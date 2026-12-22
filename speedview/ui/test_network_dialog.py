import sys
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QShortcut, QApplication
from PyQt5.QtSvg import QSvgWidget
from PyQt5.QtCore import Qt, QByteArray, pyqtSignal
from PyQt5.QtGui import QKeySequence
from speedview.utils.svg_utils import apply_rounded_mask, update_test_network_svg
from speedview.utils.icon_utils import get_app_icon
from speedview.ui.resources.svg_templates import TEST_NETWORK_SVG


class TestNetworkDialog(QWidget):
    closed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.test_in_progress = False
        self.download_speed = 0.0
        self.upload_speed = 0.0
        self.status = "Ready to test"
        self.setup_ui()
        self.setup_shortcuts()
        self.update_display()

    def update_display(self, status=None, download=None, upload=None):
        """Update the SVG display with current status and speed values."""
        status = status if status is not None else self.status
        download = download if download is not None else self.download_speed
        upload = upload if upload is not None else self.upload_speed
        svg_content = update_test_network_svg(TEST_NETWORK_SVG, status, download, upload)
        self.svg_widget.load(QByteArray(svg_content.encode('utf-8')))

    def setup_ui(self):
        """Initialize UI components"""
        self.setWindowTitle("Network Test")
        self.setWindowIcon(get_app_icon())
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet("background: transparent;")
        self.setFixedSize(300, 340)
        apply_rounded_mask(self, 10, 10, 280, 320, radius=24)

        self.layout = QVBoxLayout()
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(self.layout)

        self.svg_widget = QSvgWidget()
        self.svg_widget.setStyleSheet("background: transparent;")
        self.layout.addWidget(self.svg_widget)
        self.svg_widget.mousePressEvent = self.handle_svg_mouse_press
        self.update_display()

    def handle_svg_mouse_press(self, event):
        if event.button() == Qt.LeftButton:
            pos = event.pos()
            w = max(1, self.svg_widget.width())
            h = max(1, self.svg_widget.height())
            svg_x = pos.x() * (300.0 / w)
            svg_y = pos.y() * (340.0 / h)
            if 75 <= svg_x <= 225 and 290 <= svg_y <= 326:
                self.close()
                return
            self.dragging = True
            self.drag_start_position = event.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if getattr(self, 'dragging', False) and event.buttons() & Qt.LeftButton:
            self.move(event.globalPos() - self.drag_start_position)

    def mouseReleaseEvent(self, event):
        self.dragging = False

    def reset_for_test(self, status="Running speed test..."):
        """Clear previous run results before starting a fresh speed test."""
        self.test_in_progress = True
        self.download_speed = 0.0
        self.upload_speed = 0.0
        self.status = status
        self.update_display(status, 0.0, 0.0)

    def set_status(self, status: str):
        """Update the status label in the SVG dialog."""
        self.status = status
        self.test_in_progress = any(
            k in str(status) for k in ("Running", "Testing", "Downloading", "Uploading", "Connecting", "Contacting", "Uploaded")
        )
        self.update_display()

    def show_results(self, download_speed, upload_speed, detail=None):
        """Display the test results in the SVG dialog."""
        self.test_in_progress = False
        self.status = f"Test Complete! {detail}" if detail else "Test Complete!"
        self.download_speed = download_speed
        self.upload_speed = upload_speed
        self.update_display(self.status, download_speed, upload_speed)

    def show_partial_results(self, download_speed, error_message="Upload failed"):
        """Display partial speed test results when download succeeded but upload failed."""
        self.test_in_progress = False
        self.status = f"Partial: {error_message}"
        self.download_speed = download_speed
        self.upload_speed = 0.0
        self.update_display(self.status, download_speed, 0.0)

    def show_failure(self, message="Test Failed"):
        """Display a failure message in the SVG dialog."""
        self.test_in_progress = False
        self.status = message
        self.download_speed = 0.0
        self.upload_speed = 0.0
        self.update_display(self.status, 0.0, 0.0)

    def setup_shortcuts(self):
        QShortcut(QKeySequence("Esc"), self, self.close)

    def closeEvent(self, event):
        self.closed.emit()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    dlg = TestNetworkDialog()
    dlg.show()
    sys.exit(app.exec_())
