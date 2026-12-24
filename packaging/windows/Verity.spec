# PyInstaller spec for Windows: Verity.exe (the app) and verity-cli.exe (the same program for
# a terminal).  Built by .github/workflows/windows.yml, which first puts cd-paranoia and FLAC
# (with the DLLs they need) in build/bin.
import os
import re

root = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
version = re.search(r'__version__ = "([^"]+)"', open(os.path.join(root, "verity", "__init__.py"),
                                                     encoding="utf-8").read()).group(1)
icon = os.path.join(root, "build", "Verity.ico")
tools = os.path.join(root, "build", "bin")

a = Analysis(
    [os.path.join(SPECPATH, "verity-app.py")],
    pathex=[root],
    datas=[(os.path.join(root, "verity", "server", "page.html"), "verity/server"),
           (os.path.join(root, "verity", "support"), "verity/support"),
           (os.path.join(root, "README.md"), "verity/help"),            # the tutor's manual
           (os.path.join(root, "docs", "USER_GUIDE.md"), "verity/help"),
           (icon, "verity"),
           (tools, "bin")],                    # as data, so PyInstaller leaves them as they are
    hiddenimports=["verity.gui", "verity.video_gui", "verity.vinyl_gui", "verity.queue_gui",
                   "verity.tracks_gui", "verity.windows", "verity.server.api", "verity.server.service",
                   "verity.vinyl.capture", "verity.vinyl.export", "mutagen.flac", "mutagen.wave",
                   "mutagen.id3"],
    excludes=["tkinter", "PIL", "pytest"],
)
pyz = PYZ(a.pure)
utf8 = [("X utf8_mode=1", None, "OPTION")]     # the tools Verity runs all talk UTF-8


def exe(name, console):
    return EXE(pyz, a.scripts, utf8, exclude_binaries=True, name=name, console=console, icon=icon)


coll = COLLECT(exe("Verity", False), exe("verity-cli", True), a.binaries, a.datas, name="Verity")
