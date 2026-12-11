"""Closure learnings: the entry shape a Lead records with `splice.py lead close` and a learnings digest aggregates.

The digest's label names come from the configuration (`labels.learningsDigest`, `labels.learningsCollected`)."""

from __future__ import annotations

import re
from typing import Any

CATEGORIES = (
    "contract",
    "context",
    "dead-end",
    "tool-misuse",
    "missing-tool",
    "slow-or-flaky",
    "environment",
    "harness",
    "drift",
    "rework",
    "human-wait",
    "other",
)
FIELDS = ("category", "what", "evidence", "cost", "fix", "fix_owner")
# The fixed `fix_owner` of a fix that belongs to SPLICE core (its skills, agent, instructions, splice.py or
# reusable workflows), which the learnings digest lists in its own section until the human reports or rejects it.
SPLICE_OWNER = "splice"
# A `fix_owner` naming SPLICE core in another form; it must be exactly `splice`. A project's own `.splice/`
# configuration is the project's, not SPLICE core.
_SPLICE_NAMED = re.compile(
    r"(?i)^\s*splice\s*$|\bsplice\s+(core|plugin|skills?|agent|engine|cli)\b|skills/splice-|\bsplice\.py\b"
    r"|\bsplice-(cli|setup|delivery|factory|github|spec)"
)
# A path of a SPLICE-owned file (the pinned release's files in the repository), which no project fix may target.
_SPLICE_PATH = re.compile(
    r"\.github/(?:skills/splice-[\w.-]*|agents/splice-[\w.-]*|instructions/splice[\w.-]*|ISSUE_TEMPLATE/splice-[\w.-]*)"
    r"|\bsplice\.instructions\.md\b|\bsplice-contract\.yml\b|\bsplice-factory-assistant\.agent\.md\b"
)
OUTCOMES = ("reported", "rejected")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def entry_problems(entry: object, index: int) -> list[str]:
    """Why one entry is not exactly {category, what, evidence, cost, fix, fix_owner} of single-line text."""
    if not isinstance(entry, dict) or set(entry) != set(FIELDS):
        return [f"entry {index}: needs exactly the fields {', '.join(FIELDS)}"]
    problems = [
        f"entry {index}: {name} must be nonempty single-line text"
        for name in FIELDS
        if not isinstance(entry[name], str) or not entry[name].strip() or _CONTROL.search(entry[name])
    ]
    if not problems and entry["category"] not in CATEGORIES:
        problems.append(f"entry {index}: category {entry['category']!r} is not one of {', '.join(CATEGORIES)}")
    if not problems and entry["cost"] != "unknown" and not re.search(r"\d", entry["cost"]):
        problems.append(f"entry {index}: cost is a measured time or `unknown`")
    return problems


def owner_problems(entries: list[dict[str, str]]) -> list[str]:
    """Entries whose `fix_owner` names SPLICE core other than as exactly `splice`, or whose fix targets a SPLICE-owned
    file without that owner (SPLICE's files always equal the pinned release, so such a fix is contributed to SPLICE);
    checked when a Lead records them."""
    problems = []
    for index, entry in enumerate(entries, 1):
        if entry["fix_owner"] == SPLICE_OWNER:
            continue
        if _SPLICE_NAMED.search(entry["fix_owner"]):
            problems.append(
                f"entry {index}: a fix owned by SPLICE core names fix_owner exactly `{SPLICE_OWNER}`, "
                f"not {entry['fix_owner']!r}"
            )
        elif target := _SPLICE_PATH.search(entry["fix"]):
            problems.append(
                f"entry {index}: its fix targets the SPLICE-owned {target[0]}, which always equals the pinned "
                f"release: name fix_owner exactly `{SPLICE_OWNER}` to contribute it to SPLICE"
            )
    return problems


def splice_owned(entry: dict[str, str]) -> bool:
    return entry["fix_owner"] == SPLICE_OWNER


def parse_entries(body: object) -> list[dict[str, str]]:
    """The entries of a `{"entries": [...]}` body; an empty list is an explicit "no learnings". ValueError otherwise."""
    if not isinstance(body, dict) or set(body) != {"entries"} or not isinstance(body["entries"], list):
        raise ValueError('learnings body must be exactly {"entries": [...]}')
    entries: list[Any] = body["entries"]
    problems = [problem for index, entry in enumerate(entries, 1) for problem in entry_problems(entry, index)]
    if problems:
        raise ValueError("; ".join(problems))
    return [{name: str(entry[name]).strip() for name in FIELDS} for entry in entries]


def digest_labels(config: dict[str, Any]) -> tuple[str, str]:
    """The configured (digest, collected) label names."""
    labels = config["labels"]
    return str(labels["learningsDigest"]), str(labels["learningsCollected"])
