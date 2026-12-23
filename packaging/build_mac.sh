#!/usr/bin/env bash
# One-click macOS build script for slim LiteDive.app + LiteDive.dmg
# Run on macOS inside the `dive` conda/venv environment:
#   bash packaging/build_mac.sh

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

if ! python -c "import PyInstaller" >/dev/null 2>&1; then
  echo "[Build] Installing pyinstaller..."
  pip install pyinstaller
fi

# 1. Generate macOS .icns icon from assets/litedive-logo-512.png
PNG_SRC="${ROOT_DIR}/assets/litedive-logo-512.png"
ICNS_OUT="${ROOT_DIR}/assets/LiteDive.icns"
if [[ -f "${PNG_SRC}" ]] && command -v iconutil >/dev/null 2>&1 && command -v sips >/dev/null 2>&1; then
  echo "[Build] Generating ${ICNS_OUT}..."
  ICONSET_DIR="$(mktemp -d)/LiteDive.iconset"
  mkdir -p "${ICONSET_DIR}"
  for sz in 16 32 128 256 512; do
    sips -z "${sz}" "${sz}" "${PNG_SRC}" --out "${ICONSET_DIR}/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    if (( sz2 <= 512 )); then
      sips -z "${sz2}" "${sz2}" "${PNG_SRC}" --out "${ICONSET_DIR}/icon_${sz}x${sz}@2x.png" >/dev/null
    fi
  done
  iconutil -c icns "${ICONSET_DIR}" -o "${ICNS_OUT}"
  rm -rf "$(dirname "${ICONSET_DIR}")"
fi

# 2. Build slim LiteDive.app
echo "[Build] Verifying build environment dependencies..."
python -c "import PIL, PIL.Image, PIL.JpegImagePlugin, websockets, sounddevice, certifi, numpy, PySide6.QtWidgets; print('[Build] Deps OK: Pillow', PIL.__version__)"

echo "[Build] Running PyInstaller (slim Pillow + trimmed PySide6)..."
pyinstaller --noconfirm --clean packaging/LiteDive.spec

APP_PATH="${ROOT_DIR}/dist/LiteDive.app"
echo "[Build] Running frozen binary self-test..."
"${APP_PATH}/Contents/MacOS/LiteDive" --internal-selftest
echo "[Build] Built: ${APP_PATH}"
du -sh "${APP_PATH}"

# 3. Wrap into compressed LiteDive.dmg (using native macOS hdiutil)
if command -v hdiutil >/dev/null 2>&1; then
  DMG_PATH="${ROOT_DIR}/dist/LiteDive.dmg"
  STAGE_DIR="$(mktemp -d)"
  cp -R "${APP_PATH}" "${STAGE_DIR}/LiteDive.app"
  ln -s /Applications "${STAGE_DIR}/Applications"
  rm -f "${DMG_PATH}"
  echo "[Build] Creating compressed DMG: ${DMG_PATH}..."
  hdiutil create -volname "LiteDive" -srcfolder "${STAGE_DIR}" -ov -format UDZO "${DMG_PATH}" >/dev/null
  rm -rf "${STAGE_DIR}"
  ls -lh "${DMG_PATH}"
fi

echo "[Build] Done! First launch on another Mac (unsigned): xattr -cr /Applications/LiteDive.app"
