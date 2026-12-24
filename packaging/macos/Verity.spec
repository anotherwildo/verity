# PyInstaller spec for Verity.app.  Built by packaging/macos/build-dmg.sh.
import os
import re

root = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
version = re.search(r'__version__ = "([^"]+)"', open(os.path.join(root, "verity", "__init__.py")).read()).group(1)

a = Analysis(
    [os.path.join(SPECPATH, "verity-app.py")],
    pathex=[root],
    datas=[(os.path.join(root, "verity", "server", "page.html"), "verity/server"),
           (os.path.join(root, "verity", "support"), "verity/support"),
           (os.path.join(root, "README.md"), "verity/help"),            # the tutor's manual
           (os.path.join(root, "docs", "USER_GUIDE.md"), "verity/help")],
    hiddenimports=["verity.gui", "verity.video_gui", "verity.vinyl_gui", "verity.queue_gui",
                   "verity.tracks_gui", "verity.server.api", "verity.server.service",
                   "verity.vinyl.capture", "verity.vinyl.export", "mutagen.flac", "mutagen.wave",
                   "mutagen.id3", "discid"],
    excludes=["tkinter"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Verity", console=False,
          codesign_identity=os.environ.get("MACOS_SIGN_IDENTITY") or None,
          entitlements_file=os.path.join(SPECPATH, "entitlements.plist"))
coll = COLLECT(exe, a.binaries, a.datas, name="Verity")
app = BUNDLE(
    coll,
    name="Verity.app",
    icon=os.path.join(SPECPATH, "Verity.icns") if os.path.exists(os.path.join(SPECPATH, "Verity.icns")) else None,
    bundle_identifier="io.github.verity.Verity",
    version=version,
    info_plist={
        "CFBundleName": "Verity",
        "CFBundleDisplayName": "Verity",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "LSApplicationCategoryType": "public.app-category.music",
        "NSMicrophoneUsageDescription": "Verity records records and tapes from your turntable, "
                                        "deck or audio interface.",
    },
)
