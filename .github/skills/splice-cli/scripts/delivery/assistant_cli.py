"""Factory Assistant CLI: `splice.py assistant --issue N <command>` or
`splice.py assistant file --title=TITLE --body FILE`; prints one JSON result (exit 0, 2 refusal, 3 partial).

Every mutating command first runs one local queue step with your `gh`; `status` and `validate` are read-only.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from delivery import lifecycle, queue_step
from delivery.github import UnavailableError


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="splice.py assistant", description=__doc__)
    root.add_argument("--issue", type=int)
    commands = root.add_subparsers(dest="command", required=True)
    filing = commands.add_parser("file", help="Create a contract and place it in the delivery Project's Draft lane")
    filing.add_argument("--title", required=True, help="Literal issue title, used exactly as supplied")
    filing.add_argument("--body", type=Path, required=True, help="File path to the UTF-8 contract body")
    intake = commands.add_parser("intake", help="Place an externally filed contract in Draft")
    intake.add_argument("--issue", type=int, default=argparse.SUPPRESS)
    commands.add_parser("status", help="Read-only state and the commands allowed now")
    validate = commands.add_parser("validate", help="Validate the current or a candidate body; writes nothing")
    validate.add_argument("--body", type=Path, help="File path to a candidate UTF-8 body; defaults to the native body")
    approve = commands.add_parser(
        "approve", help="Re-validate and approve the exact revision; repair Approved only with no prior approval"
    )
    approve.add_argument("--contract", required=True, help="Exact revision identifier sha256:<digest>, not a file path")
    approve.add_argument("--source", required=True, help="Literal exact native approval message link")
    approve.add_argument(
        "--authority",
        choices=("human", "delegated-assistant", "assistant"),
        default="human",
        help="assistant: an afk-spec, afk-deliver or afk-fix contract, with --source naming what the human accepted",
    )
    approve.add_argument("--delegation", help="Literal scoped human delegation link, for delegated approval")
    approve.add_argument("--budget-reason", help="Why the Budget is outside its Tier's range (required then)")
    dispatch = commands.add_parser(
        "dispatch", help="Reserve with a new start token before Lead creation, or record the created Lead chat"
    )
    dispatch_mode = dispatch.add_mutually_exclusive_group(required=True)
    dispatch_mode.add_argument("--assistant", help="Literal link of this Assistant chat: reserve and print the token")
    dispatch_mode.add_argument("--lead", help="Literal exact native link of the created Lead chat")
    amend = commands.add_parser("amend", help="Replace the body with an approved digest (Draft, Input needed)")
    amend.add_argument("--body", type=Path, required=True, help="File path to the new UTF-8 body")
    amend.add_argument(
        "--contract", required=True, help="The current (old) revision identifier sha256:<digest>, not a file path"
    )
    amend.add_argument("--approval", required=True, help="Literal exact native approval link of the new digest")
    amend.add_argument("--budget-reason", help="Why the new Budget is outside its Tier's range (required then)")
    shelve = commands.add_parser(
        "shelve", help="Input needed, or Approved with no started Lead, to Draft on a recorded human decision"
    )
    shelve.add_argument("--source", required=True, help="Literal link or text of the human's decision")
    outcome = commands.add_parser(
        "learning-outcome", help="Record the human's outcome for a SPLICE-owned learnings entry of the issue"
    )
    outcome.add_argument("--entry", type=int, required=True, help="The entry's number among the issue's SPLICE entries")
    outcome.add_argument("--result", required=True, choices=("reported", "rejected"))
    outcome.add_argument("--source", required=True, help="The link to the report to SPLICE, or the human's reason")
    ack = commands.add_parser("ack", help="Settle an unreported completion whose Lead cannot close it")
    ack.add_argument("--source", required=True, help="Literal explanation, e.g. crashed or deleted Lead chat")
    close_parent = commands.add_parser(
        "close-parent", help="Close a grouping parent as completed once every sub-issue is closed as completed"
    )
    close_parent.add_argument("--source", required=True, help="Literal link or text the closure rests on")
    return root


def main(argv: list[str] | None = None) -> int:
    root = parser()
    args = root.parse_args(argv)
    if args.command == "file":
        if args.issue is not None:
            root.error("file creates a new issue; do not supply --issue")
    elif args.issue is None or args.issue <= 0:
        root.error("--issue must name a positive issue number")
    try:
        ctx = lifecycle.cli_context(str(Path.cwd()), args.issue or 0, "assistant")
    except (lifecycle.RefusalError, UnavailableError) as error:
        return lifecycle.emit(lifecycle.cli_failure(args.command, args.issue, error))

    def body(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise lifecycle.RefusalError("invalid-contract", f"{path} is unreadable: {error}") from error

    def run() -> dict[str, object]:
        if args.command == "file":
            return lifecycle.file_contract(ctx, args.title, body(args.body))
        if args.command == "intake":
            return lifecycle.intake(ctx)
        if args.command == "status":
            return lifecycle.status(ctx)
        if args.command == "validate":
            return lifecycle.validate(ctx, body(args.body) if args.body else None)
        if args.command == "approve":
            return lifecycle.approve(
                ctx, args.contract, args.source, args.authority, args.delegation, args.budget_reason
            )
        if args.command == "dispatch":
            return lifecycle.dispatch(ctx, args.assistant, args.lead)
        if args.command == "amend":
            return lifecycle.amend(ctx, body(args.body), args.contract, args.approval, args.budget_reason)
        if args.command == "learning-outcome":
            return lifecycle.learning_outcome(ctx, args.entry, args.result, args.source)
        if args.command == "ack":
            return lifecycle.ack(ctx, args.source)
        if args.command == "close-parent":
            return lifecycle.close_parent(ctx, args.source)
        return lifecycle.shelve(ctx, args.source)

    return lifecycle.emit(queue_step.run_command(ctx, args.command, run))
