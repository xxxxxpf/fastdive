"""Allow launching LiteDive directly via `python -m litedive` (defaults to voice mode)."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
