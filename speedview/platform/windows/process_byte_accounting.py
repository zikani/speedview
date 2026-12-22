"""Windows-native per-process byte accounting and live rate sampling.

Priority order for byte attribution:
1. Windows ETW kernel network events (`Microsoft-Windows-Kernel-Network`) when
   available and running with sufficient privileges (exact per-PID/exe bytes).
2. WinDivert engine cumulative `app_bytes` counters published in
   `windivert_engine.json` when the shaping engine is active and fresh (exact
   packet-level per-exe bytes).
3. Honest fallback indicator (`estimated_fallback`) so the caller keeps using
   `DataUsageTracker.record_traffic()` socket-count estimates clearly labeled as
   Estimated.

PID-to-executable resolution always binds cached PIDs to process `create_time`
so PID reuse cannot misattribute bytes across unrelated applications.
"""

import json
import logging
import os
import platform
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

import psutil

from speedview.config.config import WINDIVERT_ENGINE_STATUS_FILE
from speedview.models.firewall_app import canonical_identity_key, canonicalize_executable_path

logger = logging.getLogger(__name__)

STATUS_STALE_SECONDS = 15.0
EXACT_ETW_METHOD = "windows_etw_kernel_network"
EXACT_WINDIVERT_METHOD = "windivert_packet_count"
ESTIMATED_FALLBACK_METHOD = "estimated_socket_count"

MODE_EXACT_ETW = "exact_etw"
MODE_EXACT_WINDIVERT = "exact_windivert"
MODE_ESTIMATED_FALLBACK = "estimated_fallback"

MODE_LABELS = {
    MODE_EXACT_ETW: "Exact • ETW",
    MODE_EXACT_WINDIVERT: "Exact • WinDivert",
    MODE_ESTIMATED_FALLBACK: "Estimated • Socket Share",
}

_PID_CACHE_TTL_SECONDS = 300.0


def format_rate_bps(bytes_per_sec: float) -> str:
    """Format a live byte/sec throughput figure into a compact label (e.g. '2.4 MB/s')."""
    val = max(0.0, float(bytes_per_sec or 0.0))
    if val < 1.0:
        return "0 B/s"
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if val < 1024.0 or unit == "GB/s":
            if unit == "B/s":
                return f"{int(round(val))} {unit}"
            if val >= 100.0:
                return f"{val:.0f} {unit}"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(round(val))} B/s"


def _default_pid_resolver_factory(process_factory_fn: Optional[Callable[[int], Any]] = None):
    factory = process_factory_fn or psutil.Process
    # pid -> (exe_key, display_name, canon_path, create_time, cached_at)
    cache: Dict[int, Tuple[str, str, str, float, float]] = {}

    def resolve(pid: int, now: float) -> Optional[Tuple[str, str, str]]:
        if not pid or pid <= 0:
            return None
        try:
            proc = factory(int(pid))
            ct_fn = getattr(proc, "create_time", None)
            if not callable(ct_fn):
                return None
            live_ct = float(ct_fn())
        except Exception:
            cache.pop(int(pid), None)
            return None

        cached = cache.get(int(pid))
        if cached is not None and now - cached[4] < _PID_CACHE_TTL_SECONDS:
            if abs(cached[3] - live_ct) <= 1e-6:
                return cached[0], cached[1], cached[2]
            cache.pop(int(pid), None)

        try:
            raw_exe = proc.exe()
            canon = canonicalize_executable_path(raw_exe)
            if not canon:
                cache.pop(int(pid), None)
                return None
            exe_key = canonical_identity_key(canon)
            disp_name = ""
            name_fn = getattr(proc, "name", None)
            if callable(name_fn):
                disp_name = str(name_fn() or "").strip()
            if not disp_name:
                disp_name = os.path.basename(canon.replace("\\", "/"))
            cache[int(pid)] = (exe_key, disp_name, canon, live_ct, now)
            return exe_key, disp_name, canon
        except Exception:
            cache.pop(int(pid), None)
            return None

    return resolve


class WindowsEtwNetworkAccountant:
    """Windows-native ETW kernel network byte accountant with injectable backend.

    When running on Windows without an injected backend, it probes for the
    `Microsoft-Windows-Kernel-Network` ETW session via `advapi32` and degrades
    cleanly if the process is unelevated or the session cannot be opened.
    """

    def __init__(
        self,
        backend: Any = None,
        platform_name: Optional[str] = None,
        process_factory_fn: Optional[Callable[[int], Any]] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ):
        self._platform = platform_name or platform.system()
        self._backend = backend
        self._monotonic = monotonic_fn
        self._resolve_pid = _default_pid_resolver_factory(process_factory_fn)
        self._available = False
        self._reason = "ETW kernel network accounting is Windows-only."
        self._lock = threading.Lock()
        self._started = False

        if self._backend is not None:
            self._available = bool(getattr(self._backend, "available", True))
            self._reason = str(getattr(self._backend, "reason", "ETW backend ready.") or "ETW backend ready.")
        elif self._platform == "Windows":
            self._probe_windows_etw()

    def _probe_windows_etw(self) -> None:
        try:
            import ctypes  # noqa: PLC0415

            advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
            shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
            is_admin = bool(shell32.IsUserAnAdmin())
            if not is_admin:
                self._available = False
                self._reason = "Windows ETW requires administrator privileges; falling back cleanly."
                return
            if hasattr(advapi32, "StartTraceW") and hasattr(advapi32, "ControlTraceW"):
                # Native real-time ETW consumer loop requires a registered TraceEvent callback;
                # keep availability conservative until a live backend attaches events.
                self._available = False
                self._reason = "Windows ETW real-time trace consumer inactive; checking WinDivert counters."
            else:
                self._available = False
                self._reason = "advapi32 ETW APIs unavailable."
        except Exception as exc:
            self._available = False
            self._reason = f"Windows ETW probe failed: {exc}"

    @property
    def available(self) -> bool:
        return self._available

    @property
    def reason(self) -> str:
        return self._reason

    def start(self) -> bool:
        if not self._available or self._backend is None:
            return False
        with self._lock:
            if self._started:
                return True
            start_fn = getattr(self._backend, "start", None)
            if callable(start_fn):
                ok = bool(start_fn())
                self._started = ok
                return ok
            self._started = True
            return True

    def stop(self) -> None:
        if self._backend is None:
            return
        with self._lock:
            stop_fn = getattr(self._backend, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                except Exception:
                    pass
            self._started = False

    def drain_deltas(self, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """Return per-exe byte deltas `{exe_key: {recv, sent, display_name, executable_path}}`.

        Accepts backend events as dicts or tuples with either:
        - `pid` + `recv`/`sent` (resolved through `create_time`-bound PID cache)
        - or pre-resolved `executable_path` + `recv`/`sent`.
        """
        if not self._available or self._backend is None:
            return {}
        drain_fn = getattr(self._backend, "drain_events", None)
        if not callable(drain_fn):
            return {}
        ts = self._monotonic() if now is None else float(now)
        try:
            raw_events = drain_fn() or []
        except Exception as exc:
            logger.debug("ETW drain_events failed: %s", exc)
            return {}

        aggregated: Dict[str, Dict[str, Any]] = {}
        for evt in raw_events:
            if not isinstance(evt, dict):
                continue
            recv_b = max(0, int(evt.get("recv", 0) or 0))
            sent_b = max(0, int(evt.get("sent", 0) or 0))
            if recv_b == 0 and sent_b == 0:
                continue

            exe_key = ""
            disp_name = str(evt.get("display_name") or "").strip()
            exe_path = canonicalize_executable_path(evt.get("executable_path")) or ""

            if evt.get("pid") is not None:
                resolved = self._resolve_pid(int(evt["pid"]), ts)
                if resolved is None:
                    # Drop unresolvable or stale PID events rather than misattributing
                    continue
                exe_key, r_disp, r_path = resolved
                if not disp_name:
                    disp_name = r_disp
                if not exe_path:
                    exe_path = r_path
            elif exe_path:
                exe_key = canonical_identity_key(exe_path)
                if not disp_name:
                    disp_name = os.path.basename(exe_path.replace("\\", "/"))
            else:
                continue

            bucket = aggregated.get(exe_key)
            if bucket is None:
                bucket = {
                    "recv": 0,
                    "sent": 0,
                    "display_name": disp_name or exe_key,
                    "executable_path": exe_path,
                }
                aggregated[exe_key] = bucket
            bucket["recv"] += recv_b
            bucket["sent"] += sent_b

        return aggregated


class ProcessByteAccountingService:
    """Unified per-process byte delta and live upload/download rate service."""

    def __init__(
        self,
        etw_accountant: Optional[WindowsEtwNetworkAccountant] = None,
        windivert_status_path: Optional[str] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wall_time_fn: Callable[[], float] = time.time,
        stale_seconds: float = STATUS_STALE_SECONDS,
    ):
        self._etw = etw_accountant or WindowsEtwNetworkAccountant()
        self._status_path = windivert_status_path or WINDIVERT_ENGINE_STATUS_FILE
        self._monotonic = monotonic_fn
        self._wall_time = wall_time_fn
        self._stale_seconds = float(stale_seconds)
        self._lock = threading.Lock()

        self._prev_wd_counters: Dict[str, Tuple[int, int]] = {}
        self._last_sample_mono: Optional[float] = None
        self._last_mode = MODE_ESTIMATED_FALLBACK
        self._live_rates: Dict[str, Dict[str, Any]] = {}
        self._rate_by_name: Dict[str, Dict[str, Any]] = {}

    def _read_windivert_app_bytes(self) -> Tuple[Optional[Dict[str, Dict[str, Any]]], bool]:
        path = self._status_path
        if not path or not os.path.exists(path):
            return None, False
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if not isinstance(payload, dict):
                return None, False
            updated_at = float(payload.get("updated_at", 0.0) or 0.0)
            if updated_at <= 0 or (self._wall_time() - updated_at) > self._stale_seconds:
                return None, False
            status = str(payload.get("status", "")).lower()
            if status in ("stopped", "idle", ""):
                return None, False
            app_bytes = payload.get("app_bytes")
            if not isinstance(app_bytes, dict):
                return None, False
            return app_bytes, True
        except Exception:
            return None, False

    def _update_rates_locked(
        self,
        deltas: Dict[str, Dict[str, Any]],
        dt_seconds: float,
        source_mode: str,
        estimated: bool,
    ) -> None:
        safe_dt = max(0.25, float(dt_seconds))
        new_rates: Dict[str, Dict[str, Any]] = {}
        new_by_name: Dict[str, Dict[str, Any]] = {}
        for key, rec in deltas.items():
            recv_b = max(0, int(rec.get("recv", 0) or 0))
            sent_b = max(0, int(rec.get("sent", 0) or 0))
            disp = str(rec.get("display_name") or key)
            exe_path = str(rec.get("executable_path") or "")
            rate_entry = {
                "down_bps": recv_b / safe_dt,
                "up_bps": sent_b / safe_dt,
                "source": source_mode,
                "estimated": estimated,
                "display_name": disp,
                "executable_path": exe_path,
            }
            new_rates[key] = rate_entry
            norm_disp = disp.strip().lower()
            if norm_disp:
                new_by_name[norm_disp] = rate_entry
            if exe_path:
                stem = os.path.basename(exe_path.replace("\\", "/")).lower()
                if stem:
                    new_by_name.setdefault(stem, rate_entry)
                    if stem.endswith(".exe"):
                        new_by_name.setdefault(stem[:-4], rate_entry)
        self._live_rates = new_rates
        self._rate_by_name = new_by_name

    def sample_deltas(self, now: Optional[float] = None) -> Tuple[str, str, Dict[str, Dict[str, Any]]]:
        """Sample exact per-app byte deltas and refresh live rate map.

        Returns `(mode, attribution_method, deltas_dict)`. When `mode == MODE_ESTIMATED_FALLBACK`,
        `deltas_dict` is empty and the caller should fall back to socket-count estimation.
        """
        mono = self._monotonic() if now is None else float(now)
        with self._lock:
            dt = (mono - self._last_sample_mono) if self._last_sample_mono is not None else 1.0
            if dt < 0.1:
                dt = 1.0

            # 1. Preferred: Windows ETW exact kernel network counters
            if self._etw.available:
                self._etw.start()
                etw_deltas = self._etw.drain_deltas(now=mono)
                self._last_mode = MODE_EXACT_ETW
                self._last_sample_mono = mono
                self._update_rates_locked(etw_deltas, dt, MODE_EXACT_ETW, estimated=False)
                return MODE_EXACT_ETW, EXACT_ETW_METHOD, etw_deltas

            # 2. Secondary: Fresh WinDivert engine cumulative packet byte counters
            app_bytes, wd_fresh = self._read_windivert_app_bytes()
            if wd_fresh and app_bytes is not None:
                wd_deltas: Dict[str, Dict[str, Any]] = {}
                for key, raw in app_bytes.items():
                    if not isinstance(raw, dict):
                        continue
                    cur_recv = max(0, int(raw.get("recv", 0) or 0))
                    cur_sent = max(0, int(raw.get("sent", 0) or 0))
                    prev_recv, prev_sent = self._prev_wd_counters.get(key, (0, 0))
                    # Engine restart resets cumulative counters -> treat current values as new delta
                    d_recv = cur_recv - prev_recv if cur_recv >= prev_recv else cur_recv
                    d_sent = cur_sent - prev_sent if cur_sent >= prev_sent else cur_sent
                    self._prev_wd_counters[key] = (cur_recv, cur_sent)
                    if d_recv > 0 or d_sent > 0:
                        wd_deltas[key] = {
                            "recv": d_recv,
                            "sent": d_sent,
                            "display_name": str(raw.get("display_name") or key),
                            "executable_path": str(raw.get("executable_path") or ""),
                        }
                self._last_mode = MODE_EXACT_WINDIVERT
                self._last_sample_mono = mono
                self._update_rates_locked(wd_deltas, dt, MODE_EXACT_WINDIVERT, estimated=False)
                return MODE_EXACT_WINDIVERT, EXACT_WINDIVERT_METHOD, wd_deltas

            # 3. Honest fallback when neither exact Windows source is active
            self._last_mode = MODE_ESTIMATED_FALLBACK
            self._last_sample_mono = mono
            return MODE_ESTIMATED_FALLBACK, ESTIMATED_FALLBACK_METHOD, {}

    def record_estimated_rates(
        self,
        total_down_bps: float,
        total_up_bps: float,
        active_weights: Dict[str, int],
        app_paths: Optional[Dict[str, str]] = None,
    ) -> None:
        """Populate honest estimated live per-app rates when in socket-share fallback mode."""
        with self._lock:
            if self._last_mode != MODE_ESTIMATED_FALLBACK:
                return
            total_w = sum(max(0, int(w)) for w in (active_weights or {}).values())
            if total_w <= 0:
                self._live_rates = {}
                self._rate_by_name = {}
                return
            paths = app_paths or {}
            deltas_proxy: Dict[str, Dict[str, Any]] = {}
            for app_name, w in active_weights.items():
                weight = max(0, int(w))
                if weight <= 0:
                    continue
                share = weight / float(total_w)
                exe_path = str(paths.get(app_name) or "")
                key = canonical_identity_key(exe_path, app_name)
                deltas_proxy[key] = {
                    "recv": int(round(max(0.0, float(total_down_bps or 0.0)) * share)),
                    "sent": int(round(max(0.0, float(total_up_bps or 0.0)) * share)),
                    "display_name": app_name,
                    "executable_path": exe_path,
                }
            self._update_rates_locked(deltas_proxy, 1.0, MODE_ESTIMATED_FALLBACK, estimated=True)

    def accounting_status(self) -> Dict[str, Any]:
        with self._lock:
            mode = self._last_mode
        return {
            "mode": mode,
            "label": MODE_LABELS.get(mode, MODE_LABELS[MODE_ESTIMATED_FALLBACK]),
            "exact": mode != MODE_ESTIMATED_FALLBACK,
            "etw_reason": self._etw.reason,
        }

    def get_live_rates(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._live_rates.items()}

    def get_rate_for_app(self, identity_key: str = "", display_name: str = "") -> Dict[str, Any]:
        with self._lock:
            if identity_key and identity_key in self._live_rates:
                return dict(self._live_rates[identity_key])
            norm = (display_name or "").strip().lower()
            if norm and norm in self._rate_by_name:
                return dict(self._rate_by_name[norm])
            if norm.endswith(".exe") and norm[:-4] in self._rate_by_name:
                return dict(self._rate_by_name[norm[:-4]])
            if norm and f"{norm}.exe" in self._rate_by_name:
                return dict(self._rate_by_name[f"{norm}.exe"])
        return {
            "down_bps": 0.0,
            "up_bps": 0.0,
            "source": self._last_mode,
            "estimated": self._last_mode == MODE_ESTIMATED_FALLBACK,
        }

    def shutdown(self) -> None:
        self._etw.stop()
