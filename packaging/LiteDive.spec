# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform slim PyInstaller spec for LiteDive (macOS .app & Windows .exe).

Build on macOS:   bash packaging/build_mac.sh
Build on Windows: powershell -ExecutionPolicy Bypass -File packaging/build_win.ps1
"""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

SPEC_DIR = Path(SPECPATH).resolve()
ROOT_DIR = SPEC_DIR.parent
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

datas = []
binaries = []

# Bundle .env template (gateway URL prefill; user API key saved to OS user data dir)
env_file = ROOT_DIR / ".env"
if env_file.is_file():
    datas.append((str(env_file), "."))

# Collect sounddevice PortAudio, Pillow imaging codecs, and certifi CA bundle safely
for pkg in ("_sounddevice_data", "sounddevice", "PIL", "certifi"):
    try:
        datas += collect_data_files(pkg)
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

hiddenimports = [
    "litedive.hud",
    "litedive.doctor",
    "litedive.local_wire",
    "litedive.vad",
    "litedive.screen",
    "litedive.actuator",
    "litedive.speaker",
    "litedive.usage",
    "litedive.prefs",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.JpegImagePlugin",
    "PIL.PngImagePlugin",
    "PIL._imaging",
    "websockets",
    "websockets.asyncio",
    "websockets.asyncio.client",
    "websockets.exceptions",
    "sounddevice",
    "_cffi_backend",
    "certifi",
]

if IS_MAC:
    hiddenimports += [
        "ScreenCaptureKit",
        "CoreMedia",
        "Quartz",
        "Cocoa",
        "AppKit",
        "Foundation",
        "objc",
    ]
elif IS_WIN:
    hiddenimports += [
        "dxcam",
        "comtypes",
    ]

# Exclude unused heavy Qt submodules & dev/ML packages (~50-80 MB savings)
excludes = [
    "cv2",
    "opencv",
    "tkinter",
    "_tkinter",
    "matplotlib",
    "scipy",
    "pandas",
    "torch",
    "torchvision",
    "torchaudio",
    "fastapi",
    "uvicorn",
    "httpx",
    "pytest",
    "IPython",
    "jupyter",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtNetwork",
    "PySide6.QtSql",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebChannel",
    "PySide6.QtWebSockets",
    "PySide6.QtPositioning",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtBluetooth",
    "PySide6.QtNfc",
    "PySide6.QtPrintSupport",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtTest",
    "PySide6.QtDBus",
    "PySide6.QtXml",
    "PySide6.QtStateMachine",
    "PySide6.QtScxml",
    "PySide6.QtRemoteObjects",
]

a = Analysis(
    [str(SPEC_DIR / "entry.py")],
    pathex=[str(ROOT_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)

# Strip unused Qt6 shared libraries & translations pulled indirectly by PySide6
_DROP_QT_PREFIXES = (
    "qt6qml",
    "qt6quick",
    "qt6network",
    "qt6sql",
    "qt6pdf",
    "qt6multimedia",
    "qt6svg",
    "qt6opengl",
    "qt6virtualkeyboard",
    "qt6web",
    "qt6dbus",
    "qt6printsupport",
    "qt6test",
    "qt63d",
    "qt6shadertools",
)


def _keep_entry(entry) -> bool:
    name = str(entry[0]).replace("\\", "/").lower()
    base = os.path.basename(name)
    if any(base.startswith(p) or f"/{p}" in name for p in _DROP_QT_PREFIXES):
        return False
    if "/translations/" in name and not (base.startswith("qt_zh") or base.startswith("qtbase_zh")):
        return False
    return True


a.binaries = [b for b in a.binaries if _keep_entry(b)]
a.datas = [d for d in a.datas if _keep_entry(d)]

pyz = PYZ(a.pure)

icon_path = None
if IS_MAC and (ROOT_DIR / "assets" / "LiteDive.icns").is_file():
    icon_path = str(ROOT_DIR / "assets" / "LiteDive.icns")
elif IS_WIN and (ROOT_DIR / "assets" / "LiteDive.ico").is_file():
    icon_path = str(ROOT_DIR / "assets" / "LiteDive.ico")

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LiteDive",
    debug=False,
    bootloader_ignore_signals=False,
    strip=IS_MAC,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_path,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=IS_MAC,
    upx=False,
    upx_exclude=[],
    name="LiteDive",
)

if IS_MAC:
    app = BUNDLE(
        coll,
        name="LiteDive.app",
        icon=icon_path,
        bundle_identifier="com.litedive.app",
        info_plist={
            "CFBundleName": "LiteDive",
            "CFBundleDisplayName": "LiteDive",
            "CFBundleVersion": "1.0.0",
            "CFBundleShortVersionString": "1.0.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "12.3",
            "NSMicrophoneUsageDescription": "LiteDive 需要访问麦克风以接收您的实时语音操控指令。",
            "NSScreenCaptureUsageDescription": "LiteDive 需要屏幕录制权限以识别当前界面并完成精准视觉操控。",
            "NSAppleEventsUsageDescription": "LiteDive 需要控制桌面应用权限以打开软件与执行快捷操作。",
        },
    )
