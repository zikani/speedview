import os
import sys
from typing import Dict, List, Optional

from PyQt5.QtCore import QFileInfo, QPoint, Qt, QThread, pyqtSignal
from PyQt5.QtGui import QIcon, QKeySequence, QMouseEvent
from PyQt5.QtWidgets import (
    QApplication,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QShortcut,
    QVBoxLayout,
    QWidget,
)

from speedview.models.firewall_app import ApplicationIdentity, FirewallRuleState
from speedview.services.firewall_service import FirewallService
from speedview.utils.icon_utils import get_app_icon
from speedview.utils.svg_utils import apply_rounded_mask


FIREWALL_WINDOW_QSS = """
QWidget#firewallRoot {
    background-color: #0B1220;
    border: 1.5px solid #223447;
    border-radius: 18px;
    color: #F2F6FF;
    font-family: Inter, 'SF Pro Display', 'Segoe UI', Roboto, Arial, sans-serif;
}
QFrame#fwNoticeBanner {
    background-color: #111B2E;
    border: 1px solid #1E2E4A;
    border-radius: 10px;
}
QFrame#fwAppRow {
    background-color: #111B2E;
    border: 1px solid #1E2E4A;
    border-radius: 10px;
}
QFrame#fwAppRow:hover {
    border-color: #2B456F;
}
QLineEdit#fwSearchInput {
    background-color: #080E1A;
    color: #F2F6FF;
    border: 1px solid #243656;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
}
QLineEdit#fwSearchInput:focus {
    border-color: #22D3EE;
}
QScrollArea {
    background: transparent;
    border: none;
}
QWidget#fwScrollContainer {
    background: transparent;
}
QPushButton {
    background-color: #16233B;
    color: #E2ECFF;
    border: 1px solid #283C61;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 11px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #1E2F4E;
    border-color: #22D3EE;
}
QPushButton:disabled {
    background-color: #0E1626;
    color: #526482;
    border-color: #182338;
}
QPushButton#fwAllowBtn {
    background-color: #0D3B32;
    color: #8CFFD6;
    border-color: #1D6E5C;
}
QPushButton#fwAllowBtn:hover:!disabled {
    background-color: #135245;
    border-color: #2EE6A6;
}
QPushButton#fwBlockBtn {
    background-color: #4A1926;
    color: #FFB4C2;
    border-color: #882942;
}
QPushButton#fwBlockBtn:hover:!disabled {
    background-color: #662133;
    border-color: #FF5C7A;
}
QPushButton#fwCloseBtn {
    background-color: rgba(255, 92, 122, 0.14);
    color: #FF8CA1;
    border: 1px solid rgba(255, 92, 122, 0.55);
    border-radius: 11px;
    padding: 0px;
    font-size: 14px;
    font-weight: 700;
}
QPushButton#fwCloseBtn:hover {
    background-color: rgba(255, 92, 122, 0.28);
}
"""


def _state_badge_colors(state: FirewallRuleState):
    if state == FirewallRuleState.ALLOWED:
        return "#0D3B32", "#2EE6A6", "#1D6E5C"
    if state == FirewallRuleState.BLOCKED:
        return "#4A1926", "#FF8CA1", "#882942"
    if state in (FirewallRuleState.AMBIGUOUS, FirewallRuleState.UNAVAILABLE):
        return "#3B2B10", "#FBBF24", "#7C5A1B"
    return "#16233B", "#8FA3C9", "#283C61"


class _FirewallRefreshWorker(QThread):
    completed = pyqtSignal(object, bool, str, str)

    def __init__(self, service: FirewallService):
        super().__init__()
        self.service = service

    def run(self):
        try:
            apps, fw_available, note = self.service.refresh_apps()
            self.completed.emit(apps, bool(fw_available), str(note or ""), "")
        except Exception as exc:
            self.completed.emit([], False, "", str(exc))


class _FirewallActionWorker(QThread):
    completed = pyqtSignal(str, str, object, str)

    def __init__(
        self,
        service: FirewallService,
        action: str,
        identity_key: str,
        executable_path: str,
        display_name: str,
    ):
        super().__init__()
        self.service = service
        self.action = action
        self.identity_key = identity_key
        self.executable_path = executable_path
        self.display_name = display_name

    def run(self):
        try:
            if self.action == "allow":
                verified = self.service.allow_app(self.executable_path, self.display_name)
            elif self.action == "block":
                verified = self.service.block_app(self.executable_path, self.display_name)
            elif self.action == "reset":
                verified = self.service.remove_app_rule(self.executable_path)
            else:
                raise ValueError(f"Unsupported firewall action: {self.action}")
            self.completed.emit(self.action, self.identity_key, verified, "")
        except Exception as exc:
            self.completed.emit(self.action, self.identity_key, None, str(exc))


class FirewallAppRowWidget(QFrame):
    """Single application row displaying app identity, firewall state, warnings, and Allow/Disable/Reset."""

    def __init__(self, app_entry: ApplicationIdentity, icon: QIcon, on_action, parent=None):
        super().__init__(parent)
        self.app_entry = app_entry
        self.on_action = on_action
        self.setObjectName("fwAppRow")

        outer = QHBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(10)

        icon_lbl = QLabel(self)
        icon_lbl.setFixedSize(26, 26)
        if icon and not icon.isNull():
            icon_lbl.setPixmap(icon.pixmap(24, 24))
        outer.addWidget(icon_lbl, 0, Qt.AlignTop)

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(3)

        top_line = QHBoxLayout()
        top_line.setSpacing(6)

        self.name_label = QLabel(app_entry.display_name, self)
        self.name_label.setStyleSheet("color: #F2F6FF; font-size: 12.5px; font-weight: 700; background: transparent;")
        top_line.addWidget(self.name_label)

        if app_entry.pids:
            pid_lbl = QLabel(f"Running ({len(app_entry.pids)})", self)
            pid_lbl.setStyleSheet(
                "background-color: #102A42; color: #7DD3FC; border: 1px solid #1E4B73; "
                "border-radius: 5px; padding: 1px 6px; font-size: 10px; font-weight: 600;"
            )
            top_line.addWidget(pid_lbl)

        self.state_label = QLabel(app_entry.firewall_state.value, self)
        bg, fg, border = _state_badge_colors(app_entry.firewall_state)
        self.state_label.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {border}; "
            "border-radius: 5px; padding: 1px 7px; font-size: 10px; font-weight: 700;"
        )
        top_line.addWidget(self.state_label)
        top_line.addStretch(1)
        info_col.addLayout(top_line)

        if app_entry.is_resolvable and app_entry.executable_path:
            path_text = app_entry.executable_path
            path_color = "#8FA3C9"
        else:
            raw_hint = f" ({app_entry.raw_path})" if app_entry.raw_path else ""
            path_text = f"Path unresolved{raw_hint} — rule creation disabled for safety"
            path_color = "#FBBF24"

        self.path_label = QLabel(path_text, self)
        self.path_label.setWordWrap(True)
        self.path_label.setStyleSheet(f"color: {path_color}; font-size: 10.5px; background: transparent;")
        tooltip_parts = [f"Executable: {app_entry.executable_path or app_entry.raw_path or 'Unresolved'}"]
        if app_entry.publisher:
            tooltip_parts.append(f"Publisher: {app_entry.publisher}")
        if app_entry.discovery_sources:
            tooltip_parts.append(f"Sources: {', '.join(app_entry.discovery_sources)}")
        self.setToolTip("\n".join(tooltip_parts))
        info_col.addWidget(self.path_label)

        if app_entry.has_external_rules and app_entry.external_rule_summary:
            self.notice_label = QLabel(
                f"Notice: {app_entry.external_rule_summary}. Higher-priority Windows/3rd-party rules may apply.",
                self,
            )
            self.notice_label.setWordWrap(True)
            self.notice_label.setStyleSheet("color: #FBBF24; font-size: 10px; background: transparent;")
            info_col.addWidget(self.notice_label)
        else:
            self.notice_label = None

        outer.addLayout(info_col, 1)

        btn_col = QHBoxLayout()
        btn_col.setSpacing(6)

        self.allow_btn = QPushButton("Allow", self)
        self.allow_btn.setObjectName("fwAllowBtn")
        self.allow_btn.setToolTip("Create or enable SpeedView inbound & outbound Allow rule for this executable.")
        self.allow_btn.clicked.connect(lambda: self.on_action("allow", self.app_entry))

        self.block_btn = QPushButton("Disable", self)
        self.block_btn.setObjectName("fwBlockBtn")
        self.block_btn.setToolTip("Block this application's network access using a per-app firewall rule.")
        self.block_btn.clicked.connect(lambda: self.on_action("block", self.app_entry))

        self.reset_btn = QPushButton("Reset", self)
        self.reset_btn.setToolTip("Remove only SpeedView rules for this app, returning to Windows defaults.")
        self.reset_btn.clicked.connect(lambda: self.on_action("reset", self.app_entry))

        btn_col.addWidget(self.allow_btn)
        btn_col.addWidget(self.block_btn)
        btn_col.addWidget(self.reset_btn)
        outer.addLayout(btn_col, 0)

        self.set_busy(False)

    def set_busy(self, busy: bool):
        resolvable = bool(self.app_entry.is_resolvable)
        has_sv_rule = self.app_entry.firewall_state in (
            FirewallRuleState.ALLOWED,
            FirewallRuleState.BLOCKED,
        )
        self.allow_btn.setEnabled((not busy) and resolvable)
        self.block_btn.setEnabled((not busy) and resolvable)
        self.reset_btn.setEnabled((not busy) and resolvable and has_sv_rule)


class FirewallWindow(QWidget):
    """Frameless compact widget listing discovered desktop apps and SpeedView-owned firewall rules."""

    closed = pyqtSignal()

    def __init__(self, firewall_service: Optional[FirewallService] = None, parent=None, auto_refresh: bool = True):
        super().__init__(parent)
        self.service = firewall_service or FirewallService()
        self.apps: List[ApplicationIdentity] = []
        self.fw_available = False
        self._busy = False
        self._closing = False
        self._dragging = False
        self._drag_pos = QPoint()
        self._row_widgets: Dict[str, FirewallAppRowWidget] = {}
        self._icon_provider = QFileIconProvider()
        self._icon_cache: Dict[str, QIcon] = {}
        self._refresh_worker: Optional[_FirewallRefreshWorker] = None
        self._action_worker: Optional[_FirewallActionWorker] = None

        self.setup_ui()
        QShortcut(QKeySequence("Esc"), self, self.close)
        if auto_refresh:
            self.refresh_apps()

    def setup_ui(self):
        self.setObjectName("firewallRoot")
        self.setWindowTitle("SpeedView - Firewall Control")
        self.setWindowIcon(get_app_icon())
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setFixedSize(680, 560)
        apply_rounded_mask(self, 0, 0, 680, 560, radius=18)
        self.setStyleSheet(FIREWALL_WINDOW_QSS)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        header = QHBoxLayout()
        header.setSpacing(10)

        icon_lbl = QLabel(self)
        app_icon = get_app_icon()
        if not app_icon.isNull():
            icon_lbl.setPixmap(app_icon.pixmap(26, 26))
        icon_lbl.setFixedSize(26, 26)
        header.addWidget(icon_lbl)

        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        title = QLabel("APPLICATION FIREWALL", self)
        title.setStyleSheet("color: #F2F6FF; font-size: 15px; font-weight: 700; letter-spacing: 0.6px; background: transparent;")
        subtitle = QLabel("Manage SpeedView per-app Windows Defender rules (does not disable Windows Firewall)", self)
        subtitle.setStyleSheet("color: #7DD3FC; font-size: 11px; font-weight: 500; background: transparent;")
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box, 1)

        self.refresh_btn = QPushButton("Refresh", self)
        self.refresh_btn.clicked.connect(self.refresh_apps)
        header.addWidget(self.refresh_btn)

        self.close_btn = QPushButton("×", self)
        self.close_btn.setObjectName("fwCloseBtn")
        self.close_btn.setFixedSize(24, 24)
        self.close_btn.setToolTip("Close Firewall window (monitoring continues)")
        self.close_btn.clicked.connect(self.close)
        header.addWidget(self.close_btn)

        root.addLayout(header)

        # Precedence & status banner
        banner = QFrame(self)
        banner.setObjectName("fwNoticeBanner")
        b_layout = QVBoxLayout(banner)
        b_layout.setContentsMargins(10, 7, 10, 7)
        b_layout.setSpacing(2)

        self.banner_label = QLabel(
            "Disable creates a per-app Block rule for that executable only. Pre-existing higher-priority Windows "
            "or third-party security rules are left untouched and may affect effective traffic.",
            self,
        )
        self.banner_label.setWordWrap(True)
        self.banner_label.setStyleSheet("color: #9FB3D9; font-size: 10.5px; background: transparent;")
        b_layout.addWidget(self.banner_label)
        root.addWidget(banner)

        # Filter + status bar
        controls_row = QHBoxLayout()
        controls_row.setSpacing(8)
        self.search_input = QLineEdit(self)
        self.search_input.setObjectName("fwSearchInput")
        self.search_input.setPlaceholderText("Filter applications by name or path...")
        self.search_input.textChanged.connect(self._render_rows)
        controls_row.addWidget(self.search_input, 1)
        root.addLayout(controls_row)

        self.status_label = QLabel("Ready.", self)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #8FA3C9; font-size: 11px; background: transparent;")
        root.addWidget(self.status_label)

        # App list scroll area
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.list_container = QWidget(self.scroll_area)
        self.list_container.setObjectName("fwScrollContainer")
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(6)
        self.list_layout.addStretch(1)

        self.scroll_area.setWidget(self.list_container)
        root.addWidget(self.scroll_area, 1)

    def _get_app_icon(self, app_entry: ApplicationIdentity) -> QIcon:
        candidate = app_entry.icon_path or app_entry.executable_path or ""
        if candidate and candidate in self._icon_cache:
            return self._icon_cache[candidate]
        icon = QIcon()
        if candidate and os.path.exists(candidate):
            try:
                icon = self._icon_provider.icon(QFileInfo(candidate))
            except Exception:
                icon = QIcon()
        if icon.isNull():
            icon = get_app_icon()
        if candidate:
            self._icon_cache[candidate] = icon
        return icon

    def _set_busy(self, busy: bool, status_text: Optional[str] = None, error: bool = False):
        self._busy = busy
        self.refresh_btn.setEnabled(not busy)
        for row in self._row_widgets.values():
            row.set_busy(busy)
        if status_text is not None:
            color = "#FF8CA1" if error else ("#7DD3FC" if busy else "#8FA3C9")
            self.status_label.setStyleSheet(f"color: {color}; font-size: 11px; background: transparent;")
            self.status_label.setText(status_text)

    def refresh_apps(self):
        if self._closing or self._busy:
            return
        self._set_busy(True, "Discovering desktop applications and querying firewall rules...")
        worker = _FirewallRefreshWorker(self.service)
        worker.completed.connect(self._on_refresh_completed)
        self._refresh_worker = worker
        worker.start()

    def _on_refresh_completed(self, apps, fw_available: bool, note: str, error_msg: str):
        if self._closing:
            return
        self.fw_available = fw_available
        if error_msg:
            self._set_busy(False, f"Firewall refresh failed: {error_msg}", error=True)
            return

        self.apps = list(apps or [])
        self._render_rows()

        if fw_available:
            summary = f"{note} " if note else ""
            self._set_busy(False, f"{summary}Loaded {len(self.apps)} applications.")
        else:
            msg = note or "Windows Defender Firewall service is unavailable on this platform."
            self._set_busy(False, f"{msg} Discovered {len(self.apps)} active/known entries.", error=False)

    def _render_rows(self):
        while self.list_layout.count() > 0:
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._row_widgets.clear()

        query = self.search_input.text().strip().lower()
        filtered = [
            app
            for app in self.apps
            if not query
            or query in (app.display_name or "").lower()
            or query in (app.executable_path or "").lower()
            or query in (app.raw_path or "").lower()
        ]

        if not filtered:
            empty = QLabel(
                "No matching applications discovered."
                if self.apps
                else "No discoverable desktop or network applications found yet.",
                self.list_container,
            )
            empty.setAlignment(Qt.AlignCenter)
            empty.setStyleSheet("color: #6B7A9E; font-size: 12px; padding: 28px; background: transparent;")
            self.list_layout.addWidget(empty)
            self.list_layout.addStretch(1)
            return

        for app_entry in filtered:
            row = FirewallAppRowWidget(
                app_entry=app_entry,
                icon=self._get_app_icon(app_entry),
                on_action=self.trigger_rule_action,
                parent=self.list_container,
            )
            row.set_busy(self._busy)
            self._row_widgets[app_entry.identity_key] = row
            self.list_layout.addWidget(row)
        self.list_layout.addStretch(1)

    def trigger_rule_action(self, action: str, app_entry: ApplicationIdentity):
        if self._closing or self._busy:
            return
        if not app_entry.is_resolvable or not app_entry.executable_path:
            self._set_busy(False, f"Cannot apply rule: executable path for '{app_entry.display_name}' is unresolved.", error=True)
            return

        verb = {"allow": "Allowing", "block": "Blocking", "reset": "Resetting SpeedView rules for"}.get(action, action)
        self._set_busy(True, f"{verb} {app_entry.display_name} (administrator prompt may appear)...")
        worker = _FirewallActionWorker(
            service=self.service,
            action=action,
            identity_key=app_entry.identity_key,
            executable_path=app_entry.executable_path,
            display_name=app_entry.display_name,
        )
        worker.completed.connect(self._on_action_completed)
        self._action_worker = worker
        worker.start()

    def _on_action_completed(self, action: str, identity_key: str, verified_app, error_msg: str):
        if self._closing:
            return
        if error_msg or verified_app is None:
            # Never optimistically alter state on failure or UAC cancel
            self._set_busy(False, f"Action failed (state unchanged): {error_msg or 'Unknown error'}", error=True)
            return

        for app_entry in self.apps:
            if app_entry.identity_key == identity_key:
                app_entry.firewall_state = verified_app.firewall_state
                app_entry.firewall_rule_names = list(verified_app.firewall_rule_names)
                app_entry.has_external_rules = verified_app.has_external_rules
                app_entry.external_rule_summary = verified_app.external_rule_summary
                app_entry.last_error = None
                break

        self._render_rows()
        self._set_busy(
            False,
            f"Verified OS rule state for {verified_app.display_name}: {verified_app.firewall_state.value}.",
            error=False,
        )

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton and event.pos().y() <= 60:
            self._dragging = True
            self._drag_pos = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._dragging and event.buttons() & Qt.LeftButton:
            self.move(event.globalPos() - self._drag_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        self._dragging = False
        super().mouseReleaseEvent(event)

    def closeEvent(self, event):
        self._closing = True
        for worker in (self._refresh_worker, self._action_worker):
            if worker is not None and worker.isRunning():
                worker.wait(2500)
        self.closed.emit()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = FirewallWindow()
    win.show()
    sys.exit(app.exec_())
