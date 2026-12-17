"""Command-line entry point for OAR.

Subcommands are added by the issues that implement them. OAR-03 adds
``doctor`` for the LLM gateway probe; review commands are not yet
available.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from oar import __version__
from oar.llm import MODEL_ALIASES, MockLLMClient, doctor_probe


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oar",
        description=(
            "OneDev AI Reviewer: advisory AI code review for self-hosted "
            "OneDev. Review commands are not yet available."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"oar {__version__}",
        help="show the OAR version and exit",
    )
    subparsers = parser.add_subparsers(dest="command")
    doctor = subparsers.add_parser(
        "doctor",
        help="probe the LLM gateway adapter (mock by default)",
        description=(
            "Send one synthetic ping through the LLM adapter and report "
            "actual model, usage, finish reason and request ID. The live "
            "gateway protocol is unverified, so --llm live fails closed "
            "until internal probes verify it; it never contacts a gateway."
        ),
    )
    doctor.add_argument(
        "--llm",
        choices=("mock", "live"),
        default="mock",
        help="adapter to probe (default: mock)",
    )
    doctor.add_argument(
        "--model",
        default="qwen",
        help="model alias or ID to request (aliases: "
        + ", ".join(MODEL_ALIASES)
        + "; actual gateway IDs are unverified)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "doctor":
        if args.llm == "live":
            # No verified endpoint/protocol exists yet (config is a later
            # issue); report unverified instead of inventing a gateway call.
            print("llm doctor: mode=unverified ok=false")
            print(
                "detail: gateway protocol, model IDs and limits are not "
                "verified; live probe is disabled"
            )
            return 2
        try:
            report = doctor_probe(MockLLMClient(), model=args.model)
        except ValueError:
            print("error: --model must not be empty", file=sys.stderr)
            return 2
        print(report.render())
        return 0 if report.ok else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
