"""WinDivert-based per-application bandwidth shaping engine (Windows only).

Runs as a persistent elevated helper process (`main.py --windivert-engine`).
It captures TCP/UDP packets through the signed WinDivert driver (bundled with
pydivert), attributes each packet to a process via the psutil connection table,
and enforces per-executable token buckets for both upload and download.

Rules are the SpeedView bandwidth policy store (bandwidth_policies.json); the
engine hot-reloads them about once per second, so the JSON store remains the
single source of truth shared with the GUI process.
"""

import ipaddress
import json
import logging
import os
import socket
import tempfile
import time
from typing import Any, Callable, Dict, Optional, Tuple

import psutil

from speedview.config.config import (
    BANDWIDTH_POLICIES_FILE,
    WINDIVERT_ENGINE_STATUS_FILE,
    WINDIVERT_ENGINE_STOP_FILE,
)
from speedview.models.bandwidth_policy import BandwidthPolicyStore
from speedview.models.firewall_app import canonical_identity_key, canonicalize_executable_path


logger = logging.getLogger("speedview.windivert_engine")

RULES_REFRESH_SECONDS = 1.0
STATUS_REFRESH_SECONDS = 2.0
RECV_TIMEOUT_SECONDS = 0.5
STATUS_STALE_SECONDS = 15.0
CONN_MAP_TTL_SECONDS = 0.5
PID_REVALIDATE_INTERVAL_SECONDS = 0.05
PID_EXE_TTL_SECONDS = 300.0
MAX_TRACKED_APPS = 512
OPEN_RETRY_SECONDS = 5.0
STATUS_REPLACE_RETRIES = 4
ENGINE_FILTER = "not loopback and (tcp or udp)"

# WinDivert driver queue tuning for high-throughput burst stability
WINDIVERT_QUEUE_LENGTH = 8192
WINDIVERT_QUEUE_TIME_MS = 2000
WINDIVERT_QUEUE_SIZE_BYTES = 4 * 1024 * 1024

PROTOCOL_TCP = 6
PROTOCOL_UDP = 17


def _protocol_number(packet: Any) -> Optional[int]:
    proto = getattr(packet, "protocol", None)
    value = getattr(proto, "value", proto)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_ANY_IPV4 = str(ipaddress.IPv4Address(0))
_ANY_IPV6 = str(ipaddress.IPv6Address(0))


def _norm_ip(raw: Any) -> str:
    text = str(raw or "").split("%", 1)[0].strip().lower()
    if text.startswith("::ffff:"):
        text = text[7:]
    return text


class TokenBucket:
    """Byte token bucket allowing one second of burst capacity at the configured rate."""

    __slots__ = ("bytes_per_sec", "tokens", "updated")

    def __init__(self, bytes_per_sec: float):
        self.bytes_per_sec = max(1.0, float(bytes_per_sec))
        self.tokens = self.bytes_per_sec
        self.updated = time.monotonic()

    def allow(self, size: int, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        elapsed = max(0.0, now - self.updated)
        self.tokens = min(self.bytes_per_sec, self.tokens + self.bytes_per_sec * elapsed)
        self.updated = now
        size = max(1, int(size))
        if self.tokens >= size:
            self.tokens -= size
            return True
        return False


class _ConnectionTable:
    """Maps (proto, local ip/port, remote ip/port) -> canonical exe identity key.

    Backed by psutil.net_connections(kind='inet'), rebuilt at most every
    CONN_MAP_TTL_SECONDS. Process->exe resolution binds PID to process
    creation time/instance identity and revalidates before reusing cached entries.
    """

    def __init__(
        self,
        net_connections_fn: Optional[Callable[..., Any]] = None,
        process_factory_fn: Optional[Callable[[int], Any]] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ):
        self._net_connections_fn = net_connections_fn or psutil.net_connections
        self._process_factory_fn = process_factory_fn or psutil.Process
        self._monotonic = monotonic_fn
        self._map: Dict[Tuple[int, str, int, str, int], int] = {}
        self._udp_local_map: Dict[Tuple[str, int], int] = {}
        # pid -> (exe_key, create_time, canon_path, cached_at)
        self._pid_exe: Dict[int, Tuple[str, Optional[float], str, float]] = {}
        self._pid_checked_at: Dict[int, float] = {}
        self._pid_checked_gen: Dict[int, int] = {}
        self._rebuild_gen = 0
        self._exe_paths: Dict[str, str] = {}
        self._built_at = 0.0
        self.conn_enum_errors = 0
        self.pid_lookup_errors = 0
        self.last_enum_error: Optional[str] = None
        self.last_lookup_error: Optional[str] = None
        self._last_rebuild_ok = True

    def get_exe_path(self, exe_key: str) -> str:
        return self._exe_paths.get(exe_key, "")

    @staticmethod
    def _proto_number(conn_type: Any) -> Optional[int]:
        if conn_type == socket.SOCK_STREAM:
            return PROTOCOL_TCP
        if conn_type == socket.SOCK_DGRAM:
            return PROTOCOL_UDP
        text = str(conn_type or "").upper()
        if "STREAM" in text:
            return PROTOCOL_TCP
        if "DGRAM" in text:
            return PROTOCOL_UDP
        return None

    def _rebuild(self, now: float) -> None:
        new_map: Dict[Tuple[int, str, int, str, int], int] = {}
        new_udp_local: Dict[Tuple[str, int], int] = {}
        try:
            conns = self._net_connections_fn(kind="inet")
            if conns is None:
                conns = []
            self._last_rebuild_ok = True
            self.last_enum_error = None
        except Exception as exc:
            self.conn_enum_errors += 1
            self._last_rebuild_ok = False
            self.last_enum_error = str(exc)
            logger.warning("net_connections enumeration failed (flows may fail open): %s", exc)
            conns = []

        for conn in conns:
            try:
                pid = getattr(conn, "pid", None)
                if not pid or getattr(conn, "status", "") == "LISTEN":
                    continue
                proto = self._proto_number(getattr(conn, "type", None))
                if proto is None:
                    continue
                laddr = getattr(conn, "laddr", None)
                raddr = getattr(conn, "raddr", None)
                if not laddr:
                    continue
                lip = _norm_ip(laddr[0])
                lport = int(laddr[1])
                if not lip or not lport:
                    continue
                if not raddr:
                    # Unconnected UDP sockets (e.g. QUIC / HTTP3 / WebRTC) often report no raddr
                    if proto == PROTOCOL_UDP:
                        new_udp_local[(lip, lport)] = int(pid)
                    continue
                rip = _norm_ip(raddr[0])
                rport = int(raddr[1])
                if not rip or not rport:
                    if proto == PROTOCOL_UDP:
                        new_udp_local[(lip, lport)] = int(pid)
                    continue
                new_map[(proto, lip, lport, rip, rport)] = int(pid)
            except Exception:
                continue

        self._map = new_map
        self._udp_local_map = new_udp_local
        self._built_at = now
        self._rebuild_gen += 1

        active_pids = set(new_map.values()) | set(new_udp_local.values())
        for pid in list(self._pid_exe.keys()):
            if pid not in active_pids:
                # Never retain PID mappings past active socket lifetime + short check,
                # and proactively prune absent PIDs whose TTL expired.
                if now - self._pid_exe[pid][3] > PID_EXE_TTL_SECONDS:
                    del self._pid_exe[pid]
                    self._pid_checked_at.pop(pid, None)
                    self._pid_checked_gen.pop(pid, None)

        if len(self._exe_paths) > MAX_TRACKED_APPS:
            live_keys = {entry[0] for entry in self._pid_exe.values()}
            for key in list(self._exe_paths.keys()):
                if key not in live_keys and len(self._exe_paths) > MAX_TRACKED_APPS // 2:
                    del self._exe_paths[key]

    @staticmethod
    def _read_create_time(proc: Any) -> Tuple[bool, Optional[float]]:
        """Return (has_create_time, float_timestamp) for process-instance binding."""
        ct_attr = getattr(proc, "create_time", None)
        if not callable(ct_attr):
            return False, None
        raw_ct = ct_attr()
        if raw_ct is None:
            return False, None
        return True, float(raw_ct)

    def _exe_key_for_pid(self, pid: int, now: float) -> Tuple[Optional[str], str]:
        cached = self._pid_exe.get(pid)
        if cached is not None:
            cached_key, cached_ct, _cached_canon, cached_ts = cached
            last_checked = self._pid_checked_at.get(pid, -1e9)
            last_gen = self._pid_checked_gen.get(pid, -1)
            # Fast path: reuse verified PID->exe mapping within the same rebuild
            # generation and short revalidation window to avoid per-packet syscalls.
            if (
                last_gen == self._rebuild_gen
                and 0.0 <= now - last_checked < PID_REVALIDATE_INTERVAL_SECONDS
                and 0.0 <= now - cached_ts < PID_EXE_TTL_SECONDS
            ):
                return cached_key, "matched"

        try:
            proc = self._process_factory_fn(pid)
        except Exception as exc:
            self._pid_exe.pop(pid, None)
            self._pid_checked_at.pop(pid, None)
            self._pid_checked_gen.pop(pid, None)
            self.pid_lookup_errors += 1
            self.last_lookup_error = str(exc)
            return None, "pid_lookup_failed"

        try:
            has_ct, live_ct = self._read_create_time(proc)
        except Exception as exc:
            self._pid_exe.pop(pid, None)
            self._pid_checked_at.pop(pid, None)
            self._pid_checked_gen.pop(pid, None)
            self.pid_lookup_errors += 1
            self.last_lookup_error = str(exc)
            return None, "pid_lookup_failed"

        if cached is not None and now - cached[3] < PID_EXE_TTL_SECONDS:
            cached_key, cached_ct, _cached_canon, _ts = cached
            if has_ct and cached_ct is not None and abs(live_ct - cached_ct) <= 1e-6:
                self._pid_checked_at[pid] = now
                self._pid_checked_gen[pid] = self._rebuild_gen
                return cached_key, "matched"
            # PID reused (different create_time) or process lacks instance identity -> invalidate
            self._pid_exe.pop(pid, None)
            self._pid_checked_at.pop(pid, None)
            self._pid_checked_gen.pop(pid, None)

        try:
            exe_path = proc.exe()
            canon = canonicalize_executable_path(exe_path)
            if not canon:
                self._pid_exe.pop(pid, None)
                self._pid_checked_at.pop(pid, None)
                self._pid_checked_gen.pop(pid, None)
                self.pid_lookup_errors += 1
                self.last_lookup_error = f"Unresolvable executable path for PID {pid}"
                return None, "pid_lookup_failed"
            exe_key = canonical_identity_key(canon)
        except Exception as exc:
            self._pid_exe.pop(pid, None)
            self._pid_checked_at.pop(pid, None)
            self._pid_checked_gen.pop(pid, None)
            self.pid_lookup_errors += 1
            self.last_lookup_error = str(exc)
            return None, "pid_lookup_failed"

        self._exe_paths[exe_key] = canon
        if has_ct and live_ct is not None:
            self._pid_exe[pid] = (exe_key, live_ct, canon, now)
            self._pid_checked_at[pid] = now
            self._pid_checked_gen[pid] = self._rebuild_gen
        else:
            # Do not trust long-lived cache without process creation-time identity
            self._pid_exe.pop(pid, None)
            self._pid_checked_at.pop(pid, None)
            self._pid_checked_gen.pop(pid, None)
        return exe_key, "matched"

    def resolve_flow(
        self,
        proto: int,
        local_ip: Any,
        local_port: Any,
        remote_ip: Any,
        remote_port: Any,
        now: Optional[float] = None,
    ) -> Tuple[Optional[str], str]:
        """Return (canonical_exe_key_or_None, resolution_reason)."""
        now = self._monotonic() if now is None else now
        if now - self._built_at > CONN_MAP_TTL_SECONDS:
            self._rebuild(now)

        try:
            lip = _norm_ip(local_ip)
            rip = _norm_ip(remote_ip)
            lport = int(local_port)
            rport = int(remote_port)
        except (TypeError, ValueError):
            return None, "non_inet_or_invalid"
        if not lip or not rip or not lport or not rport:
            return None, "non_inet_or_invalid"

        pid = self._map.get((proto, lip, lport, rip, rport))
        if pid is None and proto == PROTOCOL_UDP:
            pid = (
                self._udp_local_map.get((lip, lport))
                or self._udp_local_map.get((_ANY_IPV4, lport))
                or self._udp_local_map.get((_ANY_IPV6, lport))
            )
        if pid is None:
            return None, "unknown_flow"
        return self._exe_key_for_pid(pid, now)

    def exe_key_for_flow(
        self,
        proto: int,
        local_ip: Any,
        local_port: Any,
        remote_ip: Any,
        remote_port: Any,
        now: Optional[float] = None,
    ) -> Optional[str]:
        """Return the canonical exe identity key owning this flow, or None."""
        exe_key, _reason = self.resolve_flow(
            proto, local_ip, local_port, remote_ip, remote_port, now=now
        )
        return exe_key


class WindivertEngine:
    """Packet capture + token-bucket shaping loop driven by the policy store."""

    def __init__(
        self,
        store: Optional[BandwidthPolicyStore] = None,
        status_path: Optional[str] = None,
        stop_path: Optional[str] = None,
        divert_factory: Optional[Callable[[], Any]] = None,
        conn_table: Optional[_ConnectionTable] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wall_time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.store = store or BandwidthPolicyStore()
        self.status_path = status_path or WINDIVERT_ENGINE_STATUS_FILE
        self.stop_path = stop_path or WINDIVERT_ENGINE_STOP_FILE
        self._divert_factory = divert_factory
        self._conn_table = conn_table or _ConnectionTable()
        self._monotonic = monotonic_fn
        self._wall_time = wall_time_fn
        self._sleep = sleep_fn

        self._divert: Any = None
        self._divert_retry_at = 0.0
        self._rules: Dict[str, int] = {}  # exe_key -> max bytes_per_sec
        self._direction_rules: Dict[str, Dict[str, int]] = {}  # exe_key -> {"down": Bps, "up": Bps}
        self._policies: Dict[str, Any] = {}
        self._buckets: Dict[Tuple[str, str], TokenBucket] = {}
        self._stats = {
            "packets_seen": 0,
            "packets_shaped": 0,
            "packets_dropped": 0,
            "packets_bypassed_unknown": 0,
            "packets_bypassed_error": 0,
            "conn_enum_errors": 0,
            "pid_lookup_errors": 0,
        }
        self._app_bytes: Dict[str, Dict[str, Any]] = {}
        self._error: Optional[str] = None
        self._last_rules_load = 0.0
        self._last_status_write = 0.0

    # -- rule management -------------------------------------------------

    @staticmethod
    def _policy_direction_bytes(pol: Any) -> Tuple[int, int]:
        """Return (down_bytes_per_sec, up_bytes_per_sec) with 0 meaning unthrottled."""
        if not getattr(pol, "enabled", True):
            return 0, 0
        if hasattr(pol, "effective_rates_bps"):
            down_bits, up_bits = pol.effective_rates_bps()
            down_bytes = max(1, int(down_bits) // 8) if down_bits > 0 else 0
            up_bytes = max(1, int(up_bits) // 8) if up_bits > 0 else 0
            return down_bytes, up_bytes
        bits = int(getattr(pol, "bits_per_second", 0) or 0)
        if bits <= 0:
            return 0, 0
        bps = max(1, bits // 8)
        direction = str(getattr(pol, "direction", "both") or "both").lower()
        if direction == "outbound":
            return 0, bps
        if direction == "inbound":
            return bps, 0
        return bps, bps

    def _reload_rules(self, now: float) -> None:
        try:
            policies = self.store.load() or {}
        except Exception as exc:
            logger.warning("Failed to load bandwidth policies: %s", exc)
            return

        self._policies = dict(policies)
        new_rules: Dict[str, int] = {}
        new_dir_rules: Dict[str, Dict[str, int]] = {}
        desired = set()

        for key, pol in policies.items():
            down_bps, up_bps = self._policy_direction_bytes(pol)
            if down_bps <= 0 and up_bps <= 0:
                continue
            new_rules[key] = max(down_bps, up_bps)
            new_dir_rules[key] = {"down": down_bps, "up": up_bps}
            if down_bps > 0:
                desired.add((key, "down"))
            if up_bps > 0:
                desired.add((key, "up"))

        self._rules = new_rules
        self._direction_rules = new_dir_rules

        for bucket_key in list(self._buckets.keys()):
            if bucket_key not in desired:
                del self._buckets[bucket_key]
        for key, dir_map in self._direction_rules.items():
            for direction in ("up", "down"):
                bps = dir_map.get(direction, 0)
                if bps <= 0:
                    continue
                bucket_key = (key, direction)
                bucket = self._buckets.get(bucket_key)
                if bucket is None or int(bucket.bytes_per_sec) != int(bps):
                    self._buckets[bucket_key] = TokenBucket(bps)

        self._last_rules_load = now

    # -- divert handle ----------------------------------------------------

    def _default_divert_factory(self) -> Any:
        import pydivert  # type: ignore

        handle = None
        last_exc = None
        for filt in (ENGINE_FILTER, "tcp or udp"):
            candidate = None
            try:
                candidate = pydivert.WinDivert(filt)
                opened = candidate.open()
                handle = opened if opened is not None else candidate
                if filt != ENGINE_FILTER:
                    logger.warning("WinDivert opened with fallback filter %r after %r failed: %s", filt, ENGINE_FILTER, last_exc)
                break
            except Exception as exc:
                last_exc = exc
                if candidate is not None:
                    try:
                        candidate.close()
                    except Exception:
                        pass
                handle = None
        if handle is None:
            raise last_exc or RuntimeError("Failed to open WinDivert handle.")

        # Tune driver queue lengths/buffers for high-throughput burst stability
        param_enum = getattr(pydivert, "Param", None)
        set_param = getattr(handle, "set_param", None)
        if param_enum is not None and callable(set_param):
            for attr, value in (
                ("QUEUE_LEN", WINDIVERT_QUEUE_LENGTH),
                ("QUEUE_LENGTH", WINDIVERT_QUEUE_LENGTH),
                ("QUEUE_TIME", WINDIVERT_QUEUE_TIME_MS),
                ("QUEUE_SIZE", WINDIVERT_QUEUE_SIZE_BYTES),
            ):
                param = getattr(param_enum, attr, None)
                if param is not None:
                    try:
                        set_param(param, value)
                    except Exception:
                        pass
        return handle

    def _open_divert(self, now: float) -> bool:
        if now < self._divert_retry_at:
            return False
        factory = self._divert_factory or self._default_divert_factory
        try:
            self._divert = factory()
            self._error = None
            logger.info("WinDivert handle opened with filter %r", ENGINE_FILTER)
            return True
        except Exception as exc:
            self._divert = None
            self._error = f"WinDivert open failed: {exc}"
            self._divert_retry_at = now + OPEN_RETRY_SECONDS
            logger.warning("%s", self._error)
            return False

    def _close_divert(self) -> None:
        if self._divert is not None:
            try:
                self._divert.close()
            except Exception:
                pass
            self._divert = None

    # -- packet handling --------------------------------------------------

    def _sync_conn_stats(self) -> None:
        self._stats["conn_enum_errors"] = int(getattr(self._conn_table, "conn_enum_errors", 0))
        self._stats["pid_lookup_errors"] = int(getattr(self._conn_table, "pid_lookup_errors", 0))

    def _handle_packet(self, packet: Any, now: float) -> bool:
        """Return True when the packet was re-injected, False when dropped."""
        self._stats["packets_seen"] += 1
        try:
            proto = _protocol_number(packet)
            if proto not in (PROTOCOL_TCP, PROTOCOL_UDP):
                self._stats["packets_bypassed_unknown"] += 1
                self._divert.send(packet, recalculate_checksum=False)
                return True

            outbound = bool(getattr(packet, "is_outbound", False))
            if outbound:
                local_ip, local_port = getattr(packet, "src_addr", None), getattr(packet, "src_port", None)
                remote_ip, remote_port = getattr(packet, "dst_addr", None), getattr(packet, "dst_port", None)
                direction = "up"
            else:
                local_ip, local_port = getattr(packet, "dst_addr", None), getattr(packet, "dst_port", None)
                remote_ip, remote_port = getattr(packet, "src_addr", None), getattr(packet, "src_port", None)
                direction = "down"

            exe_key, reason = self._conn_table.resolve_flow(
                proto, local_ip, local_port, remote_ip, remote_port, now=now
            )
            if not exe_key:
                self._sync_conn_stats()
                self._stats["packets_bypassed_unknown"] += 1
                self._divert.send(packet, recalculate_checksum=False)
                return True
            if reason == "pid_lookup_failed":
                self._sync_conn_stats()

            size = len(getattr(packet, "raw", b"") or b"") or 1
            self._record_app_bytes(exe_key, direction, size)

            dir_caps = self._direction_rules.get(exe_key)
            if not dir_caps:
                self._divert.send(packet, recalculate_checksum=False)
                return True

            bps = dir_caps.get(direction, 0)
            if not bps:
                self._divert.send(packet, recalculate_checksum=False)
                return True

            bucket = self._buckets.get((exe_key, direction))
            if bucket is not None and bucket.allow(size, now=now):
                self._stats["packets_shaped"] += 1
                self._divert.send(packet, recalculate_checksum=False)
                return True

            self._stats["packets_dropped"] += 1
            return False
        except Exception as exc:
            self._stats["packets_bypassed_error"] += 1
            self._sync_conn_stats()
            self._error = f"Packet handler fail-open error: {exc}"
            logger.warning("Packet handling error (failing open / passing through): %s", exc)
            try:
                self._divert.send(packet, recalculate_checksum=False)
            except Exception:
                pass
            return True

    # -- status ------------------------------------------------------------

    def _degraded_reason(self) -> Optional[str]:
        reasons = []
        if self._rules and self._divert is None:
            reasons.append(self._error or "WinDivert capture handle unavailable.")
        if not getattr(self._conn_table, "_last_rebuild_ok", True):
            err = getattr(self._conn_table, "last_enum_error", None)
            reasons.append(f"Connection enumeration failed ({err or 'error'}); flows fail open.")
        if self._stats["packets_bypassed_error"] > 0:
            reasons.append(
                f"Packet handler failed open on {self._stats['packets_bypassed_error']} packet(s)."
            )
        pid_errs = int(getattr(self._conn_table, "pid_lookup_errors", 0))
        if pid_errs > 0 and self._stats["packets_bypassed_unknown"] > 0:
            reasons.append(
                f"Process attribution denied/failed ({pid_errs} lookup error(s)); unattributed flows fail open."
            )
        return " ".join(reasons) if reasons else None

    def is_degraded(self) -> bool:
        return bool(self._degraded_reason())

    def _effective_runtime_status(self) -> str:
        if not self._rules:
            return "idle"
        if self.is_degraded():
            return "degraded"
        return "running"

    def _status_payload(self, status: str) -> dict:
        self._sync_conn_stats()
        degraded_reason = self._degraded_reason()
        effective = "degraded" if status == "running" and degraded_reason else status
        rules_out = []
        for key, pol in self._policies.items():
            down_bps, up_bps = self._policy_direction_bytes(pol)
            rules_out.append(
                {
                    "key": key,
                    "executable_path": getattr(pol, "executable_path", ""),
                    "display_name": getattr(pol, "display_name", ""),
                    "direction": getattr(pol, "direction", "both"),
                    "enabled": bool(getattr(pol, "enabled", True)),
                    "bytes_per_second": int(getattr(pol, "bits_per_second", 0) or 0) // 8,
                    "download_bytes_per_second": down_bps,
                    "upload_bytes_per_second": up_bps,
                }
            )
        return {
            "version": 1,
            "pid": os.getpid(),
            "status": effective,
            "degraded": bool(effective == "degraded" or degraded_reason),
            "degraded_reason": degraded_reason,
            "fail_open_policy": "passthrough",
            "error": self._error or degraded_reason,
            "updated_at": self._wall_time(),
            "rules": rules_out,
            "stats": dict(self._stats),
            "app_bytes": {k: dict(v) for k, v in self._app_bytes.items()},
        }

    def _record_app_bytes(self, exe_key: str, direction: str, size: int) -> None:
        entry = self._app_bytes.get(exe_key)
        if entry is None:
            if len(self._app_bytes) >= MAX_TRACKED_APPS:
                # Evict oldest unthrottled entry to prevent unbounded daemon memory growth
                for old_key in list(self._app_bytes.keys()):
                    if old_key not in self._direction_rules:
                        del self._app_bytes[old_key]
                        break
            pol = self._policies.get(exe_key)
            exe_path = ""
            if hasattr(self._conn_table, "get_exe_path"):
                exe_path = self._conn_table.get_exe_path(exe_key) or ""
            if not exe_path and pol is not None:
                exe_path = str(getattr(pol, "executable_path", "") or "")
            disp = ""
            if pol is not None:
                disp = str(getattr(pol, "display_name", "") or "")
            if not disp and exe_path:
                disp = os.path.basename(exe_path.replace("\\", "/"))
            entry = {
                "recv": 0,
                "sent": 0,
                "display_name": disp or exe_key,
                "executable_path": exe_path,
            }
            self._app_bytes[exe_key] = entry
        if direction == "down":
            entry["recv"] += int(size)
        else:
            entry["sent"] += int(size)

    def _write_status(self, status: str) -> None:
        path = self.status_path
        if not path:
            return
        tmp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            payload = self._status_payload(status)
            fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".wd_status_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            for attempt in range(STATUS_REPLACE_RETRIES):
                try:
                    os.replace(tmp_path, path)
                    tmp_path = None
                    break
                except PermissionError:
                    if attempt < STATUS_REPLACE_RETRIES - 1:
                        self._sleep(0.015 * (attempt + 1))
                        continue
                    raise
        except Exception as exc:
            logger.debug("Failed to write engine status: %s", exc)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _stop_requested(self) -> bool:
        return bool(self.stop_path) and os.path.exists(self.stop_path)

    # -- main loop ----------------------------------------------------------

    def run(self) -> int:
        logger.info("WinDivert shaping engine starting (status=%s)", self.status_path)
        self._write_status("starting")
        try:
            while not self._stop_requested():
                now = self._monotonic()
                if now - self._last_rules_load >= RULES_REFRESH_SECONDS:
                    self._reload_rules(now)

                if self._rules:
                    if self._divert is None:
                        self._open_divert(now)
                else:
                    if self._divert is not None:
                        self._close_divert()
                        logger.info("No active rules; WinDivert handle closed")

                if self._divert is None:
                    if now - self._last_status_write >= STATUS_REFRESH_SECONDS:
                        self._write_status("idle" if not self._rules else "degraded")
                        self._last_status_write = now
                    self._sleep(min(RECV_TIMEOUT_SECONDS, 0.5))
                    continue

                try:
                    try:
                        packet = self._divert.recv(timeout=RECV_TIMEOUT_SECONDS)
                    except TypeError:
                        packet = self._divert.recv()
                except TimeoutError:
                    packet = None
                except Exception as exc:
                    logger.warning("WinDivert recv failed: %s", exc)
                    self._error = f"WinDivert recv failed: {exc}"
                    self._close_divert()
                    self._divert_retry_at = self._monotonic() + OPEN_RETRY_SECONDS
                    packet = None

                if packet is not None:
                    self._handle_packet(packet, self._monotonic())

                if self._monotonic() - self._last_status_write >= STATUS_REFRESH_SECONDS:
                    self._write_status(self._effective_runtime_status())
                    self._last_status_write = self._monotonic()

            self._write_status("stopped")
            return 0
        finally:
            self._close_divert()
            if self.stop_path and os.path.exists(self.stop_path):
                try:
                    os.remove(self.stop_path)
                except OSError:
                    pass


def run_engine(
    store_file: Optional[str] = None,
    status_file: Optional[str] = None,
    stop_file: Optional[str] = None,
) -> int:
    """Entry point for `main.py --windivert-engine`."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = BandwidthPolicyStore(store_file or BANDWIDTH_POLICIES_FILE)
    engine = WindivertEngine(
        store=store,
        status_path=status_file or WINDIVERT_ENGINE_STATUS_FILE,
        stop_path=stop_file or WINDIVERT_ENGINE_STOP_FILE,
    )
    return engine.run()
