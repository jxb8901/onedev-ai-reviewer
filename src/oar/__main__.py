"""Allow ``python -m oar``."""

from oar.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
