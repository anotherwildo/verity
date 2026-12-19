#!/bin/bash
# Build Verity.app and Verity-<version>-<arch>.dmg on macOS.
#
# Signing and notarizing happen when these are set (GitHub secrets in the workflow):
#   MACOS_SIGN_IDENTITY   "Developer ID Application: Your Name (TEAMID)"  (cert in the keychain)
#   APPLE_ID, APPLE_TEAM_ID, APPLE_APP_PASSWORD   for notarytool
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT="$PWD"
OUT="$ROOT/dist"
VERSION=$(python3 -c 'import re;print(re.search(r"__version__ = \"([^\"]+)\"",open("verity/__init__.py").read()).group(1))')
ARCH=$(uname -m)

python3 -m pip install --quiet --upgrade pyinstaller pillow pyqt6 mutagen numpy
python3 -m pip install --quiet discid || true

# icon
python3 packaging/macos/make-icon.py build/Verity.iconset
iconutil -c icns build/Verity.iconset -o packaging/macos/Verity.icns

rm -rf build/pyinstaller "$OUT/Verity.app"
python3 -m PyInstaller --noconfirm --clean --workpath build/pyinstaller --distpath "$OUT" \
    packaging/macos/Verity.spec
APP="$OUT/Verity.app"

if [ -n "${MACOS_SIGN_IDENTITY:-}" ]; then
    echo "Signing with $MACOS_SIGN_IDENTITY"
    # sign every library and binary inside, then the app (hardened runtime for notarizing)
    find "$APP/Contents" -type f \( -name "*.dylib" -o -name "*.so" -o -perm -111 \) -print0 |
        xargs -0 -I{} codesign --force --timestamp --options runtime \
            --entitlements packaging/macos/entitlements.plist --sign "$MACOS_SIGN_IDENTITY" {} 2>/dev/null || true
    codesign --force --deep --timestamp --options runtime \
        --entitlements packaging/macos/entitlements.plist --sign "$MACOS_SIGN_IDENTITY" "$APP"
    codesign --verify --deep --strict --verbose=2 "$APP"
else
    echo "No signing identity: building an unsigned app (right-click → Open the first time)"
    codesign --force --deep --sign - "$APP"      # ad-hoc, so it runs on Apple Silicon
fi

# DMG: the app and a link to Applications
DMG="$OUT/Verity-$VERSION-macOS-$ARCH.dmg"
STAGE="$(mktemp -d)"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
cp packaging/macos/README-mac.txt "$STAGE/Read me.txt"
rm -f "$DMG"
hdiutil create -volname "Verity $VERSION" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
rm -rf "$STAGE"

if [ -n "${MACOS_SIGN_IDENTITY:-}" ]; then
    codesign --force --timestamp --sign "$MACOS_SIGN_IDENTITY" "$DMG"
    if [ -n "${APPLE_ID:-}" ] && [ -n "${APPLE_APP_PASSWORD:-}" ] && [ -n "${APPLE_TEAM_ID:-}" ]; then
        echo "Notarizing (a few minutes)…"
        xcrun notarytool submit "$DMG" --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" \
            --password "$APPLE_APP_PASSWORD" --wait
        xcrun stapler staple "$DMG"
    fi
fi
echo "Built $DMG"
