# -*- mode: python ; coding: utf-8 -*-
import os
import sys

block_cipher = None

hiddenimports = [
    "speedview.installer.gui_installer",
    "speedview.config.config",
    "speedview.config.windows",
    "speedview.utils.icon_utils",
]

if sys.platform == "win32":
    hiddenimports += [
        "win32com.client",
        "win32api",
        "pythoncom",
        "pywintypes",
        "winshell",
    ]

excludes = [
    "PIL",
    "Pillow",
    "PyInstaller",
    "setuptools",
    "pkg_resources",
    "distutils",
    "pip",
    "wheel",
    "tkinter",
    "_tkinter",
    "turtle",
    "unittest",
    "pydoc",
    "doctest",
    "lib2to3",
    "test",
    "curses",
    "xmlrpc",
    "pdb",
    "cProfile",
    "profile",
    "numpy",
    "scipy",
    "matplotlib",
    "asyncio",
    "multiprocessing",
    "requests",
    "urllib3",
    "certifi",
    "charset_normalizer",
    "idna",
    "speedtest",
    "sqlite3",
    "_sqlite3",
    "packaging",
    "PyQt5.QtSvg",
    "PyQt5.QtBluetooth",
    "PyQt5.QtDesigner",
    "PyQt5.QtHelp",
    "PyQt5.QtLocation",
    "PyQt5.QtMultimedia",
    "PyQt5.QtMultimediaWidgets",
    "PyQt5.QtNetwork",
    "PyQt5.QtNfc",
    "PyQt5.QtOpenGL",
    "PyQt5.QtPositioning",
    "PyQt5.QtPrintSupport",
    "PyQt5.QtQml",
    "PyQt5.QtQuick",
    "PyQt5.QtQuickWidgets",
    "PyQt5.QtSensors",
    "PyQt5.QtSerialPort",
    "PyQt5.QtSql",
    "PyQt5.QtTest",
    "PyQt5.QtWebChannel",
    "PyQt5.QtWebEngine",
    "PyQt5.QtWebEngineCore",
    "PyQt5.QtWebEngineWidgets",
    "PyQt5.QtWebSockets",
    "PyQt5.QtXml",
    "PyQt5.QtXmlPatterns",
]
if sys.platform != "linux":
    excludes.append("PyQt5.QtDBus")

datas = [
    ("speedview/ui/resources/speedview.png", "speedview/ui/resources"),
]
if sys.platform == "win32" and os.path.exists("speedview/ui/resources/speedview.ico"):
    datas.append(("speedview/ui/resources/speedview.ico", "speedview/ui/resources"))
elif sys.platform == "darwin" and os.path.exists("speedview/ui/resources/speedview.icns"):
    datas.append(("speedview/ui/resources/speedview.icns", "speedview/ui/resources"))

payload_root = os.path.abspath(os.path.join("dist", "SpeedView"))
if os.path.isdir(payload_root):
    for root, _dirs, files in os.walk(payload_root):
        for fname in files:
            if fname.lower().endswith((".pdb", ".pyc")):
                continue
            src_path = os.path.join(root, fname)
            rel_dir = os.path.relpath(root, payload_root)
            target_dir = "payload" if rel_dir == "." else os.path.join("payload", rel_dir)
            datas.append((src_path, target_dir))

if sys.platform == "win32" and os.path.exists("speedview/ui/resources/speedview.ico"):
    setup_icon = "speedview/ui/resources/speedview.ico"
elif sys.platform == "darwin" and os.path.exists("speedview/ui/resources/speedview.icns"):
    setup_icon = "speedview/ui/resources/speedview.icns"
elif sys.platform.startswith("linux") and os.path.exists("speedview/ui/resources/speedview.png"):
    setup_icon = "speedview/ui/resources/speedview.png"
else:
    setup_icon = None

_DROP_PATH_FRAGMENTS = (
    "/translations/",
    "/qml/",
    "/plugins/sqldrivers/",
    "/plugins/mediaservice/",
    "/plugins/audio/",
    "/plugins/geoservices/",
    "/plugins/position/",
    "/plugins/sensorgestures/",
    "/plugins/sensors/",
    "/plugins/printsupport/",
    "/plugins/texttospeech/",
    "/plugins/webview/",
    "/plugins/bearer/",
    "/plugins/playlistformats/",
    "/plugins/iconengines/",
)

_DROP_IMAGEFORMATS = (
    "qsvg",
    "qgif",
    "qjpeg",
    "qtga",
    "qtiff",
    "qwbmp",
    "qwebp",
) + (() if sys.platform == "darwin" else ("qicns",))

_DROP_BINARIES = (
    "opengl32sw",
    "d3dcompiler_47",
    "libglesv2",
    "libegl",
    "qt5svg",
    "qt5network",
    "qt5qml",
    "qt5quick",
    "qt5sql",
    "qt5printsupport",
    "qt5multimedia",
    "qt5web",
    "qt5xml",
    "qt5test",
    "qt5opengl",
    "qt5help",
    "qt5designer",
    "qt5location",
    "qt5positioning",
    "qt5sensors",
    "qt5bluetooth",
    "qt5serialport",
    "_sqlite3",
    "sqlite3",
    "_tkinter",
    "tcl8",
    "tk8",
) + (() if sys.platform == "linux" else ("qt5dbus",))


def _keep_setup_entry(entry):
    dest = entry[0].replace("\\", "/").lower()
    if dest.startswith("payload/"):
        return True
    if dest.endswith((".pdb", ".pyi")):
        return False
    if any(frag in dest for frag in _DROP_PATH_FRAGMENTS):
        return False
    if "/imageformats/" in dest and any(fmt in dest for fmt in _DROP_IMAGEFORMATS):
        return False
    base = os.path.basename(dest)
    if any(b in base for b in _DROP_BINARIES):
        return False
    return True


a = Analysis(
    ["installer.py"],
    pathex=[os.path.abspath(".")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

a.binaries = [b for b in a.binaries if _keep_setup_entry(b)]
a.datas = [d for d in a.datas if _keep_setup_entry(d)]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
strip_binaries = sys.platform != "win32"

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="SpeedView-Setup",
    debug=False,
    bootloader_ignore_signals=False,
    strip=strip_binaries,
    upx=True,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=setup_icon,
    uac_admin=(sys.platform == "win32"),
)
