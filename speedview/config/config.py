# Application-wide constants
import os


APP_NAME = "Network Speed Meter"
APP_VERSION = "1.0.10"

APP_FEATURES = [
    "Frameless translucent SVG speedometer with Download/Upload scale and gear Settings button",
    "Real-time TCP connect latency badge (ms, port 53) displayed alongside the main gauge",
    "Transparent corner Float pill (136x40) displaying live signal strength and speed",
    "Route-aware interface detection (Ethernet, Wi-Fi SSID/band, Virtual, Loopback, link speed, IPv4/IPv6)",
    "Live HTTP file streaming speed test with speedtest-cli and fast-cli fallbacks and partial-result reporting",
    "Estimated socket-weighted per-app SQLite Data Usage tracker (App | Data | Date) with Daily & Monthly reports",
    "Background system tray daemon, OS autostart (Windows/Linux/macOS), and configurable close-to-tray Float workflow",
    "Signed SHA-256 GitHub Releases auto-updater with staged transactional replacement & rollback",
]

CURRENT_CHANGELOG = [
    "Hardened temporary-file handling, installer permissions, and Windows QoS query construction (v1.0.10)",
    "Added Program Files onedir packaging, Inno Setup 6 Windows Installer/Uninstaller (SpeedView-Installer-x64.exe) & PyQt5 Setup Wizard",
    "Bundled application icon across all dialogs, Windows installer, and Desktop/Start Menu shortcuts",
    "Added 3-day GitHub Releases background auto-updater with temp .zip staging and Python subprocess swap-and-restart",
    "Updated About and Updater widgets to display all released version changelogs and features",
    "Added real-time TCP Ping / Latency indicator (#pingBadge) next to the speed gauge",
]

RELEASE_HISTORY = [
    {
        "version": "1.0.10",
        "date": "2026-12-06",
        "title": "Security Hardening & Cross-Platform Reliability",
        "features": [
            "Safer platform-native temporary paths for Linux display runtime files",
            "Owner-only permissions for generated shortcuts and temporary uninstall helpers",
            "Fixed constant WQL query for Windows QoS policy discovery",
        ],
        "changes": [
            "Replaced hard-coded /tmp paths with the platform temporary directory",
            "Restricted generated executable helper permissions to the owner",
            "Removed dynamic interpolation from the trusted QoS WQL query",
            "Updated cryptography dependency to a patched release range",
        ],
    },
    {
        "version": "1.0.9",
        "date": "2026-11-28",
        "title": "Inno Setup Installer, Setup Wizard & Live GitHub Version Sync",
        "features": [
            "Inno Setup 6 Windows Installer (SpeedView-Installer-x64.exe) installing to Program Files\\SpeedView",
            "PyQt5 GUI Setup/Uninstaller (SpeedView-Setup.exe / SpeedView-linux-x64-Setup) with Desktop shortcut creation",
            "Live GitHub Releases sync in About and Updater widgets with full multi-version changelogs",
        ],
        "changes": list(CURRENT_CHANGELOG),
    },
    {
        "version": "1.0.7",
        "date": "2026-11-28",
        "title": "Cross-Platform Packaging & macOS App Bundle Fixes",
        "features": [
            "Native macOS .icns app icon generation and onedir cross-platform release archives",
        ],
        "changes": [
            "Fixed macOS PyInstaller icon format handling by bundling speedview.icns and Pillow",
            "Switched Windows/Linux release builds to onedir .zip packages for in-place updates",
        ],
    },
    {
        "version": "1.0.6",
        "date": "2026-11-28",
        "title": "Cross-Platform Startup Registration",
        "features": [
            "Consistent XDG autostart, macOS LaunchAgents, and Windows Run registry startup management",
        ],
        "changes": [
            "Fixed cross-platform startup registration verification across Linux, macOS, and Windows",
        ],
    },
    {
        "version": "1.0.0",
        "date": "2025-04-24",
        "title": "Cross-Platform Auto-Updater, GUI Installer & Live Ping",
        "features": [
            "Real-time Ping / Latency badge next to the main speedometer gauge",
            "Transparent compact corner Float widget (136x40) with live signal bars and speed",
            "Bundled app icon (ICO/PNG/SVG/ICNS), Desktop shortcut creator & GUI Setup wizard",
            "3-day rate-limited GitHub Releases background auto-updater with Python subprocess file replacement & restart",
        ],
        "changes": [
            "Added real-time TCP Ping / Latency indicator (#pingBadge) next to the speed gauge",
            "Rescaled compact transparent corner Float widget (signal + speed only), added gear icon Settings trigger, and redesigned Settings dark theme",
            "Unified close-to-Float and minimize-to-tray background lifecycle plus OS Start on Startup registration",
        ],
    },
    {
        "version": "0.9.0",
        "date": "2026-11-15",
        "title": "Live File Speed Testing & SQLite Data Usage",
        "features": [
            "Real-time HTTP file streaming download & chunked upload speed test (measure_file_speed)",
            "Per-application SQLite Data Usage tracker (App | Data | Date) with Daily & Monthly reports",
            "System tray dynamic speed badge icon with live network tooltip sync",
        ],
        "changes": [
            "Added speedtest-cli and fast-cli fallbacks for network speed testing",
            "Built frameless SVG dialogs for Network Speed Test and Data Usage views",
            "Implemented structured Ethernet, Wi-Fi (SSID, band, signal %), Virtual, and Loopback interface detection",
        ],
    },
    {
        "version": "0.8.0",
        "date": "2026-11-01",
        "title": "Frameless SVG Speedometer & Floating Mode",
        "features": [
            "Translucent frameless SVG main speedometer card with gradient gauge arc",
            "Switchable Download/Upload gauge mode and Mbps, MB/s, Kbps units",
            "Persistent JSON settings and desktop high-speed threshold notifications",
        ],
        "changes": [
            "Implemented in-memory SVG rendering to eliminate disk temp-file flicker",
            "Added keyboard shortcuts (Ctrl+S, Ctrl+T, Ctrl+F, Ctrl+U, Esc)",
        ],
    },
]

# Default settings
DEFAULT_MAX_SPEED = 100
DEFAULT_MAX_UPLOAD = 50  # Added default max upload speed
DEFAULT_UPDATE_INTERVAL = 1.0
DEFAULT_START_MINIMIZED = False
DEFAULT_START_ON_STARTUP = False
DEFAULT_MINIMIZE_TO_TRAY = True
DEFAULT_SHOW_UPLOAD_SPEED = False
DEFAULT_CLOSE_TO_TRAY = True  # Added default close to tray
DEFAULT_ENABLE_NOTIFICATIONS = False  # Opt-in high-speed threshold alerts
DEFAULT_NOTIFICATION_THRESHOLD = 50  # Default high-speed threshold (Mbps)
DEFAULT_SPEED_UNIT = "Mbps"  # Added default speed unit

# New settings for help and update
DEFAULT_SHOW_HELP = True
DEFAULT_SHOW_ABOUT = True

# Update settings (check once every 3 days to avoid API rate limits)
DEFAULT_AUTO_UPDATE = True
UPDATE_CHECK_INTERVAL_SECONDS = 3 * 24 * 60 * 60
DEFAULT_UPDATE_URL = "https://api.github.com/repos/zikani/speedview/releases/latest"
DEFAULT_RELEASES_API_URL = "https://api.github.com/repos/zikani/speedview/releases"
DEFAULT_RELEASES_PAGE_URL = "https://github.com/zikani/speedview/releases"

# Trusted HTTPS origins permitted for update metadata, manifests, signatures, and binary downloads
TRUSTED_UPDATE_HOSTS = (
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
    "github-releases.githubusercontent.com",
)

# Ed25519 PEM public key used to verify signed SpeedView-checksums.sha256.sig release manifests.
# Configure this public key alongside the GitHub Actions RELEASE_SIGNING_PRIVATE_KEY secret.
# When empty, signature verification fails closed unless an explicit trusted public key is supplied.
RELEASE_SIGNING_PUBLIC_KEY_PEM = ""

# Download & archive extraction safety quotas
MAX_UPDATE_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_UPDATE_ENTRY_BYTES = 150 * 1024 * 1024
MAX_UPDATE_UNCOMPRESSED_BYTES = 600 * 1024 * 1024
MAX_UPDATE_ZIP_ENTRIES = 5000
MAX_UPDATE_COMPRESSION_RATIO = 50

# Canonical configuration & runtime storage paths
_CONFIG_BASE_DIR = os.getenv("APPDATA") or os.getenv("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
CONFIG_DIR = os.path.join(_CONFIG_BASE_DIR, "NetworkSpeedMeter")
CONFIG_FILE = os.path.join(CONFIG_DIR, "network_speed_meter.conf")
RELEASES_CACHE_FILE = os.path.join(CONFIG_DIR, "releases_cache.json")
DATA_USAGE_DB_FILE = os.path.join(CONFIG_DIR, "data_usage.db")
BANDWIDTH_POLICIES_FILE = os.path.join(CONFIG_DIR, "bandwidth_policies.json")
FIREWALL_OVERRIDES_FILE = os.path.join(CONFIG_DIR, "firewall_overrides.json")
WINDIVERT_ENGINE_STATUS_FILE = os.path.join(CONFIG_DIR, "windivert_engine.json")
WINDIVERT_ENGINE_STOP_FILE = os.path.join(CONFIG_DIR, "windivert_engine.stop")
RULE_TIMERS_FILE = os.path.join(CONFIG_DIR, "rule_timers.json")
QUICK_PROFILE_STATE_FILE = os.path.join(CONFIG_DIR, "quick_profile_state.json")
UPDATE_DIAGNOSTIC_LOG = os.path.join(CONFIG_DIR, "updater.log")
TEMP_SVG_FILE = "temp_speedometer.svg"

# UI Constants
WINDOW_SIZE = (500, 500)
FLOATING_WINDOW_SIZE = (136, 40)