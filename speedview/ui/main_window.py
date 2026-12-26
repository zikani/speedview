import sys
import math
import time
import threading
import logging
from PyQt5.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QMessageBox,
    QShortcut,
    QApplication,
    QSystemTrayIcon,
)
from PyQt5.QtSvg import QSvgWidget
from PyQt5.QtCore import Qt, QTimer, QPoint, QByteArray, pyqtSignal
from PyQt5.QtGui import QKeySequence, QMouseEvent

try:
    from PyQt5 import sip as _qt_sip
except ImportError:
    _qt_sip = None

from speedview.ui.resources.svg_templates import MAIN_SVG_TEMPLATE
from speedview.ui.settings_dialog import SettingsDialog
from speedview.ui.system_tray import SystemTray
from speedview.ui.floating_window import FloatingWindow
from speedview.ui.firewall_window import FirewallWindow
from speedview.ui.test_network_dialog import TestNetworkDialog
from speedview.ui.data_usage_dialog import DataUsageDialog
from speedview.utils.svg_utils import (
    apply_rounded_mask,
    update_svg_speed,
    update_svg_connection_status,
    update_svg_signal_strength,
    update_svg_ping,
)
from speedview.controllers.network_controller import NetworkController
from speedview.controllers.speed_controller import SpeedController
from speedview.models.settings import Settings
from speedview.models.data_usage import DataUsageTracker
from speedview.platform.windows.process_byte_accounting import (
    MODE_ESTIMATED_FALLBACK,
    ProcessByteAccountingService,
)
from speedview.services.bandwidth_limit_service import BandwidthLimitService
from speedview.services.firewall_service import FirewallService
from speedview.services.quick_profile_service import QuickProfileService
from speedview.services.rule_timer_service import RuleTimerService
from speedview.ui.window_geometry import restore_window_position, save_window_position
from speedview.update.updater import UpdateChecker
from speedview.utils.icon_utils import get_app_icon
from .update_dialog import UpdateDialog


class MainWindow(QWidget):
    background_update_ready = pyqtSignal(str, str)

    _THRESHOLD_STREAK_REQUIRED = 3
    _THRESHOLD_MIN_SUSTAINED_SECONDS = 2.0
    _THRESHOLD_RESET_STREAK_REQUIRED = 2
    _THRESHOLD_HYSTERESIS_RATIO = 0.80
    _THRESHOLD_COOLDOWN_SECONDS = 300.0

    def __init__(
        self,
        settings=None,
        speed_controller=None,
        network_controller=None,
        data_usage_tracker=None,
        firewall_service=None,
        bandwidth_service=None,
        accounting_service=None,
        rule_timer_service=None,
        quick_profile_service=None,
    ):
        super().__init__()
        self.settings = settings or Settings()
        self.speed_controller = speed_controller or SpeedController(self.settings)
        self.network_controller = network_controller or NetworkController(
            selected_interface=self.settings.selected_interface
        )
        self.data_usage_tracker = data_usage_tracker or DataUsageTracker()
        self.firewall_service = firewall_service or FirewallService()
        self.bandwidth_service = bandwidth_service or BandwidthLimitService(enable_windivert=True)
        self.accounting_service = accounting_service or ProcessByteAccountingService()
        self.rule_timer_service = rule_timer_service or RuleTimerService()
        self.quick_profile_service = quick_profile_service or QuickProfileService(settings=self.settings)
        self.floating_window = None
        self._firewall_window = None
        self._test_dialog = None
        self._usage_dialog = None
        self.tray = None

        self.is_dragging = False
        self.drag_position = QPoint()
        self.last_speeds = (0.0, 0.0)
        self._last_threshold_alert = float("-inf")
        self._threshold_alert_active = False
        self._above_threshold_count = 0
        self._above_threshold_since = None
        self._below_hysteresis_count = 0
        self._last_threshold_setting = None
        self._force_quit = False
        self._suppress_child_float = False
        self._checking_updates = False
        self._pending_updater = None
        self._update_thread = None
        self._bg_threads = []
        self._svg_initialized = False
        self._last_svg_state = None

        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)

        self.setup_ui()
        self.setup_connections()
        self.setup_shortcuts()
        self.init_system_tray()

        if hasattr(self.network_controller, 'check_connection_status'):
            self.network_controller.check_connection_status()
            self.connection_timer = QTimer(self)
            self.connection_timer.timeout.connect(self.network_controller.check_connection_status)
            self.connection_timer.start(3000)

        self.background_update_ready.connect(self._on_background_update_ready)
        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.start_background_update_check)
        # Poll timer every 6h; UpdateChecker enforces the 3-day GitHub API cooldown
        self.update_timer.start(6 * 60 * 60 * 1000)
        self._startup_update_timer = QTimer(self)
        self._startup_update_timer.setSingleShot(True)
        self._startup_update_timer.timeout.connect(self.start_background_update_check)
        self._startup_update_timer.start(2500)

        self._startup_bw_timer = QTimer(self)
        self._startup_bw_timer.setSingleShot(True)
        self._startup_bw_timer.timeout.connect(self._start_background_bandwidth_reconcile)
        self._startup_bw_timer.start(1200)

        self._expiring_timers = False
        self.housekeeping_timer = QTimer(self)
        self.housekeeping_timer.timeout.connect(self._check_expired_rule_timers)
        self.housekeeping_timer.start(5000)

        self.update_display()

        if self.settings.is_floating:
            self.toggle_float_mode(force=True)
        elif self.settings.start_minimized:
            self.hide()

    def _spawn_bg_thread(self, target):
        self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
        thread = threading.Thread(target=target, daemon=True)
        self._bg_threads.append(thread)
        thread.start()
        return thread

    def _start_background_bandwidth_reconcile(self):
        if self._force_quit or self.bandwidth_service is None:
            return
        try:
            if not self.bandwidth_service.get_all_policies():
                return
        except Exception:
            return

        def _worker():
            try:
                if not self._force_quit:
                    self.bandwidth_service.reconcile_on_startup(allow_uac=False)
            except Exception as exc:
                logging.debug("Background bandwidth reconciliation skipped: %s", exc)

        self._spawn_bg_thread(_worker)

    def _check_expired_rule_timers(self):
        if self._force_quit or self._expiring_timers or self.rule_timer_service is None:
            return
        self._expiring_timers = True

        def _worker():
            try:
                if self._force_quit:
                    return
                expired = self.rule_timer_service.expire_due(
                    firewall_service=self.firewall_service,
                    bandwidth_service=self.bandwidth_service,
                )
                if expired:
                    logging.info("Expired %d temporary rule timer(s).", len(expired))
            except Exception as exc:
                logging.debug("Rule timer expiry check skipped: %s", exc)
            finally:
                self._expiring_timers = False

        self._spawn_bg_thread(_worker)

    def setup_ui(self):
        """Initialize the frameless translucent SVG user interface (no menu bar or box background)."""
        logging.info("Starting setup_ui in MainWindow...")
        self.setWindowTitle("SpeedView - Network Monitor")
        self.setWindowIcon(get_app_icon())
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet("MainWindow { background: transparent; }")
        self.setFixedSize(500, 500)
        apply_rounded_mask(self, 0, 0, 500, 500, radius=28)

        self.layout = QVBoxLayout()
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)
        self.setLayout(self.layout)

        self.svg_widget = QSvgWidget()
        self.svg_widget.setStyleSheet("background: transparent;")
        self.layout.addWidget(self.svg_widget)
        self.svg_widget.mousePressEvent = self.handle_svg_click

        restore_window_position(self, self.settings, "main")

        self.current_svg_template = MAIN_SVG_TEMPLATE
        logging.info("Finished setup_ui in MainWindow.")

    def setup_connections(self):
        """Connect signals and slots"""
        self.speed_controller.speed_updated.connect(self.update_speed_display)
        try:
            if hasattr(self.speed_controller, 'bytes_transferred'):
                self.speed_controller.bytes_transferred.connect(self.on_bytes_transferred)
        except RuntimeError:
            pass
        try:
            if hasattr(self.speed_controller, 'test_completed'):
                self.speed_controller.test_completed.connect(self.on_speed_test_complete)
        except RuntimeError:
            pass
        if hasattr(self.network_controller, 'connection_updated'):
            self.network_controller.connection_updated.connect(self.on_connection_updated)
        if hasattr(self.network_controller, 'signal_strength_updated'):
            self.network_controller.signal_strength_updated.connect(self.on_signal_strength_updated)
        try:
            if hasattr(self.network_controller, 'latency_updated'):
                self.network_controller.latency_updated.connect(self.on_latency_updated)
        except RuntimeError:
            pass

    def setup_shortcuts(self):
        """Setup keyboard shortcuts"""
        QShortcut(QKeySequence("Ctrl+S"), self, self.open_settings)
        QShortcut(QKeySequence("Ctrl+T"), self, self.test_network)
        QShortcut(QKeySequence("Ctrl+F"), self, self.toggle_float_mode)
        QShortcut(QKeySequence("Ctrl+Shift+F"), self, self.open_firewall)
        QShortcut(QKeySequence("Ctrl+U"), self, self.open_data_usage)
        QShortcut(QKeySequence("Ctrl+H"), self, self.open_data_usage)
        QShortcut(QKeySequence("Esc"), self, self.hide_if_floating)

    @staticmethod
    def _is_alive(obj):
        if obj is None:
            return False
        if _qt_sip is not None:
            try:
                return not _qt_sip.isdeleted(obj)
            except TypeError:
                return True
        return True

    def _is_system_tray_available(self):
        if self.tray is not None and not isinstance(self.tray, SystemTray):
            return True
        try:
            return bool(QSystemTrayIcon.isSystemTrayAvailable())
        except Exception:
            return False

    def init_system_tray(self):
        """Initialize system tray icon if enabled and tray host exists."""
        if self.settings.minimize_to_tray and self.tray is None and self._is_system_tray_available():
            self.tray = SystemTray(self)
            if hasattr(self.tray, 'show'):
                self.tray.show()

    def ensure_tray_visible(self):
        """Ensure a system tray icon is initialized and visible when a tray host exists."""
        if not self._is_system_tray_available():
            return False
        if self.tray is None:
            self.tray = SystemTray(self)
        if hasattr(self.tray, 'show'):
            self.tray.show()
        return True

    def minimize_to_tray(self):
        """Minimize MainWindow to tray, or fall back to visible Float mode if no tray host exists."""
        if self.ensure_tray_visible():
            self.hide()
        else:
            logging.warning("System tray unavailable; keeping Float window visible instead of hiding.")
            self.toggle_float_mode(force=True)

    def on_bytes_transferred(self, delta_recv, delta_sent):
        """Persist exact Windows per-process bytes when available, or estimated socket-share deltas."""
        if self._force_quit or self.data_usage_tracker is None:
            return
        used_exact = False
        if self.accounting_service is not None:
            try:
                mode, method, exact_deltas = self.accounting_service.sample_deltas()
                if mode != MODE_ESTIMATED_FALLBACK:
                    used_exact = True
                    if exact_deltas:
                        self.data_usage_tracker.record_exact_process_bytes(
                            exact_deltas,
                            attribution_method=method,
                        )
            except Exception as exc:
                logging.debug("Exact byte accounting sample failed (falling back): %s", exc)

        if not used_exact:
            self.data_usage_tracker.record_traffic(delta_recv, delta_sent)
            if self.accounting_service is not None and hasattr(self.data_usage_tracker, "get_active_network_apps_snapshot"):
                try:
                    interval = max(0.25, float(getattr(self.settings, "update_interval", 1.0) or 1.0))
                    weights, paths = self.data_usage_tracker.get_active_network_apps_snapshot()
                    self.accounting_service.record_estimated_rates(
                        total_down_bps=float(delta_recv or 0) / interval,
                        total_up_bps=float(delta_sent or 0) / interval,
                        active_weights=weights,
                        app_paths=paths,
                    )
                except Exception:
                    pass

        if self._is_alive(self._usage_dialog) and self._usage_dialog.isVisible():
            self._usage_dialog.refresh_display()

    def _get_real_connection_info(self):
        selected = getattr(self.settings, 'selected_interface', None)
        if hasattr(self.network_controller, 'get_cached_interface_details'):
            details = self.network_controller.get_cached_interface_details(selected)
        elif hasattr(self.network_controller, 'get_interface_details'):
            details = self.network_controller.get_interface_details(selected)
        else:
            details = None

        if details is not None:
            conn_type = details.get("connection_type", "Unknown")
            summary_parts = []
            if details.get("interface"):
                summary_parts.append(details["interface"])
            if details.get("ssid"):
                summary_parts.append(details["ssid"])
            if details.get("band"):
                summary_parts.append(details["band"])
            if details.get("link_speed_mbps"):
                summary_parts.append(f"{details['link_speed_mbps']} Mbps")
            ip_parts = [p for p in (details.get("ipv4"), details.get("ipv6")) if p]
            meta = " • ".join(ip_parts) if ip_parts else (details.get("summary") or "")
            type_line = f"{conn_type} ({' • '.join(summary_parts)})" if summary_parts else conn_type
            return type_line, meta

        try:
            conn_type, band = self.network_controller.get_connection_info(selected)
        except TypeError:
            conn_type, band = self.network_controller.get_connection_info()
        return conn_type, band

    def _render_svg(self, download_speed, upload_speed):
        """Render complete SVG frame directly into memory when visible and state changed."""
        show_upload = bool(self.settings.show_upload_speed)
        display_speed = upload_speed if show_upload else download_speed
        max_scale = self.settings.max_upload if show_upload else self.settings.max_speed

        if self.isVisible() or not self._svg_initialized:
            status = getattr(self.network_controller, 'connection_status', 'Unknown')
            type_line, meta = self._get_real_connection_info()
            strength = getattr(self.network_controller, 'signal_strength', 0)
            latency_ms = getattr(self.network_controller, 'latency_ms', None)

            render_state = (
                round(float(display_speed or 0.0), 2),
                max_scale,
                show_upload,
                self.settings.speed_unit,
                status,
                type_line,
                meta,
                strength,
                latency_ms,
            )
            if render_state != self._last_svg_state or not self._svg_initialized:
                self._last_svg_state = render_state
                svg_content = update_svg_speed(
                    self.current_svg_template,
                    speed=display_speed,
                    max_speed=max_scale,
                    show_upload=show_upload,
                    speed_unit=self.settings.speed_unit,
                )
                svg_content = update_svg_connection_status(
                    svg_content,
                    status=status,
                    connection_type=type_line,
                    meta_text=meta,
                )
                svg_content = update_svg_signal_strength(svg_content, strength)
                svg_content = update_svg_ping(svg_content, latency_ms)
                self.svg_widget.load(QByteArray(svg_content.encode('utf-8')))
                self._svg_initialized = True

        if self.tray is not None:
            if hasattr(self.tray, 'update_tray_icon'):
                self.tray.update_tray_icon(display_speed)
            elif hasattr(self.tray, 'update_icon'):
                self.tray.update_icon(display_speed)

    def _reset_threshold_alert_state(self):
        self._threshold_alert_active = False
        self._above_threshold_count = 0
        self._above_threshold_since = None
        self._below_hysteresis_count = 0

    def _evaluate_speed_threshold_alert(self, display_speed):
        if not getattr(self.settings, 'enable_notifications', False):
            self._reset_threshold_alert_state()
            self._last_threshold_setting = None
            return

        if getattr(self.speed_controller, 'test_in_progress', False) or self._test_dialog is not None:
            self._above_threshold_count = 0
            self._above_threshold_since = None
            return

        if self.tray is None or not hasattr(self.tray, 'show_message'):
            return

        try:
            speed_val = float(display_speed)
            threshold = float(getattr(self.settings, 'notification_threshold', 50))
        except (TypeError, ValueError):
            return

        if not math.isfinite(speed_val) or not math.isfinite(threshold) or threshold <= 0 or speed_val < 0:
            return

        if self._last_threshold_setting != threshold:
            self._last_threshold_setting = threshold
            self._reset_threshold_alert_state()

        hysteresis_floor = threshold * self._THRESHOLD_HYSTERESIS_RATIO
        now = time.monotonic()

        if speed_val >= threshold:
            self._below_hysteresis_count = 0
            if self._above_threshold_since is None:
                self._above_threshold_since = now
            self._above_threshold_count += 1
            sustained_elapsed = now - self._above_threshold_since
            if (
                not self._threshold_alert_active
                and self._above_threshold_count >= self._THRESHOLD_STREAK_REQUIRED
                and sustained_elapsed >= self._THRESHOLD_MIN_SUSTAINED_SECONDS
                and (now - self._last_threshold_alert) >= self._THRESHOLD_COOLDOWN_SECONDS
            ):
                thresh_label = int(threshold) if threshold.is_integer() else threshold
                try:
                    self.tray.show_message(
                        "High Network Speed Alert",
                        f"Sustained speed reached {speed_val:.2f} Mbps (threshold: {thresh_label} Mbps)",
                    )
                except Exception as exc:
                    logging.warning("Failed to deliver high-speed tray notification: %s", exc)
                    return
                self._threshold_alert_active = True
                self._last_threshold_alert = now
        else:
            self._above_threshold_count = 0
            self._above_threshold_since = None
            if self._threshold_alert_active:
                if speed_val <= hysteresis_floor:
                    self._below_hysteresis_count += 1
                    if self._below_hysteresis_count >= self._THRESHOLD_RESET_STREAK_REQUIRED:
                        self._threshold_alert_active = False
                        self._below_hysteresis_count = 0
                else:
                    self._below_hysteresis_count = 0

    def showEvent(self, event):
        super().showEvent(event)
        self._last_svg_state = None
        self.update_display()

    def update_display(self):
        """Update all display elements using live controller and settings state"""
        download_speed, upload_speed = self.speed_controller.get_current_speeds()
        self.last_speeds = (download_speed, upload_speed)
        self._render_svg(download_speed, upload_speed)

    def update_speed_display(self, download_speed, upload_speed):
        """Slot for speed_controller.speed_updated(download_speed, upload_speed)."""
        self.last_speeds = (download_speed, upload_speed)
        self._render_svg(download_speed, upload_speed)
        show_upload = bool(self.settings.show_upload_speed)
        display_speed = upload_speed if show_upload else download_speed
        self._evaluate_speed_threshold_alert(display_speed)

    def on_connection_updated(self, status=None, strength=None):
        self.update_display()

    def on_signal_strength_updated(self, strength):
        self.update_display()

    def on_latency_updated(self, latency_ms):
        self.update_display()

    def update_connection_display(self):
        self.update_display()

    def update_signal_strength(self, strength):
        self.update_display()

    def handle_svg_click(self, event: QMouseEvent):
        """Map widget coordinates to 500x500 SVG viewBox, handle buttons, or drag frameless window."""
        if event.button() != Qt.LeftButton:
            return
        pos = event.pos()
        widget_width = max(1, self.svg_widget.width())
        widget_height = max(1, self.svg_widget.height())
        svg_x = pos.x() * (500.0 / widget_width)
        svg_y = pos.y() * (500.0 / widget_height)
        logging.info(f"SVG clicked at widget ({pos.x()}, {pos.y()}) mapped to SVG ({svg_x:.1f}, {svg_y:.1f})")

        # Minimize button (442, 24) -> minimize to tray
        if ((svg_x - 442) ** 2 + (svg_y - 24) ** 2) <= 144:
            self.minimize_to_tray()
        # Close button (472, 24) -> switch to float widget
        elif ((svg_x - 472) ** 2 + (svg_y - 24) ** 2) <= 144:
            self.close()
        # Test Network button (175..325, 400..440)
        elif 175 <= svg_x <= 325 and 400 <= svg_y <= 440:
            self.test_network()
        # Settings icon (450, 80) r=20
        elif ((svg_x - 450) ** 2 + (svg_y - 80) ** 2) <= 400:
            self.open_settings()
        # Firewall button (50..150, 400..440)
        elif 50 <= svg_x <= 150 and 400 <= svg_y <= 440:
            self.open_firewall()
        # Usage button (350..450, 400..440) -> open Data Usage & close MainWindow
        elif 350 <= svg_x <= 450 and 400 <= svg_y <= 440:
            self.open_data_usage(close_main=True)
        else:
            self.is_dragging = True
            self.drag_position = event.globalPos() - self.frameGeometry().topLeft()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self.is_dragging and event.buttons() & Qt.LeftButton:
            self.move(event.globalPos() - self.drag_position)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self.is_dragging:
            save_window_position(self, self.settings, "main", persist=True)
        self.is_dragging = False
        event.accept()

    def open_settings(self):
        """Open settings dialog"""
        dialog = SettingsDialog(parent=self, settings=self.settings)
        if dialog.exec_():
            self.apply_settings_changes()

    def apply_settings_changes(self):
        """Apply live changes from settings"""
        if hasattr(self.speed_controller, 'set_update_interval'):
            self.speed_controller.set_update_interval(self.settings.update_interval)
        if hasattr(self.network_controller, 'set_interface'):
            self.network_controller.set_interface(self.settings.selected_interface)

        if self.settings.minimize_to_tray and self.tray is None:
            self.init_system_tray()
        elif not self.settings.minimize_to_tray and self.tray is not None:
            if hasattr(self.tray, 'cleanup'):
                self.tray.cleanup()
            elif hasattr(self.tray, 'hide'):
                self.tray.hide()
            self.tray = None

        self.update_display()
        if self.floating_window is not None:
            self.floating_window.update_display()

    def open_firewall(self):
        """Open or focus the dedicated Firewall Control widget without duplicates."""
        if self._is_alive(self._firewall_window):
            self._firewall_window.refresh_apps()
            self._firewall_window.show()
            self._firewall_window.raise_()
            self._firewall_window.activateWindow()
            return
        self._firewall_window = FirewallWindow(
            firewall_service=self.firewall_service,
            bandwidth_service=self.bandwidth_service,
            accounting_service=self.accounting_service,
            rule_timer_service=self.rule_timer_service,
            quick_profile_service=self.quick_profile_service,
            settings=self.settings,
            parent=None,
        )
        self._firewall_window.show()
        self._firewall_window.raise_()
        self._firewall_window.activateWindow()

    def open_data_usage(self, close_main=False):
        """Open the SVG Data Usage window showing App | Data | Date and Daily/Monthly totals."""
        if not self._is_alive(self._usage_dialog):
            self._usage_dialog = DataUsageDialog(
                tracker=self.data_usage_tracker,
                bandwidth_service=self.bandwidth_service,
                firewall_service=self.firewall_service,
                accounting_service=self.accounting_service,
                rule_timer_service=self.rule_timer_service,
                settings=self.settings,
                parent=None,
            )
            self._usage_dialog.closed.connect(self._on_child_closed_open_float)
        else:
            self._usage_dialog.refresh_display()
        self._usage_dialog.show()
        self._usage_dialog.raise_()
        self._usage_dialog.activateWindow()
        if close_main:
            self.ensure_tray_visible()
            self.hide()

    def show_history(self):
        """Alias for open_data_usage."""
        self.open_data_usage()

    def test_network(self):
        """Start a network speed test with visual SVG dialog"""
        if self._test_dialog is not None and self._test_dialog.isVisible():
            self._test_dialog.raise_()
            self._test_dialog.activateWindow()
            return

        self._test_dialog = TestNetworkDialog(self)
        self._test_dialog.closed.connect(self._on_child_closed_open_float)
        if hasattr(self._test_dialog, 'reset_for_test'):
            self._test_dialog.reset_for_test("Running speed test...")
        else:
            self._test_dialog.set_status("Running speed test...")
        self._test_dialog.show()
        self._test_dialog.raise_()
        self._test_dialog.activateWindow()

        if hasattr(self.network_controller, 'speed_test_progress'):
            try:
                self.network_controller.speed_test_progress.disconnect(self._on_test_dialog_progress)
            except (TypeError, RuntimeError):
                pass
            try:
                self.network_controller.speed_test_progress.connect(self._on_test_dialog_progress)
            except RuntimeError:
                pass

        if hasattr(self.network_controller, 'speed_test_complete'):
            try:
                self.network_controller.speed_test_complete.disconnect(self._on_test_dialog_result)
            except (TypeError, RuntimeError):
                pass
            self.network_controller.speed_test_complete.connect(self._on_test_dialog_result)

        if hasattr(self.network_controller, 'speed_test_partial'):
            try:
                self.network_controller.speed_test_partial.disconnect(self._on_test_dialog_partial)
            except (TypeError, RuntimeError):
                pass
            try:
                self.network_controller.speed_test_partial.connect(self._on_test_dialog_partial)
            except RuntimeError:
                pass

        if hasattr(self.network_controller, 'speed_test_failed'):
            try:
                self.network_controller.speed_test_failed.disconnect(self._on_test_dialog_failed)
            except (TypeError, RuntimeError):
                pass
            self.network_controller.speed_test_failed.connect(self._on_test_dialog_failed)

        if hasattr(self.network_controller, 'run_speed_test'):
            self.network_controller.run_speed_test()
        elif hasattr(self.speed_controller, 'run_speed_test'):
            self.speed_controller.run_speed_test()

    def _disconnect_test_signals(self):
        if hasattr(self.network_controller, 'speed_test_progress'):
            try:
                self.network_controller.speed_test_progress.disconnect(self._on_test_dialog_progress)
            except (TypeError, RuntimeError):
                pass
        if hasattr(self.network_controller, 'speed_test_complete'):
            try:
                self.network_controller.speed_test_complete.disconnect(self._on_test_dialog_result)
            except (TypeError, RuntimeError):
                pass
        if hasattr(self.network_controller, 'speed_test_partial'):
            try:
                self.network_controller.speed_test_partial.disconnect(self._on_test_dialog_partial)
            except (TypeError, RuntimeError):
                pass
        if hasattr(self.network_controller, 'speed_test_failed'):
            try:
                self.network_controller.speed_test_failed.disconnect(self._on_test_dialog_failed)
            except (TypeError, RuntimeError):
                pass

    def _on_test_dialog_progress(self, status, download_speed, upload_speed):
        if self._force_quit or not self._is_alive(self._test_dialog):
            return
        if self._test_dialog.isVisible():
            self._test_dialog.update_display(status, download_speed, upload_speed)

    def _on_test_dialog_result(self, download_speed, upload_speed):
        if not self._force_quit and self._is_alive(self._test_dialog):
            if download_speed == 0 and upload_speed == 0:
                self._test_dialog.show_failure()
            else:
                dl_b = int(getattr(self.network_controller, 'last_download_bytes', 0) or 0)
                ul_b = int(getattr(self.network_controller, 'last_upload_bytes', 0) or 0)
                detail = None
                if dl_b > 0 and ul_b > 0:
                    provider = getattr(self.network_controller, 'last_test_provider', None)
                    prefix = "fast.com • " if provider == "fast.com" else ""
                    detail = f"{prefix}DL {dl_b / (1024 * 1024):.1f} MB • UL {ul_b / (1024 * 1024):.1f} MB"
                try:
                    self._test_dialog.show_results(download_speed, upload_speed, detail=detail)
                except TypeError:
                    self._test_dialog.show_results(download_speed, upload_speed)
        self._disconnect_test_signals()

    def _on_test_dialog_partial(self, download_speed, upload_speed, warning_msg):
        if not self._force_quit and self._is_alive(self._test_dialog):
            if hasattr(self._test_dialog, 'show_partial_results'):
                self._test_dialog.show_partial_results(download_speed, warning_msg)
            else:
                self._test_dialog.show_failure(warning_msg)
        self._disconnect_test_signals()

    def _on_test_dialog_failed(self, error_msg):
        if not self._force_quit and self._is_alive(self._test_dialog):
            msg = str(error_msg).splitlines()[0] if error_msg else "Test Failed"
            self._test_dialog.show_failure(msg)
        self._disconnect_test_signals()

    def on_speed_test_complete(self, download_speed, upload_speed):
        """Handle completed speed test"""
        if self._test_dialog is not None:
            self._on_test_dialog_result(download_speed, upload_speed)
            return
        if download_speed == 0 and upload_speed == 0:
            QMessageBox.warning(self, "Test Failed", "Network speed test failed. Please check your connection.")
        elif self.settings.show_test_notifications and self.tray is not None and hasattr(self.tray, 'show_message'):
            self.tray.show_message(
                "Speed Test Complete",
                f"Download: {download_speed:.2f} Mbps\nUpload: {upload_speed:.2f} Mbps",
            )

    def toggle_float_mode(self, force=False):
        """Toggle floating window"""
        if not self.floating_window or force:
            if self.floating_window:
                self.floating_window.close()
            self.settings.is_floating = True
            self.floating_window = FloatingWindow(
                self.speed_controller,
                self.settings,
                self.network_controller,
            )
            self.floating_window.expand_requested.connect(self._on_floating_expand)
            self.floating_window.closed.connect(self._on_floating_closed)
            self.floating_window.show()
            self.hide()
        else:
            self.settings.is_floating = False
            self.floating_window.close()
            self.floating_window = None
            self.show()

    def _on_child_closed_open_float(self):
        """Closing any secondary window opens the Float gadget unless shutting down."""
        if self._force_quit or self._suppress_child_float:
            return
        self.ensure_tray_visible()
        self.toggle_float_mode(force=True)

    def _on_floating_closed(self):
        """When Float widget is closed, minimize to tray if available, or restore MainWindow."""
        self.floating_window = None
        self.settings.is_floating = False
        if self._force_quit or self._suppress_child_float:
            return
        if not self.ensure_tray_visible():
            # No tray host available: keep MainWindow accessible instead of stranding in background
            self.show()
            self.activateWindow()
            self.raise_()

    def _on_floating_expand(self):
        self.settings.is_floating = False
        self.floating_window = None
        self.show()
        self.activateWindow()
        self.raise_()

    def hide_if_floating(self):
        """Hide window if in floating mode"""
        if self.settings.is_floating:
            self.hide()

    def force_quit(self):
        """Explicitly shut down background monitoring and exit the application."""
        self._force_quit = True
        self._suppress_child_float = True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _disconnect_controller_signals(self):
        pairs = (
            (self.speed_controller, "speed_updated", self.update_speed_display),
            (self.speed_controller, "bytes_transferred", self.on_bytes_transferred),
            (self.speed_controller, "test_completed", self.on_speed_test_complete),
            (self.network_controller, "connection_updated", self.on_connection_updated),
            (self.network_controller, "signal_strength_updated", self.on_signal_strength_updated),
            (self.network_controller, "latency_updated", self.on_latency_updated),
            (self, "background_update_ready", self._on_background_update_ready),
        )
        for obj, sig_name, slot in pairs:
            if obj is None:
                continue
            sig = getattr(obj, sig_name, None)
            disc = getattr(sig, "disconnect", None)
            if not callable(disc):
                continue
            try:
                disc(slot)
            except (TypeError, RuntimeError, AttributeError):
                pass

    def _safe_close_child(self, win, signal_slots=()):
        if not self._is_alive(win):
            return
        for sig_name, slot in signal_slots:
            sig = getattr(win, sig_name, None)
            disc = getattr(sig, "disconnect", None)
            if not callable(disc):
                continue
            try:
                disc(slot)
            except (TypeError, RuntimeError, AttributeError):
                pass
        try:
            win.close()
        except RuntimeError:
            pass

    def closeEvent(self, event):
        """Honor close_to_tray setting; shut down workers, timers, and SQLite tracker on exit."""
        save_window_position(self, self.settings, "main", persist=False)
        self.settings.window_size = [self.width(), self.height()]
        self.settings.window_position = [self.x(), self.y()]
        try:
            self.settings.save()
        except Exception as e:
            logging.warning("Could not save settings on close: %s", e)

        if not self._force_quit:
            if not bool(getattr(self.settings, 'close_to_tray', True)):
                self._force_quit = True
                self._suppress_child_float = True
            else:
                event.ignore()
                self.ensure_tray_visible()
                self.toggle_float_mode(force=True)
                return

        self._suppress_child_float = True
        for timer_attr in (
            'connection_timer',
            'update_timer',
            '_startup_update_timer',
            '_startup_bw_timer',
            'housekeeping_timer',
        ):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                try:
                    timer.stop()
                    timer.timeout.disconnect()
                except (TypeError, RuntimeError):
                    pass

        self._disconnect_test_signals()
        self._disconnect_controller_signals()

        if hasattr(self.speed_controller, 'stop'):
            try:
                self.speed_controller.stop(timeout=2.0)
            except Exception as e:
                logging.warning("Error stopping speed controller: %s", e)
        else:
            try:
                if hasattr(self.speed_controller, 'timer') and hasattr(self.speed_controller.timer, 'stop'):
                    self.speed_controller.timer.stop()
            except RuntimeError:
                pass

        if hasattr(self.network_controller, 'stop'):
            try:
                self.network_controller.stop(timeout=2.0)
            except Exception as e:
                logging.warning("Error stopping network controller: %s", e)

        if self._update_thread is not None and self._update_thread.is_alive():
            self._update_thread.join(timeout=1.5)
        for bg_thread in list(self._bg_threads):
            if bg_thread.is_alive():
                bg_thread.join(timeout=1.0)
        self._bg_threads.clear()

        if self.accounting_service is not None and hasattr(self.accounting_service, 'shutdown'):
            try:
                self.accounting_service.shutdown()
            except Exception as e:
                logging.warning("Error shutting down accounting service: %s", e)

        if self.data_usage_tracker is not None and hasattr(self.data_usage_tracker, 'close'):
            try:
                self.data_usage_tracker.close()
            except Exception as e:
                logging.warning("Error closing data usage tracker: %s", e)

        if self.bandwidth_service is not None and hasattr(self.bandwidth_service, 'shutdown'):
            try:
                self.bandwidth_service.shutdown()
            except Exception as e:
                logging.warning("Error shutting down bandwidth service: %s", e)

        if self.tray is not None:
            if hasattr(self.tray, 'cleanup'):
                self.tray.cleanup()
            elif hasattr(self.tray, 'hide'):
                self.tray.hide()
            self.tray = None

        self._safe_close_child(
            self.floating_window,
            (("expand_requested", self._on_floating_expand), ("closed", self._on_floating_closed)),
        )
        self.floating_window = None
        self._safe_close_child(self._firewall_window)
        self._firewall_window = None
        self._safe_close_child(self._usage_dialog, (("closed", self._on_child_closed_open_float),))
        self._usage_dialog = None
        self._safe_close_child(self._test_dialog, (("closed", self._on_child_closed_open_float),))
        self._test_dialog = None

        if self._is_alive(getattr(self, 'svg_widget', None)):
            try:
                if 'mousePressEvent' in getattr(self.svg_widget, '__dict__', {}):
                    del self.svg_widget.mousePressEvent
            except Exception:
                pass

        try:
            self.hide()
        except RuntimeError:
            pass

        event.accept()

        app = QApplication.instance()
        if app is not None and not app.closingDown():
            app.quit()

    def start_background_update_check(self, force=False):
        """Check GitHub Releases in the background (throttled to every 3 days)."""
        if self._force_quit or self._checking_updates:
            return
        if not force and not getattr(self.settings, 'auto_update', True):
            return

        probe = UpdateChecker(settings=self.settings)
        if not probe.should_check_for_updates(force=force):
            return

        self._checking_updates = True

        def _worker():
            try:
                if self._force_quit:
                    return
                updater = UpdateChecker(settings=self.settings)
                if not updater.check_for_updates(force=force) or self._force_quit:
                    return
                if not updater.download_url or updater.download_url == updater.release_page_url:
                    return
                staged_path = updater.download_update()
                if staged_path and not self._force_quit and self._is_alive(self):
                    self._pending_updater = updater
                    try:
                        self.background_update_ready.emit(str(updater.latest_version or ""), staged_path)
                    except RuntimeError:
                        pass
            except Exception as exc:
                logging.warning("Background update check failed: %s", exc)
            finally:
                self._checking_updates = False

        self._update_thread = threading.Thread(target=_worker, daemon=True)
        self._update_thread.start()

    def _on_background_update_ready(self, latest_version, staged_path):
        """Apply downloaded background update when running as a packaged binary."""
        if self._force_quit or not self._is_alive(self):
            return
        if self.tray is not None and hasattr(self.tray, 'show_message'):
            self.tray.show_message(
                "SpeedView Update Ready",
                f"Version {latest_version} downloaded in background.",
            )
        if self._pending_updater is not None and self._pending_updater.can_self_replace():
            if self._pending_updater.install_update(staged_path, restart=True):
                self.force_quit()

    def check_for_updates(self):
        """Check for software updates manually."""
        update_dialog = UpdateDialog(parent=self, settings=self.settings, force_check=True)
        update_dialog.exec_()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = MainWindow()
    if not window.settings.start_minimized and not window.settings.is_floating:
        window.show()
    sys.exit(app.exec_())