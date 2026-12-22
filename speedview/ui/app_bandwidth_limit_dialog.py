import inspect
from typing import Optional

from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QShortcut,
    QVBoxLayout,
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
from speedview.models.data_usage import format_bytes
from speedview.models.firewall_app import BandwidthPolicyState
from speedview.services.bandwidth_limit_service import BandwidthCapability, BandwidthLimitService
from speedview.services.rule_timer_service import TIMER_PRESETS, RuleTimerService
from speedview.utils.icon_utils import get_app_icon


LIMIT_DIALOG_QSS = """
QDialog#appLimitDialog {
    background-color: #0B1220;
    color: #F2F6FF;
    border: 1px solid #223447;
    font-family: Inter, 'SF Pro Display', 'Segoe UI', Roboto, Arial, sans-serif;
}
QLabel {
    color: #CBD5F5;
    background: transparent;
}
QLineEdit, QComboBox {
    background-color: #080E1A;
    color: #F2F6FF;
    border: 1px solid #243656;
    border-radius: 7px;
    padding: 6px 9px;
    font-size: 12px;
}
QLineEdit:focus, QComboBox:focus {
    border-color: #22D3EE;
}
QComboBox QAbstractItemView {
    background-color: #0E1628;
    color: #F2F6FF;
    selection-background-color: #1E3A5F;
}
QCheckBox {
    color: #CBD5F5;
    font-size: 11px;
    spacing: 6px;
    background: transparent;
}
QPushButton {
    background-color: #16233B;
    color: #E2ECFF;
    border: 1px solid #283C61;
    border-radius: 7px;
    padding: 6px 12px;
    font-size: 11.5px;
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
QPushButton#applyLimitBtn {
    background-color: #2563EB;
    color: #FFFFFF;
    border-color: #3B82F6;
    font-weight: 700;
}
QPushButton#applyLimitBtn:hover:!disabled {
    background-color: #3B82F6;
}
QPushButton#removeLimitBtn {
    background-color: #4A1926;
    color: #FFB4C2;
    border-color: #882942;
}
QPushButton#removeLimitBtn:hover:!disabled {
    background-color: #662133;
    border-color: #FF5C7A;
}
"""


def _policy_badge_style(state: BandwidthPolicyState) -> str:
    if state == BandwidthPolicyState.ACTIVE:
        return (
            "background-color: #0D3B32; color: #2EE6A6; border: 1px solid #1D6E5C; "
            "border-radius: 5px; padding: 2px 8px; font-size: 10px; font-weight: 700;"
        )
    if state in (
        BandwidthPolicyState.DEGRADED,
        BandwidthPolicyState.FAILED,
        BandwidthPolicyState.MISSING,
        BandwidthPolicyState.UNSUPPORTED,
    ):
        return (
            "background-color: #3B2B10; color: #FBBF24; border: 1px solid #7C5A1B; "
            "border-radius: 5px; padding: 2px 8px; font-size: 10px; font-weight: 700;"
        )
    if state == BandwidthPolicyState.CONFIGURED:
        return (
            "background-color: #102A42; color: #7DD3FC; border: 1px solid #1E4B73; "
            "border-radius: 5px; padding: 2px 8px; font-size: 10px; font-weight: 700;"
        )
    return (
        "background-color: #16233B; color: #8FA3C9; border: 1px solid #283C61; "
        "border-radius: 5px; padding: 2px 8px; font-size: 10px; font-weight: 700;"
    )


def _accepts_kwarg(fn, kw_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kw_name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


class _BandwidthActionWorker(QThread):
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
                kwargs = {
                    "executable_path": self.executable_path,
                    "display_name": self.display_name,
                    "limit_value": self.limit_value,
                    "limit_unit": self.limit_unit,
                }
                if _accepts_kwarg(self.bw_service.apply_limit, "direction"):
                    kwargs["direction"] = self.direction
                if _accepts_kwarg(self.bw_service.apply_limit, "kill_existing_connections"):
                    kwargs["kill_existing_connections"] = self.kill_connections
                policy = self.bw_service.apply_limit(**kwargs)
                self.completed.emit("apply", self.executable_path, policy, "")
            elif self.action == "remove":
                self.bw_service.remove_limit(self.executable_path)
                self.completed.emit("remove", self.executable_path, None, "")
            else:
                raise ValueError(f"Unsupported bandwidth action: {self.action}")
        except Exception as exc:
            self.completed.emit(self.action, self.executable_path, None, str(exc))


class AppBandwidthLimitDialog(QDialog):
    """Simple dedicated dialog for setting or removing an app's speed limit."""

    policy_changed = pyqtSignal(str, str, object)  # action, executable_path, policy_or_None

    def __init__(
        self,
        app_name: str,
        executable_path: Optional[str],
        bandwidth_service: BandwidthLimitService,
        capability: Optional[BandwidthCapability] = None,
        existing_policy: Optional[BandwidthPolicy] = None,
        usage_bytes: int = 0,
        period_label: str = "today",
        rule_timer_service: Optional[RuleTimerService] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.app_name = str(app_name or "App")
        self.executable_path = executable_path or ""
        self.bandwidth_service = bandwidth_service
        self.rule_timer_service = rule_timer_service
        self.existing_policy = existing_policy
        self.usage_bytes = int(usage_bytes or 0)
        self.period_label = period_label
        self._capability = capability or BandwidthCapability(
            supported=False,
            outbound_supported=False,
            inbound_supported=False,
            requires_elevation=True,
            reason="Checking speed-limit support on this computer...",
        )
        self._busy = False
        self._closing = False
        self._pending_duration_minutes = 0
        self._action_worker: Optional[_BandwidthActionWorker] = None

        self.setup_ui()
        QShortcut(QKeySequence("Esc"), self, self.close)
        self._refresh_state_display()

    def setup_ui(self):
        self.setObjectName("appLimitDialog")
        self.setWindowTitle(f"Speed Limit — {self.app_name}")
        self.setWindowIcon(get_app_icon())
        self.setModal(True)
        self.setFixedWidth(390)
        self.setStyleSheet(LIMIT_DIALOG_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        # Header with app name and status pill
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        self.title_label = QLabel(self.app_name, self)
        self.title_label.setStyleSheet("color: #F2F6FF; font-size: 16px; font-weight: 700;")
        hdr_row.addWidget(self.title_label, 1)

        self.policy_status_badge = QLabel(BandwidthPolicyState.NONE.value, self)
        hdr_row.addWidget(self.policy_status_badge)
        layout.addLayout(hdr_row)

        # Simple usage & current limit line
        meta_row = QHBoxLayout()
        self.usage_label = QLabel(f"Est. usage ({self.period_label}): {format_bytes(self.usage_bytes)}", self)
        self.usage_label.setStyleSheet("color: #22D3EE; font-size: 11px; font-weight: 600;")
        meta_row.addWidget(self.usage_label)
        meta_row.addStretch(1)

        self.current_limit_label = QLabel("No limit", self)
        self.current_limit_label.setStyleSheet("color: #9FB3D9; font-size: 11px; font-weight: 600;")
        meta_row.addWidget(self.current_limit_label)
        layout.addLayout(meta_row)

        # Friendly plain-language note (still honest about estimated usage vs OS throttling)
        inbound_ok = bool(getattr(self._capability, "inbound_supported", False))
        if inbound_ok:
            note_text = "Usage numbers are estimated. Speed limits apply to both download and upload traffic."
        else:
            note_text = (
                "Usage numbers are estimated. Only upload speed can be limited on this setup "
                "(download / inbound limiting isn't available without the Windows driver)."
            )
        self.note_label = QLabel(note_text, self)
        self.note_label.setWordWrap(True)
        self.note_label.setStyleSheet("color: #8FA3C9; font-size: 10.5px;")
        layout.addWidget(self.note_label)

        # Speed limit input
        rate_row = QHBoxLayout()
        rate_row.setSpacing(8)
        rate_lbl = QLabel("Speed limit:", self)
        rate_lbl.setFixedWidth(82)
        rate_row.addWidget(rate_lbl)

        self.limit_input = QLineEdit(self)
        self.limit_input.setObjectName("bwLimitInput")
        self.limit_input.setPlaceholderText("e.g. 5")
        if self.existing_policy is not None:
            val = self.existing_policy.limit_value
            self.limit_input.setText(f"{int(val)}" if float(val).is_integer() else f"{val}")
        rate_row.addWidget(self.limit_input, 1)

        self.unit_combo = QComboBox(self)
        self.unit_combo.setObjectName("bwUnitCombo")
        for unit in VALID_BANDWIDTH_UNITS:
            self.unit_combo.addItem(unit)
        self.unit_combo.setCurrentText(self.existing_policy.limit_unit if self.existing_policy else "Mbps")
        self.unit_combo.setFixedWidth(74)
        rate_row.addWidget(self.unit_combo)
        layout.addLayout(rate_row)

        # Direction selector
        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        dir_lbl = QLabel("Apply to:", self)
        dir_lbl.setFixedWidth(82)
        dir_row.addWidget(dir_lbl)

        self.direction_combo = QComboBox(self)
        self.direction_combo.setObjectName("bwDirectionCombo")
        if inbound_ok:
            self.direction_combo.addItem("Download & Upload", BANDWIDTH_DIRECTION_BOTH)
            self.direction_combo.addItem("Download only", BANDWIDTH_DIRECTION_INBOUND)
        self.direction_combo.addItem("Upload only", BANDWIDTH_DIRECTION_OUTBOUND)
        if self.existing_policy is not None:
            idx = self.direction_combo.findData(getattr(self.existing_policy, "direction", BANDWIDTH_DIRECTION_BOTH))
            if idx >= 0:
                self.direction_combo.setCurrentIndex(idx)
        dir_row.addWidget(self.direction_combo, 1)
        layout.addLayout(dir_row)

        # Duration selector
        dur_row = QHBoxLayout()
        dur_row.setSpacing(8)
        dur_lbl = QLabel("Keep for:", self)
        dur_lbl.setFixedWidth(82)
        dur_row.addWidget(dur_lbl)

        self.duration_combo = QComboBox(self)
        self.duration_combo.setObjectName("bwDurationCombo")
        for label, minutes in TIMER_PRESETS:
            self.duration_combo.addItem(label, minutes)
        dur_row.addWidget(self.duration_combo, 1)
        layout.addLayout(dur_row)

        # Friendly immediate reconnect option
        self.apply_now_checkbox = QCheckBox("Apply right away to current connections", self)
        self.apply_now_checkbox.setChecked(True)
        layout.addWidget(self.apply_now_checkbox)

        # Status / error feedback
        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #9FB3D9; font-size: 10.5px;")
        if self.executable_path:
            self.status_label.setToolTip(self.executable_path)
        layout.addWidget(self.status_label)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.remove_limit_btn = QPushButton("Remove Limit", self)
        self.remove_limit_btn.setObjectName("removeLimitBtn")
        self.remove_limit_btn.clicked.connect(self.remove_limit)
        btn_row.addWidget(self.remove_limit_btn)

        btn_row.addStretch(1)

        cancel_btn = QPushButton("Close", self)
        cancel_btn.clicked.connect(self.close)
        btn_row.addWidget(cancel_btn)

        self.apply_limit_btn = QPushButton("Save Limit", self)
        self.apply_limit_btn.setObjectName("applyLimitBtn")
        self.apply_limit_btn.clicked.connect(self.apply_limit)
        btn_row.addWidget(self.apply_limit_btn)
        layout.addLayout(btn_row)

    def _set_status(self, text: str, is_error: bool = False):
        color = "#FF8CA1" if is_error else "#9FB3D9"
        self.status_label.setStyleSheet(f"color: {color}; font-size: 10.5px;")
        self.status_label.setText(text)

    def _refresh_state_display(self):
        pol = self.existing_policy
        has_exe = bool(self.executable_path)
        can_enforce = bool(
            self._capability.supported
            and (self._capability.outbound_supported or self._capability.inbound_supported)
        )

        if pol is not None:
            state = pol.state
            self.policy_status_badge.setText(state.value)
            self.policy_status_badge.setStyleSheet(_policy_badge_style(state))
            rate_txt = format_bandwidth_limit(pol.limit_kbps, pol.limit_value, pol.limit_unit)
            self.current_limit_label.setText(f"Current: {rate_txt}")
            if state == BandwidthPolicyState.DEGRADED:
                self._set_status(
                    f"Degraded: {pol.last_error or 'Some app connections may not be limited right now.'}",
                    is_error=True,
                )
        else:
            state = BandwidthPolicyState.UNSUPPORTED if not self._capability.supported else BandwidthPolicyState.NONE
            self.policy_status_badge.setText(state.value)
            self.policy_status_badge.setStyleSheet(_policy_badge_style(state))
            self.current_limit_label.setText("Current: No limit")
            if not has_exe:
                self._set_status("Couldn't find this app's file on disk, so a limit can't be set.", is_error=True)
            elif not can_enforce:
                self._set_status(self._capability.reason or "Speed limits aren't supported on this computer.", is_error=True)

        self.apply_limit_btn.setEnabled((not self._busy) and has_exe and can_enforce)
        self.remove_limit_btn.setEnabled((not self._busy) and has_exe and pol is not None)

    def apply_limit(self):
        if self._closing or self._busy:
            return
        if not self.executable_path:
            self._set_status("Couldn't find this app's file on disk.", is_error=True)
            return
        if not self._capability.supported or not (
            self._capability.outbound_supported or self._capability.inbound_supported
        ):
            self._set_status(self._capability.reason or "Speed limits aren't supported on this computer.", is_error=True)
            return

        raw_val = self.limit_input.text().strip()
        try:
            numeric_val = float(raw_val)
        except ValueError:
            self._set_status("Please enter a valid positive number.", is_error=True)
            return

        try:
            norm_val, norm_unit, limit_kbps, _bps = validate_bandwidth_limit(numeric_val, self.unit_combo.currentText())
        except BandwidthValidationError as exc:
            self._set_status(str(exc), is_error=True)
            return

        direction = self.direction_combo.currentData() or BANDWIDTH_DIRECTION_OUTBOUND
        dir_text = {
            BANDWIDTH_DIRECTION_BOTH: "download & upload",
            BANDWIDTH_DIRECTION_INBOUND: "download only",
            BANDWIDTH_DIRECTION_OUTBOUND: "upload only",
        }.get(direction, direction)
        formatted = format_bandwidth_limit(limit_kbps, norm_val, norm_unit)

        reply = QMessageBox.question(
            self,
            "Confirm Speed Limit",
            f"Limit {self.app_name} to {formatted} ({dir_text})?\n\n"
            "Windows may ask for administrator permission.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            self._set_status("Cancelled — no changes made.")
            return

        self._pending_duration_minutes = int(self.duration_combo.currentData() or 0)
        self._busy = True
        self._refresh_state_display()
        self._set_status(f"Saving {formatted} limit for {self.app_name}...")

        worker = _BandwidthActionWorker(
            bw_service=self.bandwidth_service,
            action="apply",
            executable_path=self.executable_path,
            display_name=self.app_name,
            limit_value=norm_val,
            limit_unit=norm_unit,
            direction=direction,
            kill_connections=self.apply_now_checkbox.isChecked(),
        )
        worker.completed.connect(self._on_action_completed)
        self._action_worker = worker
        worker.start()

    def remove_limit(self):
        if self._closing or self._busy or not self.executable_path:
            return
        self._busy = True
        self._refresh_state_display()
        self._set_status(f"Removing speed limit for {self.app_name}...")

        worker = _BandwidthActionWorker(
            bw_service=self.bandwidth_service,
            action="remove",
            executable_path=self.executable_path,
            display_name=self.app_name,
        )
        worker.completed.connect(self._on_action_completed)
        self._action_worker = worker
        worker.start()

    def _on_action_completed(self, action: str, executable_path: str, policy, error_msg: str):
        if self._closing:
            return
        self._busy = False
        if error_msg:
            self._refresh_state_display()
            self._set_status(f"Couldn't update limit: {error_msg}", is_error=True)
            return

        if action == "apply" and policy is not None:
            self.existing_policy = policy
            if self.rule_timer_service is not None:
                self.rule_timer_service.set_timer(
                    "throttle",
                    executable_path,
                    policy.display_name,
                    self._pending_duration_minutes,
                )
            mins = self._pending_duration_minutes
            self._pending_duration_minutes = 0
            rate_txt = format_bandwidth_limit(policy.limit_kbps, policy.limit_value, policy.limit_unit)
            dur_note = f" (clears in {mins}m)" if mins > 0 else ""
            self._refresh_state_display()
            if policy.state == BandwidthPolicyState.DEGRADED:
                self._set_status(
                    f"Degraded limit set ({rate_txt}){dur_note}: {policy.last_error or 'some connections may bypass it.'}",
                    is_error=True,
                )
            else:
                self._set_status(f"Saved! {self.app_name} is limited to {rate_txt}{dur_note}.")
            self.policy_changed.emit("apply", executable_path, policy)
        elif action == "remove":
            self.existing_policy = None
            if self.rule_timer_service is not None:
                self.rule_timer_service.cancel_timer("throttle", executable_path)
            self._refresh_state_display()
            self._set_status(f"Speed limit removed for {self.app_name}.")
            self.policy_changed.emit("remove", executable_path, None)

    def closeEvent(self, event):
        self._closing = True
        if self._action_worker is not None and self._action_worker.isRunning():
            self._action_worker.wait(2500)
        super().closeEvent(event)
