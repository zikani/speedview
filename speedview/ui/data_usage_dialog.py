import inspect
import sys
from typing import Dict, List, Optional

from PyQt5.QtCore import QByteArray, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QKeySequence
from PyQt5.QtSvg import QSvgWidget
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QShortcut,
    QVBoxLayout,
    QWidget,
)

from speedview.models.bandwidth_policy import (
    BANDWIDTH_DIRECTION_BOTH,
    BANDWIDTH_DIRECTION_INBOUND,
    BANDWIDTH_DIRECTION_LABEL,
    BANDWIDTH_DIRECTION_OUTBOUND,
    BandwidthPolicy,
    BandwidthValidationError,
    VALID_BANDWIDTH_UNITS,
    format_bandwidth_limit,
    validate_bandwidth_limit,
)
from speedview.models.data_usage import DataUsageTracker, format_bytes
from speedview.models.firewall_app import (
    ApplicationIdentity,
    BandwidthPolicyState,
    canonical_identity_key,
    canonicalize_executable_path,
)
from speedview.platform.windows.process_byte_accounting import ProcessByteAccountingService
from speedview.services.bandwidth_limit_service import BandwidthCapability, BandwidthLimitService
from speedview.services.firewall_service import FirewallService
from speedview.services.rule_timer_service import TIMER_PRESETS, RuleTimerService
from speedview.ui.resources.svg_templates import DATA_USAGE_SVG_TEMPLATE
from speedview.ui.window_geometry import restore_window_position, save_window_position
from speedview.utils.icon_utils import get_app_icon
from speedview.utils.svg_utils import apply_rounded_mask, update_data_usage_svg


DATA_USAGE_CONTROL_QSS = """
QWidget#dataUsageRoot {
    background-color: #0B1220;
    border: 1.5px solid #223447;
    border-radius: 22px;
    color: #F2F6FF;
    font-family: Inter, 'SF Pro Display', 'Segoe UI', Roboto, Arial, sans-serif;
}
QFrame#bwControlCard {
    background-color: #111B2E;
    border: 1px solid #1E2E4A;
    border-radius: 14px;
}
QComboBox, QLineEdit {
    background-color: #080E1A;
    color: #F2F6FF;
    border: 1px solid #243656;
    border-radius: 7px;
    padding: 5px 8px;
    font-size: 11.5px;
}
QComboBox:focus, QLineEdit:focus {
    border-color: #22D3EE;
}
QComboBox QAbstractItemView {
    background-color: #0E1628;
    color: #F2F6FF;
    selection-background-color: #1E3A5F;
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
QPushButton:hover:!disabled {
    background-color: #1E2F4E;
    border-color: #22D3EE;
}
QPushButton:disabled {
    background-color: #0E1626;
    color: #526482;
    border-color: #182338;
}
QPushButton#bwApplyBtn {
    background-color: #2563EB;
    color: #FFFFFF;
    border-color: #3B82F6;
    font-weight: 700;
}
QPushButton#bwApplyBtn:hover:!disabled {
    background-color: #3B82F6;
}
QPushButton#bwRemoveBtn {
    background-color: #4A1926;
    color: #FFB4C2;
    border-color: #882942;
}
QPushButton#bwRemoveBtn:hover:!disabled {
    background-color: #662133;
    border-color: #FF5C7A;
}
"""


def _policy_badge_style(state: BandwidthPolicyState) -> str:
    if state == BandwidthPolicyState.ACTIVE:
        return (
            "background-color: #0D3B32; color: #2EE6A6; border: 1px solid #1D6E5C; "
            "border-radius: 5px; padding: 1px 7px; font-size: 10px; font-weight: 700;"
        )
    if state in (
        BandwidthPolicyState.DEGRADED,
        BandwidthPolicyState.FAILED,
        BandwidthPolicyState.MISSING,
        BandwidthPolicyState.UNSUPPORTED,
    ):
        return (
            "background-color: #3B2B10; color: #FBBF24; border: 1px solid #7C5A1B; "
            "border-radius: 5px; padding: 1px 7px; font-size: 10px; font-weight: 700;"
        )
    if state == BandwidthPolicyState.CONFIGURED:
        return (
            "background-color: #102A42; color: #7DD3FC; border: 1px solid #1E4B73; "
            "border-radius: 5px; padding: 1px 7px; font-size: 10px; font-weight: 700;"
        )
    return (
        "background-color: #16233B; color: #8FA3C9; border: 1px solid #283C61; "
        "border-radius: 5px; padding: 1px 7px; font-size: 10px; font-weight: 700;"
    )


class _BandwidthSyncWorker(QThread):
    completed = pyqtSignal(object, object, object, str)

    def __init__(self, bw_service: BandwidthLimitService, fw_service: FirewallService):
        super().__init__()
        self.bw_service = bw_service
        self.fw_service = fw_service

    def run(self):
        try:
            capability = self.bw_service.probe_capabilities()
            policies = self.bw_service.reconcile_policies()
            discovered = self.fw_service.discover_installed_apps()
            self.completed.emit(capability, policies, discovered, "")
        except Exception as exc:
            self.completed.emit(None, [], [], str(exc))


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


class DataUsageDialog(QWidget):
    """Frameless SVG-rendered Data Usage window with per-app Upload/Outbound bandwidth controls."""

    closed = pyqtSignal()

    def __init__(
        self,
        tracker=None,
        parent=None,
        bandwidth_service: Optional[BandwidthLimitService] = None,
        firewall_service: Optional[FirewallService] = None,
        auto_sync: bool = True,
        accounting_service: Optional[ProcessByteAccountingService] = None,
        rule_timer_service: Optional[RuleTimerService] = None,
        settings=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self.tracker = tracker or DataUsageTracker()
        self.bandwidth_service = bandwidth_service or BandwidthLimitService(enable_windivert=True)
        self.firewall_service = firewall_service or FirewallService()
        self.accounting_service = accounting_service
        self.rule_timer_service = rule_timer_service or RuleTimerService()
        self.mode = "daily"
        self.dragging = False
        self.drag_start_position = None
        self._closing = False
        self._busy = False
        self._pending_duration_minutes = 0

        self._capability = BandwidthCapability(
            supported=False,
            outbound_supported=False,
            inbound_supported=False,
            requires_elevation=True,
            reason="Checking Windows QoS capabilities...",
        )
        self._policies_by_key: Dict[str, BandwidthPolicy] = {}
        self._discovered_apps: List[ApplicationIdentity] = []
        self._latest_usage_rows: List[dict] = []
        self._displayed_usage_rows: List[dict] = []
        self._selectable_entries: List[dict] = []
        self._bandwidth_panel_visible = False
        self._selected_app_name: Optional[str] = None
        self._sync_worker: Optional[_BandwidthSyncWorker] = None
        self._action_worker: Optional[_BandwidthActionWorker] = None

        self.setup_ui()
        restore_window_position(self, self.settings, "data_usage")
        self.setup_shortcuts()
        self._load_cached_policies()
        self.refresh_display()
        if auto_sync:
            self.sync_bandwidth_state()

        self.refresh_timer = QTimer(self)
        self.refresh_timer.timeout.connect(self.refresh_display)
        self.refresh_timer.start(2000)

    def setup_ui(self):
        self.setObjectName("dataUsageRoot")
        self.setWindowTitle("SpeedView - Data Usage & Bandwidth Control")
        self.setWindowIcon(get_app_icon())
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setFixedSize(540, 418)
        apply_rounded_mask(self, 0, 0, 540, 418, radius=22)
        self.setStyleSheet(DATA_USAGE_CONTROL_QSS)

        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(10, 6, 10, 8)
        self.layout.setSpacing(6)

        self.svg_widget = QSvgWidget(self)
        self.svg_widget.setFixedSize(520, 362)
        self.svg_widget.setStyleSheet("background: transparent;")
        self.layout.addWidget(self.svg_widget, 0, Qt.AlignHCenter)
        self.svg_widget.mousePressEvent = self.handle_svg_mouse_press

        # Compact search / sort / accounting-source bar
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(4, 0, 4, 0)
        toolbar.setSpacing(6)

        self.search_input = QLineEdit(self)
        self.search_input.setObjectName("usageSearchInput")
        self.search_input.setPlaceholderText("Search apps...")
        self.search_input.setFixedHeight(26)
        self.search_input.textChanged.connect(self.refresh_display)
        toolbar.addWidget(self.search_input, 1)

        self.sort_combo = QComboBox(self)
        self.sort_combo.setObjectName("usageSortCombo")
        self.sort_combo.setFixedHeight(26)
        self.sort_combo.addItem("Sort: Usage", "usage")
        self.sort_combo.addItem("Sort: Download ↓", "down")
        self.sort_combo.addItem("Sort: Upload ↑", "up")
        self.sort_combo.addItem("Sort: Name", "name")
        self.sort_combo.currentIndexChanged.connect(self.refresh_display)
        toolbar.addWidget(self.sort_combo)

        self.accounting_badge = QLabel("Estimated", self)
        self.accounting_badge.setFixedHeight(24)
        self.accounting_badge.setStyleSheet(
            "background-color: #3B2B10; color: #FBBF24; border: 1px solid #7C5A1B; "
            "border-radius: 5px; padding: 1px 7px; font-size: 9.5px; font-weight: 700;"
        )
        toolbar.addWidget(self.accounting_badge)
        self.layout.addLayout(toolbar)

        # Per-Application Bandwidth Control card
        self.control_card = QFrame(self)
        self.control_card.setObjectName("bwControlCard")
        c_layout = QVBoxLayout(self.control_card)
        c_layout.setContentsMargins(12, 10, 12, 10)
        c_layout.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(6)
        card_title = QLabel("PER-APP BANDWIDTH LIMIT", self.control_card)
        card_title.setStyleSheet(
            "color: #F2F6FF; font-size: 12px; font-weight: 700; letter-spacing: 0.6px; background: transparent;"
        )
        hdr_row.addWidget(card_title)

        self.direction_badge = QLabel(f"{BANDWIDTH_DIRECTION_LABEL} Only", self.control_card)
        self.direction_badge.setStyleSheet(
            "background-color: #102A42; color: #7DD3FC; border: 1px solid #1E4B73; "
            "border-radius: 5px; padding: 1px 7px; font-size: 10px; font-weight: 700;"
        )
        hdr_row.addWidget(self.direction_badge)
        hdr_row.addStretch(1)

        self.refresh_apps_btn = QPushButton("Refresh Apps", self.control_card)
        self.refresh_apps_btn.clicked.connect(self.sync_bandwidth_state)
        hdr_row.addWidget(self.refresh_apps_btn)

        self.hide_bw_panel_btn = QPushButton("Hide", self.control_card)
        self.hide_bw_panel_btn.setObjectName("bwHideBtn")
        self.hide_bw_panel_btn.clicked.connect(self.hide_bandwidth_panel)
        hdr_row.addWidget(self.hide_bw_panel_btn)
        c_layout.addLayout(hdr_row)

        self.disclaimer_label = QLabel(
            "Estimated usage above is separate from OS throttling. Download / inbound limiting is unsupported without a kernel driver.",
            self.control_card,
        )
        self.disclaimer_label.setWordWrap(True)
        self.disclaimer_label.setStyleSheet("color: #8FA3C9; font-size: 10px; background: transparent;")
        c_layout.addWidget(self.disclaimer_label)
        self._update_capability_labels()

        # App selection row
        app_row = QHBoxLayout()
        app_row.setSpacing(8)
        app_lbl = QLabel("App:", self.control_card)
        app_lbl.setStyleSheet("color: #CBD5F5; font-size: 11.5px; font-weight: 600; background: transparent;")
        app_row.addWidget(app_lbl)

        self.app_combo = QComboBox(self.control_card)
        self.app_combo.setObjectName("bwAppCombo")
        self.app_combo.currentIndexChanged.connect(self._on_selected_app_changed)
        app_row.addWidget(self.app_combo, 1)
        c_layout.addLayout(app_row)

        # Selected app status row
        meta_row = QHBoxLayout()
        meta_row.setSpacing(8)
        self.selected_usage_label = QLabel("Est. usage: 0 B", self.control_card)
        self.selected_usage_label.setStyleSheet("color: #22D3EE; font-size: 11px; font-weight: 600; background: transparent;")
        meta_row.addWidget(self.selected_usage_label)

        self.policy_status_badge = QLabel(BandwidthPolicyState.NONE.value, self.control_card)
        self.policy_status_badge.setStyleSheet(_policy_badge_style(BandwidthPolicyState.NONE))
        meta_row.addWidget(self.policy_status_badge)
        meta_row.addStretch(1)

        self.effective_limit_label = QLabel("Limit: None", self.control_card)
        self.effective_limit_label.setStyleSheet("color: #CBD5F5; font-size: 11px; font-weight: 600; background: transparent;")
        meta_row.addWidget(self.effective_limit_label)
        c_layout.addLayout(meta_row)

        self.selected_path_label = QLabel("Executable: Select an application", self.control_card)
        self.selected_path_label.setStyleSheet("color: #8FA3C9; font-size: 10.5px; background: transparent;")
        c_layout.addWidget(self.selected_path_label)

        # Limit input row
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(6)
        self.direction_combo = QComboBox(self.control_card)
        self.direction_combo.setObjectName("bwDirectionCombo")
        self.direction_combo.addItem("Both ↓↑", BANDWIDTH_DIRECTION_BOTH)
        self.direction_combo.addItem("Upload ↑", BANDWIDTH_DIRECTION_OUTBOUND)
        self.direction_combo.addItem("Download ↓", BANDWIDTH_DIRECTION_INBOUND)
        self.direction_combo.setFixedWidth(104)
        ctrl_row.addWidget(self.direction_combo)

        self.limit_input = QLineEdit(self.control_card)
        self.limit_input.setObjectName("bwLimitInput")
        self.limit_input.setPlaceholderText("e.g. 5")
        self.limit_input.setFixedWidth(74)
        ctrl_row.addWidget(self.limit_input)

        self.unit_combo = QComboBox(self.control_card)
        self.unit_combo.setObjectName("bwUnitCombo")
        for unit in VALID_BANDWIDTH_UNITS:
            self.unit_combo.addItem(unit)
        self.unit_combo.setCurrentText("Mbps")
        self.unit_combo.setFixedWidth(68)
        ctrl_row.addWidget(self.unit_combo)

        self.apply_limit_btn = QPushButton("Apply Limit", self.control_card)
        self.apply_limit_btn.setObjectName("bwApplyBtn")
        self.apply_limit_btn.clicked.connect(self.apply_selected_limit)
        ctrl_row.addWidget(self.apply_limit_btn)

        self.remove_limit_btn = QPushButton("Remove Limit", self.control_card)
        self.remove_limit_btn.setObjectName("bwRemoveBtn")
        self.remove_limit_btn.clicked.connect(self.remove_selected_limit)
        ctrl_row.addWidget(self.remove_limit_btn)
        c_layout.addLayout(ctrl_row)

        opts_row = QHBoxLayout()
        opts_row.setSpacing(8)
        self.kill_sockets_checkbox = QCheckBox(
            "Reset active TCP sockets on apply",
            self.control_card,
        )
        self.kill_sockets_checkbox.setStyleSheet("color: #CBD5F5; font-size: 10.5px; background: transparent;")
        self.kill_sockets_checkbox.setChecked(True)
        opts_row.addWidget(self.kill_sockets_checkbox, 1)

        dur_lbl = QLabel("Duration:", self.control_card)
        dur_lbl.setStyleSheet("color: #CBD5F5; font-size: 10.5px; font-weight: 600; background: transparent;")
        opts_row.addWidget(dur_lbl)

        self.duration_combo = QComboBox(self.control_card)
        self.duration_combo.setObjectName("bwDurationCombo")
        for label, minutes in TIMER_PRESETS:
            self.duration_combo.addItem(label, minutes)
        self.duration_combo.setFixedWidth(96)
        opts_row.addWidget(self.duration_combo)
        c_layout.addLayout(opts_row)

        # Capability / last result line
        self.operation_result_label = QLabel(self._capability.reason, self.control_card)
        self.operation_result_label.setWordWrap(True)
        self.operation_result_label.setStyleSheet("color: #9FB3D9; font-size: 10.5px; background: transparent;")
        c_layout.addWidget(self.operation_result_label)

        self.layout.addWidget(self.control_card)
        self.control_card.setVisible(False)

    def setup_shortcuts(self):
        QShortcut(QKeySequence("Esc"), self, self.close)

    def _load_cached_policies(self):
        try:
            saved = self.bandwidth_service.get_all_policies()
        except Exception:
            saved = []
        self._policies_by_key = {canonical_identity_key(p.executable_path): p for p in saved}

    def sync_bandwidth_state(self):
        if self._closing or self._busy:
            return
        self._set_busy(True, "Probing Windows QoS & WinDivert capabilities and reconciling saved policies...")
        worker = _BandwidthSyncWorker(self.bandwidth_service, self.firewall_service)
        worker.completed.connect(self._on_sync_completed)
        self._sync_worker = worker
        worker.start()

    def _direction_label(self) -> str:
        label = getattr(self._capability, "direction_label", None)
        return label or BANDWIDTH_DIRECTION_LABEL

    def _update_capability_labels(self):
        label = self._direction_label()
        self.direction_badge.setText(f"{label} Only" if label == BANDWIDTH_DIRECTION_LABEL else label)
        inbound_ok = bool(getattr(self._capability, "inbound_supported", False))
        if hasattr(self, "direction_combo"):
            prev = self.direction_combo.currentData()
            self.direction_combo.blockSignals(True)
            self.direction_combo.clear()
            if inbound_ok:
                self.direction_combo.addItem("Both ↓↑", BANDWIDTH_DIRECTION_BOTH)
                self.direction_combo.addItem("Download ↓", BANDWIDTH_DIRECTION_INBOUND)
            self.direction_combo.addItem("Upload ↑", BANDWIDTH_DIRECTION_OUTBOUND)
            idx = self.direction_combo.findData(prev)
            if idx >= 0:
                self.direction_combo.setCurrentIndex(idx)
            self.direction_combo.blockSignals(False)

        if inbound_ok:
            self.disclaimer_label.setText(
                "Estimated usage above is separate from throttling. Limits use the elevated "
                "WinDivert engine across TCP & UDP/QUIC (unattributed flows fail open)."
            )
        else:
            self.disclaimer_label.setText(
                "Estimated usage above is separate from OS throttling. Download / inbound limiting "
                "requires the WinDivert driver; fallback uses Upload / Outbound Windows Policy QoS."
            )

    def _on_sync_completed(self, capability, policies, discovered, error_msg: str):
        if self._closing:
            return
        if capability is not None:
            self._capability = capability
        self._update_capability_labels()
        self._policies_by_key = {canonical_identity_key(p.executable_path): p for p in (policies or [])}
        self._discovered_apps = list(discovered or [])
        self._rebuild_selectable_apps()
        degraded = [p for p in self._policies_by_key.values() if p.state == BandwidthPolicyState.DEGRADED]
        if error_msg:
            self._set_busy(False, f"Capability check error: {error_msg}", is_error=True)
        elif degraded:
            reason = degraded[0].last_error or "Engine attribution incomplete; unattributed flows fail open."
            self._set_busy(False, f"Degraded enforcement: {reason}", is_error=True)
        else:
            self._set_busy(False, self._capability.reason, is_error=False)
        self._update_selected_app_details()

    def _set_busy(self, busy: bool, status_text: Optional[str] = None, is_error: bool = False):
        self._busy = busy
        self.refresh_apps_btn.setEnabled(not busy)
        if status_text is not None:
            color = "#FF8CA1" if is_error else ("#7DD3FC" if busy else "#9FB3D9")
            self.operation_result_label.setStyleSheet(f"color: {color}; font-size: 10.5px; background: transparent;")
            self.operation_result_label.setText(status_text)
        self._update_action_button_states()

    def _rebuild_selectable_apps(self):
        prev_selection_key = None
        idx = self.app_combo.currentIndex()
        if 0 <= idx < len(self._selectable_entries):
            prev_selection_key = self._selectable_entries[idx]["key"]

        # Map discovered apps by canonical key AND lowercase base name for resolving tracker rows
        discovered_by_key: Dict[str, ApplicationIdentity] = {}
        discovered_by_name: Dict[str, ApplicationIdentity] = {}
        for app_obj in self._discovered_apps:
            discovered_by_key[app_obj.identity_key] = app_obj
            norm_disp = (app_obj.display_name or "").strip().lower()
            if norm_disp and norm_disp not in discovered_by_name:
                discovered_by_name[norm_disp] = app_obj
            if app_obj.executable_path:
                stem = app_obj.executable_path.replace("\\", "/").split("/")[-1].lower()
                if stem not in discovered_by_name:
                    discovered_by_name[stem] = app_obj
                if stem.endswith(".exe"):
                    discovered_by_name.setdefault(stem[:-4], app_obj)

        merged: Dict[str, dict] = {}
        ordered_keys: List[str] = []

        # 1. Primary source: Data Usage rows (preserving usage bytes)
        for row in self._latest_usage_rows:
            app_name = str(row.get("app") or "Unknown")
            raw_exe = canonicalize_executable_path(row.get("executable_path"))
            if not raw_exe:
                matched = discovered_by_name.get(app_name.strip().lower())
                if matched is None and not app_name.lower().endswith(".exe"):
                    matched = discovered_by_name.get(f"{app_name.strip().lower()}.exe")
                if matched and matched.executable_path:
                    raw_exe = matched.executable_path

            key = canonical_identity_key(raw_exe, app_name)
            if key not in merged:
                merged[key] = {
                    "key": key,
                    "display_name": app_name,
                    "executable_path": raw_exe,
                    "bytes": int(row.get("bytes") or 0),
                    "has_usage": True,
                }
                ordered_keys.append(key)
            else:
                merged[key]["bytes"] += int(row.get("bytes") or 0)

        # 2. Secondary source: persisted policies not yet in today's/month's rows
        for pol in self._policies_by_key.values():
            key = canonical_identity_key(pol.executable_path)
            if key not in merged:
                merged[key] = {
                    "key": key,
                    "display_name": pol.display_name,
                    "executable_path": pol.executable_path,
                    "bytes": 0,
                    "has_usage": False,
                }
                ordered_keys.append(key)

        # 3. Tertiary source: discovered apps (including 0 B active/installed apps)
        for app_obj in self._discovered_apps:
            if not app_obj.is_resolvable or not app_obj.executable_path:
                continue
            key = app_obj.identity_key
            if key not in merged:
                merged[key] = {
                    "key": key,
                    "display_name": app_obj.display_name,
                    "executable_path": app_obj.executable_path,
                    "bytes": 0,
                    "has_usage": False,
                }
                ordered_keys.append(key)

        entries = [merged[k] for k in ordered_keys]
        self._selectable_entries = entries

        self.app_combo.blockSignals(True)
        self.app_combo.clear()
        for entry in entries:
            usage_tag = format_bytes(entry["bytes"]) if entry["has_usage"] else "0 B (no usage yet)"
            pol = self._policies_by_key.get(entry["key"])
            pol_tag = f" • Limit: {format_bandwidth_limit(pol.limit_kbps, pol.limit_value, pol.limit_unit)}" if pol else ""
            self.app_combo.addItem(f"{entry['display_name']} — {usage_tag}{pol_tag}")

        target_index = 0
        if prev_selection_key:
            for i, entry in enumerate(entries):
                if entry["key"] == prev_selection_key:
                    target_index = i
                    break
        if entries:
            self.app_combo.setCurrentIndex(target_index)
        self.app_combo.blockSignals(False)

    def _current_entry(self) -> Optional[dict]:
        idx = self.app_combo.currentIndex()
        if 0 <= idx < len(self._selectable_entries):
            return self._selectable_entries[idx]
        return None

    def _on_selected_app_changed(self, _idx: int):
        entry = self._current_entry()
        if entry:
            pol = self._policies_by_key.get(entry["key"])
            if pol:
                self.limit_input.setText(
                    f"{int(pol.limit_value)}" if float(pol.limit_value).is_integer() else f"{pol.limit_value}"
                )
                self.unit_combo.setCurrentText(pol.limit_unit)
                if hasattr(self, "direction_combo"):
                    d_idx = self.direction_combo.findData(getattr(pol, "direction", BANDWIDTH_DIRECTION_BOTH))
                    if d_idx >= 0:
                        self.direction_combo.setCurrentIndex(d_idx)
            elif not self.limit_input.text().strip():
                self.limit_input.setText("")
        self._update_selected_app_details()

    def _update_action_button_states(self):
        entry = self._current_entry()
        has_exe = bool(entry and entry.get("executable_path"))
        has_policy = bool(entry and entry["key"] in self._policies_by_key)
        can_enforce = bool(
            self._capability.supported
            and (self._capability.outbound_supported or self._capability.inbound_supported)
        )

        self.apply_limit_btn.setEnabled((not self._busy) and has_exe and can_enforce)
        self.remove_limit_btn.setEnabled((not self._busy) and has_exe and has_policy)

    def _update_selected_app_details(self):
        entry = self._current_entry()
        if not entry:
            self.selected_usage_label.setText("Est. usage: 0 B")
            self.selected_path_label.setStyleSheet("color: #8FA3C9; font-size: 10.5px; background: transparent;")
            self.selected_path_label.setText("Executable: No discoverable or tracked apps available")
            self.policy_status_badge.setText(BandwidthPolicyState.NONE.value)
            self.policy_status_badge.setStyleSheet(_policy_badge_style(BandwidthPolicyState.NONE))
            self.effective_limit_label.setText("Limit: None")
            self._update_action_button_states()
            return

        period = "today" if self.mode == "daily" else "this month"
        usage_str = format_bytes(entry["bytes"]) if entry["has_usage"] else "0 B"
        self.selected_usage_label.setText(f"Est. usage ({period}): {usage_str}")

        exe_path = entry.get("executable_path")
        if exe_path:
            short_path = exe_path if len(exe_path) <= 68 else f"...{exe_path[-65:]}"
            self.selected_path_label.setStyleSheet("color: #8FA3C9; font-size: 10.5px; background: transparent;")
            self.selected_path_label.setText(f"Executable: {short_path}")
            self.selected_path_label.setToolTip(exe_path)
        else:
            self.selected_path_label.setStyleSheet("color: #FBBF24; font-size: 10.5px; background: transparent;")
            self.selected_path_label.setText("Executable path unresolved — cannot apply OS policy by display name alone.")
            self.selected_path_label.setToolTip("")

        pol = self._policies_by_key.get(entry["key"])
        if pol is not None:
            state = pol.state
            self.policy_status_badge.setText(state.value)
            self.policy_status_badge.setStyleSheet(_policy_badge_style(state))
            rate_txt = format_bandwidth_limit(pol.limit_kbps, pol.limit_value, pol.limit_unit)
            self.effective_limit_label.setText(f"{self._direction_label()}: {rate_txt}")
        else:
            state = BandwidthPolicyState.UNSUPPORTED if not self._capability.supported else BandwidthPolicyState.NONE
            self.policy_status_badge.setText(state.value)
            self.policy_status_badge.setStyleSheet(_policy_badge_style(state))
            self.effective_limit_label.setText("Limit: None")

        self._update_action_button_states()

    def _set_bandwidth_panel_visible(self, visible: bool):
        show = bool(visible)
        self._bandwidth_panel_visible = show
        self.control_card.setVisible(show)
        target_height = 690 if show else 418
        self.setFixedSize(540, target_height)
        apply_rounded_mask(self, 0, 0, 540, target_height, radius=22)

    def show_bandwidth_panel(self):
        self._set_bandwidth_panel_visible(True)

    def hide_bandwidth_panel(self):
        self._selected_app_name = None
        self._set_bandwidth_panel_visible(False)
        self.refresh_display()

    def select_app_by_name(self, app_name: str):
        target = (app_name or "").strip().lower()
        for i, entry in enumerate(self._selectable_entries):
            if entry["display_name"].strip().lower() == target:
                self._selected_app_name = entry["display_name"]
                self.app_combo.setCurrentIndex(i)
                self.show_bandwidth_panel()
                return True
        return False

    def apply_selected_limit(self):
        if self._closing or self._busy:
            return
        entry = self._current_entry()
        if not entry or not entry.get("executable_path"):
            self._set_busy(False, "Cannot apply limit: selected application has no resolved executable path.", is_error=True)
            return
        if not self._capability.supported or not (
            self._capability.outbound_supported or self._capability.inbound_supported
        ):
            self._set_busy(False, self._capability.reason, is_error=True)
            return

        raw_val = self.limit_input.text().strip()
        try:
            numeric_val = float(raw_val)
        except ValueError:
            self._set_busy(False, "Enter a valid positive number for the bandwidth limit.", is_error=True)
            return

        unit = self.unit_combo.currentText()
        try:
            norm_val, norm_unit, limit_kbps, _bps = validate_bandwidth_limit(numeric_val, unit)
        except BandwidthValidationError as exc:
            self._set_busy(False, str(exc), is_error=True)
            return

        selected_dir = (
            self.direction_combo.currentData()
            if hasattr(self, "direction_combo")
            else ("both" if getattr(self._capability, "inbound_supported", False) else BANDWIDTH_DIRECTION_OUTBOUND)
        ) or BANDWIDTH_DIRECTION_OUTBOUND
        kill_conns = bool(
            self.kill_sockets_checkbox.isChecked() if hasattr(self, "kill_sockets_checkbox") else False
        )
        formatted = format_bandwidth_limit(limit_kbps, norm_val, norm_unit)
        direction_note = (
            f"Direction: {selected_dir}. "
            + (
                "Enforced via the elevated WinDivert engine."
                if getattr(self._capability, "inbound_supported", False)
                else "Download / inbound speed is NOT throttled."
            )
        )
        reply = QMessageBox.question(
            self,
            "Confirm Bandwidth Limit",
            f"Apply a {selected_dir} limit of {formatted} to:\n"
            f"{entry['display_name']}\n({entry['executable_path']})\n\n"
            f"{direction_note} Administrator approval may be requested.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            self._set_busy(False, "Bandwidth limit change cancelled.", is_error=False)
            return

        self._pending_duration_minutes = (
            int(self.duration_combo.currentData() or 0) if hasattr(self, "duration_combo") else 0
        )
        timer_suffix = f" for {self._pending_duration_minutes}m" if self._pending_duration_minutes > 0 else ""
        self._set_busy(True, f"Applying {formatted} ({selected_dir}){timer_suffix} policy to {entry['display_name']}...")
        worker = _BandwidthActionWorker(
            bw_service=self.bandwidth_service,
            action="apply",
            executable_path=entry["executable_path"],
            display_name=entry["display_name"],
            limit_value=norm_val,
            limit_unit=norm_unit,
            direction=selected_dir,
            kill_connections=kill_conns,
        )
        worker.completed.connect(self._on_action_completed)
        self._action_worker = worker
        worker.start()

    def remove_selected_limit(self):
        if self._closing or self._busy:
            return
        entry = self._current_entry()
        if not entry or not entry.get("executable_path"):
            self._set_busy(False, "No resolved executable selected to remove limit.", is_error=True)
            return

        self._set_busy(True, f"Removing SpeedView QoS limit for {entry['display_name']}...")
        worker = _BandwidthActionWorker(
            bw_service=self.bandwidth_service,
            action="remove",
            executable_path=entry["executable_path"],
            display_name=entry["display_name"],
        )
        worker.completed.connect(self._on_action_completed)
        self._action_worker = worker
        worker.start()

    def _on_action_completed(self, action: str, executable_path: str, policy, error_msg: str):
        if self._closing:
            return
        key = canonical_identity_key(executable_path)
        if error_msg:
            self._load_cached_policies()
            self._rebuild_selectable_apps()
            self._set_busy(False, f"Policy update failed: {error_msg}", is_error=True)
            self._update_selected_app_details()
            return

        if action == "apply" and policy is not None:
            self._policies_by_key[key] = policy
            if self.rule_timer_service is not None:
                self.rule_timer_service.set_timer(
                    "throttle",
                    executable_path,
                    policy.display_name,
                    self._pending_duration_minutes,
                )
            timer_note = f" (auto-clears in {self._pending_duration_minutes}m)" if self._pending_duration_minutes > 0 else ""
            self._pending_duration_minutes = 0
            self._rebuild_selectable_apps()
            rate_txt = format_bandwidth_limit(policy.limit_kbps, policy.limit_value, policy.limit_unit)
            if policy.state == BandwidthPolicyState.DEGRADED:
                self._set_busy(
                    False,
                    f"Degraded {self._direction_label()} limit for {policy.display_name} ({rate_txt}){timer_note}: "
                    f"{policy.last_error or 'unattributed flows fail open.'}",
                    is_error=True,
                )
            else:
                self._set_busy(
                    False,
                    f"Active {self._direction_label()} limit verified for {policy.display_name}: {rate_txt}{timer_note}.",
                    is_error=False,
                )
        elif action == "remove":
            self._policies_by_key.pop(key, None)
            if self.rule_timer_service is not None:
                self.rule_timer_service.cancel_timer("throttle", executable_path)
            self._rebuild_selectable_apps()
            self._set_busy(False, "Removed SpeedView QoS bandwidth limit cleanly.", is_error=False)
        else:
            self._set_busy(False, "Policy state updated.", is_error=False)
        self._update_selected_app_details()

    def _collect_live_rates_by_name(self) -> Dict[str, dict]:
        if self.accounting_service is None:
            return {}
        out: Dict[str, dict] = {}
        for info in self.accounting_service.get_live_rates().values():
            disp = str(info.get("display_name") or "").strip().lower()
            if disp:
                out[disp] = info
        return out

    def _filter_and_sort_rows(self, rows: List[dict], live_rates: Dict[str, dict]) -> List[dict]:
        query = self.search_input.text().strip().lower() if hasattr(self, "search_input") else ""
        filtered = [
            r for r in rows
            if not query
            or query in str(r.get("app") or "").lower()
            or query in str(r.get("executable_path") or "").lower()
        ]
        sort_key = self.sort_combo.currentData() if hasattr(self, "sort_combo") else "usage"
        if sort_key == "name":
            filtered.sort(key=lambda r: str(r.get("app") or "").lower())
        elif sort_key == "down":
            filtered.sort(
                key=lambda r: float((live_rates.get(str(r.get("app") or "").strip().lower()) or {}).get("down_bps", 0.0)),
                reverse=True,
            )
        elif sort_key == "up":
            filtered.sort(
                key=lambda r: float((live_rates.get(str(r.get("app") or "").strip().lower()) or {}).get("up_bps", 0.0)),
                reverse=True,
            )
        else:
            filtered.sort(key=lambda r: int(r.get("bytes", 0) or 0), reverse=True)
        return filtered

    def refresh_display(self):
        daily_total, daily_rows = self.tracker.get_daily_usage()
        monthly_total, monthly_rows = self.tracker.get_monthly_usage()
        rows = daily_rows if self.mode == "daily" else monthly_rows
        self._latest_usage_rows = list(rows)

        summary = DataUsageTracker.summarize_rows_accounting(rows)
        if hasattr(self, "accounting_badge"):
            self.accounting_badge.setText(summary["label"])
            if summary["exact"]:
                self.accounting_badge.setStyleSheet(
                    "background-color: #0D3B32; color: #2EE6A6; border: 1px solid #1D6E5C; "
                    "border-radius: 5px; padding: 1px 7px; font-size: 9.5px; font-weight: 700;"
                )
            else:
                self.accounting_badge.setStyleSheet(
                    "background-color: #3B2B10; color: #FBBF24; border: 1px solid #7C5A1B; "
                    "border-radius: 5px; padding: 1px 7px; font-size: 9.5px; font-weight: 700;"
                )

        live_rates = self._collect_live_rates_by_name()
        displayed_rows = self._filter_and_sort_rows(rows, live_rates)
        self._displayed_usage_rows = displayed_rows

        svg_content = update_data_usage_svg(
            DATA_USAGE_SVG_TEMPLATE,
            daily_total_str=format_bytes(daily_total),
            monthly_total_str=format_bytes(monthly_total),
            rows=displayed_rows,
            mode=self.mode,
            selected_app=self._selected_app_name if self._bandwidth_panel_visible else None,
            live_rates=live_rates,
            accounting_label=summary["label"],
        )
        try:
            self.svg_widget.load(QByteArray(svg_content.encode("utf-8")))
        except RuntimeError:
            pass

        self._rebuild_selectable_apps()
        self._update_selected_app_details()

    def handle_svg_mouse_press(self, event):
        if event.button() != Qt.LeftButton:
            return
        pos = event.pos()
        w = max(1, self.svg_widget.width())
        h = max(1, self.svg_widget.height())
        svg_x = pos.x() * (520.0 / w)
        svg_y = pos.y() * (480.0 / h)

        # Top-right close X (486, 26) r=11
        if (svg_x - 486) ** 2 + (svg_y - 26) ** 2 <= 169:
            self.close()
            event.accept()
            return

        # Bottom CLOSE button (185..335, 428..464)
        if 185 <= svg_x <= 335 and 428 <= svg_y <= 464:
            self.close()
            event.accept()
            return

        # DAILY tab (28..133, 130..160)
        if 28 <= svg_x <= 133 and 130 <= svg_y <= 160:
            self.mode = "daily"
            self.refresh_display()
            event.accept()
            return

        # MONTHLY tab (143..258, 130..160)
        if 143 <= svg_x <= 258 and 130 <= svg_y <= 160:
            self.mode = "monthly"
            self.refresh_display()
            event.accept()
            return

        # RESET button (392..492, 130..160) -> requires user confirmation
        if 392 <= svg_x <= 492 and 130 <= svg_y <= 160:
            reply = QMessageBox.question(
                self,
                "Reset Data Usage",
                "Clear all recorded estimated data usage history?\n\nThis action cannot be undone.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                self.tracker.clear_usage()
                self.refresh_display()
            event.accept()
            return

        # Clicking an app row inside the SVG usage table reveals bandwidth controls for that app
        rows_for_hit = self._displayed_usage_rows or self._latest_usage_rows
        if 34 <= svg_x <= 486 and 208 <= svg_y <= 411 and rows_for_hit:
            row_idx = int((svg_y - 208) // 29)
            if 0 <= row_idx < len(rows_for_hit[:7]):
                clicked_app = rows_for_hit[row_idx].get("app", "")
                self._selected_app_name = clicked_app
                self.select_app_by_name(clicked_app)
                self.show_bandwidth_panel()
                self.refresh_display()
                event.accept()
                return

        # Drag window anywhere else
        self.dragging = True
        self.drag_start_position = event.globalPos() - self.frameGeometry().topLeft()
        event.accept()

    def mouseMoveEvent(self, event):
        if self.dragging and event.buttons() & Qt.LeftButton:
            self.move(event.globalPos() - self.drag_start_position)
            event.accept()

    def mouseReleaseEvent(self, event):
        if self.dragging:
            save_window_position(self, self.settings, "data_usage", persist=True)
        self.dragging = False
        event.accept()

    def showEvent(self, event):
        if not self.refresh_timer.isActive():
            self.refresh_timer.start(2000)
        self.refresh_display()
        super().showEvent(event)

    def closeEvent(self, event):
        self._closing = True
        self.refresh_timer.stop()
        save_window_position(self, self.settings, "data_usage", persist=True)
        for worker in (self._sync_worker, self._action_worker):
            if worker is not None and worker.isRunning():
                worker.wait(2500)
        self.closed.emit()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    dlg = DataUsageDialog()
    dlg.show()
    sys.exit(app.exec_())
