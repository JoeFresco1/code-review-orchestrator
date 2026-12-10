"""Command-line entry point for the code review engine."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from code_review_engine import __version__

PROGRAM = "code-review"
CONTRACT_DATE = "2026-12-10"


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level parser for the commands implemented so far."""
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="Read-only, evidence-verified code review engine.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{PROGRAM} {__version__} (contract {CONTRACT_DATE})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a stable process exit code."""
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help(sys.stderr)
    return 2
