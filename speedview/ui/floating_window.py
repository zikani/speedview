import logging
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QShortcut, QApplication
from PyQt5.QtSvg import QSvgWidget
from PyQt5.QtCore import Qt, QTimer, QByteArray, pyqtSignal
from PyQt5.QtGui import QKeySequence
from speedview.utils.svg_utils import apply_rounded_mask, update_floating_svg
from speedview.utils.icon_utils import get_app_icon
from speedview.ui.resources.svg_templates import FLOATING_SVG_TEMPLATE
from speedview.ui.window_geometry import restore_window_position, save_window_position


class FloatingWindow(QWidget):
    expand_requested = pyqtSignal()
    closed = pyqtSignal()

    def __init__(self, speed_controller, settings, network_controller):
        super().__init__()
        self.speed_controller = speed_controller
        self.settings = settings
        self.network_controller = network_controller
        logging.info("FloatingWindow initialized")

        self.setup_ui()
        self.setup_shortcuts()

        self.dragging = False
        self.drag_start_position = None
        self._last_render_state = None
        self._svg_initialized = False

        if hasattr(self.speed_controller, 'speed_updated'):
            self.speed_controller.speed_updated.connect(self.on_speed_updated)
        if hasattr(self.network_controller, 'connection_updated'):
            self.network_controller.connection_updated.connect(self.on_connection_updated)

        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.update_display)
        self.update_timer.start(5000)

        self.update_display()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowOpacity(0.88)
        self.setStyleSheet("background: transparent;")

    def setup_ui(self):
        """Initialize the compact transparent UI (signal + speed only)."""
        self.setWindowTitle("SpeedView - Floating Mode")
        self.setWindowIcon(get_app_icon())
        self.setFixedSize(136, 40)
        apply_rounded_mask(self, 0, 0, 136, 40, radius=14)

        self.layout = QVBoxLayout()
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(self.layout)

        self.svg_widget = QSvgWidget()
        self.svg_widget.setStyleSheet("background: transparent;")
        self.layout.addWidget(self.svg_widget)
        self.svg_widget.mousePressEvent = self.handle_svg_mouse_press
        if not restore_window_position(self, self.settings, "floating"):
            self.position_in_corner()

    def position_in_corner(self, margin=16):
        """Anchor the floating widget in the bottom-right corner of the primary screen."""
        app = QApplication.instance()
        if app is None:
            return
        screen = app.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
        else:
            avail = app.desktop().availableGeometry()
        x = avail.right() - self.width() - margin
        y = avail.bottom() - self.height() - margin
        self.move(max(avail.left(), x), max(avail.top(), y))

    def setup_shortcuts(self):
        """Configure keyboard shortcuts"""
        QShortcut(QKeySequence("Esc"), self, self.close)

    def update_display(self, forced_speeds=None):
        """Update the display with current signal strength and speed."""
        if forced_speeds is not None:
            download_speed, upload_speed = forced_speeds
        else:
            try:
                download_speed, upload_speed = self.speed_controller.get_current_speeds()
            except Exception:
                logging.exception("Failed to get current speeds in FloatingWindow")
                download_speed, upload_speed = 0.0, 0.0

        download_speed = download_speed if download_speed is not None else 0.0
        upload_speed = upload_speed if upload_speed is not None else 0.0
        display_speed = upload_speed if getattr(self.settings, 'show_upload_speed', False) else download_speed

        signal_strength = getattr(self.network_controller, 'signal_strength', 0)
        speed_unit = getattr(self.settings, 'speed_unit', 'Mbps')
        if not self.isVisible() and self._svg_initialized:
            return

        render_state = (round(float(display_speed), 1), signal_strength, speed_unit)
        if render_state == self._last_render_state and self._svg_initialized:
            return
        self._last_render_state = render_state
        self._svg_initialized = True

        svg_content = update_floating_svg(
            FLOATING_SVG_TEMPLATE,
            speed=display_speed,
            signal_strength=signal_strength,
            speed_unit=speed_unit,
        )
        self.svg_widget.load(QByteArray(svg_content.encode('utf-8')))

    def on_speed_updated(self, download_speed, upload_speed):
        """Slot to handle speed updates from controller in a thread-safe way."""
        try:
            self.update_display((download_speed, upload_speed))
        except RuntimeError:
            pass

    def on_connection_updated(self, status, strength):
        """Slot to handle connection status updates from network controller."""
        try:
            self.update_display()
        except RuntimeError:
            pass

    def showEvent(self, event):
        if not restore_window_position(self, self.settings, "floating"):
            self.position_in_corner()
        super().showEvent(event)

    def handle_svg_mouse_press(self, event):
        """Handle mouse press events for dragging and buttons with proper coordinate mapping."""
        if event.button() == Qt.LeftButton:
            pos = event.pos()
            widget_width = max(1, self.svg_widget.width())
            widget_height = max(1, self.svg_widget.height())
            svg_x = pos.x() * (136.0 / widget_width)
            svg_y = pos.y() * (40.0 / widget_height)

            # Close button at (122, 20) -> minimize to tray
            if (svg_x - 122) ** 2 + (svg_y - 20) ** 2 <= 81:
                self.close()
                event.accept()
                return

            # Expand button at (103, 20) -> expand back to main window
            if (svg_x - 103) ** 2 + (svg_y - 20) ** 2 <= 81:
                self.settings.is_floating = False
                self.expand_requested.emit()
                self.close()
                event.accept()
                return

            self.dragging = True
            self.drag_start_position = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.dragging:
            self.move(event.globalPos() - self.drag_start_position)
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            if self.dragging:
                save_window_position(self, self.settings, "floating", persist=True)
            self.dragging = False
            event.accept()

    def closeEvent(self, event):
        self.update_timer.stop()
        save_window_position(self, self.settings, "floating", persist=True)
        speed_sig = getattr(self.speed_controller, 'speed_updated', None)
        if speed_sig is not None and hasattr(speed_sig, 'disconnect'):
            try:
                speed_sig.disconnect(self.on_speed_updated)
            except (TypeError, RuntimeError):
                pass
        conn_sig = getattr(self.network_controller, 'connection_updated', None)
        if conn_sig is not None and hasattr(conn_sig, 'disconnect'):
            try:
                conn_sig.disconnect(self.on_connection_updated)
            except (TypeError, RuntimeError):
                pass
        self.closed.emit()
        event.accept()