"""Module entry point for ``python -m mile201``."""

from __future__ import annotations

import sys

from mile201.cli import main

if __name__ == "__main__":
    sys.exit(main())
