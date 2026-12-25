import os
import sys

import pytest


@pytest.fixture
def as_tool():
    """Make a stand-in command-line tool runnable: Windows can't run a script by its
    first line, so there it gets a .cmd next to it that starts Python."""
    def make(path):
        if os.name != "nt":
            return path
        cmd = path.with_suffix(".cmd")
        cmd.write_text(f'@"{sys.executable}" "{path}" %*\n')
        return cmd
    return make
