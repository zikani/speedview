import inspect
import os
import sys
from typing import Dict, List, Optional

from PyQt5.QtCore import QFileInfo, QPoint, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QIcon, QKeySequence, QMouseEvent
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QShortcut,
    QVBoxLayout,
    QWidget,
)

from speedview.models.bandwidth_policy import (
    BANDWIDTH_DIRECTION_BOTH,
    BANDWIDTH_DIRECTION_INBOUND,
    BANDWIDTH_DIRECTION_OUTBOUND,
    BandwidthPolicy,
    BandwidthValidationError,
    VALID_BANDWIDTH_UNITS,
    format_bandwidth_limit,
    validate_bandwidth_limit,
)
from speedview.models.firewall_app import (
    ApplicationIdentity,
    BandwidthPolicyState,
    FirewallRuleState,
    canonical_identity_key,
)
from speedview.platform.windows.firewall_com_provider import FirewallStatusSnapshot
from speedview.platform.windows.process_byte_accounting import (
    ProcessByteAccountingService,
    format_rate_bps,
)
from speedview.services.bandwidth_limit_service import BandwidthCapability, BandwidthLimitService
from speedview.services.firewall_service import FirewallService
from speedview.services.quick_profile_service import (
    QUICK_PROFILE_ORDER,
    QuickProfileService,
    get_profile_description,
)
from speedview.services.rule_timer_service import TIMER_PRESETS, RuleTimerService
from speedview.ui.window_geometry import restore_window_position, save_window_position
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
QFrame#fwNoticeBanner, QFrame#fwProfilesCard, QFrame#fwQuickProfileCard {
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
QLineEdit#fwSearchInput, QLineEdit, QComboBox {
    background-color: #080E1A;
    color: #F2F6FF;
    border: 1px solid #243656;
    border-radius: 8px;
    padding: 5px 9px;
    font-size: 11.5px;
}
QLineEdit#fwSearchInput:focus, QLineEdit:focus, QComboBox:focus {
    border-color: #22D3EE;
}
QCheckBox {
    color: #CBD5F5;
    font-size: 11px;
    font-weight: 600;
    spacing: 6px;
    background: transparent;
}
QCheckBox::indicator {
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1px solid #334A70;
    background-color: #080E1A;
}
QCheckBox::indicator:checked {
    background-color: #22D3EE;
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
    padding: 5px 9px;
    font-size: 11px;
    font-weight: 600;
}
QPushButton:hover:!disabled {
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
QPushButton#fwThrottleBtn {
    background-color: #102A42;
    color: #7DD3FC;
    border-color: #1E4B73;
}
QPushButton#fwThrottleBtn:hover:!disabled {
    background-color: #173D61;
    border-color: #22D3EE;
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


def _profile_button_style(enabled: Optional[bool], active: bool) -> str:
    if enabled is True:
        border = "#2EE6A6" if active else "#1D6E5C"
        return (
            f"background-color: #0D3B32; color: #8CFFD6; border: 1.5px solid {border}; "
            "border-radius: 6px; padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
        )
    if enabled is False:
        border = "#FF5C7A" if active else "#882942"
        return (
            f"background-color: #4A1926; color: #FFB4C2; border: 1.5px solid {border}; "
            "border-radius: 6px; padding: 3px 8px; font-size: 10.5px; font-weight: 700;"
        )
    return (
        "background-color: #16233B; color: #8FA3C9; border: 1px solid #283C61; "
        "border-radius: 6px; padding: 3px 8px; font-size: 10.5px; font-weight: 600;"
    )


def _accepts_kwarg(fn, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
        return kwarg_name in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


class _FirewallRefreshWorker(QThread):
    completed = pyqtSignal(object, bool, str, str)

    def __init__(self, service: FirewallService, bw_service: Optional[BandwidthLimitService] = None):
        super().__init__()
        self.service = service
        self.bw_service = bw_service
        self.status_snapshot: Optional[FirewallStatusSnapshot] = None
        self.bw_policies: Dict[str, BandwidthPolicy] = {}
        self.bw_capability: Optional[BandwidthCapability] = None

    def run(self):
        try:
            apps, fw_available, note = self.service.refresh_apps()
            self.status_snapshot = getattr(self.service, "last_status_snapshot", None)
            if self.bw_service is not None:
                try:
                    self.bw_capability = self.bw_service.probe_capabilities()
                    policies = self.bw_service.reconcile_policies()
                    self.bw_policies = {
                        canonical_identity_key(p.executable_path): p for p in (policies or [])
                    }
                except Exception:
                    self.bw_policies = {}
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
        aggressive: bool = False,
    ):
        super().__init__()
        self.service = service
        self.action = action
        self.identity_key = identity_key
        self.executable_path = executable_path
        self.display_name = display_name
        self.aggressive = aggressive

    def run(self):
        try:
            if self.action == "allow":
                if _accepts_kwarg(self.service.allow_app, "aggressive"):
                    verified = self.service.allow_app(
                        self.executable_path,
                        self.display_name,
                        aggressive=self.aggressive,
                    )
                else:
                    verified = self.service.allow_app(self.executable_path, self.display_name)
            elif self.action == "block":
                if _accepts_kwarg(self.service.block_app, "aggressive"):
                    verified = self.service.block_app(
                        self.executable_path,
                        self.display_name,
                        aggressive=self.aggressive,
                    )
                else:
                    verified = self.service.block_app(self.executable_path, self.display_name)
            elif self.action == "reset":
                verified = self.service.remove_app_rule(self.executable_path)
            else:
                raise ValueError(f"Unsupported firewall action: {self.action}")
            self.completed.emit(self.action, self.identity_key, verified, "")
        except Exception as exc:
            self.completed.emit(self.action, self.identity_key, None, str(exc))


class _FirewallProfileWorker(QThread):
    completed = pyqtSignal(object, str)

    def __init__(self, service: FirewallService, op: str, profile: str = "All", enabled: bool = True):
        super().__init__()
        self.service = service
        self.op = op
        self.profile = profile
        self.enabled = enabled

    def run(self):
        try:
            if self.op == "start_service":
                snap = self.service.start_firewall_service()
            else:
                snap = self.service.set_firewall_profile_enabled(self.profile, self.enabled)
            self.completed.emit(snap, "")
        except Exception as exc:
            self.completed.emit(None, str(exc))


class _RowThrottleWorker(QThread):
    completed = pyqtSignal(str, str, object, str)

    def __init__(
        self,
        bw_service: BandwidthLimitService,
        action: str,
        executable_path: str,
        display_name: str,
        limit_value: float = 0.0,
        limit_unit: str = "Mbps",
        direction: str = "auto",
        kill_connections: bool = False,
    ):
        super().__init__()
        self.bw_service = bw_service
        self.action = action
        self.executable_path = executable_path
        self.display_name = display_name
        self.limit_value = limit_value
        self.limit_unit = limit_unit
        self.direction = direction
        self.kill_connections = kill_connections

    def run(self):
        try:
            if self.action == "apply":
                pol = self.bw_service.apply_limit(
                    executable_path=self.executable_path,
                    display_name=self.display_name,
                    limit_value=self.limit_value,
                    limit_unit=self.limit_unit,
                    direction=self.direction,
                    kill_existing_connections=self.kill_connections,
                )
                self.completed.emit("apply", self.executable_path, pol, "")
            elif self.action == "remove":
                self.bw_service.remove_limit(self.executable_path)
                self.completed.emit("remove", self.executable_path, None, "")
            else:
                raise ValueError(f"Unsupported throttle action: {self.action}")
        except Exception as exc:
            self.completed.emit(self.action, self.executable_path, None, str(exc))


class _QuickProfileWorker(QThread):
    completed = pyqtSignal(object, object, str)

    def __init__(
        self,
        profile_service: QuickProfileService,
        profile_name: str,
        apps: List[ApplicationIdentity],
        bw_service: BandwidthLimitService,
    ):
        super().__init__()
        self.profile_service = profile_service
        self.profile_name = profile_name
        self.apps = list(apps)
        self.bw_service = bw_service

    def run(self):
        try:
            result = self.profile_service.apply_profile(
                self.profile_name,
                self.apps,
                self.bw_service,
            )
            policies = self.bw_service.get_all_policies()
            pol_map = {canonical_identity_key(p.executable_path): p for p in (policies or [])}
            self.completed.emit(result, pol_map, "")
        except Exception as exc:
            self.completed.emit(None, {}, str(exc))


def _quick_profile_button_style(active: bool) -> str:
    if active:
        return (
            "background-color: #133A5C; color: #7DD3FC; border: 1.5px solid #22D3EE; "
            "border-radius: 6px; padding: 3px 9px; font-size: 10.5px; font-weight: 700;"
        )
    return (
        "background-color: #16233B; color: #9FB3D9; border: 1px solid #283C61; "
        "border-radius: 6px; padding: 3px 9px; font-size: 10.5px; font-weight: 600;"
    )


class _QuickThrottleDialog(QDialog):
    """Compact dark dialog for setting or removing an application's bandwidth cap from FirewallWindow."""

    def __init__(
        self,
        app_entry: ApplicationIdentity,
        capability: Optional[BandwidthCapability],
        existing_policy: Optional[BandwidthPolicy],
        parent=None,
    ):
        super().__init__(parent)
        self.app_entry = app_entry
        self.capability = capability
        self.existing_policy = existing_policy
        self.requested_action = ""
        self.setWindowTitle(f"Bandwidth Throttle — {app_entry.display_name}")
        self.setWindowIcon(get_app_icon())
        self.setModal(True)
        self.setFixedWidth(400)
        self.setStyleSheet(
            "QDialog { background-color: #0B1220; color: #F2F6FF; border: 1px solid #223447; "
            "font-family: Inter, 'Segoe UI', Arial, sans-serif; } "
            "QLabel { color: #CBD5F5; background: transparent; } "
            "QLineEdit, QComboBox { background-color: #080E1A; color: #F2F6FF; border: 1px solid #243656; "
            "border-radius: 6px; padding: 5px 8px; } "
            "QCheckBox { color: #CBD5F5; background: transparent; } "
            "QPushButton { background-color: #16233B; color: #E2ECFF; border: 1px solid #283C61; "
            "border-radius: 7px; padding: 6px 12px; font-weight: 600; } "
            "QPushButton#applyBtn { background-color: #2563EB; color: #FFFFFF; border-color: #3B82F6; } "
            "QPushButton#removeBtn { background-color: #4A1926; color: #FFB4C2; border-color: #882942; }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        hdr = QLabel(f"<b>{app_entry.display_name}</b>", self)
        hdr.setStyleSheet("font-size: 14px; color: #F2F6FF;")
        layout.addWidget(hdr)

        exe_lbl = QLabel(app_entry.executable_path or "", self)
        exe_lbl.setWordWrap(True)
        exe_lbl.setStyleSheet("font-size: 10.5px; color: #8FA3C9;")
        layout.addWidget(exe_lbl)

        dir_row = QHBoxLayout()
        dir_row.addWidget(QLabel("Direction:", self))
        self.dir_combo = QComboBox(self)
        inbound_ok = bool(capability and capability.inbound_supported)
        if inbound_ok:
            self.dir_combo.addItem("Both (Download + Upload)", BANDWIDTH_DIRECTION_BOTH)
            self.dir_combo.addItem("Download / Inbound Only", BANDWIDTH_DIRECTION_INBOUND)
        self.dir_combo.addItem("Upload / Outbound Only", BANDWIDTH_DIRECTION_OUTBOUND)
        if existing_policy is not None:
            idx = self.dir_combo.findData(existing_policy.direction)
            if idx >= 0:
                self.dir_combo.setCurrentIndex(idx)
        dir_row.addWidget(self.dir_combo, 1)
        layout.addLayout(dir_row)

        rate_row = QHBoxLayout()
        rate_row.addWidget(QLabel("Max Rate:", self))
        self.rate_input = QLineEdit(self)
        self.rate_input.setPlaceholderText("e.g. 5")
        if existing_policy is not None:
            val = existing_policy.limit_value
            self.rate_input.setText(f"{int(val)}" if float(val).is_integer() else f"{val}")
        rate_row.addWidget(self.rate_input, 1)

        self.unit_combo = QComboBox(self)
        for u in VALID_BANDWIDTH_UNITS:
            self.unit_combo.addItem(u)
        self.unit_combo.setCurrentText(existing_policy.limit_unit if existing_policy else "Mbps")
        rate_row.addWidget(self.unit_combo)
        layout.addLayout(rate_row)

        dur_row = QHBoxLayout()
        dur_row.addWidget(QLabel("Duration:", self))
        self.duration_combo = QComboBox(self)
        for label, minutes in TIMER_PRESETS:
            self.duration_combo.addItem(label, minutes)
        dur_row.addWidget(self.duration_combo, 1)
        layout.addLayout(dur_row)

        self.kill_cb = QCheckBox("Reset existing active TCP sockets to re-pace immediately", self)
        self.kill_cb.setChecked(True)
        layout.addWidget(self.kill_cb)

        self.err_label = QLabel("", self)
        self.err_label.setWordWrap(True)
        self.err_label.setStyleSheet("color: #FF8CA1; font-size: 11px;")
        layout.addWidget(self.err_label)

        btn_row = QHBoxLayout()
        self.remove_btn = QPushButton("Remove Limit", self)
        self.remove_btn.setObjectName("removeBtn")
        self.remove_btn.setEnabled(existing_policy is not None)
        self.remove_btn.clicked.connect(self._on_remove)
        btn_row.addWidget(self.remove_btn)
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self.apply_btn = QPushButton("Apply Limit", self)
        self.apply_btn.setObjectName("applyBtn")
        self.apply_btn.setEnabled(bool(capability and capability.supported))
        self.apply_btn.clicked.connect(self._on_apply)
        btn_row.addWidget(self.apply_btn)
        layout.addLayout(btn_row)

        if capability and not capability.supported:
            self.err_label.setText(capability.reason)

    def _on_apply(self):
        try:
            raw = float(self.rate_input.text().strip())
            norm_val, norm_unit, _kbps, _bps = validate_bandwidth_limit(raw, self.unit_combo.currentText())
        except (ValueError, BandwidthValidationError) as exc:
            self.err_label.setText(str(exc))
            return
        self.selected_value = norm_val
        self.selected_unit = norm_unit
        self.selected_direction = self.dir_combo.currentData() or BANDWIDTH_DIRECTION_OUTBOUND
        self.selected_kill = self.kill_cb.isChecked()
        self.selected_duration_minutes = int(self.duration_combo.currentData() or 0)
        self.requested_action = "apply"
        self.accept()

    def _on_remove(self):
        self.requested_action = "remove"
        self.accept()


class FirewallAppRowWidget(QFrame):
    """Single application row displaying app identity, firewall state, throttle badge, and Allow/Disable/Reset/Throttle."""

    def __init__(
        self,
        app_entry: ApplicationIdentity,
        icon: QIcon,
        on_action,
        on_throttle=None,
        on_timed_block=None,
        bandwidth_policy: Optional[BandwidthPolicy] = None,
        live_rate: Optional[dict] = None,
        block_timer_label: str = "",
        throttle_timer_label: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.app_entry = app_entry
        self.on_action = on_action
        self.on_throttle = on_throttle
        self.on_timed_block = on_timed_block
        self.bandwidth_policy = bandwidth_policy
        self.setObjectName("fwAppRow")

        outer = QHBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(8)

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

        self.block_timer_badge: Optional[QLabel] = None
        if block_timer_label:
            self.block_timer_badge = QLabel(f"⏱ {block_timer_label}", self)
            self.block_timer_badge.setStyleSheet(
                "background-color: #4A1926; color: #FFB4C2; border: 1px solid #882942; "
                "border-radius: 5px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;"
            )
            top_line.addWidget(self.block_timer_badge)

        self.throttle_badge: Optional[QLabel] = None
        if bandwidth_policy is not None and bandwidth_policy.enabled:
            rate_txt = format_bandwidth_limit(
                bandwidth_policy.limit_kbps,
                bandwidth_policy.limit_value,
                bandwidth_policy.limit_unit,
            )
            dir_arrow = {"both": "↓↑", "inbound": "↓", "outbound": "↑"}.get(bandwidth_policy.direction, "↑")
            suffix = f" ({throttle_timer_label})" if throttle_timer_label else ""
            self.throttle_badge = QLabel(f"Limit {rate_txt} {dir_arrow}{suffix}", self)
            t_bg = "#0D3B32" if bandwidth_policy.state == BandwidthPolicyState.ACTIVE else "#3B2B10"
            t_fg = "#2EE6A6" if bandwidth_policy.state == BandwidthPolicyState.ACTIVE else "#FBBF24"
            t_bd = "#1D6E5C" if bandwidth_policy.state == BandwidthPolicyState.ACTIVE else "#7C5A1B"
            self.throttle_badge.setStyleSheet(
                f"background-color: {t_bg}; color: {t_fg}; border: 1px solid {t_bd}; "
                "border-radius: 5px; padding: 1px 6px; font-size: 10px; font-weight: 700;"
            )
            top_line.addWidget(self.throttle_badge)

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

        # Live Download / Upload rate column
        rate_col = QVBoxLayout()
        rate_col.setContentsMargins(0, 0, 0, 0)
        rate_col.setSpacing(1)
        self.down_rate_label = QLabel("↓ 0 B/s", self)
        self.down_rate_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.down_rate_label.setFixedWidth(74)
        self.down_rate_label.setStyleSheet("color: #22D3EE; font-size: 10px; font-weight: 700; background: transparent;")
        self.up_rate_label = QLabel("↑ 0 B/s", self)
        self.up_rate_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.up_rate_label.setFixedWidth(74)
        self.up_rate_label.setStyleSheet("color: #A78BFA; font-size: 10px; font-weight: 600; background: transparent;")
        rate_col.addStretch(1)
        rate_col.addWidget(self.down_rate_label)
        rate_col.addWidget(self.up_rate_label)
        rate_col.addStretch(1)
        outer.addLayout(rate_col, 0)
        self.update_live_rate(live_rate)

        btn_col = QHBoxLayout()
        btn_col.setSpacing(4)

        self.allow_btn = QPushButton("Allow", self)
        self.allow_btn.setObjectName("fwAllowBtn")
        self.allow_btn.setToolTip("Create or enable SpeedView inbound & outbound Allow rule for this executable.")
        self.allow_btn.clicked.connect(lambda: self.on_action("allow", self.app_entry))

        self.block_btn = QPushButton("Disable", self)
        self.block_btn.setObjectName("fwBlockBtn")
        self.block_btn.setToolTip("Block this application's network access (+ active socket kill / WFP in Aggressive Mode).")
        self.block_btn.clicked.connect(lambda: self.on_action("block", self.app_entry))

        self.block_timer_btn = QPushButton("⏱", self)
        self.block_timer_btn.setObjectName("fwBlockBtn")
        self.block_timer_btn.setFixedWidth(26)
        self.block_timer_btn.setToolTip("Temporarily block this app for 15m, 30m, 1h, or 4h.")
        self.block_timer_btn.clicked.connect(self._open_block_timer_menu)

        self.reset_btn = QPushButton("Reset", self)
        self.reset_btn.setToolTip("Remove SpeedView rules for this app and restore any overridden Windows rules.")
        self.reset_btn.clicked.connect(lambda: self.on_action("reset", self.app_entry))

        self.throttle_btn = QPushButton("Throttle", self)
        self.throttle_btn.setObjectName("fwThrottleBtn")
        self.throttle_btn.setToolTip("Set or remove per-application bandwidth throttle (Download / Upload).")
        self.throttle_btn.clicked.connect(
            lambda: self.on_throttle(self.app_entry) if self.on_throttle else None
        )

        btn_col.addWidget(self.allow_btn)
        btn_col.addWidget(self.block_btn)
        btn_col.addWidget(self.block_timer_btn)
        btn_col.addWidget(self.reset_btn)
        btn_col.addWidget(self.throttle_btn)
        outer.addLayout(btn_col, 0)

        self.set_busy(False)

    def _open_block_timer_menu(self):
        if self.on_timed_block is None:
            return
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #0E1628; color: #F2F6FF; border: 1px solid #243656; } "
            "QMenu::item:selected { background-color: #1E3A5F; }"
        )
        for label, mins in TIMER_PRESETS:
            if mins <= 0:
                continue
            act = menu.addAction(f"Block for {label}")
            act.triggered.connect(lambda _c=False, m=mins: self.on_timed_block(self.app_entry, m))
        menu.exec_(self.block_timer_btn.mapToGlobal(self.block_timer_btn.rect().bottomLeft()))

    def update_live_rate(self, live_rate: Optional[dict]):
        info = live_rate if isinstance(live_rate, dict) else {}
        down_bps = float(info.get("down_bps", 0.0) or 0.0)
        up_bps = float(info.get("up_bps", 0.0) or 0.0)
        est = bool(info.get("estimated", False))
        prefix = "~" if est and (down_bps >= 1.0 or up_bps >= 1.0) else ""
        self.down_rate_label.setText(f"↓ {prefix}{format_rate_bps(down_bps)}")
        self.up_rate_label.setText(f"↑ {prefix}{format_rate_bps(up_bps)}")
        if est:
            tip = "Live rate (Estimated socket share)"
        else:
            tip = "Live rate (Exact per-process accounting)"
        self.down_rate_label.setToolTip(tip)
        self.up_rate_label.setToolTip(tip)

    def set_busy(self, busy: bool):
        resolvable = bool(self.app_entry.is_resolvable)
        has_sv_rule = self.app_entry.firewall_state in (
            FirewallRuleState.ALLOWED,
            FirewallRuleState.BLOCKED,
        )
        self.allow_btn.setEnabled((not busy) and resolvable)
        self.block_btn.setEnabled((not busy) and resolvable)
        self.block_timer_btn.setEnabled((not busy) and resolvable and self.on_timed_block is not None)
        self.reset_btn.setEnabled((not busy) and resolvable and has_sv_rule)
        self.throttle_btn.setEnabled((not busy) and resolvable and self.on_throttle is not None)


class FirewallWindow(QWidget):
    """Frameless compact widget managing Windows Defender Firewall profiles, aggressive per-app rules, and bandwidth limits."""

    closed = pyqtSignal()

    def __init__(
        self,
        firewall_service: Optional[FirewallService] = None,
        parent=None,
        auto_refresh: bool = True,
        bandwidth_service: Optional[BandwidthLimitService] = None,
        accounting_service: Optional[ProcessByteAccountingService] = None,
        rule_timer_service: Optional[RuleTimerService] = None,
        quick_profile_service: Optional[QuickProfileService] = None,
        settings=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self.service = firewall_service or FirewallService()
        self.bandwidth_service = bandwidth_service or BandwidthLimitService(enable_windivert=True)
        self.accounting_service = accounting_service
        self.rule_timer_service = rule_timer_service or RuleTimerService()
        self.quick_profile_service = quick_profile_service or QuickProfileService(settings=self.settings)
        self.apps: List[ApplicationIdentity] = []
        self.fw_available = False
        self.status_snapshot: Optional[FirewallStatusSnapshot] = None
        self._bw_policies: Dict[str, BandwidthPolicy] = {}
        self._bw_capability: Optional[BandwidthCapability] = None
        self._pending_throttle_duration = 0
        self._pending_block_duration = 0
        self._busy = False
        self._closing = False
        self._dragging = False
        self._drag_pos = QPoint()
        self._row_widgets: Dict[str, FirewallAppRowWidget] = {}
        self._profile_buttons: Dict[str, QPushButton] = {}
        self._quick_profile_buttons: Dict[str, QPushButton] = {}
        self._icon_provider = QFileIconProvider()
        self._icon_cache: Dict[str, QIcon] = {}
        self._refresh_worker: Optional[_FirewallRefreshWorker] = None
        self._action_worker: Optional[_FirewallActionWorker] = None
        self._profile_worker: Optional[_FirewallProfileWorker] = None
        self._throttle_worker: Optional[_RowThrottleWorker] = None
        self._quick_profile_worker: Optional[_QuickProfileWorker] = None

        self.setup_ui()
        restore_window_position(self, self.settings, "firewall")
        QShortcut(QKeySequence("Esc"), self, self.close)
        self._live_rate_timer = QTimer(self)
        self._live_rate_timer.timeout.connect(self._refresh_live_rates)
        self._live_rate_timer.start(2000)
        if auto_refresh:
            self.refresh_apps()

    def setup_ui(self):
        self.setObjectName("firewallRoot")
        self.setWindowTitle("SpeedView - Firewall & Bandwidth Control")
        self.setWindowIcon(get_app_icon())
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setFixedSize(790, 660)
        apply_rounded_mask(self, 0, 0, 790, 660, radius=18)
        self.setStyleSheet(FIREWALL_WINDOW_QSS)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(9)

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
        title = QLabel("WINDOWS FIREWALL & BANDWIDTH CONTROL", self)
        title.setStyleSheet("color: #F2F6FF; font-size: 14.5px; font-weight: 700; letter-spacing: 0.6px; background: transparent;")
        subtitle = QLabel("Toggle Windows Defender profiles, enforce aggressive app blocks & WFP, or cap bandwidth", self)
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

        # Windows Defender Firewall Profiles Bar (Enable / Disable Windows Firewall Profiles)
        profiles_card = QFrame(self)
        profiles_card.setObjectName("fwProfilesCard")
        p_layout = QHBoxLayout(profiles_card)
        p_layout.setContentsMargins(10, 7, 10, 7)
        p_layout.setSpacing(6)

        p_title = QLabel("Windows Firewall:", profiles_card)
        p_title.setStyleSheet("color: #CBD5F5; font-size: 11px; font-weight: 700; background: transparent;")
        p_layout.addWidget(p_title)

        for prof_name in ("Domain", "Private", "Public"):
            btn = QPushButton(f"{prof_name}: --", profiles_card)
            btn.setToolTip(f"Click to Enable or Disable the Windows Defender {prof_name} Firewall profile.")
            btn.setStyleSheet(_profile_button_style(None, False))
            btn.clicked.connect(lambda _chk=False, p=prof_name: self.toggle_firewall_profile(p))
            self._profile_buttons[prof_name] = btn
            p_layout.addWidget(btn)

        p_layout.addStretch(1)

        self.enable_all_btn = QPushButton("Enable All", profiles_card)
        self.enable_all_btn.setObjectName("fwAllowBtn")
        self.enable_all_btn.clicked.connect(lambda: self.set_all_firewall_profiles(True))
        p_layout.addWidget(self.enable_all_btn)

        self.disable_all_btn = QPushButton("Disable All", profiles_card)
        self.disable_all_btn.setObjectName("fwBlockBtn")
        self.disable_all_btn.clicked.connect(lambda: self.set_all_firewall_profiles(False))
        p_layout.addWidget(self.disable_all_btn)

        self.start_service_btn = QPushButton("Start MpsSvc", profiles_card)
        self.start_service_btn.setVisible(False)
        self.start_service_btn.clicked.connect(self.start_firewall_service)
        p_layout.addWidget(self.start_service_btn)

        root.addWidget(profiles_card)

        # One-click Quick Profile bar
        qp_card = QFrame(self)
        qp_card.setObjectName("fwQuickProfileCard")
        qp_layout = QHBoxLayout(qp_card)
        qp_layout.setContentsMargins(10, 6, 10, 6)
        qp_layout.setSpacing(6)

        qp_label = QLabel("Quick Profile:", qp_card)
        qp_label.setStyleSheet("color: #CBD5F5; font-size: 11px; font-weight: 700; background: transparent;")
        qp_layout.addWidget(qp_label)

        current_qp = self.quick_profile_service.active_profile if self.quick_profile_service else "Normal"
        for qp_name in QUICK_PROFILE_ORDER:
            qbtn = QPushButton(qp_name, qp_card)
            qbtn.setToolTip(get_profile_description(qp_name))
            qbtn.setStyleSheet(_quick_profile_button_style(qp_name == current_qp))
            qbtn.clicked.connect(lambda _chk=False, p=qp_name: self.apply_quick_profile(p))
            self._quick_profile_buttons[qp_name] = qbtn
            qp_layout.addWidget(qbtn)

        qp_layout.addStretch(1)
        root.addWidget(qp_card)

        # Enforcement mode + Precedence banner
        banner = QFrame(self)
        banner.setObjectName("fwNoticeBanner")
        b_layout = QVBoxLayout(banner)
        b_layout.setContentsMargins(10, 7, 10, 7)
        b_layout.setSpacing(4)

        self.aggressive_checkbox = QCheckBox(
            "Aggressive Enforcement (kill open TCP sockets, add kernel WFP block, override conflicting rules)",
            banner,
        )
        self.aggressive_checkbox.setChecked(True)
        b_layout.addWidget(self.aggressive_checkbox)

        self.banner_label = QLabel(
            "Disable creates Inbound/Outbound Block rules (+ TCP socket kill & WFP when Aggressive is checked). "
            "Overridden external Windows rules are tracked and restored automatically on Reset.",
            self,
        )
        self.banner_label.setWordWrap(True)
        self.banner_label.setStyleSheet("color: #9FB3D9; font-size: 10px; background: transparent;")
        b_layout.addWidget(self.banner_label)
        root.addWidget(banner)

        # Filter + sort bar
        controls_row = QHBoxLayout()
        controls_row.setSpacing(8)
        self.search_input = QLineEdit(self)
        self.search_input.setObjectName("fwSearchInput")
        self.search_input.setPlaceholderText("Filter applications by name or path...")
        self.search_input.textChanged.connect(self._render_rows)
        controls_row.addWidget(self.search_input, 1)

        self.sort_combo = QComboBox(self)
        self.sort_combo.setObjectName("fwSortCombo")
        self.sort_combo.addItem("Sort: Name", "name")
        self.sort_combo.addItem("Sort: Download ↓", "down")
        self.sort_combo.addItem("Sort: Upload ↑", "up")
        self.sort_combo.addItem("Sort: Active Rules First", "rules")
        self.sort_combo.currentIndexChanged.connect(self._render_rows)
        controls_row.addWidget(self.sort_combo)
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

    def _update_profile_bar(self, snap: Optional[FirewallStatusSnapshot]):
        self.status_snapshot = snap
        running = bool(snap and snap.service_running)
        self.start_service_btn.setVisible(bool(snap is not None and not running))
        self.enable_all_btn.setEnabled((not self._busy) and running)
        self.disable_all_btn.setEnabled((not self._busy) and running)
        active_set = set(snap.active_profiles) if snap else set()
        enabled_map = snap.profiles_enabled if snap else {}

        for prof_name, btn in self._profile_buttons.items():
            state = enabled_map.get(prof_name) if running else None
            tag = "ON" if state is True else ("OFF" if state is False else "--")
            active_marker = " *" if prof_name in active_set else ""
            btn.setText(f"{prof_name}: {tag}{active_marker}")
            btn.setStyleSheet(_profile_button_style(state, prof_name in active_set))
            btn.setEnabled((not self._busy) and running)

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
        self.start_service_btn.setEnabled(not busy)
        running = bool(self.status_snapshot and self.status_snapshot.service_running)
        self.enable_all_btn.setEnabled((not busy) and running)
        self.disable_all_btn.setEnabled((not busy) and running)
        for btn in self._profile_buttons.values():
            btn.setEnabled((not busy) and running)
        for qbtn in self._quick_profile_buttons.values():
            qbtn.setEnabled(not busy)
        for row in self._row_widgets.values():
            row.set_busy(busy)
        if status_text is not None:
            color = "#FF8CA1" if error else ("#7DD3FC" if busy else "#8FA3C9")
            self.status_label.setStyleSheet(f"color: {color}; font-size: 11px; background: transparent;")
            self.status_label.setText(status_text)

    def _update_quick_profile_buttons(self):
        active = self.quick_profile_service.active_profile if self.quick_profile_service else "Normal"
        for name, btn in self._quick_profile_buttons.items():
            btn.setStyleSheet(_quick_profile_button_style(name == active))

    def apply_quick_profile(self, profile_name: str):
        if self._closing or self._busy or self.quick_profile_service is None:
            return
        self._set_busy(True, f"Applying '{profile_name}' quick profile...")
        worker = _QuickProfileWorker(self.quick_profile_service, profile_name, self.apps, self.bandwidth_service)
        worker.completed.connect(self._on_quick_profile_completed)
        self._quick_profile_worker = worker
        worker.start()

    def _on_quick_profile_completed(self, result, pol_map, error_msg: str):
        if self._closing:
            return
        self._update_quick_profile_buttons()
        if error_msg or result is None:
            self._set_busy(False, f"Quick profile failed: {error_msg or 'Unknown error'}", error=True)
            return
        if isinstance(pol_map, dict):
            self._bw_policies = dict(pol_map)
        self._render_rows()
        if result.errors:
            self._set_busy(
                False,
                f"Profile '{result.profile}' applied with {len(result.errors)} error(s): {result.errors[0]}",
                error=True,
            )
        else:
            self._set_busy(
                False,
                f"Profile '{result.profile}' active ({len(result.applied)} capped, {len(result.removed)} cleared).",
            )

    def _get_live_rate_for_app(self, app_entry: ApplicationIdentity) -> Optional[dict]:
        if self.accounting_service is None:
            return None
        return self.accounting_service.get_rate_for_app(
            identity_key=app_entry.identity_key,
            display_name=app_entry.display_name,
        )

    def _refresh_live_rates(self):
        if self._closing or not self.isVisible():
            return
        for app_entry in self.apps:
            row = self._row_widgets.get(app_entry.identity_key)
            if row is not None:
                row.update_live_rate(self._get_live_rate_for_app(app_entry))

    def refresh_apps(self):
        if self._closing or self._busy:
            return
        self._set_busy(True, "Discovering desktop applications, firewall state, and bandwidth limits...")
        worker = _FirewallRefreshWorker(self.service, self.bandwidth_service)
        worker.completed.connect(self._on_refresh_completed)
        self._refresh_worker = worker
        worker.start()

    def _on_refresh_completed(self, apps, fw_available: bool, note: str, error_msg: str):
        if self._closing:
            return
        self.fw_available = fw_available
        if self._refresh_worker is not None:
            if self._refresh_worker.status_snapshot is not None:
                self._update_profile_bar(self._refresh_worker.status_snapshot)
            if self._refresh_worker.bw_policies:
                self._bw_policies = dict(self._refresh_worker.bw_policies)
            if self._refresh_worker.bw_capability is not None:
                self._bw_capability = self._refresh_worker.bw_capability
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

        sort_key = self.sort_combo.currentData() if hasattr(self, "sort_combo") else "name"
        if sort_key == "down":
            filtered.sort(
                key=lambda a: float((self._get_live_rate_for_app(a) or {}).get("down_bps", 0.0)),
                reverse=True,
            )
        elif sort_key == "up":
            filtered.sort(
                key=lambda a: float((self._get_live_rate_for_app(a) or {}).get("up_bps", 0.0)),
                reverse=True,
            )
        elif sort_key == "rules":
            def _rule_rank(a: ApplicationIdentity):
                has_block = 0 if a.firewall_state == FirewallRuleState.BLOCKED else 1
                has_pol = 0 if a.identity_key in self._bw_policies else 1
                has_allow = 0 if a.firewall_state == FirewallRuleState.ALLOWED else 1
                return (has_block, has_pol, has_allow, (a.display_name or "").lower())
            filtered.sort(key=_rule_rank)
        else:
            filtered.sort(key=lambda a: (a.display_name or "").lower())

        for app_entry in filtered:
            pol = self._bw_policies.get(app_entry.identity_key)
            block_timer_lbl = ""
            throttle_timer_lbl = ""
            if self.rule_timer_service is not None and app_entry.executable_path:
                bt = self.rule_timer_service.get_timer("block", app_entry.executable_path)
                if bt:
                    block_timer_lbl = self.rule_timer_service.format_remaining(bt["expires_at"])
                tt = self.rule_timer_service.get_timer("throttle", app_entry.executable_path)
                if tt:
                    throttle_timer_lbl = self.rule_timer_service.format_remaining(tt["expires_at"])
            row = FirewallAppRowWidget(
                app_entry=app_entry,
                icon=self._get_app_icon(app_entry),
                on_action=self.trigger_rule_action,
                on_throttle=self.open_app_throttle_dialog,
                on_timed_block=self.trigger_timed_block,
                bandwidth_policy=pol,
                live_rate=self._get_live_rate_for_app(app_entry),
                block_timer_label=block_timer_lbl,
                throttle_timer_label=throttle_timer_lbl,
                parent=self.list_container,
            )
            row.set_busy(self._busy)
            self._row_widgets[app_entry.identity_key] = row
            self.list_layout.addWidget(row)
        self.list_layout.addStretch(1)

    def toggle_firewall_profile(self, profile_name: str):
        if self._closing or self._busy:
            return
        if not hasattr(self.service, "set_firewall_profile_enabled"):
            return
        current = None
        if self.status_snapshot is not None:
            current = self.status_snapshot.profiles_enabled.get(profile_name)
        target_enabled = not bool(current)
        if not target_enabled:
            reply = QMessageBox.question(
                self,
                "Disable Windows Firewall Profile",
                f"Disable Windows Defender Firewall for the '{profile_name}' network profile?\n\n"
                "Administrator privileges are required.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        verb = "Enabling" if target_enabled else "Disabling"
        self._set_busy(True, f"{verb} Windows Defender Firewall ({profile_name} profile)...")
        worker = _FirewallProfileWorker(self.service, "set_profile", profile=profile_name, enabled=target_enabled)
        worker.completed.connect(self._on_profile_completed)
        self._profile_worker = worker
        worker.start()

    def set_all_firewall_profiles(self, enabled: bool):
        if self._closing or self._busy:
            return
        if not hasattr(self.service, "set_firewall_profile_enabled"):
            return
        if not enabled:
            reply = QMessageBox.question(
                self,
                "Disable All Windows Firewall Profiles",
                "Disable Windows Defender Firewall across Domain, Private, and Public profiles?\n\n"
                "Your device will have no Windows Firewall protection until re-enabled.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
        verb = "Enabling" if enabled else "Disabling"
        self._set_busy(True, f"{verb} Windows Defender Firewall across all profiles...")
        worker = _FirewallProfileWorker(self.service, "set_profile", profile="All", enabled=enabled)
        worker.completed.connect(self._on_profile_completed)
        self._profile_worker = worker
        worker.start()

    def start_firewall_service(self):
        if self._closing or self._busy or not hasattr(self.service, "start_firewall_service"):
            return
        self._set_busy(True, "Starting Windows Defender Firewall service (BFE / MpsSvc)...")
        worker = _FirewallProfileWorker(self.service, "start_service")
        worker.completed.connect(self._on_profile_completed)
        self._profile_worker = worker
        worker.start()

    def _on_profile_completed(self, snap, error_msg: str):
        if self._closing:
            return
        if error_msg or snap is None:
            self._set_busy(False, f"Firewall profile update failed: {error_msg or 'Unknown error'}", error=True)
            return
        self._update_profile_bar(snap)
        self.fw_available = bool(snap.service_running)
        self._set_busy(False, snap.summary or "Updated Windows Defender Firewall profile state.", error=False)

    def open_app_throttle_dialog(self, app_entry: ApplicationIdentity):
        if self._closing or self._busy:
            return
        if not app_entry.is_resolvable or not app_entry.executable_path:
            self._set_busy(False, f"Cannot throttle '{app_entry.display_name}': executable path unresolved.", error=True)
            return
        cap = self._bw_capability or self.bandwidth_service.probe_capabilities()
        self._bw_capability = cap
        existing = self._bw_policies.get(app_entry.identity_key)
        dlg = _QuickThrottleDialog(app_entry, cap, existing, parent=self)
        if not dlg.exec_():
            return

        if dlg.requested_action == "apply":
            self._pending_throttle_duration = int(getattr(dlg, "selected_duration_minutes", 0) or 0)
            fmt = format_bandwidth_limit(None, dlg.selected_value, dlg.selected_unit)
            self._set_busy(True, f"Applying {fmt} ({dlg.selected_direction}) throttle to {app_entry.display_name}...")
            worker = _RowThrottleWorker(
                bw_service=self.bandwidth_service,
                action="apply",
                executable_path=app_entry.executable_path,
                display_name=app_entry.display_name,
                limit_value=dlg.selected_value,
                limit_unit=dlg.selected_unit,
                direction=dlg.selected_direction,
                kill_connections=dlg.selected_kill,
            )
            worker.completed.connect(self._on_throttle_completed)
            self._throttle_worker = worker
            worker.start()
        elif dlg.requested_action == "remove":
            self._pending_throttle_duration = 0
            self._set_busy(True, f"Removing bandwidth throttle for {app_entry.display_name}...")
            worker = _RowThrottleWorker(
                bw_service=self.bandwidth_service,
                action="remove",
                executable_path=app_entry.executable_path,
                display_name=app_entry.display_name,
            )
            worker.completed.connect(self._on_throttle_completed)
            self._throttle_worker = worker
            worker.start()

    def _on_throttle_completed(self, action: str, executable_path: str, policy, error_msg: str):
        if self._closing:
            return
        key = canonical_identity_key(executable_path)
        if error_msg:
            self._set_busy(False, f"Bandwidth throttle failed: {error_msg}", error=True)
            return
        if action == "apply" and policy is not None:
            self._bw_policies[key] = policy
            if self.rule_timer_service is not None:
                self.rule_timer_service.set_timer(
                    "throttle",
                    executable_path,
                    policy.display_name,
                    self._pending_throttle_duration,
                )
            timer_note = f" for {self._pending_throttle_duration}m" if self._pending_throttle_duration > 0 else ""
            self._pending_throttle_duration = 0
            self._render_rows()
            rate_txt = format_bandwidth_limit(policy.limit_kbps, policy.limit_value, policy.limit_unit)
            self._set_busy(False, f"Bandwidth limit verified for {policy.display_name}: {rate_txt} ({policy.direction}){timer_note}.")
        elif action == "remove":
            self._bw_policies.pop(key, None)
            if self.rule_timer_service is not None:
                self.rule_timer_service.cancel_timer("throttle", executable_path)
            self._render_rows()
            self._set_busy(False, "Removed bandwidth throttle cleanly.")

    def trigger_timed_block(self, app_entry: ApplicationIdentity, duration_minutes: int):
        self._pending_block_duration = max(0, int(duration_minutes or 0))
        self.trigger_rule_action("block", app_entry, keep_timer=True)

    def trigger_rule_action(self, action: str, app_entry: ApplicationIdentity, keep_timer: bool = False):
        if self._closing or self._busy:
            return
        if not app_entry.is_resolvable or not app_entry.executable_path:
            self._set_busy(False, f"Cannot apply rule: executable path for '{app_entry.display_name}' is unresolved.", error=True)
            return
        if not keep_timer:
            self._pending_block_duration = 0

        aggressive = bool(self.aggressive_checkbox.isChecked())
        verb = {"allow": "Allowing", "block": "Blocking", "reset": "Resetting SpeedView rules for"}.get(action, action)
        dur_hint = f" for {self._pending_block_duration}m" if action == "block" and self._pending_block_duration > 0 else ""
        self._set_busy(True, f"{verb} {app_entry.display_name}{dur_hint} (administrator prompt may appear)...")
        worker = _FirewallActionWorker(
            service=self.service,
            action=action,
            identity_key=app_entry.identity_key,
            executable_path=app_entry.executable_path,
            display_name=app_entry.display_name,
            aggressive=aggressive,
        )
        worker.completed.connect(self._on_action_completed)
        self._action_worker = worker
        worker.start()

    def _on_action_completed(self, action: str, identity_key: str, verified_app, error_msg: str):
        if self._closing:
            return
        if error_msg or verified_app is None:
            self._pending_block_duration = 0
            # Never optimistically alter state on failure or UAC cancel
            self._set_busy(False, f"Action failed (state unchanged): {error_msg or 'Unknown error'}", error=True)
            return

        target_exe = getattr(verified_app, "executable_path", "") or ""
        for app_entry in self.apps:
            if app_entry.identity_key == identity_key:
                app_entry.firewall_state = verified_app.firewall_state
                app_entry.firewall_rule_names = list(verified_app.firewall_rule_names)
                app_entry.has_external_rules = verified_app.has_external_rules
                app_entry.external_rule_summary = verified_app.external_rule_summary
                app_entry.terminated_connections = getattr(verified_app, "terminated_connections", 0)
                app_entry.wfp_blocked = getattr(verified_app, "wfp_blocked", False)
                app_entry.external_rules_overridden = getattr(verified_app, "external_rules_overridden", 0)
                app_entry.last_error = None
                if not target_exe:
                    target_exe = app_entry.executable_path or ""
                break

        if self.rule_timer_service is not None and target_exe:
            if action == "block":
                self.rule_timer_service.set_timer(
                    "block",
                    target_exe,
                    verified_app.display_name,
                    self._pending_block_duration,
                )
            elif action in ("allow", "reset"):
                self.rule_timer_service.cancel_timer("block", target_exe)
        timer_note = f", auto-clears in {self._pending_block_duration}m" if action == "block" and self._pending_block_duration > 0 else ""
        self._pending_block_duration = 0

        self._render_rows()
        details = []
        killed = getattr(verified_app, "terminated_connections", 0)
        if killed:
            details.append(f"killed {killed} active socket(s)")
        if getattr(verified_app, "wfp_blocked", False):
            details.append("WFP kernel block active")
        overridden = getattr(verified_app, "external_rules_overridden", 0)
        if overridden:
            details.append(f"overrode {overridden} conflicting rule(s)")
        if timer_note:
            details.append(timer_note.lstrip(", "))
        suffix = f" ({', '.join(details)})" if details else ""
        self._set_busy(
            False,
            f"Verified OS rule state for {verified_app.display_name}: {verified_app.firewall_state.value}{suffix}.",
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
        if self._dragging:
            save_window_position(self, self.settings, "firewall", persist=True)
        self._dragging = False
        super().mouseReleaseEvent(event)

    def closeEvent(self, event):
        self._closing = True
        self._live_rate_timer.stop()
        save_window_position(self, self.settings, "firewall", persist=True)
        for worker in (
            self._refresh_worker,
            self._action_worker,
            self._profile_worker,
            self._throttle_worker,
            self._quick_profile_worker,
        ):
            if worker is not None and worker.isRunning():
                worker.wait(2500)
        self.closed.emit()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = FirewallWindow()
    win.show()
    sys.exit(app.exec_())
