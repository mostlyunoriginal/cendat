"""PyInstaller entry script: the packaged app starts here."""

import sys

from cendat_gui.app import main

if __name__ == "__main__":
    sys.exit(main())
