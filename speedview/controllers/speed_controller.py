import logging
import math
import platform
import subprocess
import threading
import time
import psutil
from PyQt5.QtCore import QObject, QTimer, pyqtSignal


class SpeedController(QObject):
    """Controls network speed measurement and calculations."""

    speed_updated = pyqtSignal(float, float)  # Download speed, Upload speed (Mbps)
    test_completed = pyqtSignal(float, float)  # Speed test download, upload (Mbps)
    bytes_transferred = pyqtSignal(int, int)  # delta_recv, delta_sent (bytes)
    adapter_status = pyqtSignal(str, bool)  # adapter_name_or_all, available

    def __init__(self, settings):
        super().__init__()
        self.settings = settings

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._test_thread = None

        self.prev_bytes_recv = 0
        self.prev_bytes_sent = 0
        self._has_baseline = False
        self._last_sample_time = None
        self._last_interface = getattr(self.settings, "selected_interface", None)
        self.last_download_speed = 0.0
        self.last_upload_speed = 0.0
        self.last_adapter_available = True
        self.last_adapter_status = "active" if self._last_interface else "aggregate"
        self.test_in_progress = False

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_speed)
        interval_sec = self._coerce_interval_seconds(getattr(self.settings, "update_interval", 1.0))
        self.timer.start(int(round(interval_sec * 1000)))

    @staticmethod
    def _coerce_interval_seconds(interval) -> float:
        try:
            val = float(interval)
        except (TypeError, ValueError):
            return 1.0
        if not math.isfinite(val):
            return 1.0
        return min(60.0, max(0.1, val))

    def _reset_baseline_locked(self):
        self.prev_bytes_recv = 0
        self.prev_bytes_sent = 0
        self._has_baseline = False
        self._last_sample_time = None

    def update_speed(self):
        """Update network speed measurements using actual monotonic elapsed time."""
        try:
            with self._lock:
                if self._stop_event.is_set():
                    return

                selected = getattr(self.settings, "selected_interface", None)
                if selected == "":
                    selected = None

                # Reset baseline counters if interface selection changed
                if selected != self._last_interface:
                    self._last_interface = selected
                    self._reset_baseline_locked()

                if selected:
                    stats = psutil.net_io_counters(pernic=True) or {}
                    net_io = stats.get(selected)
                    if net_io is None:
                        # Selected adapter is missing/disconnected: never fall back silently to aggregate counters
                        was_available = self.last_adapter_available
                        self._reset_baseline_locked()
                        self.last_download_speed = 0.0
                        self.last_upload_speed = 0.0
                        self.last_adapter_available = False
                        self.last_adapter_status = "unavailable"
                        emit_adapter_change = was_available
                    else:
                        emit_adapter_change = not self.last_adapter_available
                        self.last_adapter_available = True
                        self.last_adapter_status = "active"
                else:
                    net_io = psutil.net_io_counters()
                    emit_adapter_change = not self.last_adapter_available
                    self.last_adapter_available = net_io is not None
                    self.last_adapter_status = "aggregate" if net_io is not None else "unavailable"

                if selected and net_io is None:
                    self.speed_updated.emit(0.0, 0.0)
                    if emit_adapter_change:
                        self.adapter_status.emit(selected, False)
                    return

                if net_io is None:
                    return

                if emit_adapter_change:
                    self.adapter_status.emit(selected or "all", True)

                bytes_recv = int(net_io.bytes_recv)
                bytes_sent = int(net_io.bytes_sent)
                now = time.monotonic()

                # Treat the initial sample as a baseline-only event
                if not self._has_baseline or self._last_sample_time is None:
                    self.prev_bytes_recv = bytes_recv
                    self.prev_bytes_sent = bytes_sent
                    self._last_sample_time = now
                    self._has_baseline = True
                    return

                # Treat counter wrap/reset cleanly as a new baseline instead of emitting a spike
                if bytes_recv < self.prev_bytes_recv or bytes_sent < self.prev_bytes_sent:
                    logging.info(
                        "Counter reset detected on interface %s; re-baselining counters",
                        selected or "all",
                    )
                    self.prev_bytes_recv = bytes_recv
                    self.prev_bytes_sent = bytes_sent
                    self._last_sample_time = now
                    self._has_baseline = True
                    return

                elapsed = max(0.05, now - self._last_sample_time)
                delta_recv = bytes_recv - self.prev_bytes_recv
                delta_sent = bytes_sent - self.prev_bytes_sent

                download_speed = (delta_recv * 8.0) / (1024.0 * 1024.0 * elapsed)
                upload_speed = (delta_sent * 8.0) / (1024.0 * 1024.0 * elapsed)

                self.prev_bytes_recv = bytes_recv
                self.prev_bytes_sent = bytes_sent
                self._last_sample_time = now
                self.last_download_speed = download_speed
                self.last_upload_speed = upload_speed

            logging.debug(
                "Periodic speed update (%s, dt=%.3fs): download=%.2f Mbps, upload=%.2f Mbps",
                selected or "all",
                elapsed,
                download_speed,
                upload_speed,
            )
            self.speed_updated.emit(download_speed, upload_speed)
            if delta_recv > 0 or delta_sent > 0:
                self.bytes_transferred.emit(delta_recv, delta_sent)
        except Exception as e:
            logging.exception("Error updating speed: %s", e)

    def set_update_interval(self, interval):
        """Change the update interval safely within [0.1s, 60.0s]."""
        val = self._coerce_interval_seconds(interval)
        self.settings.update_interval = val
        try:
            self.timer.setInterval(int(round(val * 1000)))
        except RuntimeError:
            pass

    def get_current_speeds(self):
        """Get the most recently calculated speeds."""
        return self.last_download_speed, self.last_upload_speed

    def get_network_interfaces(self):
        """Get list of available network interfaces."""
        interfaces = []
        try:
            stats = psutil.net_if_stats()
            for interface in stats:
                interfaces.append(interface)
        except Exception as e:
            logging.exception("Error getting network interfaces: %s", e)
        return interfaces

    def run_speed_test(self):
        """Start a speed test in a tracked background thread."""
        with self._lock:
            if self.test_in_progress or self._stop_event.is_set():
                logging.info("Speed test already in progress or stopping; skipping.")
                return
            self.test_in_progress = True
            self._test_thread = threading.Thread(target=self._speed_test_thread, daemon=True)
            thread = self._test_thread
        logging.info("Starting speed test thread...")
        thread.start()

    def _speed_test_thread(self):
        """Thread to run network speed test."""
        try:
            import speedtest
            logging.info("Running network speed test...")
            st = speedtest.Speedtest(timeout=12)
            st.get_best_server()
            if self._stop_event.is_set():
                return
            download_speed = st.download() / 1_000_000
            if self._stop_event.is_set():
                return
            upload_speed = st.upload() / 1_000_000
            logging.info("Speed test complete: download=%.2f Mbps, upload=%.2f Mbps", download_speed, upload_speed)
            self.test_completed.emit(download_speed, upload_speed)
        except Exception as e:
            logging.exception("Speed test failed: %s", e)
            if not self._stop_event.is_set():
                self.test_completed.emit(0.0, 0.0)
        finally:
            with self._lock:
                self.test_in_progress = False

    def stop(self, timeout=2.0):
        """Stop polling timer and wait up to `timeout` seconds for any active worker thread."""
        self._stop_event.set()
        try:
            if hasattr(self, "timer") and self.timer is not None:
                self.timer.stop()
        except RuntimeError:
            pass
        thread = self._test_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout)))

    def toggle_network_adapter(self, interface_name, enable=True):
        """Enable or disable a network adapter."""
        name = str(interface_name or "").strip()
        if not name or any(ch in name for ch in ("\x00", "\r", "\n")):
            logging.warning("Refusing invalid interface name for toggle_network_adapter")
            return False
        try:
            system = platform.system()
            if system == "Windows":
                state = "enable" if enable else "disable"
                res = subprocess.run(
                    ["netsh", "interface", "set", "interface", name, state],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                return res.returncode == 0
            if system == "Linux":
                state = "up" if enable else "down"
                res = subprocess.run(
                    ["ip", "link", "set", name, state],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                return res.returncode == 0
        except Exception as e:
            logging.error("Error toggling network adapter %s: %s", name, e)
        return False