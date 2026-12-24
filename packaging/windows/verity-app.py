"""Starts Verity in the packaged Windows app: the window, or a command (verity-cli.exe)."""
import sys


def selftest() -> int:
    """`Verity --selftest [log file]`: check that everything Verity needs is in the package
    (the build runs this; it needs no disc drive or screen).  A Windows app has no console,
    so what it finds can go in a file."""
    import faulthandler
    import os
    import subprocess
    log = open(sys.argv[2], "w", encoding="utf-8", buffering=1) if len(sys.argv) > 2 else sys.stdout
    if log:
        faulthandler.enable(log)

    def say(text):
        if log:
            print(text, file=log, flush=True)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from verity import __version__, gui, platform, queue_gui, tracks_gui, tutor, video_gui, vinyl_gui  # noqa: F401
    from verity.server import service  # noqa: F401
    from verity.support import IMAGE
    platform.setup_path()

    def runs(tool, *args):
        path = platform.which(tool) or ""
        if not path.startswith(platform.bundled_bin()):
            return False
        p = subprocess.run([path, *args], capture_output=True, text=True, timeout=30)
        say(f"{tool}: {(p.stdout + p.stderr).strip().splitlines()[:1]}")
        return p.returncode == 0
    app = QApplication([])
    win = gui.MainWindow()
    win.show()
    app.processEvents()
    say("window made")
    checks = {"cd-paranoia": runs("cd-paranoia", "--version"), "flac": runs("flac", "--version"),
              "icon": not gui.app_icon().isNull(), "support image": IMAGE.is_file(),
              "manual": len(tutor.find_docs("verity", "verity-ripper")) == 2,
              "UTF-8": sys.flags.utf8_mode == 1}
    win.close()
    win._tutor.stop()
    bad = [k for k, ok in checks.items() if not ok]
    say(f"Verity {__version__}: " + (f"FAILED: {', '.join(bad)}" if bad else "all good"))
    return 1 if bad else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    from verity.cli import main
    sys.exit(main(sys.argv[1:]))
