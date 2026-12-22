import json
import logging
import math
import os
import tempfile
import time
import psutil

from speedview.config.config import (
    CONFIG_DIR,
    CONFIG_FILE,
    DEFAULT_AUTO_UPDATE,
    DEFAULT_CLOSE_TO_TRAY,
    DEFAULT_ENABLE_NOTIFICATIONS,
    DEFAULT_MAX_SPEED,
    DEFAULT_MAX_UPLOAD,
    DEFAULT_MINIMIZE_TO_TRAY,
    DEFAULT_NOTIFICATION_THRESHOLD,
    DEFAULT_SHOW_UPLOAD_SPEED,
    DEFAULT_SPEED_UNIT,
    DEFAULT_START_MINIMIZED,
    DEFAULT_START_ON_STARTUP,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_UPDATE_URL,
)
from speedview.update.updater import UntrustedOriginError, validate_update_url


logger = logging.getLogger(__name__)

CURRENT_SETTINGS_VERSION = 2
VALID_SPEED_UNITS = ("Mbps", "MB/s", "Kbps")
VALID_QUICK_PROFILES = ("Normal", "Gaming", "Streaming", "Metered")
ALLOWED_WINDOW_POSITION_KEYS = ("main", "floating", "firewall", "data_usage", "settings", "test_network")


class SettingsError(Exception):
    """Base class for settings related errors."""


class ValidationError(SettingsError):
    """Error raised when settings validation fails."""


class SaveError(SettingsError):
    """Error raised when settings cannot be saved."""


class LoadError(SettingsError):
    """Error raised when settings cannot be loaded."""


def _is_real_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _coerce_bool(val, field_name, strict=False, default=False):
    if isinstance(val, bool):
        return val
    if strict:
        raise ValidationError(f"{field_name} must be a boolean.")
    return default


def _coerce_number(val, field_name, min_val, max_val, default, as_int=False, strict=False):
    if not _is_real_number(val):
        if strict:
            raise ValidationError(f"{field_name} must be a finite number.")
        return default
    num = float(val)
    if num < min_val or num > max_val:
        if strict:
            raise ValidationError(f"{field_name} must be between {min_val} and {max_val}.")
        return default
    return int(round(num)) if as_int else num


def _coerce_pair(val, field_name, min_item, max_item, strict=False, default=None):
    if val is None:
        return None
    if hasattr(val, "width") and hasattr(val, "height"):
        val = [val.width(), val.height()]
    elif hasattr(val, "x") and hasattr(val, "y"):
        val = [val.x(), val.y()]
    if (
        not isinstance(val, (list, tuple))
        or len(val) != 2
        or not all(_is_real_number(item) for item in val)
    ):
        if strict:
            raise ValidationError(f"{field_name} must be a 2-element numeric list or None.")
        return list(default) if default is not None else None
    a, b = int(round(float(val[0]))), int(round(float(val[1])))
    if a < min_item or a > max_item or b < min_item or b > max_item:
        if strict:
            raise ValidationError(f"{field_name} coordinates out of allowed range.")
        return [max(min_item, min(max_item, a)), max(min_item, min(max_item, b))]
    return [a, b]


class Settings:
    """Validated, schema-allowlisted, atomically persisted SpeedView configuration."""

    PERSISTED_KEYS = (
        "settings_version",
        "max_speed",
        "max_upload",
        "update_interval",
        "auto_select_interface",
        "selected_interface",
        "start_minimized",
        "start_on_startup",
        "minimize_to_tray",
        "close_to_tray",
        "show_upload_speed",
        "show_test_notifications",
        "speed_unit",
        "is_floating",
        "enable_notifications",
        "notification_threshold",
        "window_size",
        "window_position",
        "window_positions",
        "active_quick_profile",
        "auto_update",
        "last_update_check",
        "update_url",
    )

    def __init__(self, config_file=None, auto_load=True):
        self._config_file = config_file or CONFIG_FILE
        self.last_load_error = None
        self._set_defaults()
        if auto_load:
            self.load(strict=False)

    def _set_defaults(self):
        self.settings_version = CURRENT_SETTINGS_VERSION
        self.max_speed = DEFAULT_MAX_SPEED
        self.max_upload = DEFAULT_MAX_UPLOAD
        self.update_interval = DEFAULT_UPDATE_INTERVAL
        self.auto_select_interface = False
        self.selected_interface = self._get_default_interface()

        self.start_minimized = DEFAULT_START_MINIMIZED
        self.start_on_startup = DEFAULT_START_ON_STARTUP
        self.minimize_to_tray = DEFAULT_MINIMIZE_TO_TRAY
        self.close_to_tray = DEFAULT_CLOSE_TO_TRAY
        self.show_upload_speed = DEFAULT_SHOW_UPLOAD_SPEED
        self.speed_unit = DEFAULT_SPEED_UNIT
        self.is_floating = False
        self.show_test_notifications = True

        self.enable_notifications = DEFAULT_ENABLE_NOTIFICATIONS
        self.notification_threshold = DEFAULT_NOTIFICATION_THRESHOLD

        self.window_size = None
        self.window_position = None
        self.window_positions = {}
        self.active_quick_profile = "Normal"

        self.auto_update = DEFAULT_AUTO_UPDATE
        self.last_update_check = 0.0
        self.update_url = DEFAULT_UPDATE_URL

    def _get_default_interface(self):
        """Get the best active non-loopback network interface via route/gateway evidence, then interface type."""
        try:
            stats = psutil.net_if_stats()
        except Exception as e:
            logger.debug("Error inspecting network interfaces: %s", e)
            return None

        # Prefer active non-loopback Wi-Fi interfaces
        for interface, stat in stats.items():
            flags = (getattr(stat, "flags", "") or "").lower()
            if stat.isup and "loopback" not in flags and interface != "lo":
                low = interface.lower()
                if "wi-fi" in low or "wlan" in low or low.startswith("wl"):
                    return interface
        # Next prefer physical Ethernet interfaces
        for interface, stat in stats.items():
            flags = (getattr(stat, "flags", "") or "").lower()
            if stat.isup and "loopback" not in flags and interface != "lo":
                if not any(x in interface.lower() for x in ("vethernet", "vmware", "virtual", "docker", "virbr")):
                    return interface
        # Next any active non-loopback interface
        for interface, stat in stats.items():
            flags = (getattr(stat, "flags", "") or "").lower()
            if stat.isup and "loopback" not in flags and interface != "lo":
                return interface
        return None

    @staticmethod
    def _migrate_raw_data(raw):
        """Migrate older persisted config dictionaries to CURRENT_SETTINGS_VERSION."""
        migrated = dict(raw)
        ver = migrated.get("settings_version", 1)
        if not isinstance(ver, int) or isinstance(ver, bool):
            ver = 1

        if ver < 2:
            # Normalize legacy keys or placeholder URLs cleanly during v1 -> v2 migration
            url = migrated.get("update_url")
            if isinstance(url, str) and "yourusername" in url:
                migrated["update_url"] = DEFAULT_UPDATE_URL
            unit = migrated.get("speed_unit")
            if isinstance(unit, str):
                unit_map = {"mbps": "Mbps", "mb/s": "MB/s", "kbps": "Kbps"}
                migrated["speed_unit"] = unit_map.get(unit.strip().lower(), unit)
            migrated["settings_version"] = CURRENT_SETTINGS_VERSION
        return migrated

    def _apply_from_dict(self, raw_data, strict=False):
        if not isinstance(raw_data, dict):
            raise LoadError("Configuration root must be a JSON object.")

        migrated = self._migrate_raw_data(raw_data)

        unknown_keys = [k for k in migrated.keys() if k not in self.PERSISTED_KEYS]
        if unknown_keys:
            logger.warning("Ignoring unknown configuration key(s): %s", ", ".join(unknown_keys))

        filtered = {k: migrated[k] for k in self.PERSISTED_KEYS if k in migrated}
        # Only assign allowlisted attributes — never arbitrary keys that could shadow methods or internals
        for key, value in filtered.items():
            object.__setattr__(self, key, value)

        self.validate_settings(strict=strict)

        if self.auto_select_interface:
            self.selected_interface = self._get_default_interface()

    def load(self, strict=False):
        """Load and validate settings from canonical configuration file."""
        self.last_load_error = None
        if not os.path.exists(self._config_file):
            return
        try:
            with open(self._config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._apply_from_dict(data, strict=strict)
        except Exception as exc:
            self.last_load_error = str(exc)
            logger.warning("Error loading settings from %s (%s); using clean defaults.", self._config_file, exc)
            self._set_defaults()
            if strict:
                if isinstance(exc, SettingsError):
                    raise
                raise LoadError(f"Failed to load settings: {exc}") from exc

    def to_dict(self):
        """Serialize only allowlisted configuration keys."""
        return {
            "settings_version": int(self.settings_version),
            "max_speed": float(self.max_speed) if not float(self.max_speed).is_integer() else int(self.max_speed),
            "max_upload": float(self.max_upload) if not float(self.max_upload).is_integer() else int(self.max_upload),
            "update_interval": float(self.update_interval),
            "auto_select_interface": bool(self.auto_select_interface),
            "selected_interface": self.selected_interface,
            "start_minimized": bool(self.start_minimized),
            "start_on_startup": bool(self.start_on_startup),
            "minimize_to_tray": bool(self.minimize_to_tray),
            "close_to_tray": bool(self.close_to_tray),
            "show_upload_speed": bool(self.show_upload_speed),
            "show_test_notifications": bool(self.show_test_notifications),
            "speed_unit": self.speed_unit,
            "is_floating": bool(self.is_floating),
            "enable_notifications": bool(self.enable_notifications),
            "notification_threshold": int(self.notification_threshold),
            "window_size": self._serialize_qt_geometry(self.window_size),
            "window_position": self._serialize_qt_geometry(self.window_position),
            "window_positions": {
                str(k): self._serialize_qt_geometry(v)
                for k, v in (self.window_positions or {}).items()
                if k in ALLOWED_WINDOW_POSITION_KEYS and v is not None
            },
            "active_quick_profile": str(self.active_quick_profile or "Normal"),
            "auto_update": bool(self.auto_update),
            "last_update_check": float(self.last_update_check or 0.0),
            "update_url": self.update_url,
        }

    @staticmethod
    def _serialize_qt_geometry(val):
        if val is None:
            return None
        if hasattr(val, "width") and hasattr(val, "height"):
            return [int(val.width()), int(val.height())]
        if hasattr(val, "x") and hasattr(val, "y"):
            return [int(val.x()), int(val.y())]
        return list(val)

    def save(self):
        """Validate strictly and persist settings atomically via temp file + fsync + os.replace."""
        tmp_path = None
        try:
            self.validate_settings(strict=True)
            data = self.to_dict()

            config_dir = os.path.dirname(os.path.abspath(self._config_file))
            os.makedirs(config_dir, exist_ok=True)

            fd, tmp_path = tempfile.mkstemp(dir=config_dir, prefix=".settings_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4)
                f.flush()
                os.fsync(f.fileno())

            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass

            os.replace(tmp_path, self._config_file)
            tmp_path = None
            return True
        except ValidationError:
            raise
        except Exception as exc:
            if isinstance(exc, SaveError):
                raise
            raise SaveError(f"Failed to save settings: {exc}") from exc
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def restore_defaults(self):
        """Reset all settings to default values cleanly."""
        self._set_defaults()

    def validate_settings(self, strict=False):
        """Validate schema types, numeric bounds, enums, and trusted HTTPS update URL."""
        if not isinstance(self.settings_version, int) or isinstance(self.settings_version, bool) or self.settings_version < 1:
            if strict:
                raise ValidationError("settings_version must be a positive integer.")
            self.settings_version = CURRENT_SETTINGS_VERSION

        self.max_speed = _coerce_number(self.max_speed, "max_speed", 1, 100000, DEFAULT_MAX_SPEED, strict=strict)
        self.max_upload = _coerce_number(self.max_upload, "max_upload", 1, 100000, DEFAULT_MAX_UPLOAD, strict=strict)
        self.update_interval = float(
            _coerce_number(self.update_interval, "update_interval", 0.1, 60.0, DEFAULT_UPDATE_INTERVAL, strict=strict)
        )
        self.notification_threshold = _coerce_number(
            self.notification_threshold,
            "notification_threshold",
            1,
            100000,
            DEFAULT_NOTIFICATION_THRESHOLD,
            as_int=True,
            strict=strict,
        )
        self.last_update_check = float(
            _coerce_number(self.last_update_check or 0.0, "last_update_check", 0.0, 1e12, 0.0, strict=strict)
        )

        self.auto_select_interface = _coerce_bool(self.auto_select_interface, "auto_select_interface", strict=strict, default=False)
        self.start_minimized = _coerce_bool(self.start_minimized, "start_minimized", strict=strict, default=DEFAULT_START_MINIMIZED)
        self.start_on_startup = _coerce_bool(self.start_on_startup, "start_on_startup", strict=strict, default=DEFAULT_START_ON_STARTUP)
        self.minimize_to_tray = _coerce_bool(self.minimize_to_tray, "minimize_to_tray", strict=strict, default=DEFAULT_MINIMIZE_TO_TRAY)
        self.close_to_tray = _coerce_bool(self.close_to_tray, "close_to_tray", strict=strict, default=DEFAULT_CLOSE_TO_TRAY)
        self.show_upload_speed = _coerce_bool(self.show_upload_speed, "show_upload_speed", strict=strict, default=DEFAULT_SHOW_UPLOAD_SPEED)
        self.is_floating = _coerce_bool(self.is_floating, "is_floating", strict=strict, default=False)
        self.show_test_notifications = _coerce_bool(self.show_test_notifications, "show_test_notifications", strict=strict, default=True)
        self.enable_notifications = _coerce_bool(self.enable_notifications, "enable_notifications", strict=strict, default=DEFAULT_ENABLE_NOTIFICATIONS)
        self.auto_update = _coerce_bool(self.auto_update, "auto_update", strict=strict, default=DEFAULT_AUTO_UPDATE)

        if self.speed_unit not in VALID_SPEED_UNITS:
            if strict:
                raise ValidationError(f"speed_unit must be one of {VALID_SPEED_UNITS}.")
            self.speed_unit = DEFAULT_SPEED_UNIT

        if self.selected_interface is not None and (
            not isinstance(self.selected_interface, str) or not self.selected_interface.strip()
        ):
            if strict:
                raise ValidationError("selected_interface must be a non-empty string or None.")
            self.selected_interface = self._get_default_interface()

        self.window_size = _coerce_pair(
            self.window_size, "window_size", 200, 3840, strict=strict, default=[260, 320]
        )
        self.window_position = _coerce_pair(
            self.window_position, "window_position", -4000, 4000, strict=strict, default=[100, 100]
        )
        if self.window_positions is None:
            self.window_positions = {}
        elif not isinstance(self.window_positions, dict):
            if strict:
                raise ValidationError("window_positions must be a mapping of window keys to [x, y] coordinates.")
            self.window_positions = {}
        else:
            cleaned_positions = {}
            for w_key, w_pos in self.window_positions.items():
                if w_key not in ALLOWED_WINDOW_POSITION_KEYS:
                    if strict:
                        raise ValidationError(f"Unsupported window_positions key: {w_key}")
                    continue
                coerced = _coerce_pair(
                    w_pos, f"window_positions.{w_key}", -4000, 8000, strict=strict, default=None
                )
                if coerced is not None:
                    cleaned_positions[str(w_key)] = coerced
            self.window_positions = cleaned_positions

        if self.active_quick_profile not in VALID_QUICK_PROFILES:
            if strict:
                raise ValidationError(f"active_quick_profile must be one of {VALID_QUICK_PROFILES}.")
            self.active_quick_profile = "Normal"

        if not self.update_url:
            self.update_url = DEFAULT_UPDATE_URL
        try:
            self.update_url = validate_update_url(self.update_url, allow_insecure_http=False)
        except UntrustedOriginError as exc:
            if strict:
                raise ValidationError(str(exc)) from exc
            self.update_url = DEFAULT_UPDATE_URL

        if self.auto_select_interface:
            self.selected_interface = self._get_default_interface()

    def backup_settings(self, backup_dir=None):
        """Write an allowlisted, atomic backup of persisted settings."""
        try:
            target_dir = backup_dir or CONFIG_DIR
            os.makedirs(target_dir, exist_ok=True)
            timestamp = time.strftime("%Y%m%d-%H%M%S")
            backup_path = os.path.join(target_dir, f"settings_backup_{timestamp}.json")
            data = self.to_dict()
            fd, tmp_path = tempfile.mkstemp(dir=target_dir, prefix=".backup_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, backup_path)
            return backup_path
        except Exception as exc:
            raise SaveError(f"Failed to backup settings: {exc}") from exc

    def restore_from_backup(self, backup_path):
        """Restore settings from a validated backup JSON file."""
        try:
            with open(backup_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._apply_from_dict(data, strict=True)
            self.save()
        except Exception as exc:
            if isinstance(exc, SettingsError):
                raise
            raise LoadError(f"Failed to restore settings: {exc}") from exc
