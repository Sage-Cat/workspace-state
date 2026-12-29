"""The `wsctl` command line."""
from __future__ import annotations

import argparse
import sys

from . import __version__, alerts, deployment, lifecycle
from .browser import BrowserUnavailable


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="wsctl",
        description="Save and restore the workspaces of a GNOME desktop",
    )
    result.add_argument("--version", action="version", version=__version__)
    commands = result.add_subparsers(dest="command", required=True)
    for module in (lifecycle, alerts, deployment):
        module.add_parser(commands)
    return result


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        return int(args.func(args))
    except (BrowserUnavailable, OSError, ValueError, RuntimeError) as error:
        print(f"wsctl: {error}", file=sys.stderr)
        return 2
