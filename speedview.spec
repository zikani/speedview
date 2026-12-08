# -*- mode: python ; coding: utf-8 -*-
import os
import sys
from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

hiddenimports = collect_submodules("speedview") + [
    "PyQt5.QtSvg",
]

if sys.platform == "win32":
    hiddenimports += [
        "win32com.client",
        "pythoncom",
        "pywintypes",
        "winshell",
    ]
    try:
        hiddenimports += collect_submodules("pydivert")
    except Exception:
        pass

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
    ("speedview/ui/resources/speedview_icon.svg", "speedview/ui/resources"),
    ("CHANGELOG.md", "."),
]
if sys.platform == "win32" and os.path.exists("speedview/ui/resources/speedview.ico"):
    datas.append(("speedview/ui/resources/speedview.ico", "speedview/ui/resources"))
elif sys.platform == "darwin" and os.path.exists("speedview/ui/resources/speedview.icns"):
    datas.append(("speedview/ui/resources/speedview.icns", "speedview/ui/resources"))

if sys.platform == "win32":
    try:
        from PyInstaller.utils.hooks import collect_data_files

        datas += collect_data_files("pydivert")
    except Exception:
        pass

if sys.platform == "win32" and os.path.exists("speedview/ui/resources/speedview.ico"):
    app_icon = "speedview/ui/resources/speedview.ico"
elif sys.platform == "darwin" and os.path.exists("speedview/ui/resources/speedview.icns"):
    app_icon = "speedview/ui/resources/speedview.icns"
elif sys.platform.startswith("linux") and os.path.exists("speedview/ui/resources/speedview.png"):
    app_icon = "speedview/ui/resources/speedview.png"
else:
    app_icon = None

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
    "/plugins/gamepads/",
    "/plugins/sceneparsers/",
    "/plugins/renderplugins/",
    "/plugins/geometryloaders/",
)

_DROP_IMAGEFORMATS = (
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
    "_tkinter",
    "tcl8",
    "tk8",
) + (() if sys.platform == "linux" else ("qt5dbus",))


def _keep_toc_entry(entry):
    dest = entry[0].replace("\\", "/").lower()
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
    ["main.py"],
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

a.binaries = [b for b in a.binaries if _keep_toc_entry(b)]
a.datas = [d for d in a.datas if _keep_toc_entry(d)]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
strip_binaries = sys.platform != "win32"

if sys.platform == "darwin":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="SpeedView",
        debug=False,
        bootloader_ignore_signals=False,
        strip=strip_binaries,
        upx=True,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=app_icon,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=strip_binaries,
        upx=True,
        upx_exclude=[],
        name="SpeedView",
    )
    app = BUNDLE(
        coll,
        name="SpeedView.app",
        icon=app_icon,
        bundle_identifier="com.speedview.app",
    )
else:
    # Program Files / extracted onedir layout for clean upgrades and auto-updating
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="SpeedView",
        debug=False,
        bootloader_ignore_signals=False,
        strip=strip_binaries,
        upx=True,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=app_icon,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=strip_binaries,
        upx=True,
        upx_exclude=[],
        name="SpeedView",
    )
