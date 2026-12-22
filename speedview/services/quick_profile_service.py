"""One-click quick network profiles (Normal, Gaming, Streaming, Metered).

Profiles only own rules they explicitly create (tracked in
`quick_profile_state.json`), so switching profiles never deletes manual user
firewall rules or bandwidth limits.
"""

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from speedview.config.config import QUICK_PROFILE_STATE_FILE
from speedview.models.bandwidth_policy import BANDWIDTH_DIRECTION_BOTH
from speedview.models.firewall_app import canonical_identity_key

logger = logging.getLogger(__name__)

PROFILE_NORMAL = "Normal"
PROFILE_GAMING = "Gaming"
PROFILE_STREAMING = "Streaming"
PROFILE_METERED = "Metered"

QUICK_PROFILE_ORDER = (
    PROFILE_NORMAL,
    PROFILE_GAMING,
    PROFILE_STREAMING,
    PROFILE_METERED,
)


@dataclass(frozen=True)
class QuickProfileSpec:
    name: str
    description: str
    throttle_mbps: Optional[float] = None
    match_tokens: Tuple[str, ...] = ()
    direction: str = BANDWIDTH_DIRECTION_BOTH


PROFILE_SPECS: Dict[str, QuickProfileSpec] = {
    PROFILE_NORMAL: QuickProfileSpec(
        name=PROFILE_NORMAL,
        description="Removes profile-applied limits while keeping your manual rules untouched.",
        throttle_mbps=None,
        match_tokens=(),
    ),
    PROFILE_GAMING: QuickProfileSpec(
        name=PROFILE_GAMING,
        description="Caps background updaters, cloud sync, and torrents at 1 Mbps to keep ping low.",
        throttle_mbps=1.0,
        match_tokens=(
            "onedrive",
            "dropbox",
            "googledrive",
            "googleupdate",
            "microsoftedgeupdate",
            "qbittorrent",
            "utorrent",
            "bittorrent",
            "transmission",
            "wuauclt",
            "tiworker",
            "epicwebhelper",
            "battlenetupdate",
        ),
    ),
    PROFILE_STREAMING: QuickProfileSpec(
        name=PROFILE_STREAMING,
        description="Limits heavy background syncs and updaters to 0.5 Mbps for smooth streaming.",
        throttle_mbps=0.5,
        match_tokens=(
            "onedrive",
            "dropbox",
            "googledrive",
            "googleupdate",
            "qbittorrent",
            "utorrent",
            "bittorrent",
            "transmission",
            "steam",
            "epicgameslauncher",
            "battle.net",
            "wuauclt",
        ),
    ),
    PROFILE_METERED: QuickProfileSpec(
        name=PROFILE_METERED,
        description="Caps background apps, cloud sync, launchers, and updaters at 2 Mbps to save data.",
        throttle_mbps=2.0,
        match_tokens=(
            "onedrive",
            "dropbox",
            "googledrive",
            "googleupdate",
            "microsoftedgeupdate",
            "qbittorrent",
            "utorrent",
            "bittorrent",
            "transmission",
            "steam",
            "epicgameslauncher",
            "battle.net",
            "wuauclt",
            "tiworker",
        ),
    ),
}


@dataclass
class QuickProfileResult:
    profile: str
    applied: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def get_profile_description(profile_name: str) -> str:
    spec = PROFILE_SPECS.get(profile_name, PROFILE_SPECS[PROFILE_NORMAL])
    return spec.description


class QuickProfileService:
    """Applies and cleanly reverts profile-owned bandwidth rules without touching manual rules."""

    def __init__(self, state_file: Optional[str] = None, settings: Any = None):
        self.state_file = state_file or QUICK_PROFILE_STATE_FILE
        self.settings = settings
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "active_profile": PROFILE_NORMAL,
            "owned_throttles": {},  # identity_key -> executable_path
        }
        self._load_unlocked()

    def _load_unlocked(self) -> None:
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            prof = str(data.get("active_profile") or PROFILE_NORMAL)
            if prof not in PROFILE_SPECS:
                prof = PROFILE_NORMAL
            owned_raw = data.get("owned_throttles") or {}
            owned = (
                {str(k): str(v) for k, v in owned_raw.items() if isinstance(v, str) and v}
                if isinstance(owned_raw, dict)
                else {}
            )
            self._state = {"active_profile": prof, "owned_throttles": owned}
        except Exception as exc:
            logger.warning("Failed to load quick profile state: %s", exc)

    def _save_unlocked(self) -> None:
        if not self.state_file:
            return
        parent = os.path.dirname(os.path.abspath(self.state_file))
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".quick_profile_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._state, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, self.state_file)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    @property
    def active_profile(self) -> str:
        with self._lock:
            return str(self._state.get("active_profile") or PROFILE_NORMAL)

    def get_owned_throttle_keys(self) -> List[str]:
        with self._lock:
            return list((self._state.get("owned_throttles") or {}).keys())

    @staticmethod
    def _matches_profile(app_entry: Any, spec: QuickProfileSpec) -> bool:
        if not spec.match_tokens:
            return False
        name = str(getattr(app_entry, "display_name", "") or "").lower()
        exe = str(getattr(app_entry, "executable_path", "") or "").lower()
        haystack = f"{name} {exe}"
        return any(token in haystack for token in spec.match_tokens)

    def apply_profile(
        self,
        profile_name: str,
        apps: Iterable[Any],
        bandwidth_service: Any,
        manual_policy_keys: Optional[Iterable[str]] = None,
    ) -> QuickProfileResult:
        """Switch to `profile_name`, reverting prior profile-owned caps and leaving manual caps intact."""
        if profile_name not in PROFILE_SPECS:
            raise ValueError(f"Unsupported quick profile: {profile_name}")
        spec = PROFILE_SPECS[profile_name]
        result = QuickProfileResult(profile=profile_name)

        with self._lock:
            prev_owned: Dict[str, str] = dict(self._state.get("owned_throttles") or {})

        # Inspect existing policies before making changes so manual rules are preserved.
        existing_keys = set(manual_policy_keys or ())
        if bandwidth_service is not None and not existing_keys:
            try:
                for pol in bandwidth_service.get_all_policies() or ():
                    existing_keys.add(canonical_identity_key(pol.executable_path))
            except Exception:
                pass
        manual_keys = existing_keys - set(prev_owned.keys())

        # 1. Remove previously profile-owned throttles cleanly.
        still_owned: Dict[str, str] = {}
        for key, exe_path in prev_owned.items():
            if bandwidth_service is None:
                continue
            try:
                bandwidth_service.remove_limit(exe_path)
                result.removed.append(exe_path)
            except Exception as exc:
                result.errors.append(f"Failed removing {exe_path}: {exc}")
                still_owned[key] = exe_path

        # 2. Apply new profile-owned caps (skip apps that already have a manual user policy).
        new_owned: Dict[str, str] = dict(still_owned)
        if spec.throttle_mbps is not None and bandwidth_service is not None:
            for app in apps or ():
                if not getattr(app, "is_resolvable", False):
                    continue
                exe_path = str(getattr(app, "executable_path", "") or "").strip()
                if not exe_path:
                    continue
                if not self._matches_profile(app, spec):
                    continue
                key = canonical_identity_key(exe_path)
                if key in manual_keys:
                    continue
                disp = str(getattr(app, "display_name", "") or os.path.basename(exe_path))
                try:
                    bandwidth_service.apply_limit(
                        executable_path=exe_path,
                        display_name=disp,
                        limit_value=spec.throttle_mbps,
                        limit_unit="Mbps",
                        direction=spec.direction,
                        kill_existing_connections=False,
                    )
                    new_owned[key] = exe_path
                    result.applied.append(disp)
                except Exception as exc:
                    result.errors.append(f"Failed capping {disp}: {exc}")

        with self._lock:
            self._state = {
                "active_profile": profile_name,
                "owned_throttles": new_owned,
            }
            self._save_unlocked()

        if self.settings is not None:
            try:
                self.settings.active_quick_profile = profile_name
                if hasattr(self.settings, "save"):
                    self.settings.save()
            except Exception as exc:
                logger.debug("Could not persist active_quick_profile to settings: %s", exc)

        return result
