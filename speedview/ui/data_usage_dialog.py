import sys
from typing import Dict, List, Optional

from PyQt5.QtCore import QByteArray, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QKeySequence
from PyQt5.QtSvg import QSvgWidget
from PyQt5.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QShortcut,
    QVBoxLayout,
    QWidget,
)

from speedview.models.bandwidth_policy import BandwidthPolicy
from speedview.models.data_usage import DataUsageTracker, format_bytes
from speedview.models.firewall_app import (
    ApplicationIdentity,
    canonical_identity_key,
    canonicalize_executable_path,
)
from speedview.platform.windows.process_byte_accounting import ProcessByteAccountingService
from speedview.services.bandwidth_limit_service import BandwidthCapability, BandwidthLimitService
from speedview.services.firewall_service import FirewallService
from speedview.services.rule_timer_service import RuleTimerService
from speedview.ui.app_bandwidth_limit_dialog import AppBandwidthLimitDialog
from speedview.ui.resources.svg_templates import DATA_USAGE_SVG_TEMPLATE
from speedview.ui.window_geometry import restore_window_position, save_window_position
from speedview.utils.icon_utils import get_app_icon
from speedview.utils.svg_utils import apply_rounded_mask, update_data_usage_svg


DATA_USAGE_QSS = """
QWidget#dataUsageRoot {
    background-color: #0B1220;
    border: 1.5px solid #223447;
    border-radius: 22px;
    color: #F2F6FF;
    font-family: Inter, 'SF Pro Display', 'Segoe UI', Roboto, Arial, sans-serif;
}
QComboBox, QLineEdit {
    background-color: #080E1A;
    color: #F2F6FF;
    border: 1px solid #243656;
    border-radius: 7px;
    padding: 4px 8px;
    font-size: 11px;
}
QComboBox:focus, QLineEdit:focus {
    border-color: #22D3EE;
}
QComboBox QAbstractItemView {
    background-color: #0E1628;
    color: #F2F6FF;
    selection-background-color: #1E3A5F;
}
"""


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


class DataUsageDialog(QWidget):
    """Compact Data Usage window. Clicking an app opens a separate simple speed-limit dialog."""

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

        self._capability = BandwidthCapability(
            supported=False,
            outbound_supported=False,
            inbound_supported=False,
            requires_elevation=True,
            reason="Checking speed-limit support on this computer...",
        )
        self._policies_by_key: Dict[str, BandwidthPolicy] = {}
        self._discovered_apps: List[ApplicationIdentity] = []
        self._latest_usage_rows: List[dict] = []
        self._displayed_usage_rows: List[dict] = []
        self._selected_app_name: Optional[str] = None
        self._limit_dialog: Optional[AppBandwidthLimitDialog] = None
        self._sync_worker: Optional[_BandwidthSyncWorker] = None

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
        self.setWindowTitle("SpeedView - Data Usage")
        self.setWindowIcon(get_app_icon())
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setFixedSize(540, 418)
        apply_rounded_mask(self, 0, 0, 540, 418, radius=22)
        self.setStyleSheet(DATA_USAGE_QSS)

        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(10, 6, 10, 8)
        self.layout.setSpacing(4)

        self.svg_widget = QSvgWidget(self)
        self.svg_widget.setFixedSize(520, 352)
        self.svg_widget.setStyleSheet("background: transparent;")
        self.layout.addWidget(self.svg_widget, 0, Qt.AlignHCenter)
        self.svg_widget.mousePressEvent = self.handle_svg_mouse_press

        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(6, 0, 6, 0)
        toolbar.setSpacing(6)

        self.search_input = QLineEdit(self)
        self.search_input.setObjectName("usageSearchInput")
        self.search_input.setPlaceholderText("Search apps...")
        self.search_input.setFixedHeight(25)
        self.search_input.textChanged.connect(self.refresh_display)
        toolbar.addWidget(self.search_input, 1)

        self.sort_combo = QComboBox(self)
        self.sort_combo.setObjectName("usageSortCombo")
        self.sort_combo.setFixedHeight(25)
        self.sort_combo.addItem("Most Data", "usage")
        self.sort_combo.addItem("Fastest Download", "down")
        self.sort_combo.addItem("Fastest Upload", "up")
        self.sort_combo.addItem("Name", "name")
        self.sort_combo.currentIndexChanged.connect(self.refresh_display)
        toolbar.addWidget(self.sort_combo)

        self.accounting_badge = QLabel("Estimated", self)
        self.accounting_badge.setFixedHeight(23)
        self.accounting_badge.setStyleSheet(
            "background-color: #3B2B10; color: #FBBF24; border: 1px solid #7C5A1B; "
            "border-radius: 5px; padding: 1px 7px; font-size: 9.5px; font-weight: 700;"
        )
        toolbar.addWidget(self.accounting_badge)
        self.layout.addLayout(toolbar)

        self.hint_label = QLabel("Click any app above to set or remove its speed limit.", self)
        self.hint_label.setAlignment(Qt.AlignCenter)
        self.hint_label.setStyleSheet("color: #6B7A9E; font-size: 10px; background: transparent;")
        self.layout.addWidget(self.hint_label)

    def setup_shortcuts(self):
        QShortcut(QKeySequence("Esc"), self, self.close)

    def _load_cached_policies(self):
        try:
            saved = self.bandwidth_service.get_all_policies()
        except Exception:
            saved = []
        self._policies_by_key = {canonical_identity_key(p.executable_path): p for p in saved}

    def sync_bandwidth_state(self):
        if self._closing or (self._sync_worker is not None and self._sync_worker.isRunning()):
            return
        worker = _BandwidthSyncWorker(self.bandwidth_service, self.firewall_service)
        worker.completed.connect(self._on_sync_completed)
        self._sync_worker = worker
        worker.start()

    def _on_sync_completed(self, capability, policies, discovered, _error_msg: str):
        if self._closing:
            return
        if capability is not None:
            self._capability = capability
        self._policies_by_key = {canonical_identity_key(p.executable_path): p for p in (policies or [])}
        self._discovered_apps = list(discovered or [])

    def _resolve_app_entry(self, app_name: str) -> dict:
        target = str(app_name or "").strip()
        target_low = target.lower()

        discovered_by_name: Dict[str, ApplicationIdentity] = {}
        for app_obj in self._discovered_apps:
            norm_disp = (app_obj.display_name or "").strip().lower()
            if norm_disp and norm_disp not in discovered_by_name:
                discovered_by_name[norm_disp] = app_obj
            if app_obj.executable_path:
                stem = app_obj.executable_path.replace("\\", "/").split("/")[-1].lower()
                discovered_by_name.setdefault(stem, app_obj)
                if stem.endswith(".exe"):
                    discovered_by_name.setdefault(stem[:-4], app_obj)

        for row in self._latest_usage_rows:
            row_name = str(row.get("app") or "").strip()
            if row_name.lower() == target_low:
                raw_exe = canonicalize_executable_path(row.get("executable_path"))
                if not raw_exe:
                    matched = discovered_by_name.get(target_low) or discovered_by_name.get(f"{target_low}.exe")
                    if matched and matched.executable_path:
                        raw_exe = matched.executable_path
                return {
                    "key": canonical_identity_key(raw_exe, row_name),
                    "display_name": row_name or target,
                    "executable_path": raw_exe,
                    "bytes": int(row.get("bytes") or 0),
                }

        for pol in self._policies_by_key.values():
            if (pol.display_name or "").strip().lower() == target_low:
                return {
                    "key": canonical_identity_key(pol.executable_path),
                    "display_name": pol.display_name,
                    "executable_path": pol.executable_path,
                    "bytes": 0,
                }

        matched = discovered_by_name.get(target_low) or discovered_by_name.get(f"{target_low}.exe")
        if matched:
            return {
                "key": matched.identity_key,
                "display_name": matched.display_name,
                "executable_path": matched.executable_path,
                "bytes": 0,
            }

        return {
            "key": canonical_identity_key(None, target),
            "display_name": target or "App",
            "executable_path": None,
            "bytes": 0,
        }

    def open_limit_dialog(self, app_name: str, modal: bool = True) -> AppBandwidthLimitDialog:
        """Open the separate simple speed-limit dialog for the selected app."""
        entry = self._resolve_app_entry(app_name)
        self._selected_app_name = entry["display_name"]
        existing_policy = self._policies_by_key.get(entry["key"])
        period = "today" if self.mode == "daily" else "this month"

        if self._limit_dialog is not None:
            try:
                self._limit_dialog.close()
                self._limit_dialog.deleteLater()
            except RuntimeError:
                pass
            self._limit_dialog = None

        dlg = AppBandwidthLimitDialog(
            app_name=entry["display_name"],
            executable_path=entry.get("executable_path"),
            bandwidth_service=self.bandwidth_service,
            capability=self._capability,
            existing_policy=existing_policy,
            usage_bytes=entry.get("bytes", 0),
            period_label=period,
            rule_timer_service=self.rule_timer_service,
            parent=self,
        )
        dlg.policy_changed.connect(self._on_limit_dialog_changed)
        dlg.finished.connect(self._on_limit_dialog_closed)
        self._limit_dialog = dlg
        self.refresh_display()
        if modal:
            dlg.setModal(True)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        else:
            dlg.show()
        return dlg

    def _on_limit_dialog_changed(self, action: str, executable_path: str, policy):
        key = canonical_identity_key(executable_path)
        if action == "apply" and policy is not None:
            self._policies_by_key[key] = policy
        elif action == "remove":
            self._policies_by_key.pop(key, None)
        self.refresh_display()

    def _on_limit_dialog_closed(self, _result=0):
        self._selected_app_name = None
        self.refresh_display()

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
            selected_app=self._selected_app_name,
            live_rates=live_rates,
            accounting_label=summary["label"],
        )
        try:
            self.svg_widget.load(QByteArray(svg_content.encode("utf-8")))
        except RuntimeError:
            pass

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

        # Clicking an app row opens the separate simple speed-limit dialog
        rows_for_hit = self._displayed_usage_rows or self._latest_usage_rows
        if 34 <= svg_x <= 486 and 208 <= svg_y <= 411 and rows_for_hit:
            row_idx = int((svg_y - 208) // 29)
            if 0 <= row_idx < len(rows_for_hit[:7]):
                clicked_app = rows_for_hit[row_idx].get("app", "")
                self.open_limit_dialog(clicked_app)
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
        if self._limit_dialog is not None:
            try:
                self._limit_dialog.close()
                self._limit_dialog.deleteLater()
            except RuntimeError:
                pass
            self._limit_dialog = None
        if self._sync_worker is not None:
            try:
                self._sync_worker.completed.disconnect(self._on_sync_completed)
            except (TypeError, RuntimeError):
                pass
            if self._sync_worker.isRunning():
                self._sync_worker.wait(2500)
        self.closed.emit()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    dlg = DataUsageDialog()
    dlg.show()
    sys.exit(app.exec_())
