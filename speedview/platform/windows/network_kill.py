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


def _default_tcp4_deleter(local_ip: str, local_port: int, remote_ip: str, remote_port: int) -> bool:
    """Terminate a single IPv4 TCP TCB via Win32 iphlpapi.SetTcpEntry (requires elevation)."""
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

    iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
    iphlpapi.SetTcpEntry.argtypes = [ctypes.POINTER(_MIB_TCPROW)]
    iphlpapi.SetTcpEntry.restype = ctypes.c_ulong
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


def terminate_executable_connections(
    executable_path: Optional[str],
    pids: Optional[Iterable[int]] = None,
    platform_name: Optional[str] = None,
    net_connections_fn: Optional[Callable[..., Any]] = None,
    process_factory: Optional[Callable[[int], Any]] = None,
    tcp_row_deleter: Optional[Callable[[str, int, str, int], bool]] = None,
) -> int:
    """Terminate active established/non-listening IPv4 TCP connections for `executable_path`.

    Returns the count of TCP connections closed via SetTcpEntry.
    """
    plat = platform_name or platform.system()
    if plat != "Windows" and tcp_row_deleter is None:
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

    if pids is not None:
        for pid in pids:
            try:
                pid_int = int(pid)
            except (TypeError, ValueError):
                continue
            if _pid_matches_exe(pid_int, target_key, proc_fn):
                verified_pids.add(pid_int)
            else:
                rejected_pids.add(pid_int)

    try:
        conns = conn_fn(kind="tcp4") or []
    except Exception as exc:
        logger.debug("Could not enumerate tcp4 connections for %s: %s", canon, exc)
        return 0

    terminated = 0
    for conn in conns:
        pid = getattr(conn, "pid", None)
        if not pid:
            continue
        pid_int = int(pid)
        if pid_int in rejected_pids:
            continue
        if pid_int not in verified_pids:
            if _pid_matches_exe(pid_int, target_key, proc_fn):
                verified_pids.add(pid_int)
            else:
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
            logger.debug("SetTcpEntry failed for pid=%s %s:%s->%s:%s: %s", pid_int, lip, lport, rip, rport, exc)

    return terminated
