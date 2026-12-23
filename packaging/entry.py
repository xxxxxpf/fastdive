"""Standalone PyInstaller entrypoint for LiteDive desktop app (.app / .exe)."""

from __future__ import annotations

import multiprocessing
import sys

from litedive.cli import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main(sys.argv[1:]))
