#!/usr/bin/env bash
set -euo pipefail

echo "========= TheBetterSpot macOS Build Script =========="

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

export PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python

mkdir -p build dist

if [ -d ".venv.nosync" ]; then
    VENV_DIR=".venv.nosync"
    echo " => Using existing .venv.nosync virtual environment..."
elif [ -d ".venv" ]; then
    VENV_DIR=".venv"
    echo " => Using existing .venv virtual environment..."
else
    VENV_DIR=".venv.nosync"
    echo " => Creating virtual environment in ${VENV_DIR}..."
    python3 -m venv "${VENV_DIR}"
    "${VENV_DIR}/bin/pip" install --upgrade pip wheel pyinstaller
    "${VENV_DIR}/bin/pip" install -r requirements.txt
fi

if [ ! -x "${VENV_DIR}/bin/pyinstaller" ]; then
    echo " => Installing PyInstaller into ${VENV_DIR}..."
    "${VENV_DIR}/bin/pip" install pyinstaller
fi

echo " => Checking bundled FFmpeg binary..."
if [ ! -f "dist/ffmpeg" ]; then
    if [ -f "/usr/local/bin/ffmpeg" ]; then
        cp /usr/local/bin/ffmpeg dist/ffmpeg
    elif uname -m | grep -q x86_64; then
        curl -L -o build/ffmpeg.zip https://evermeet.cx/ffmpeg/ffmpeg-7.1.zip
        unzip -o build/ffmpeg.zip -d dist
    fi
fi

FFBIN=""
if [ -f "dist/ffmpeg" ]; then
    chmod +x dist/ffmpeg
    FFBIN="--add-binary=dist/ffmpeg:onthespot/bin"
fi

echo " => Running PyInstaller to create TheBetterSpot.app..."
rm -rf dist/TheBetterSpot.app dist/TheBetterSpot
rm -rf "$HOME/Library/Application Support/pyinstaller"/bincache*/x86_64/adhoc/no-entitlements/onthespot/bin/ffmpeg
"${VENV_DIR}/bin/pyinstaller" --noconfirm --clean --windowed \
    --hidden-import="zeroconf._utils.ipaddress" \
    --hidden-import="zeroconf._handlers.answers" \
    --hidden-import="PyQt6.QtCore" \
    --hidden-import="PyQt6.QtGui" \
    --hidden-import="PyQt6.QtWidgets" \
    --hidden-import="PyQt6.QtNetwork" \
    --add-data="src/onthespot/qt/qtui/*.ui:onthespot/qt/qtui" \
    --add-data="src/onthespot/resources/icons/*.png:onthespot/resources/icons" \
    --add-data="src/onthespot/resources/translations/*.qm:onthespot/resources/translations" \
    ${FFBIN} \
    --paths="src" \
    --paths="src/onthespot" \
    --name="TheBetterSpot" \
    --osx-bundle-identifier="org.thebetterspot.TheBetterSpot" \
    --icon="src/onthespot/resources/icons/thebetterspot.png" \
    src/portable.py

echo " => Setting executable permissions..."
chmod -R +x dist/TheBetterSpot.app/Contents/MacOS/

echo " => Creating TheBetterSpot.dmg..."
rm -f dist/TheBetterSpot.dmg TheBetterSpot.dmg
rm -rf dist/dmg
mkdir -p dist/dmg
cp -R dist/TheBetterSpot.app dist/dmg/TheBetterSpot.app
ln -sf /Applications dist/dmg/Applications

cat << 'EOF' > dist/dmg/README.txt
TheBetterSpot for macOS
=======================

1. Drag TheBetterSpot.app into the Applications folder.
2. On first launch, TheBetterSpot automatically imports your existing
   OnTheSpot configuration, OAuth token, playlists, and download database
   into ~/.config/thebetterspot (leaving ~/.config/onthespot untouched).
3. If macOS Gatekeeper prompts on first launch, right-click TheBetterSpot.app
   and click "Open".
EOF

hdiutil create -volname "TheBetterSpot" -srcfolder dist/dmg -ov -format UDZO dist/TheBetterSpot.dmg
cp -f dist/TheBetterSpot.dmg "${ROOT_DIR}/TheBetterSpot.dmg"

echo " => Cleaning up temporary PyInstaller build artifacts..."
rm -rf build dist/dmg dist/TheBetterSpot *.spec

echo " => Done! Built:"
echo "    - App Bundle: ${ROOT_DIR}/dist/TheBetterSpot.app"
echo "    - Disk Image: ${ROOT_DIR}/TheBetterSpot.dmg (and dist/TheBetterSpot.dmg)"
