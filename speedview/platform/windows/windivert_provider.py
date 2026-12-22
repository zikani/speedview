"""User-mode controller for the elevated WinDivert shaping engine.

The engine is a persistent helper process (`main.py --windivert-engine`) that
must run as Administrator because WinDivert can only be opened elevated. This
provider probes capability, launches the engine through a single UAC prompt,
and reads its heartbeat status file. Rules themselves live in the shared
bandwidth policy store; the engine hot-reloads them.
"""

from dataclasses import dataclass
import json
import logging
import os
import platform
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from speedview.config.config import WINDIVERT_ENGINE_STATUS_FILE, WINDIVERT_ENGINE_STOP_FILE
from speedview.platform.windows.com_runtime import (
    ServiceUnavailableError,
    WindowsProviderError,
    is_admin,
    launch_elevated_detached,
)


logger = logging.getLogger(__name__)

STATUS_STALE_SECONDS = 15.0
START_TIMEOUT_SECONDS = 30.0
STOP_TIMEOUT_SECONDS = 15.0


@dataclass
class WindivertCapability:
    supported: bool
    inbound_supported: bool = False
    outbound_supported: bool = False
    requires_elevation: bool = True
    direction_label: str = "Both directions"
    provider_name: str = "WinDivert packet shaping (pydivert)"
    reason: str = ""


def _default_module_probe() -> tuple:
    """Return (ok, detail) for pydivert availability and bundled WinDivert binaries."""
    try:
        import pydivert.windivert_dll as windivert_dll  # type: ignore
    except Exception as exc:
        return False, f"pydivert package is not installed or failed to import: {exc}"

    dll_dir = os.path.dirname(os.path.abspath(getattr(windivert_dll, "__file__", "")))
    missing = [
        name
        for name in ("WinDivert64.dll", "WinDivert64.sys")
        if not os.path.isfile(os.path.join(dll_dir, name))
    ]
    if missing:
        return False, f"Bundled WinDivert binaries missing: {', '.join(missing)}"
    return True, ""


class WindowsWindivertProvider:
    """Probe, launch, and monitor the elevated WinDivert shaping engine."""

    def __init__(
        self,
        platform_name: Optional[str] = None,
        is_admin_fn: Optional[Callable[[], bool]] = None,
        module_probe_fn: Optional[Callable[[], tuple]] = None,
        status_path: Optional[str] = None,
        stop_path: Optional[str] = None,
        launcher_fn: Optional[Callable[[List[str]], None]] = None,
        pid_exists_fn: Optional[Callable[[int], bool]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wall_time_fn: Callable[[], float] = time.time,
    ):
        self._platform = platform_name or platform.system()
        self._is_admin_fn = is_admin_fn or is_admin
        self._module_probe_fn = module_probe_fn or _default_module_probe
        self.status_path = status_path or WINDIVERT_ENGINE_STATUS_FILE
        self.stop_path = stop_path or WINDIVERT_ENGINE_STOP_FILE
        self._launcher_fn = launcher_fn
        self._pid_exists_fn = pid_exists_fn
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._wall_time = wall_time_fn

    @property
    def is_windows(self) -> bool:
        return self._platform == "Windows"

    def probe_capabilities(self) -> WindivertCapability:
        if not self.is_windows:
            return WindivertCapability(
                supported=False,
                reason="WinDivert bandwidth shaping is only available on Windows 10/11 x64.",
            )

        ok, detail = self._module_probe_fn()
        if not ok:
            return WindivertCapability(supported=False, reason=detail)

        needs_uac = not bool(self._is_admin_fn())
        return WindivertCapability(
            supported=True,
            inbound_supported=True,
            outbound_supported=True,
            requires_elevation=needs_uac,
            reason=(
                "Bidirectional per-app bandwidth shaping via WinDivert (administrator approval required)."
                if needs_uac
                else "Bidirectional per-app bandwidth shaping via WinDivert is active-capable."
            ),
        )

    # -- status ---------------------------------------------------------

    def _pid_alive(self, pid: int) -> bool:
        if self._pid_exists_fn is not None:
            try:
                return bool(self._pid_exists_fn(pid))
            except Exception:
                return False
        try:
            import psutil  # type: ignore

            return bool(psutil.pid_exists(int(pid)))
        except Exception:
            return False

    def engine_status(self) -> Optional[Dict[str, Any]]:
        """Return fresh engine status dict, or None when absent/stale/dead."""
        if not self.status_path or not os.path.isfile(self.status_path):
            return None
        data = None
        for attempt in range(3):
            try:
                with open(self.status_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                break
            except PermissionError:
                if attempt < 2:
                    self._sleep(0.01 * (attempt + 1))
                    continue
                return None
            except Exception:
                return None
        if not isinstance(data, dict):
            return None

        try:
            updated = float(data.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            return None
        if self._wall_time() - updated > STATUS_STALE_SECONDS:
            return None

        pid = data.get("pid")
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return None
        if pid_int != os.getpid() and not self._pid_alive(pid_int):
            return None
        return data

    # -- lifecycle ---------------------------------------------------------

    @staticmethod
    def _engine_command() -> List[str]:
        if getattr(sys, "frozen", False):
            return [sys.executable, "--windivert-engine"]
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        return [sys.executable, os.path.join(project_root, "main.py"), "--windivert-engine"]

    def _launch_engine(self) -> None:
        if self._launcher_fn is not None:
            self._launcher_fn(self._engine_command())
            return
        launch_elevated_detached(self._engine_command())

    def ensure_engine_running(self, timeout: float = START_TIMEOUT_SECONDS) -> Dict[str, Any]:
        """Launch the elevated engine if needed and wait for a fresh heartbeat."""
        cap = self.probe_capabilities()
        if not cap.supported:
            raise ServiceUnavailableError(cap.reason)

        existing = self.engine_status()
        if existing is not None and existing.get("status") not in ("stopped",):
            return existing

        # Clear a stale stop marker so a fresh engine does not exit immediately.
        if self.stop_path and os.path.exists(self.stop_path):
            try:
                os.remove(self.stop_path)
            except OSError:
                pass

        try:
            self._launch_engine()
        except WindowsProviderError:
            raise
        except Exception as exc:
            raise WindowsProviderError(f"Unable to launch the WinDivert engine: {exc}") from exc

        deadline = self._monotonic() + max(1.0, float(timeout))
        last_status: Optional[Dict[str, Any]] = None
        poll_interval = 0.15
        while self._monotonic() < deadline:
            last_status = self.engine_status()
            if last_status is not None and last_status.get("status") not in ("stopped",):
                return last_status
            self._sleep(poll_interval)
            poll_interval = min(0.5, poll_interval + 0.05)

        detail = ""
        if last_status and last_status.get("error"):
            detail = f" Last engine error: {last_status['error']}."
        raise ServiceUnavailableError(
            "WinDivert shaping engine did not report a heartbeat in time. "
            "If your antivirus or endpoint policy blocks WinDivert64.sys, allow it and retry." + detail
        )

    def stop_engine(self, timeout: float = STOP_TIMEOUT_SECONDS) -> bool:
        """Ask the engine to exit via its stop marker file. Best-effort."""
        status = self.engine_status()
        if status is None:
            return False
        if not self.stop_path:
            return False
        try:
            parent = os.path.dirname(os.path.abspath(self.stop_path))
            os.makedirs(parent, exist_ok=True)
            with open(self.stop_path, "w", encoding="utf-8") as f:
                f.write(str(int(self._wall_time())))
        except OSError as exc:
            logger.warning("Could not write WinDivert stop marker: %s", exc)
            return False

        deadline = self._monotonic() + max(1.0, float(timeout))
        poll_interval = 0.15
        while self._monotonic() < deadline:
            if self.engine_status() is None:
                return True
            self._sleep(poll_interval)
            poll_interval = min(0.4, poll_interval + 0.05)
        return False
