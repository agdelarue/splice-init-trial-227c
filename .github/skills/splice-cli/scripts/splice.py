#!/usr/bin/env python3
"""SPLICE: the one command line behind the SPLICE skills, workflows and hooks.

Usage: splice.py <command> [arguments]   (splice.py <command> --help for each)

  lead          Delivery Lead lifecycle, in the Lead's own worktree: status, start, proof, queue, pause, report,
                resume, complete, watch, close
  assistant     Factory Assistant lifecycle, in the primary checkout: status, validate, approve, dispatch, amend,
                shelve, ack
  status        Read-only lifecycle state and the commands a role may run now
  ci            Used by SPLICE's reusable workflows: PR scope and gate, full-run selection, preview tags, promote and
                failure reports
  clean         Preview (default) or remove done deliveries' worktrees and branches
  learnings     Aggregate closure learnings into the learnings digest issue
  dependencies  Publish Renovate lookup results and maintain Draft ecosystem upgrade contracts
  usage         Export every recorded delivery usage record as CSV
  plan          The test plan for your diff: local commands to run before proof, PR checks CI will run;
                --propose drafts a test plan from an existing repository's workflows
  specs         The spec check: schema, requirements and scenarios, links, index coverage and conformance
  doctor        Readiness checks for this repository and clone; keeps this clone's post-checkout hook current
  setup         Seed the project-owned files (workflows, spec and research indexes, PR template, dependency
                upkeep) from the installed templates (previews unless --apply)
  upgrade       Move this checkout to another SPLICE release or preview release: its files, reusable workflows and
                pin (previews unless --apply); the one command that runs another release
  install       Run by /splice-init and upgrade as the fetched release: write its SPLICE files and pin, and make
                remote SPLICE workflow calls local
  github-setup  Labels, the delivery Project, the default-branch ruleset and Dependabot alerts

SPLICE lives in the repository (.github/skills/splice-*), pinned in .splice/config.json (spliceVersion,
spliceCommit). A repository runs one SPLICE, the pin on its default branch: an older checkout refuses until pulled,
and a newer one (an upgrade Lead's worktree) runs the default branch's copy. Linux, macOS or WSL2; Python 3.11+, git
and an authenticated gh.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

# SPLICE's code is committed in the repository: running it must leave no bytecode beside it.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

COMMANDS = {
    "lead": ("delivery.lead_cli", "main"),
    "assistant": ("delivery.assistant_cli", "main"),
    "status": ("delivery.status_cli", "main"),
    "ci": ("delivery.ci", "main"),
    "clean": ("delivery.clean", "main"),
    "learnings": ("delivery.digest", "main"),
    "dependencies": ("delivery.dependencies", "main"),
    "usage": ("delivery.usage_cli", "main"),
    "specs": ("delivery.specs", "main"),
    "plan": ("delivery.plan", "main"),
    "doctor": ("delivery.install", "doctor_main"),
    "setup": ("delivery.install", "setup_main"),
    "upgrade": ("delivery.install", "upgrade_main"),
    "install": ("delivery.install", "install_main"),
    "github-setup": ("delivery.github_setup", "main"),
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(__doc__)
        return 0
    if args[0] not in COMMANDS:
        print(f"splice.py: unknown command {args[0]!r}\n{__doc__}", file=sys.stderr)
        return 2
    from delivery import release
    from delivery.common import BlockedError, platform_problem

    try:
        problem = platform_problem()
        if problem:
            raise BlockedError(problem)
        entry = release.dispatch(args[0], args[1:])
        if entry is not None:
            release.hand_over(entry, args[0], args[1:])
    except (BlockedError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error), "command": args[0]}))
        return 3
    module, function = COMMANDS[args[0]]
    return int(getattr(importlib.import_module(module), function)(args[1:]))


if __name__ == "__main__":
    sys.exit(main())
