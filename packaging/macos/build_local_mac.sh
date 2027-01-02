#!/usr/bin/env bash
# Local macOS desktop client builder for Cue.
#
# Produces a double-clickable Cue.app (native menu bar app + bundled Cue source and
# runtime dependencies) using this checkout and its local .venv, without requiring
# uv, standalone Python downloads, or Developer ID credentials.
#
# Usage:
#   packaging/macos/build_local_mac.sh             # builds packaging/macos/build/Cue.app
#   packaging/macos/build_local_mac.sh --install   # also replaces /Applications/Cue.app
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
BUILD_DIR="$SCRIPT_DIR/build"
APP_BUNDLE="$BUILD_DIR/Cue.app"
INSTALL_DIR="${CUE_INSTALL_DIR:-/Applications}"
DO_INSTALL=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --install) DO_INSTALL=1; shift ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

VERSION="$(python3 -c '
import pathlib, re
txt = pathlib.Path("'"$REPO_ROOT"'/pyproject.toml").read_text(encoding="utf-8")
m = re.search(r"^version\s*=\s*\"([^\"]+)\"", txt, re.M)
if not m:
    raise SystemExit("Could not parse version from pyproject.toml")
print(m.group(1))
')"

PYTHON_BIN="${CUE_PYTHON:-$REPO_ROOT/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
    echo "ERROR: Python environment not found at $PYTHON_BIN" >&2
    echo "Create it with: python3 -m venv .venv && .venv/bin/pip install -e ." >&2
    exit 1
fi
if ! "$PYTHON_BIN" -c 'import fastapi, uvicorn, httpx, cryptography' >/dev/null 2>&1; then
    echo "ERROR: $PYTHON_BIN is missing Cue runtime dependencies" >&2
    exit 1
fi

PY_VER="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
BASE_PYTHON="$("$PYTHON_BIN" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
PY_SITE="$("$PYTHON_BIN" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
if [[ ! -x "$BASE_PYTHON" ]]; then
    echo "ERROR: Could not resolve a runnable Python interpreter" >&2
    exit 1
fi

echo "==> Building Cue.app locally (version=${VERSION}, Python ${PY_VER})"
rm -rf "$APP_BUNDLE"
mkdir -p "$APP_BUNDLE/Contents/MacOS" \
    "$APP_BUNDLE/Contents/Resources/runtime/bin" \
    "$APP_BUNDLE/Contents/Resources/runtime/lib/python${PY_VER}/site-packages" \
    "$APP_BUNDLE/Contents/Resources/app"

# 1. Compile the native menu bar app for this Mac's architecture
echo "==> Compiling CueApp.swift ($(uname -m))..."
swiftc -Osize -whole-module-optimization \
    -framework AppKit -framework Foundation \
    "$SCRIPT_DIR/CueApp.swift" \
    -o "$APP_BUNDLE/Contents/MacOS/Cue"
strip -x "$APP_BUNDLE/Contents/MacOS/Cue" 2>/dev/null || true
chmod 0755 "$APP_BUNDLE/Contents/MacOS/Cue"

# 2. Render and assemble AppIcon.icns using only built-in macOS tools
echo "==> Generating AppIcon.icns..."
ICONSET="$BUILD_DIR/AppIcon.iconset"
rm -rf "$ICONSET"
mkdir -p "$ICONSET"
ICON_PNG="$BUILD_DIR/icon_1024.png"
swift "$SCRIPT_DIR/render_icon.swift" "$ICON_PNG" 1024
for spec in "16 16x16" "32 16x16@2x" "32 32x32" "64 32x32@2x" "128 128x128" "256 128x128@2x" "256 256x256" "512 256x256@2x" "512 512x512" "1024 512x512@2x"; do
    px="${spec%% *}"
    name="${spec#* }"
    sips -z "$px" "$px" "$ICON_PNG" --out "$ICONSET/icon_${name}.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP_BUNDLE/Contents/Resources/AppIcon.icns"
rm -rf "$ICONSET" "$ICON_PNG"

# 3. Bundle Cue pure-Python source, bootstrap and license/runtime metadata
cp -f "$SCRIPT_DIR/bootstrap_serve.py" "$APP_BUNDLE/Contents/Resources/bootstrap_serve.py"
cp -f "$REPO_ROOT/requirements.lock" "$APP_BUNDLE/Contents/Resources/requirements.lock"
rsync -a \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    --exclude='*.so' \
    --exclude='*.dylib' \
    "$REPO_ROOT/cinebridge/" "$APP_BUNDLE/Contents/Resources/app/cinebridge/"

# 4. Bundle runtime dependencies from the local venv (excluding dev/test tooling)
echo "==> Bundling runtime dependencies..."
SITE_DEST="$APP_BUNDLE/Contents/Resources/runtime/lib/python${PY_VER}/site-packages"
rsync -a \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    --exclude='/__editable__*' \
    --exclude='/cinebridge*' \
    --exclude='/_pytest*' \
    --exclude='/pytest*' \
    --exclude='/ruff*' \
    --exclude='/websockets*' \
    --exclude='/pip*' \
    --exclude='/setuptools*' \
    --exclude='/_distutils_hack' \
    --exclude='/distutils-precedence.pth' \
    --exclude='/pygments*' \
    --exclude='/iniconfig*' \
    --exclude='/pluggy*' \
    "$PY_SITE/" "$SITE_DEST/"

# 5. Runtime interpreter wrapper: uses the machine's Python with bundled site-packages
cat > "$APP_BUNDLE/Contents/Resources/runtime/bin/python3" <<PYWRAPPER
#!/bin/sh
SELF_DIR="\$(CDPATH= cd -- "\$(dirname -- "\$0")" && pwd)"
SITE="\$SELF_DIR/../lib/python${PY_VER}/site-packages"
export PYTHONPATH="\$SITE\${PYTHONPATH:+:\$PYTHONPATH}"
exec "${BASE_PYTHON}" "\$@"
PYWRAPPER
chmod 0755 "$APP_BUNDLE/Contents/Resources/runtime/bin/python3"
ln -sf python3 "$APP_BUNDLE/Contents/Resources/runtime/bin/python"

# 6. Info.plist
cat > "$APP_BUNDLE/Contents/Info.plist" << PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDisplayName</key>
    <string>Cue</string>
    <key>CFBundleExecutable</key>
    <string>Cue</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>com.mukicheung.cue</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>Cue</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>${VERSION}</string>
    <key>CFBundleVersion</key>
    <string>${VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>12.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
PLIST_EOF

# 7. Ad-hoc sign so macOS runs the locally built bundle cleanly
codesign --force --deep --sign - "$APP_BUNDLE" >/dev/null

echo "==> Built $APP_BUNDLE"

if [[ "$DO_INSTALL" -eq 1 ]]; then
    TARGET="$INSTALL_DIR/Cue.app"
    echo "==> Installing to $TARGET..."
    rm -rf "$TARGET"
    ditto "$APP_BUNDLE" "$TARGET"
    xattr -cr "$TARGET" 2>/dev/null || true
    echo "==> Installed $TARGET"
fi
