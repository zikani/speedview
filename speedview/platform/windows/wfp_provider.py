"""Windows Filtering Platform (WFP / fwpuclnt.dll) kernel-level per-app blocking.

Provides an aggressive enforcement layer below Windows Defender Firewall rules
by installing deterministic per-executable FWP_ACTION_BLOCK filters at the ALE
connect/recv-accept layers (IPv4 + IPv6) inside SpeedView's own WFP sublayer.
"""

import ctypes
import hashlib
import logging
import platform
from typing import Any, Callable, Dict, Optional
import uuid

from speedview.models.firewall_app import canonical_identity_key, canonicalize_executable_path
from speedview.platform.windows.com_runtime import (
    ServiceUnavailableError,
    WindowsProviderError,
    check_windows_service_running,
    is_admin,
)


logger = logging.getLogger(__name__)

# Deterministic SpeedView WFP Sublayer GUID
SPEEDVIEW_WFP_SUBLAYER_UUID = uuid.UUID("7f3d9a12-4c8b-4a31-9e1e-22c8a71d0f01")

# Well-known Windows WFP Layer & Condition GUIDs (fwpmu.h)
FWPM_LAYER_ALE_AUTH_CONNECT_V4 = uuid.UUID("c38d57d1-05a7-4c33-904f-7fbceee60e82")
FWPM_LAYER_ALE_AUTH_CONNECT_V6 = uuid.UUID("4a72393b-319f-44bc-84c3-ba54dcb3b6b4")
FWPM_LAYER_ALE_AUTH_RECV_ACCEPT_V4 = uuid.UUID("e1cd9fe7-f4b5-4273-96c0-592e487b8650")
FWPM_LAYER_ALE_AUTH_RECV_ACCEPT_V6 = uuid.UUID("a3b42c97-9f04-4672-b87e-cee9c483257f")
FWPM_CONDITION_ALE_APP_ID = uuid.UUID("d78e1e87-8644-4ea5-9437-d809ecefc971")

_WFP_BLOCK_LAYERS = (
    ("connect_v4", FWPM_LAYER_ALE_AUTH_CONNECT_V4),
    ("connect_v6", FWPM_LAYER_ALE_AUTH_CONNECT_V6),
    ("recv_v4", FWPM_LAYER_ALE_AUTH_RECV_ACCEPT_V4),
    ("recv_v6", FWPM_LAYER_ALE_AUTH_RECV_ACCEPT_V6),
)

FWPM_SUBLAYER_FLAG_PERSISTENT = 0x00000001
FWPM_FILTER_FLAG_PERSISTENT = 0x00000001
FWPM_FILTER_FLAG_INDEXED = 0x00000040
FWP_MATCH_EQUAL = 0
FWP_UINT64 = 4
FWP_BYTE_BLOB_TYPE = 12
FWP_EMPTY = 0
FWP_ACTION_BLOCK = 0x00000001 | 0x00001000  # FWP_ACTION_FLAG_TERMINATING | 1 -> 0x1001
RPC_C_AUTHN_WINNT = 10
FWP_E_ALREADY_EXISTS = 0x80320009
FWP_E_FILTER_NOT_FOUND = 0x80320003
FWP_E_SUBLAYER_NOT_FOUND = 0x80320007
FWP_E_INVALID_FLAGS = 0x8032000E
FWP_E_INVALID_PARAMETER = 0x8032000D
E_INVALIDARG = 0x80070057
MAX_WFP_FILTER_WEIGHT = 0xFFFFFFFFFFFFFFFF


def _strip_verbatim_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: uuid.UUID) -> "_GUID":
        raw = value.bytes_le
        g = cls()
        ctypes.memmove(ctypes.byref(g), raw, 16)
        return g


class _FWP_BYTE_BLOB(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("data", ctypes.POINTER(ctypes.c_uint8)),
    ]


class _FWPM_DISPLAY_DATA0(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_wchar_p),
        ("description", ctypes.c_wchar_p),
    ]


class _FWP_VALUE0_UNION(ctypes.Union):
    _fields_ = [
        ("uint64", ctypes.POINTER(ctypes.c_uint64)),
        ("byteBlob", ctypes.POINTER(_FWP_BYTE_BLOB)),
    ]


class _FWP_VALUE0(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("value", _FWP_VALUE0_UNION),
    ]


class _FWPM_FILTER_CONDITION0(ctypes.Structure):
    _fields_ = [
        ("fieldKey", _GUID),
        ("matchType", ctypes.c_int),
        ("conditionValue", _FWP_VALUE0),
    ]


class _FWPM_ACTION0_UNION(ctypes.Union):
    _fields_ = [
        ("filterType", _GUID),
        ("calloutKey", _GUID),
    ]


class _FWPM_ACTION0(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("actionKey", _FWPM_ACTION0_UNION),
    ]


class _FWPM_CONTEXT_UNION(ctypes.Union):
    _fields_ = [
        ("rawContext", ctypes.c_uint64),
        ("providerContextKey", _GUID),
    ]


class _FWPM_FILTER0(ctypes.Structure):
    _fields_ = [
        ("filterKey", _GUID),
        ("displayData", _FWPM_DISPLAY_DATA0),
        ("flags", ctypes.c_uint32),
        ("providerKey", ctypes.POINTER(_GUID)),
        ("providerData", _FWP_BYTE_BLOB),
        ("layerKey", _GUID),
        ("subLayerKey", _GUID),
        ("weight", _FWP_VALUE0),
        ("numFilterConditions", ctypes.c_uint32),
        ("filterCondition", ctypes.POINTER(_FWPM_FILTER_CONDITION0)),
        ("action", _FWPM_ACTION0),
        ("context", _FWPM_CONTEXT_UNION),
        ("reserved", ctypes.POINTER(_GUID)),
        ("filterId", ctypes.c_uint64),
        ("effectiveWeight", _FWP_VALUE0),
    ]


class _FWPM_SUBLAYER0(ctypes.Structure):
    _fields_ = [
        ("subLayerKey", _GUID),
        ("displayData", _FWPM_DISPLAY_DATA0),
        ("flags", ctypes.c_uint32),
        ("providerKey", ctypes.POINTER(_GUID)),
        ("providerData", _FWP_BYTE_BLOB),
        ("weight", ctypes.c_uint16),
    ]


def build_wfp_filter_uuids(canonical_exe: str) -> Dict[str, uuid.UUID]:
    """Build deterministic per-app filter UUIDs across all enforced WFP layers."""
    key = canonical_identity_key(canonical_exe)
    out: Dict[str, uuid.UUID] = {}
    for label, _layer_guid in _WFP_BLOCK_LAYERS:
        digest = hashlib.sha256(f"speedview-wfp:{key}:{label}".encode("utf-8")).digest()[:16]
        out[label] = uuid.UUID(bytes=digest)
    return out


class _Win32WfpBackend:
    """Direct ctypes bridge to Windows fwpuclnt.dll."""

    def __init__(self):
        self._dll = ctypes.WinDLL("fwpuclnt", use_last_error=True)
        self._dll.FwpmEngineOpen0.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._dll.FwpmEngineOpen0.restype = ctypes.c_uint32
        self._dll.FwpmEngineClose0.argtypes = [ctypes.c_void_p]
        self._dll.FwpmEngineClose0.restype = ctypes.c_uint32
        self._dll.FwpmGetAppIdFromFileName0.argtypes = [
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.POINTER(_FWP_BYTE_BLOB)),
        ]
        self._dll.FwpmGetAppIdFromFileName0.restype = ctypes.c_uint32
        self._dll.FwpmFreeMemory0.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        self._dll.FwpmFreeMemory0.restype = None
        self._dll.FwpmSubLayerAdd0.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_FWPM_SUBLAYER0),
            ctypes.c_void_p,
        ]
        self._dll.FwpmSubLayerAdd0.restype = ctypes.c_uint32
        self._dll.FwpmFilterAdd0.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_FWPM_FILTER0),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint64),
        ]
        self._dll.FwpmFilterAdd0.restype = ctypes.c_uint32
        self._dll.FwpmFilterDeleteByKey0.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
        ]
        self._dll.FwpmFilterDeleteByKey0.restype = ctypes.c_uint32
        self._dll.FwpmSubLayerDeleteByKey0.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
        ]
        self._dll.FwpmSubLayerDeleteByKey0.restype = ctypes.c_uint32
        self._dll.FwpmFilterGetByKey0.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.POINTER(_FWPM_FILTER0)),
        ]
        self._dll.FwpmFilterGetByKey0.restype = ctypes.c_uint32
        self._dll.FwpmTransactionBegin0.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self._dll.FwpmTransactionBegin0.restype = ctypes.c_uint32
        self._dll.FwpmTransactionCommit0.argtypes = [ctypes.c_void_p]
        self._dll.FwpmTransactionCommit0.restype = ctypes.c_uint32
        self._dll.FwpmTransactionAbort0.argtypes = [ctypes.c_void_p]
        self._dll.FwpmTransactionAbort0.restype = ctypes.c_uint32

    def _open_engine(self) -> ctypes.c_void_p:
        handle = ctypes.c_void_p()
        rc = self._dll.FwpmEngineOpen0(None, RPC_C_AUTHN_WINNT, None, None, ctypes.byref(handle))
        if rc != 0 or not handle.value:
            raise WindowsProviderError(f"FwpmEngineOpen0 failed (0x{rc:08X})", hresult=rc)
        return handle

    def _close_engine(self, handle: ctypes.c_void_p) -> None:
        if handle and handle.value:
            self._dll.FwpmEngineClose0(handle)

    def _begin_tx(self, engine: ctypes.c_void_p) -> bool:
        rc = self._dll.FwpmTransactionBegin0(engine, 0)
        if rc != 0:
            raise WindowsProviderError(f"FwpmTransactionBegin0 failed (0x{rc:08X})", hresult=rc)
        return True

    def _commit_tx(self, engine: ctypes.c_void_p) -> None:
        rc = self._dll.FwpmTransactionCommit0(engine)
        if rc != 0:
            raise WindowsProviderError(f"FwpmTransactionCommit0 failed (0x{rc:08X})", hresult=rc)

    def _abort_tx(self, engine: ctypes.c_void_p) -> None:
        try:
            self._dll.FwpmTransactionAbort0(engine)
        except Exception:
            pass

    def _ensure_sublayer(self, engine: ctypes.c_void_p) -> None:
        sub = _FWPM_SUBLAYER0()
        sub.subLayerKey = _GUID.from_uuid(SPEEDVIEW_WFP_SUBLAYER_UUID)
        sub.displayData.name = "SpeedView Aggressive Enforcement"
        sub.displayData.description = "SpeedView kernel WFP sublayer for per-app blocking"
        sub.flags = FWPM_SUBLAYER_FLAG_PERSISTENT
        sub.weight = 0xFFFF
        rc = self._dll.FwpmSubLayerAdd0(engine, ctypes.byref(sub), None)
        if rc not in (0, FWP_E_ALREADY_EXISTS):
            raise WindowsProviderError(f"FwpmSubLayerAdd0 failed (0x{rc:08X})", hresult=rc)

    def block_app(self, canonical_exe: str, display_name: str = "") -> int:
        wfp_exe = _strip_verbatim_prefix(canonical_exe)
        engine = self._open_engine()
        app_id_ptr = ctypes.POINTER(_FWP_BYTE_BLOB)()
        in_tx = False
        try:
            in_tx = self._begin_tx(engine)
            self._ensure_sublayer(engine)
            rc = self._dll.FwpmGetAppIdFromFileName0(wfp_exe, ctypes.byref(app_id_ptr))
            if rc != 0 or not app_id_ptr:
                raise WindowsProviderError(
                    f"FwpmGetAppIdFromFileName0 failed for {wfp_exe} (0x{rc:08X})",
                    hresult=rc,
                )

            uuids = build_wfp_filter_uuids(canonical_exe)
            added = 0
            label = display_name or wfp_exe
            max_weight = ctypes.c_uint64(MAX_WFP_FILTER_WEIGHT)
            for suffix, layer_uuid in _WFP_BLOCK_LAYERS:
                filt_uuid = uuids[suffix]
                filt_guid = _GUID.from_uuid(filt_uuid)
                # Remove prior filter if present so updates are idempotent
                self._dll.FwpmFilterDeleteByKey0(engine, ctypes.byref(filt_guid))

                cond = _FWPM_FILTER_CONDITION0()
                cond.fieldKey = _GUID.from_uuid(FWPM_CONDITION_ALE_APP_ID)
                cond.matchType = FWP_MATCH_EQUAL
                cond.conditionValue.type = FWP_BYTE_BLOB_TYPE
                cond.conditionValue.value.byteBlob = app_id_ptr

                filt = _FWPM_FILTER0()
                filt.filterKey = filt_guid
                filt.displayData.name = f"SpeedView WFP Block ({label} - {suffix})"
                filt.displayData.description = f"Kernel ALE block for {wfp_exe}"
                filt.flags = FWPM_FILTER_FLAG_PERSISTENT | FWPM_FILTER_FLAG_INDEXED
                filt.layerKey = _GUID.from_uuid(layer_uuid)
                filt.subLayerKey = _GUID.from_uuid(SPEEDVIEW_WFP_SUBLAYER_UUID)
                filt.weight.type = FWP_UINT64
                filt.weight.value.uint64 = ctypes.pointer(max_weight)
                filt.numFilterConditions = 1
                filt.filterCondition = ctypes.pointer(cond)
                filt.action.type = FWP_ACTION_BLOCK

                filter_id = ctypes.c_uint64(0)
                add_rc = self._dll.FwpmFilterAdd0(engine, ctypes.byref(filt), None, ctypes.byref(filter_id))
                if add_rc in (FWP_E_INVALID_FLAGS, FWP_E_INVALID_PARAMETER, E_INVALIDARG):
                    filt.flags = FWPM_FILTER_FLAG_PERSISTENT
                    add_rc = self._dll.FwpmFilterAdd0(engine, ctypes.byref(filt), None, ctypes.byref(filter_id))
                if add_rc != 0:
                    raise WindowsProviderError(
                        f"FwpmFilterAdd0 failed on {suffix} (0x{add_rc:08X})",
                        hresult=add_rc,
                    )
                added += 1

            self._commit_tx(engine)
            in_tx = False
            return added
        finally:
            if in_tx:
                self._abort_tx(engine)
            if app_id_ptr:
                raw_ptr = ctypes.c_void_p(ctypes.cast(app_id_ptr, ctypes.c_void_p).value)
                if raw_ptr.value:
                    self._dll.FwpmFreeMemory0(ctypes.byref(raw_ptr))
            self._close_engine(engine)

    def unblock_app(self, canonical_exe: str) -> int:
        engine = self._open_engine()
        removed = 0
        in_tx = False
        try:
            in_tx = self._begin_tx(engine)
            for filt_uuid in build_wfp_filter_uuids(canonical_exe).values():
                guid = _GUID.from_uuid(filt_uuid)
                rc = self._dll.FwpmFilterDeleteByKey0(engine, ctypes.byref(guid))
                if rc == 0:
                    removed += 1
                elif rc != FWP_E_FILTER_NOT_FOUND:
                    logger.debug("FwpmFilterDeleteByKey0 rc=0x%08X", rc)
            self._commit_tx(engine)
            in_tx = False
            return removed
        finally:
            if in_tx:
                self._abort_tx(engine)
            self._close_engine(engine)

    def is_app_blocked(self, canonical_exe: str) -> bool:
        engine = self._open_engine()
        try:
            uuids = build_wfp_filter_uuids(canonical_exe)
            found = 0
            for filt_uuid in uuids.values():
                guid = _GUID.from_uuid(filt_uuid)
                filt_ptr = ctypes.POINTER(_FWPM_FILTER0)()
                rc = self._dll.FwpmFilterGetByKey0(engine, ctypes.byref(guid), ctypes.byref(filt_ptr))
                if rc == 0 and filt_ptr:
                    found += 1
                    raw_ptr = ctypes.c_void_p(ctypes.cast(filt_ptr, ctypes.c_void_p).value)
                    if raw_ptr.value:
                        self._dll.FwpmFreeMemory0(ctypes.byref(raw_ptr))
            return found == len(uuids)
        finally:
            self._close_engine(engine)

    def clear_app_filters(self, canonical_exes: Any) -> int:
        engine = self._open_engine()
        removed = 0
        in_tx = False
        try:
            in_tx = self._begin_tx(engine)
            for exe in canonical_exes:
                for filt_uuid in build_wfp_filter_uuids(exe).values():
                    guid = _GUID.from_uuid(filt_uuid)
                    rc = self._dll.FwpmFilterDeleteByKey0(engine, ctypes.byref(guid))
                    if rc == 0:
                        removed += 1
            self._commit_tx(engine)
            in_tx = False
            return removed
        finally:
            if in_tx:
                self._abort_tx(engine)
            self._close_engine(engine)


class WindowsWfpProvider:
    """Managed wrapper around Windows Filtering Platform (BFE / fwpuclnt.dll)."""

    def __init__(
        self,
        platform_name: Optional[str] = None,
        service_check_fn: Optional[Callable[[str], Optional[bool]]] = None,
        is_admin_fn: Optional[Callable[[], bool]] = None,
        backend: Optional[Any] = None,
    ):
        self._platform = platform_name or platform.system()
        self._service_check_fn = service_check_fn or check_windows_service_running
        self._is_admin_fn = is_admin_fn or is_admin
        self._backend = backend

    @property
    def is_windows(self) -> bool:
        return self._platform == "Windows"

    def _get_backend(self) -> Any:
        if self._backend is not None:
            return self._backend
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Filtering Platform requires Windows.")
        self._backend = _Win32WfpBackend()
        return self._backend

    def is_available(self) -> bool:
        if not self.is_windows:
            return False
        bfe = self._service_check_fn("BFE")
        return bfe is not False

    def block_app(self, executable_path: str, display_name: str = "") -> int:
        """Install kernel WFP ALE block filters for `executable_path`. Returns filter count added."""
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            raise ValueError("Canonical executable path required for WFP block.")
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Filtering Platform requires Windows.")
        if not self.is_available():
            raise ServiceUnavailableError("Windows Base Filtering Engine (BFE) service is not running.")
        if not self._is_admin_fn():
            raise WindowsProviderError("Administrator privileges required for kernel WFP filter writes.")
        return int(self._get_backend().block_app(canon, display_name))

    def unblock_app(self, executable_path: str) -> int:
        """Remove SpeedView WFP ALE block filters for `executable_path`."""
        canon = canonicalize_executable_path(executable_path)
        if not canon or not self.is_windows:
            return 0
        if not self.is_available():
            return 0
        if not self._is_admin_fn():
            return 0
        return int(self._get_backend().unblock_app(canon))

    def is_app_blocked(self, executable_path: str) -> bool:
        """Verify all SpeedView WFP kernel block filters for `executable_path` exist in BFE."""
        canon = canonicalize_executable_path(executable_path)
        if not canon or not self.is_windows or not self.is_available() or not self._is_admin_fn():
            return False
        backend = self._get_backend()
        checker = getattr(backend, "is_app_blocked", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(canon))
        except Exception:
            return False

    def clear_app_filters(self, executable_paths: Any) -> int:
        """Atomically remove SpeedView WFP block filters for a collection of executables."""
        if not self.is_windows or not self.is_available() or not self._is_admin_fn():
            return 0
        canons = [c for p in (executable_paths or []) if (c := canonicalize_executable_path(p))]
        if not canons:
            return 0
        backend = self._get_backend()
        clearer = getattr(backend, "clear_app_filters", None)
        if callable(clearer):
            return int(clearer(canons))
        removed = 0
        for canon in canons:
            removed += int(backend.unblock_app(canon))
        return removed
