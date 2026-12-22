"""Windows active TCP connection termination helper (iphlpapi.dll SetTcpEntry).

Used by aggressive firewall enforcement and bandwidth re-pacing to immediately
sever existing established IPv4 TCP sockets owned by a specific canonical
executable path so active flows cannot bypass newly installed block/throttle rules.
"""

import ctypes
import logging
import platform
import socket
import struct
from typing import Any, Callable, Iterable, Optional, Set

import psutil

from speedview.models.firewall_app import canonical_identity_key, canonicalize_executable_path


logger = logging.getLogger(__name__)

MIB_TCP_STATE_DELETE_TCB = 12


class _MIB_TCPROW(ctypes.Structure):
    _fields_ = [
        ("dwState", ctypes.c_ulong),
        ("dwLocalAddr", ctypes.c_ulong),
        ("dwLocalPort", ctypes.c_ulong),
        ("dwRemoteAddr", ctypes.c_ulong),
        ("dwRemotePort", ctypes.c_ulong),
    ]


_IPHLPAPI_DLL: Any = None


def _get_iphlpapi() -> Any:
    """Lazily load and cache iphlpapi.dll with SetTcpEntry signature configured once."""
    global _IPHLPAPI_DLL
    if _IPHLPAPI_DLL is None:
        dll = ctypes.WinDLL("iphlpapi", use_last_error=True)
        dll.SetTcpEntry.argtypes = [ctypes.POINTER(_MIB_TCPROW)]
        dll.SetTcpEntry.restype = ctypes.c_ulong
        _IPHLPAPI_DLL = dll
    return _IPHLPAPI_DLL


def _default_tcp4_deleter(local_ip: str, local_port: int, remote_ip: str, remote_port: int) -> bool:
    """Terminate a single IPv4 TCP TCB via cached Win32 iphlpapi.SetTcpEntry (requires elevation)."""
    if platform.system() != "Windows":
        return False
    try:
        local_addr = struct.unpack("=I", socket.inet_aton(local_ip))[0]
        remote_addr = struct.unpack("=I", socket.inet_aton(remote_ip))[0]
    except OSError:
        return False

    row = _MIB_TCPROW()
    row.dwState = MIB_TCP_STATE_DELETE_TCB
    row.dwLocalAddr = local_addr
    row.dwLocalPort = socket.htons(int(local_port) & 0xFFFF)
    row.dwRemoteAddr = remote_addr
    row.dwRemotePort = socket.htons(int(remote_port) & 0xFFFF)

    iphlpapi = _get_iphlpapi()
    rc = int(iphlpapi.SetTcpEntry(ctypes.byref(row)))
    return rc == 0


def _pid_matches_exe(
    pid: int,
    target_key: str,
    process_factory: Callable[[int], Any],
) -> bool:
    try:
        proc = process_factory(int(pid))
        exe_path = proc.exe()
    except Exception:
        return False
    canon = canonicalize_executable_path(exe_path)
    return bool(canon and canonical_identity_key(canon) == target_key)


def _read_pid_identity(
    pid: int,
    process_factory: Callable[[int], Any],
) -> Optional[tuple]:
    """Return (canonical_exe_key, optional_create_time) or None when inaccessible/exited."""
    try:
        proc = process_factory(int(pid))
        exe_path = proc.exe()
        ct_attr = getattr(proc, "create_time", None)
        ct_val = float(ct_attr()) if callable(ct_attr) else None
    except Exception:
        return None
    canon = canonicalize_executable_path(exe_path)
    if not canon:
        return None
    return canonical_identity_key(canon), ct_val


def _terminate_conn_list(
    conns: Iterable[Any],
    target_key: str,
    proc_fn: Callable[[int], Any],
    deleter: Callable[[str, int, str, int], bool],
    verified_pids: Set[int],
    rejected_pids: Set[int],
    pid_create_times: dict,
) -> int:
    terminated = 0
    for conn in conns:
        pid = getattr(conn, "pid", None)
        if not pid:
            continue
        pid_int = int(pid)
        if pid_int in rejected_pids:
            continue
        if pid_int not in verified_pids:
            ident = _read_pid_identity(pid_int, proc_fn)
            if ident is not None and ident[0] == target_key:
                verified_pids.add(pid_int)
                if ident[1] is not None:
                    pid_create_times[pid_int] = ident[1]
            else:
                rejected_pids.add(pid_int)
                continue
        elif pid_int in pid_create_times:
            # Guard against rapid PID reuse between enumeration and termination
            ident = _read_pid_identity(pid_int, proc_fn)
            if ident is None or ident[0] != target_key:
                verified_pids.discard(pid_int)
                rejected_pids.add(pid_int)
                continue
            if ident[1] is not None and abs(ident[1] - pid_create_times[pid_int]) > 1e-6:
                verified_pids.discard(pid_int)
                rejected_pids.add(pid_int)
                continue

        status = str(getattr(conn, "status", "") or "").upper()
        if status == "LISTEN":
            continue
        laddr = getattr(conn, "laddr", None)
        raddr = getattr(conn, "raddr", None)
        if not laddr or not raddr:
            continue
        try:
            lip = str(laddr[0]).split("%", 1)[0]
            lport = int(laddr[1])
            rip = str(raddr[0]).split("%", 1)[0]
            rport = int(raddr[1])
        except (IndexError, TypeError, ValueError):
            continue
        if not lip or not rip or not lport or not rport:
            continue

        try:
            if deleter(lip, lport, rip, rport):
                terminated += 1
        except Exception as exc:
            logger.debug("TCP termination failed for pid=%s %s:%s->%s:%s: %s", pid_int, lip, lport, rip, rport, exc)
    return terminated


def terminate_executable_connections(
    executable_path: Optional[str],
    pids: Optional[Iterable[int]] = None,
    platform_name: Optional[str] = None,
    net_connections_fn: Optional[Callable[..., Any]] = None,
    process_factory: Optional[Callable[[int], Any]] = None,
    tcp_row_deleter: Optional[Callable[[str, int, str, int], bool]] = None,
    tcp6_row_deleter: Optional[Callable[[str, int, str, int], bool]] = None,
) -> int:
    """Terminate active non-listening IPv4 (and optional IPv6 hook) TCP connections for `executable_path`.

    Returns the count of TCP connections closed.
    """
    plat = platform_name or platform.system()
    if plat != "Windows" and tcp_row_deleter is None and tcp6_row_deleter is None:
        return 0

    canon = canonicalize_executable_path(executable_path)
    if not canon:
        return 0
    target_key = canonical_identity_key(canon)

    conn_fn = net_connections_fn or psutil.net_connections
    proc_fn = process_factory or psutil.Process
    deleter = tcp_row_deleter or _default_tcp4_deleter

    verified_pids: Set[int] = set()
    rejected_pids: Set[int] = set()
    pid_create_times: dict = {}

    if pids is not None:
        for pid in pids:
            try:
                pid_int = int(pid)
            except (TypeError, ValueError):
                continue
            ident = _read_pid_identity(pid_int, proc_fn)
            if ident is not None and ident[0] == target_key:
                verified_pids.add(pid_int)
                if ident[1] is not None:
                    pid_create_times[pid_int] = ident[1]
            else:
                rejected_pids.add(pid_int)

    terminated = 0
    try:
        conns_v4 = conn_fn(kind="tcp4") or []
    except Exception as exc:
        logger.debug("Could not enumerate tcp4 connections for %s: %s", canon, exc)
        conns_v4 = []

    terminated += _terminate_conn_list(
        conns_v4,
        target_key,
        proc_fn,
        deleter,
        verified_pids,
        rejected_pids,
        pid_create_times,
    )

    if tcp6_row_deleter is not None:
        try:
            conns_v6 = conn_fn(kind="tcp6") or []
        except Exception as exc:
            logger.debug("Could not enumerate tcp6 connections for %s: %s", canon, exc)
            conns_v6 = []
        terminated += _terminate_conn_list(
            conns_v6,
            target_key,
            proc_fn,
            tcp6_row_deleter,
            verified_pids,
            rejected_pids,
            pid_create_times,
        )

    return terminated
