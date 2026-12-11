"""Allow running with `python3 -m printer_monitor`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
