"""Publish Renovate lookup results as a notification and ordinary Draft upgrade contracts.

The pinned Renovate runs with dryRun=lookup, so even a tick and a write-capable App cannot create a branch.
Its JSON debug record `packageFiles with updates` is the input, not dashboard checkbox text.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from delivery import lifecycle, release
from delivery.common import BlockedError, Gh
from delivery.contract import revision
from delivery.digest import GitHubSource
from delivery.github import DRAFT, UnavailableError

MARKER = "<!-- splice-dependency-upgrade:"
HOLD_SECTION = re.compile(r"(?ims)^#{2,3} Held items\s*\n(.*?)(?=^#{1,3} |\Z)")
# Managers sharing a manifest/lock family are one ecosystem, not separate upgrades.
ECOSYSTEMS = {
    "pip_requirements": "python",
    "pip_setup": "python",
    "pep621": "python",
    "poetry": "python",
    "pipenv": "python",
    "uv": "python",
}


def title(ecosystem: str) -> str:
    return f"Upgrade {ecosystem} dependencies"


def marker(ecosystem: str) -> str:
    return f"{MARKER}{ecosystem} -->"


def lookup(path: Path, repository: str) -> dict[str, Any]:
    found = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            if record.get("repository") != repository:
                continue
            if record.get("level", 0) >= 50:
                raise BlockedError("Renovate reported an error; no contracts were refreshed")
            if record.get("msg") == "packageFiles with updates":
                found.append(record["config"])
    if len(found) != 1 or not isinstance(found[0], dict):
        raise BlockedError("Expected one pinned Renovate lookup result for this repository")
    return found[0]


def updates(
    package_files: dict[str, Any], splice: str, repository: str, now: datetime
) -> tuple[dict[str, list[str]], list[str]]:
    grouped: dict[str, set[str]] = {}
    dashboard: set[str] = set()
    for manager, files in package_files.items():
        ecosystem = ECOSYSTEMS.get(manager, manager)
        for file in files:
            for dep in file["deps"]:
                if dep.get("lookupFailed"):
                    raise BlockedError(f"Renovate lookup failed for {dep.get('depName')}")
                name = dep.get("packageName") or dep.get("depName")
                own_pin = (
                    file["packageFile"] == ".splice/config.json"
                    and name == splice
                    and dep.get("datasource") == "github-releases"
                )
                for update in dep.get("updates", []):
                    target = update.get("newValue") or update.get("newVersion") or update.get("newDigest")
                    if not name or not target or not re.fullmatch(r"[\w.-]+", ecosystem):
                        raise BlockedError("Renovate returned an update without a package, target or manager")
                    timestamp = update.get("releaseTimestamp")
                    published = datetime.fromisoformat(timestamp.replace("Z", "+00:00")) if timestamp else None
                    if not (own_pin and repository == splice):
                        if update.get("pendingChecks"):
                            continue
                        # The pinned Renovate age-checks digest updates separately and marks held ones
                        # pendingChecks; its digest result intentionally has no releaseTimestamp.
                        if update.get("updateType") not in {"digest", "pinDigest"} and (
                            published is None or now - published < timedelta(days=7)
                        ):
                            continue
                    current = dep.get("currentValue") or ""
                    if dep.get("currentDigest"):
                        current += f"@{dep['currentDigest']}"
                    if update.get("newDigest"):
                        target = f"{update.get('newValue') or ''}@{update['newDigest']}"
                    line = (
                        f"- `{name}`: `{current}` -> `{target}` "
                        f"({update.get('updateType', 'update')}; `{file['packageFile']}`)"
                    )
                    dashboard.add(line)
                    if not own_pin:
                        grouped.setdefault(ecosystem, set()).add(line)
    return {key: sorted(value) for key, value in sorted(grouped.items())}, sorted(dashboard)


def held_items(pulls: list[dict[str, Any]], ecosystem: str) -> str:
    previous = sorted(
        (pull for pull in pulls if pull.get("merged_at") and pull["title"] == title(ecosystem)),
        key=lambda pull: pull["merged_at"],
        reverse=True,
    )
    if not previous:
        return "None."
    section = HOLD_SECTION.search(previous[0].get("body") or "")
    if not section or section[1].strip() == "None.":
        return "None."
    items = re.split(r"(?m)^(?=- )", section[1].strip())
    items = [item.strip() for item in items if item.strip()]

    def support_end(item: str) -> str:
        match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", item)
        return match[0] if match else "9999-12-31"

    return "\n".join(sorted(items, key=support_end))


def body(ecosystem: str, pending: list[str], holds: str, dashboard: str) -> str:
    return (
        f"{marker(ecosystem)}\n\n## Goal\n\nUpgrade the {ecosystem} ecosystem's pending dependencies.\n\n"
        "## Kind\n\nafk-deliver\n\n## Boundaries\n\n**Decided**\n\n"
        "- Detection files Draft work only; review, approval and explicit human dispatch go are still required.\n\n"
        "**In scope**\n\n- Every pending patch, minor, digest and major update below, and the ecosystem's held items.\n"
        "- A Delivery Lead updates the manifests and locks and delivers through the CI lane.\n"
        "- Address every major update's upgrade-guide items in the PR and run the ecosystem's tests.\n\n"
        "### Pending updates\n\n" + "\n".join(pending) + "\n\n### Held items\n\n" + holds + "\n\n"
        "**Out of scope**\n\n- Product or data changes and SPLICE's own upgrades.\n"
        "- Adopting a held major without the human's agreement.\n\n## Acceptance criteria\n\n"
        "| AC | Criterion | Judged by | Evidence |\n|---|---|---|---|\n"
        "| AC1 | No specified behavior changes | hard: spec-conformance | Contract-aware spec check |\n"
        "| AC2 | The ecosystem's tests pass on the updated lock | hard: ecosystem tests | Command and result |\n"
        "| AC3 | Each major update's upgrade-guide items are addressed and every held item is recorded in the PR "
        "with its reason and published support end date | agentic: read-only review | PR review |\n\n"
        f"## References\n\n- {dashboard}\n\n## Tier and Budget\n\nroutine, 25\n"
    )


def maintain(
    ctx: lifecycle.Context,
    pending: dict[str, list[str]],
    pulls: list[dict[str, Any]],
    dashboard: str,
) -> list[dict[str, Any]]:
    """Use lifecycle filing/intake/amendment without stepping the delivery queue or starting CI."""
    existing = ctx.gh.open_issue_bodies()
    pending = dict(pending)
    for _number, text in existing:
        match = re.match(r"<!-- splice-dependency-upgrade:([\w.-]+) -->", text)
        if match:
            pending.setdefault(match[1], [])
    if pending and ctx.gh.viewer() not in ctx.settings.trusted_authors:
        raise BlockedError(
            "Draft filing and amendment require SPLICE_PROJECT_TOKEN belonging to a configured "
            "delivery.trustedAuthors account; no contracts were changed"
        )
    results = []
    for ecosystem, items in pending.items():
        matches = [
            number
            for number, text in existing
            if marker(ecosystem) in text or ctx.gh.issue(number).title == title(ecosystem)
        ]
        if len(matches) > 1:
            raise BlockedError(f"Multiple open {ecosystem} upgrade contracts; Assistant reconciliation required")
        proposed = body(ecosystem, items, held_items(pulls, ecosystem), dashboard)
        if not matches:
            result = lifecycle.file_contract(ctx, title(ecosystem), proposed)
            ctx.gh.add_label(ctx.issue, str(ctx.settings.config["labels"]["dependencies"]))
        else:
            ctx.issue = matches[0]
            issue = ctx.gh.issue(ctx.issue)
            if not issue.has_item:
                lifecycle.intake(ctx)
                issue = ctx.gh.issue(ctx.issue)
            if marker(ecosystem) in issue.body:
                # Preserve the Assistant's reviewed boundaries, criteria, sizing and holds.
                lines = "\n".join(items) or "None."
                proposed, count = re.subn(
                    r"(?s)(### Pending updates\n\n).*?(\n\n### Held items\n)",
                    lambda match, lines=lines: match[1] + lines + match[2],
                    issue.body,
                    count=1,
                )
                if count != 1:
                    raise BlockedError(f"Upgrade #{ctx.issue} has no pending-updates section")
            if issue.body == proposed:
                result = {"issue": ctx.issue, "state": "unchanged"}
            elif issue.lane == DRAFT:
                result = lifecycle.amend(ctx, proposed, revision(issue.body), dashboard)
            else:
                # Started contracts require their Lead's recorded human answer; never manufacture one.
                proposal = (
                    "Dependency Dashboard detected changed updates. Factory Assistant: review through the "
                    "ordinary amendment rules; a started delivery needs its Lead's recorded human answer.\n\n"
                    + proposed
                )
                if not any(comment.body == proposal for comment in ctx.gh.comments(ctx.issue)):
                    ctx.gh.comment(ctx.issue, proposal)
                result = {"issue": ctx.issue, "state": "amendment-required"}
            ctx.gh.add_label(ctx.issue, str(ctx.settings.config["labels"]["dependencies"]))
        results.append(result)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--renovate-log", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        ctx = lifecycle.cli_context(str(Path.cwd()), 0, "assistant")
        lifecycle.assistant_checkout(ctx)
        source = GitHubSource(Gh(ctx.settings.repository))
        pending, listed = updates(
            lookup(args.renovate_log, ctx.settings.repository),
            release.repository(),
            ctx.settings.repository,
            datetime.now(UTC),
        )
        dashboards = [
            item
            for item in source._pages(f"repos/{source.repo}/issues?state=open")
            if "pull_request" not in item and item["title"] == "Dependency Dashboard"
        ]
        if len(dashboards) > 1:
            raise BlockedError("Multiple Dependency Dashboards; Assistant reconciliation required")
        notification = (
            "A notification, not a contract: no lane, approval or dispatch.\n\n"
            f"Last checked: {datetime.now(UTC).isoformat()}\n\n"
            + ("\n".join(listed) if listed else "No eligible pending updates.")
            + "\n"
        )
        if dashboards:
            item = dashboards[0]
            source.edit_body(int(item["number"]), notification)
        else:
            item = source.create_issue("Dependency Dashboard", notification, [])
        pulls = (
            source._pages(f"repos/{source.repo}/pulls?state=closed&base={ctx.settings.default_branch}")
            if pending
            else []
        )
        results = maintain(ctx, pending, pulls, str(item["html_url"]))
        print(json.dumps({"ok": True, "contracts": results}))
        return 0
    except (
        BlockedError,
        UnavailableError,
        lifecycle.RefusalError,
        lifecycle.PartialWriteError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ) as error:
        print(json.dumps({"ok": False, "error": str(error)}))
        return 1
