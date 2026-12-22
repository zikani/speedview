"""Persistent auto-expiring timers for temporary firewall blocks and bandwidth throttles."""

import json
import logging
import os
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

from speedview.config.config import RULE_TIMERS_FILE
from speedview.models.firewall_app import canonical_identity_key

logger = logging.getLogger(__name__)

VALID_TIMER_KINDS = ("block", "throttle")
TIMER_PRESETS = (
    ("Permanent", 0),
    ("15 min", 15),
    ("30 min", 30),
    ("1 hr", 60),
    ("4 hr", 240),
)


class RuleTimerService:
    """Stores and expires temporary per-app block and throttle timers atomically."""

    def __init__(
        self,
        store_file: Optional[str] = None,
        wall_time_fn=time.time,
    ):
        self.store_file = store_file or RULE_TIMERS_FILE
        self._wall_time = wall_time_fn
        self._lock = threading.Lock()
        self._timers: Dict[str, Dict[str, Any]] = {}
        self._load_unlocked()

    @staticmethod
    def _timer_key(kind: str, executable_path: str) -> str:
        return f"{kind}:{canonical_identity_key(executable_path)}"

    def _load_unlocked(self) -> None:
        if not self.store_file or not os.path.exists(self.store_file):
            self._timers = {}
            return
        try:
            with open(self.store_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                self._timers = {}
                return
            cleaned: Dict[str, Dict[str, Any]] = {}
            for k, v in data.items():
                if not isinstance(v, dict):
                    continue
                kind = str(v.get("kind", ""))
                exe = str(v.get("executable_path", "")).strip()
                expires = v.get("expires_at")
                if kind not in VALID_TIMER_KINDS or not exe:
                    continue
                try:
                    exp_f = float(expires)
                except (TypeError, ValueError):
                    continue
                cleaned[str(k)] = {
                    "kind": kind,
                    "identity_key": canonical_identity_key(exe),
                    "executable_path": exe,
                    "display_name": str(v.get("display_name") or os.path.basename(exe)),
                    "duration_minutes": int(v.get("duration_minutes") or 0),
                    "expires_at": exp_f,
                }
            self._timers = cleaned
        except Exception as exc:
            logger.warning("Failed to load rule timers from %s: %s", self.store_file, exc)
            self._timers = {}

    def _save_unlocked(self) -> None:
        if not self.store_file:
            return
        parent = os.path.dirname(os.path.abspath(self.store_file))
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".rule_timers_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._timers, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, self.store_file)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def set_timer(
        self,
        kind: str,
        executable_path: str,
        display_name: str,
        duration_minutes: int,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Set or clear a temporary timer. `duration_minutes <= 0` clears any existing timer."""
        if kind not in VALID_TIMER_KINDS:
            raise ValueError(f"Unsupported timer kind: {kind}")
        if not executable_path:
            raise ValueError("executable_path is required for a rule timer")
        dur = int(duration_minutes or 0)
        key = self._timer_key(kind, executable_path)
        with self._lock:
            if dur <= 0:
                if key in self._timers:
                    self._timers.pop(key, None)
                    self._save_unlocked()
                return None
            ts = self._wall_time() if now is None else float(now)
            record = {
                "kind": kind,
                "identity_key": canonical_identity_key(executable_path),
                "executable_path": str(executable_path),
                "display_name": str(display_name or os.path.basename(executable_path)),
                "duration_minutes": dur,
                "expires_at": ts + dur * 60.0,
            }
            self._timers[key] = record
            self._save_unlocked()
            return dict(record)

    def cancel_timer(self, kind: str, executable_path: str) -> bool:
        if kind not in VALID_TIMER_KINDS or not executable_path:
            return False
        key = self._timer_key(kind, executable_path)
        with self._lock:
            if key not in self._timers:
                return False
            self._timers.pop(key, None)
            self._save_unlocked()
            return True

    def get_timer(
        self,
        kind: str,
        executable_path: str,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        if kind not in VALID_TIMER_KINDS or not executable_path:
            return None
        key = self._timer_key(kind, executable_path)
        ts = self._wall_time() if now is None else float(now)
        with self._lock:
            rec = self._timers.get(key)
            if rec is None or rec["expires_at"] <= ts:
                return None
            return dict(rec)

    def list_active(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = self._wall_time() if now is None else float(now)
        with self._lock:
            return [dict(v) for v in self._timers.values() if v["expires_at"] > ts]

    def format_remaining(self, expires_at: float, now: Optional[float] = None) -> str:
        ts = self._wall_time() if now is None else float(now)
        rem = float(expires_at) - ts
        if rem <= 0:
            return "expiring"
        if rem < 60:
            return "<1m"
        mins = int(rem // 60)
        if mins < 60:
            return f"{mins}m"
        hours = mins // 60
        rem_mins = mins % 60
        return f"{hours}h {rem_mins}m" if rem_mins else f"{hours}h"

    def expire_due(
        self,
        firewall_service: Any = None,
        bandwidth_service: Any = None,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Remove any rules whose timer expired. Keeps failed removals to retry next tick."""
        ts = self._wall_time() if now is None else float(now)
        with self._lock:
            due = [(k, dict(v)) for k, v in self._timers.items() if v["expires_at"] <= ts]
        if not due:
            return []

        expired_ok: List[Dict[str, Any]] = []
        keys_to_delete: List[str] = []
        for key, rec in due:
            kind = rec["kind"]
            exe_path = rec["executable_path"]
            removed = True
            try:
                if kind == "block" and firewall_service is not None:
                    firewall_service.remove_app_rule(exe_path)
                elif kind == "throttle" and bandwidth_service is not None:
                    bandwidth_service.remove_limit(exe_path)
            except Exception as exc:
                removed = False
                logger.warning("Failed to expire %s timer for %s: %s", kind, exe_path, exc)
            if removed:
                keys_to_delete.append(key)
                expired_ok.append(rec)

        if keys_to_delete:
            with self._lock:
                for key in keys_to_delete:
                    self._timers.pop(key, None)
                self._save_unlocked()
        return expired_ok
