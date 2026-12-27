"""Start the window with ``python -m cloudvault.gui``."""

import sys

try:
    import PySide6  # noqa: F401
except ImportError:
    sys.exit(
        "error: PySide6 is missing. See \"The window\" in README.md."
    )

from cloudvault.gui.app import main

if __name__ == "__main__":
    sys.exit(main())
