"""WinDivert-based per-application bandwidth shaping engine (Windows only).

Runs as a persistent elevated helper process (`main.py --windivert-engine`).
It captures TCP/UDP packets through the signed WinDivert driver (bundled with
pydivert), attributes each packet to a process via the psutil connection table,
and enforces per-executable token buckets for both upload and download.

Rules are the SpeedView bandwidth policy store (bandwidth_policies.json); the
engine hot-reloads them about once per second, so the JSON store remains the
single source of truth shared with the GUI process.
"""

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
PID_EXE_TTL_SECONDS = 300.0
OPEN_RETRY_SECONDS = 5.0
ENGINE_FILTER = "tcp or udp"

PROTOCOL_TCP = 6
PROTOCOL_UDP = 17


def _protocol_number(packet: Any) -> Optional[int]:
    proto = getattr(packet, "protocol", None)
    value = getattr(proto, "value", proto)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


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
    CONN_MAP_TTL_SECONDS. Process->exe resolution is cached per PID.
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
        self._pid_exe: Dict[int, Tuple[Optional[str], float]] = {}
        self._built_at = 0.0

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
        try:
            conns = self._net_connections_fn(kind="inet") or []
        except Exception as exc:
            logger.debug("net_connections enumeration failed: %s", exc)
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
                if not laddr or not raddr:
                    continue
                lip = _norm_ip(laddr[0])
                rip = _norm_ip(raddr[0])
                lport = int(laddr[1])
                rport = int(raddr[1])
                if not lip or not rip or not lport or not rport:
                    continue
                new_map[(proto, lip, lport, rip, rport)] = int(pid)
            except Exception:
                continue

        self._map = new_map
        self._built_at = now

        active_pids = set(new_map.values())
        for pid in list(self._pid_exe.keys()):
            if pid not in active_pids and now - self._pid_exe[pid][1] > PID_EXE_TTL_SECONDS:
                del self._pid_exe[pid]

    def _exe_key_for_pid(self, pid: int, now: float) -> Optional[str]:
        cached = self._pid_exe.get(pid)
        if cached is not None and now - cached[1] < PID_EXE_TTL_SECONDS:
            return cached[0]

        exe_key = None
        try:
            exe_path = self._process_factory_fn(pid).exe()
            canon = canonicalize_executable_path(exe_path)
            if canon:
                exe_key = canonical_identity_key(canon)
        except Exception:
            exe_key = None

        self._pid_exe[pid] = (exe_key, now)
        return exe_key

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
        now = self._monotonic() if now is None else now
        if now - self._built_at > CONN_MAP_TTL_SECONDS:
            self._rebuild(now)

        try:
            lip = _norm_ip(local_ip)
            rip = _norm_ip(remote_ip)
            lport = int(local_port)
            rport = int(remote_port)
        except (TypeError, ValueError):
            return None
        if not lip or not rip or not lport or not rport:
            return None

        pid = self._map.get((proto, lip, lport, rip, rport))
        if pid is None:
            return None
        return self._exe_key_for_pid(pid, now)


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
        self._rules: Dict[str, int] = {}  # exe_key -> bytes_per_sec
        self._policies: Dict[str, Any] = {}
        self._buckets: Dict[Tuple[str, str], TokenBucket] = {}
        self._stats = {"packets_seen": 0, "packets_shaped": 0, "packets_dropped": 0}
        self._error: Optional[str] = None
        self._last_rules_load = 0.0
        self._last_status_write = 0.0

    # -- rule management -------------------------------------------------

    def _reload_rules(self, now: float) -> None:
        try:
            policies = self.store.load() or {}
        except Exception as exc:
            logger.warning("Failed to load bandwidth policies: %s", exc)
            return

        self._policies = dict(policies)
        self._rules = {
            key: max(1, int(pol.bits_per_second) // 8)
            for key, pol in policies.items()
            if getattr(pol, "enabled", True) and int(getattr(pol, "bits_per_second", 0) or 0) > 0
        }

        desired = {(key, direction) for key in self._rules for direction in ("up", "down")}
        for bucket_key in list(self._buckets.keys()):
            if bucket_key not in desired:
                del self._buckets[bucket_key]
        for key, bps in self._rules.items():
            for direction in ("up", "down"):
                bucket_key = (key, direction)
                bucket = self._buckets.get(bucket_key)
                if bucket is None or int(bucket.bytes_per_sec) != int(bps):
                    self._buckets[bucket_key] = TokenBucket(bps)

        self._last_rules_load = now

    # -- divert handle ----------------------------------------------------

    def _default_divert_factory(self) -> Any:
        import pydivert  # type: ignore

        return pydivert.WinDivert(ENGINE_FILTER).open()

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

    def _handle_packet(self, packet: Any, now: float) -> bool:
        """Return True when the packet was re-injected, False when dropped."""
        self._stats["packets_seen"] += 1
        try:
            proto = _protocol_number(packet)
            if proto not in (PROTOCOL_TCP, PROTOCOL_UDP):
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

            exe_key = self._conn_table.exe_key_for_flow(
                proto, local_ip, local_port, remote_ip, remote_port, now=now
            )
            bps = self._rules.get(exe_key) if exe_key else None
            if not bps:
                self._divert.send(packet, recalculate_checksum=False)
                return True

            bucket = self._buckets.get((exe_key, direction))
            size = len(getattr(packet, "raw", b"") or b"") or 1
            if bucket is not None and bucket.allow(size, now=now):
                self._stats["packets_shaped"] += 1
                self._divert.send(packet, recalculate_checksum=False)
                return True

            self._stats["packets_dropped"] += 1
            return False
        except Exception as exc:
            logger.debug("Packet handling error (passing through): %s", exc)
            try:
                self._divert.send(packet, recalculate_checksum=False)
            except Exception:
                pass
            return True

    # -- status ------------------------------------------------------------

    def _status_payload(self, status: str) -> dict:
        return {
            "version": 1,
            "pid": os.getpid(),
            "status": status,
            "error": self._error,
            "updated_at": self._wall_time(),
            "rules": [
                {
                    "key": key,
                    "executable_path": getattr(pol, "executable_path", ""),
                    "display_name": getattr(pol, "display_name", ""),
                    "enabled": bool(getattr(pol, "enabled", True)),
                    "bytes_per_second": int(getattr(pol, "bits_per_second", 0) or 0) // 8,
                }
                for key, pol in self._policies.items()
            ],
            "stats": dict(self._stats),
        }

    def _write_status(self, status: str) -> None:
        path = self.status_path
        if not path:
            return
        try:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            payload = self._status_payload(status)
            fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".wd_status_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp_path, path)
        except Exception as exc:
            logger.debug("Failed to write engine status: %s", exc)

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
                    packet = self._divert.recv(timeout=RECV_TIMEOUT_SECONDS)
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
                    self._write_status("running")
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
