"""Allow launching WindDive directly via `python -m winddive` (defaults to voice mode)."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
