"""Command-line entry point for OAR.

Bootstrap scope (OAR-01): ``--help`` and ``--version`` only. Subcommands
are added by the issues that implement them; none are speculatively
declared here.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from oar import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oar",
        description=(
            "OneDev AI Reviewer: advisory AI code review for self-hosted "
            "OneDev. Bootstrap build; review commands are not yet available."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"oar {__version__}",
        help="show the OAR version and exit",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    # No subcommands exist yet; show help rather than doing nothing silently.
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
