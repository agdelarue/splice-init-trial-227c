"""Read-only lifecycle state: `splice.py status --issue N --role lead|assistant` prints state, phase, consistency,
discrepancies and that role's allowed commands. It never writes."""

from __future__ import annotations

import argparse
from pathlib import Path

from delivery import lifecycle
from delivery.github import UnavailableError


def main(argv: list[str] | None = None) -> int:
    root = argparse.ArgumentParser(prog="splice.py status", description=__doc__)
    root.add_argument("--issue", type=int, required=True)
    root.add_argument("--role", choices=("lead", "assistant"), required=True)
    args = root.parse_args(argv)
    try:
        ctx = lifecycle.cli_context(str(Path.cwd()), args.issue, args.role)
    except (lifecycle.RefusalError, UnavailableError) as error:
        return lifecycle.emit(lifecycle.cli_failure("status", args.issue, error))
    return lifecycle.emit(lifecycle.execute(ctx, "status", lambda: lifecycle.status(ctx)))
