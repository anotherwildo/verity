# Entry point for Verity.app (PyInstaller).
import sys

from verity.cli import main

sys.exit(main(sys.argv[1:] if len(sys.argv) > 1 and not sys.argv[1].startswith("-psn") else []))
