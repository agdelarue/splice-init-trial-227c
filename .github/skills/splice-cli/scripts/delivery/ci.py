"""CI scope and gate, scheduled full runs that tag previews, preview promotion and full-run failure contracts."""

from __future__ import annotations

import argparse
import base64
import fnmatch
import html
import io
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree

from delivery.common import BlockedError, Gh, commit, git, load_config, repository, workflows
from delivery.contract import (
    DEFAULT_TIERS,
    ContractError,
    classification,
    contract_mode,
    execution_profile,
    post_merge_criteria,
    tier_budget,
    tiers,
    validate_contract,
    workflow_owned_criteria,
)

FULL_TITLE = re.compile(r"Full CI ([0-9a-f]{40})")
FULL_AUTOMATIC_EVENTS = frozenset({"push", "schedule"})
FULL_EVENTS = FULL_AUTOMATIC_EVENTS | {"workflow_dispatch"}
# Runs created this long before a history window are still read: an automatic run may wait in its concurrency
# group behind a running full validation before its select job starts.
FULL_LOOKBACK = timedelta(days=1)
VALIDATE_PREFIX = "validate / "
# The PR Merge gate job before SPLICE ran from reusable workflows (now `gate / CI gate`).
LEGACY_GATE_JOB = "CI gate"
# The Preview Release `select` job calling SPLICE's splice-full-select.yml, whose job is named `Select`.
SELECT_JOB = "select / Select"
PREVIEW_TAG = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)-preview\.([1-9]\d*)")
RELEASE_TAG = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
FIRST_VERSION = (0, 1, 0)
BUMPS = ("minor", "major", "patch")
# Recorded on a release tag by promote; the version later previews count toward. Absent means minor.
NEXT_BUMP_LINE = re.compile(r"^Next version bump: (major|minor|patch)$", re.M)
TAGS_QUERY = """query($owner:String!,$name:String!,$cursor:String){repository(owner:$owner,name:$name){
  refs(refPrefix:"refs/tags/",first:100,after:$cursor){nodes{name target{__typename oid
  ... on Tag{message target{__typename oid}}}} pageInfo{hasNextPage endCursor}}}}"""
FAILED_JOB_CONCLUSIONS = frozenset({"failure", "timed_out"})
FAILURE_TEMPLATE = Path(__file__).resolve().parents[2] / "assets/full-ci-failure.md"
# GitHub serves reads without read-after-write consistency: a just-written tag ref or tag object may answer 404 for
# a few seconds. Provisional bound, not a measured lag distribution; the wait is seconds against a full run.
TAG_READBACK_SECONDS = 60
TAG_READBACK_POLL_SECONDS = 2
# Keeps the failure contract well under GitHub's issue body limit.
CANDIDATE_LIMIT = 50
# The execution tier a failure contract declares when the repository configures execution profiles and has it;
# otherwise the first configured tier.
FAILURE_TIER = "standard"
# The failure contract's key: the newest preview tag (or `none`) its range starts from.
FAILURE_KEY_PREFIX = "<!-- splice-full-failure preview="
FAILURE_KEY = FAILURE_KEY_PREFIX + "{preview} -->"
# The approval authority of the failure reporter, which approves only the failure contract it filed.
REPORTER = "full-failure-reporter"


STAGES = ("local", "pr", "full")
SUITE_KEYS = frozenset({"jobs", "stages", "local", "narrow", "junit", "skippable", "exemptWhenTargeted"})


@dataclass(frozen=True)
class Suite:
    """One test suite of the test plan: where it must pass (`stages`: `local`, `pr`, `full`), how a Lead runs it
    (`local`, a shell command; `{files}` takes the narrowed test files), how CI runs it (`jobs`, workflow job ids)
    and an optional project command narrowing what runs locally for a diff (`narrow`)."""

    name: str
    jobs: tuple[str, ...]
    stages: frozenset[str]
    local: str | None = None
    narrow: str | None = None
    # Per CI job, the names (globs) of the JUnit XML artifacts it uploads; full-run failure contracts list the failing
    # tests of the jobs that failed.
    junit: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Jobs that may legitimately skip when the suite is selected (a skipped one passes; a failed or cancelled one does
    # not), and jobs not required at all on a targeted run.
    skippable: frozenset[str] = frozenset()
    exempt_when_targeted: frozenset[str] = frozenset()


def _suite(name: str, value: object, full_only: set[str], local_commands: dict[str, Any]) -> Suite:
    if isinstance(value, list):
        # The earlier form: CI jobs only; `fullOnlySuites` and `localCommands` give its stages.
        if not value:
            raise BlockedError(f"ci.suites.{name} must name at least one job")
        stages = {"full"} if name in full_only else {"pr", "full"}
        local = local_commands.get(name)
        if local is not None:
            stages.add("local")
        return Suite(name, tuple(str(job) for job in value), frozenset(stages), local)
    if not isinstance(value, dict) or set(value) - SUITE_KEYS:
        raise BlockedError(f"ci.suites.{name} must be a job list or an object with {', '.join(sorted(SUITE_KEYS))}")
    if name in full_only or name in local_commands:
        raise BlockedError(f"ci.suites.{name}: give its stages and local command in the suite, not fullOnlySuites")
    jobs, stages = value.get("jobs") or [], value.get("stages")
    local, narrow = value.get("local"), value.get("narrow")
    if not isinstance(stages, list) or not stages or set(stages) - set(STAGES):
        raise BlockedError(f"ci.suites.{name}.stages must list one or more of {', '.join(STAGES)}")
    if not isinstance(jobs, list) or not all(isinstance(job, str) and job for job in jobs):
        raise BlockedError(f"ci.suites.{name}.jobs must be workflow job ids")
    if {"pr", "full"} & set(stages) and not jobs:
        raise BlockedError(
            f"ci.suites.{name} runs in CI ({', '.join(sorted({'pr', 'full'} & set(stages)))}) but has no jobs"
        )
    if ("local" in stages) != (isinstance(local, str) and bool(local.strip())):
        raise BlockedError(f"ci.suites.{name}: a local stage needs a local command, and a local command a local stage")
    if narrow is not None and (not isinstance(narrow, str) or not narrow.strip() or "local" not in stages):
        raise BlockedError(f"ci.suites.{name}.narrow must be a command of a suite with a local stage")
    if isinstance(local, str) and "{files}" in local and narrow is None:
        raise BlockedError(f"ci.suites.{name}.local takes {{files}} only with a narrow command that lists them")
    junit = value.get("junit") or {}
    if (
        not isinstance(junit, dict)
        or set(junit) - set(jobs)
        or not all(
            isinstance(names, list) and names and all(isinstance(n, str) and n for n in names)
            for names in junit.values()
        )
    ):
        raise BlockedError(f"ci.suites.{name}.junit must map its jobs to the JUnit artifact names each uploads")
    optional = {}
    for key in ("skippable", "exemptWhenTargeted"):
        listed = value.get(key) or []
        if not isinstance(listed, list) or set(listed) - set(jobs):
            raise BlockedError(f"ci.suites.{name}.{key} must list jobs of the suite")
        optional[key] = frozenset(listed)
    return Suite(
        name,
        tuple(jobs),
        frozenset(stages),
        local,
        narrow,
        tuple((job, tuple(names)) for job, names in junit.items()),
        optional["skippable"],
        optional["exemptWhenTargeted"],
    )


class CiConfig:
    """Validated view of the `ci` configuration section: the test plan (suites and their stages), the path rules that
    select suites for a diff, and the workflows that run them."""

    def __init__(self, config: dict[str, Any]) -> None:
        ci = config["ci"]
        self.default_branch = str(config["defaultBranch"])
        labels = config["labels"]
        self.intake_label = str(labels["intake"])
        self.full_failure_label = str(labels["fullFailure"])
        # Read only when a failure contract is filed, so a malformed value never blocks the other commands.
        self.execution_profiles = config.get("executionProfiles")
        # Each workflow's identity: its configured file plus the aliases a rename still recognizes.
        self.pr_merge, self.preview_release = workflows(config)
        self.gate_job = str(ci["gateJob"])
        self.always_jobs = tuple(ci["alwaysJobs"])
        full_only = set(ci.get("fullOnlySuites") or [])
        local_commands = ci.get("localCommands") or {}
        if not isinstance(local_commands, dict) or not all(
            isinstance(command, str) and command.strip() for command in local_commands.values()
        ):
            raise BlockedError("ci.localCommands must map suite names to shell commands")
        if not isinstance(ci["suites"], dict) or not ci["suites"]:
            raise BlockedError("ci.suites must name at least one suite")
        self.plan: dict[str, Suite] = {
            str(name): _suite(str(name), value, full_only, local_commands) for name, value in ci["suites"].items()
        }
        if (full_only | set(local_commands)) - self.plan.keys():
            raise BlockedError("ci.fullOnlySuites or ci.localCommands names an unknown suite")
        # CI jobs by suite: every suite that runs in CI.
        self.suites: dict[str, tuple[str, ...]] = {name: s.jobs for name, s in self.plan.items() if s.jobs}
        self.pr_suites = tuple(name for name, s in self.plan.items() if "pr" in s.stages)
        self.full_suites = tuple(name for name, s in self.plan.items() if "full" in s.stages)
        self.local_suites = tuple(name for name, s in self.plan.items() if "local" in s.stages)
        self.full_only = tuple(name for name in self.full_suites if name not in self.pr_suites)
        owners: dict[str, list[str]] = {}
        for name, suite in self.plan.items():
            for job in suite.jobs:
                owners.setdefault(job, []).append(name)
        # A job several suites share reports a verdict per suite (its `verdicts` output); the gate reads them.
        self.shared_jobs = {job: tuple(names) for job, names in owners.items() if len(names) > 1}
        command = ci.get("scopeCommand")
        if command is not None and not (isinstance(command, str) and command.strip()):
            raise BlockedError("ci.scopeCommand must be a shell command or null")
        # A project command run in the scope job on the same selection; its JSON is the `project` scope output.
        self.scope_command: str | None = command
        revert = ci.get("revertAfterMinutes")
        if revert is not None and (isinstance(revert, bool) or not isinstance(revert, int) or revert <= 0):
            raise BlockedError("ci.revertAfterMinutes must be a positive whole number of minutes, or null")
        # How long a full-run failure contract waits for a fix-forward before reverting the identified culprit.
        self.revert_after: int | None = revert
        files = ci.get("versionFiles") or []
        if not isinstance(files, list) or not all(
            isinstance(item, dict)
            and set(item) == {"path", "key"}
            and isinstance(item["path"], str)
            and item["path"].strip()
            and isinstance(item["key"], str)
            and item["key"].strip()
            for item in files
        ):
            raise BlockedError('ci.versionFiles must be a list of {"path": "<JSON file>", "key": "<dotted key>"}')
        # JSON files whose value at the dotted key must already hold a release's version (without the `v`) at the
        # preview commit promote releases: the version bump lands in a PR before the release.
        self.version_files: tuple[tuple[str, str], ...] = tuple((item["path"], item["key"]) for item in files)
        hours = ci["fullRunIntervalHours"]
        if isinstance(hours, bool) or not isinstance(hours, int | float) or hours <= 0:
            raise BlockedError("ci.fullRunIntervalHours must be a positive number")
        self.full_interval = timedelta(hours=hours)
        self.areas: dict[str, tuple[str, ...]] = {}
        for area, suites in ci["areas"].items():
            expanded = tuple(self.plan) if "*" in suites else tuple(suites)
            if set(expanded) - self.plan.keys():
                raise BlockedError(f"ci.areas.{area} names an unknown suite")
            self.areas[area] = expanded
        # Path rules: the first rule with an `area` gives a path its area; every matching rule's `add` adds suites.
        self.rules: tuple[tuple[str, tuple[str, ...]], ...] = ()
        self.additions: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = ()
        for rule in ci["areaRules"]:
            paths, area, add = tuple(rule.get("paths") or ()), rule.get("area"), tuple(rule.get("add") or ())
            if not paths or (area is None and not add) or set(rule) - {"area", "paths", "add"}:
                raise BlockedError("ci.areaRules entries need paths and an area, suites to add, or both")
            if area is not None:
                self.rules += ((str(area), paths),)
            if add:
                if set(add) - self.plan.keys():
                    raise BlockedError(
                        f"ci.areaRules adds unknown suites: {', '.join(sorted(set(add) - self.plan.keys()))}"
                    )
                self.additions += ((paths, add),)
        unknown = {area for area, _ in self.rules} - self.areas.keys()
        if unknown:
            raise BlockedError(f"ci.areaRules uses undefined areas: {', '.join(sorted(unknown))}")

    @property
    def all_jobs(self) -> frozenset[str]:
        return frozenset({*self.always_jobs, *(job for jobs in self.suites.values() for job in jobs)})

    @property
    def validate_gate(self) -> str:
        """The CI gate's job name inside a full run, which calls the PR Merge workflow as job `validate`."""
        return VALIDATE_PREFIX + self.gate_job

    @property
    def recorded_gates(self) -> frozenset[str]:
        """Gate names a past full run may carry: the current one, and the in-repository `CI gate` job SPLICE used
        before it ran from reusable workflows, so previews tagged before that upgrade can still be promoted."""
        return frozenset({self.validate_gate, VALIDATE_PREFIX + LEGACY_GATE_JOB})


def changed_paths(raw: str) -> list[str]:
    """Paths from `git diff --name-status -z`, including both sides of renames and copies."""
    fields = raw.split("\0")
    if fields[-1] != "":
        raise BlockedError("Incomplete NUL-delimited diff")
    paths: list[str] = []
    index = 0
    while index < len(fields) - 1:
        status = fields[index]
        if not re.fullmatch(r"(?:[ACDMRTUXB]|[RC]\d+)", status):
            raise BlockedError("Unknown diff status; scope cannot be established")
        count = 2 if status[0] in "RC" else 1
        names = fields[index + 1 : index + 1 + count]
        if len(names) != count or any(not name for name in names):
            raise BlockedError("Incomplete diff entry")
        paths.extend(names)
        index += count + 1
    return paths


def path_matches(path: str, pattern: str) -> bool:
    """An area-rule pattern: a prefix ending in `/`, a glob over the whole path (`*` crosses directories), else an
    exact path."""
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if any(char in pattern for char in "*?["):
        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern


def path_area(path: str, ci: CiConfig) -> str | None:
    """First matching area for a plain relative path, or None when unmapped."""
    if path.startswith("/") or any(part in {"", ".", ".."} for part in path.split("/")):
        return None
    for area, patterns in ci.rules:
        if any(path_matches(path, pattern) for pattern in patterns):
            return area
    return None


def select_suites(paths: list[str], ci: CiConfig) -> dict[str, Any]:
    """The suites a diff selects, in configured order: each path's area (the first area rule it matches) plus every
    matching rule's added suites; an unmapped path or an empty diff selects every suite. `suites` keeps the PR stage,
    `local` the local stage, `selected` every stage."""
    by_area: dict[str, list[str]] = {}
    selected: set[str] = set()
    for path in paths:
        area = path_area(path, ci)
        by_area.setdefault(area or "unmapped", []).append(path)
        selected |= set(ci.areas[area]) if area is not None else set(ci.plan)
        for patterns, add in ci.additions:
            if any(path_matches(path, pattern) for pattern in patterns):
                selected |= set(add)
    if not paths:
        by_area["unmapped"] = []
        selected = set(ci.plan)
    return {
        "areas": by_area,
        "selected": [suite for suite in ci.plan if suite in selected],
        "suites": [suite for suite in ci.pr_suites if suite in selected],
        "local": [suite for suite in ci.local_suites if suite in selected],
    }


def exact_suites(value: str, ci: CiConfig) -> list[str]:
    """Every full suite, or an explicit distinct comma-separated subset of the suites CI runs (a targeted run)."""
    if not value:
        return list(ci.full_suites)
    requested = [suite.strip() for suite in value.split(",")]
    if any(suite not in ci.suites for suite in requested) or len(set(requested)) != len(requested):
        raise BlockedError(f"Suites must be distinct comma-separated names from: {', '.join(ci.suites)}")
    return [suite for suite in ci.suites if suite in requested]


def git_output(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, text=True, capture_output=True, timeout=60).stdout.strip()


def _diff_paths(base: str, head: str, *, merge_base: bool) -> list[str]:
    spec = [f"{base}...{head}"] if merge_base else [base, head]
    raw = subprocess.run(
        ["git", "diff", "--name-status", "-z", "--find-renames", *spec, "--"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    return changed_paths(raw)


def is_ancestor(ancestor: str, descendant: str) -> bool:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant], capture_output=True, text=True, timeout=60
    )
    if result.returncode not in {0, 1}:
        raise BlockedError(f"Ancestry of {ancestor} is unknown: {result.stderr.strip()}")
    return result.returncode == 0


def scope(event: dict[str, Any], ref: str, ci: CiConfig, suites: str = "") -> dict[str, str]:
    """Exact-commit runs (`ref`) select every suite or an explicit subset; a PR selects only PR suites."""
    if ref:
        target = commit(ref)
        if git_output("cat-file", "-t", target) != "commit":
            raise BlockedError("Exact CI candidate is not a commit")
        if not is_ancestor(target, f"origin/{ci.default_branch}"):
            raise BlockedError(f"Exact CI candidate is not reachable from {ci.default_branch}")
        selected = exact_suites(suites, ci)
        mode = "targeted" if suites else "exact"
        outputs = {
            "mode": mode,
            "suites": json.dumps(selected),
            "areas": "[]",
            "candidate": target,
            "base": "",
            "targeted": "true" if suites else "false",
        }
        return {
            **outputs,
            "project": project_scope(ci, outputs, [], {}),
            "summary": f"### CI scope: {mode}\n\nCommit: `{target}`\n\nSuites: {', '.join(selected)}\n",
        }
    if suites:
        raise BlockedError("Suite overrides require an exact-commit run")
    pr = event.get("pull_request")
    if not isinstance(pr, dict) or pr["base"]["ref"] != ci.default_branch:
        raise BlockedError(f"Expected a {ci.default_branch}-targeted PR or an exact commit")
    base, head = commit(pr["base"]["sha"]), commit(pr["head"]["sha"])
    paths = _diff_paths(base, head, merge_base=True)
    selection = select_suites(paths, ci)
    selected = selection["suites"]
    mode = "full" if selected and selected == list(ci.pr_suites) else "scoped" if selected else "docs"
    outputs = {
        "mode": mode,
        "suites": json.dumps(selected),
        "areas": json.dumps(sorted(selection["areas"])),
        "candidate": head,
        "base": base,
        "targeted": "false",
    }
    areas = {path: area for area, items in selection["areas"].items() for path in items}
    return {
        **outputs,
        "project": project_scope(ci, outputs, paths, areas),
        "summary": scope_summary(selection, mode, ci),
    }


def project_scope(ci: CiConfig, outputs: dict[str, str], paths: list[str], areas: dict[str, str]) -> str:
    """The `project` scope output: `{}`, or the JSON object `ci.scopeCommand` prints for this selection. It runs in
    the checkout and reads one JSON object on stdin: mode, paths, areas (path -> area), suites (the selected CI suites),
    candidate, base and targeted."""
    if ci.scope_command is None:
        return "{}"
    given = {
        "mode": outputs["mode"],
        "paths": paths,
        "areas": areas,
        "suites": json.loads(outputs["suites"]),
        "candidate": outputs["candidate"],
        "base": outputs["base"],
        "targeted": outputs["targeted"] == "true",
    }
    try:
        ran = subprocess.run(
            ci.scope_command,
            shell=True,
            input=json.dumps(given),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BlockedError(f"ci.scopeCommand failed: {error}") from error
    if ran.returncode:
        detail = (ran.stderr or ran.stdout).strip().splitlines()[-1:] or [""]
        raise BlockedError(f"ci.scopeCommand exited {ran.returncode}: {detail[0]}")
    try:
        value = json.loads(ran.stdout)
    except json.JSONDecodeError as error:
        raise BlockedError(f"ci.scopeCommand must print one JSON object: {error}") from error
    if not isinstance(value, dict):
        raise BlockedError("ci.scopeCommand must print one JSON object")
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def scope_summary(selection: dict[str, Any], mode: str, ci: CiConfig) -> str:
    lines = [
        f"### CI scope: {mode}",
        "",
        f"Suites: {', '.join(selection['suites']) or 'none (always-run checks only)'}",
        "",
    ]
    if ci.full_only:
        lines += [f"Full runs only: {', '.join(ci.full_only)}", ""]
    lines += ["| Area | Files | Suites | Examples |", "|---|---|---|---|"]
    for area, paths in sorted(selection["areas"].items()):
        suites = ", ".join(ci.areas.get(area, ci.pr_suites)) or "-"
        examples = ", ".join(f"`{path}`" for path in paths[:3]) + (", ..." if len(paths) > 3 else "")
        lines.append(f"| {area} | {len(paths)} | {suites} | {examples} |")
    return "\n".join(lines) + "\n"


def aggregate(needs: dict[str, Any], ci: CiConfig, self_job: str = "") -> None:
    """Fail unless every always-run job succeeded and every selected suite passed. `self_job` names the configured
    job running this aggregation (a canary gate), which cannot depend on itself and is still running.

    A suite passes when each of its jobs succeeded, or skipped and either is declared `skippable` or a sibling job
    covered the suite (it succeeded and its `verdicts` output, a JSON object suite -> verdict, says `pass` for it); on a
    targeted run its `exemptWhenTargeted` jobs are not required at all. A job that succeeded and reports a verdict for
    the suite must report `pass`, and a job several suites share must report one.
    """
    if self_job:
        needs = {**needs, self_job: {"result": "success", "outputs": {}}}
    missing_wiring = sorted(ci.all_jobs - needs.keys())
    if missing_wiring:
        raise BlockedError(f"The gate job does not depend on configured jobs: {', '.join(missing_wiring)}")
    outputs = needs.get("scope", {}).get("outputs", {})
    try:
        suites = json.loads(outputs.get("suites", ""))
    except json.JSONDecodeError:
        suites = None
    if not isinstance(suites, list) or any(suite not in ci.suites for suite in suites):
        raise BlockedError("Scope output is missing or invalid")
    targeted = outputs.get("targeted") == "true"
    failed = sorted(name for name in ci.always_jobs if needs.get(name, {}).get("result") != "success")
    problems = []
    for name in suites:
        suite = ci.plan[name]
        verdicts = {job: _verdict(needs.get(job, {}), name) for job in suite.jobs}
        covered = any(needs.get(job, {}).get("result") == "success" and verdicts[job] == "pass" for job in suite.jobs)
        for job in suite.jobs:
            if targeted and job in suite.exempt_when_targeted:
                continue
            result = needs.get(job, {}).get("result")
            if result == "skipped" and (job in suite.skippable or covered):
                continue
            if result != "success":
                failed.append(job)
            elif verdicts[job] not in (None, "pass") or (verdicts[job] is None and job in ci.shared_jobs):
                problems.append(f"{job} reports {verdicts[job] or 'no verdict'} for suite {name}")
    if failed:
        raise BlockedError(f"Required CI jobs did not succeed: {', '.join(sorted(set(failed)))}")
    if problems:
        raise BlockedError("Suites did not pass: " + "; ".join(problems))


def _verdict(need: dict[str, Any], suite: str) -> str | None:
    """A job's verdict for a suite from its `verdicts` output; None when it reports none for that suite."""
    raw = (need.get("outputs") or {}).get("verdicts")
    try:
        verdicts = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return "unreadable"
    value = verdicts.get(suite) if isinstance(verdicts, dict) else None
    return None if value is None else str(value)


def _tag(tag: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tag) or ".." in tag or tag.endswith((".", ".lock")):
        raise BlockedError("Tag must be a simple immutable tag name")
    return tag


# Run helpers.


def _pages(github: Gh, path: str, key: str | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        response = github.api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        batch = response[key] if key else response
        items += batch
        if len(batch) < 100:
            return items
        page += 1


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def run_url(github: Gh, run_id: int) -> str:
    return f"https://github.com/{github.repo}/actions/runs/{run_id}"


def run_jobs(github: Gh, run_id: int, attempt: int | None = None) -> list[dict[str, Any]]:
    """One attempt's jobs, or the latest attempt of each job."""
    path = f"repos/{github.repo}/actions/runs/{run_id}/" + (
        f"attempts/{attempt}/jobs" if attempt is not None else "jobs?filter=latest"
    )
    return _pages(github, path, "jobs")


def full_subject(github: Gh, ci: CiConfig, run: dict[str, Any], events: frozenset[str]) -> bool:
    """Whether a run is this repository's Preview Release workflow, under any recognized file, on the default branch,
    for one of the events."""
    return (
        ci.preview_release.owns(run.get("path"))
        and str((run.get("repository") or {}).get("full_name", "")).lower() == github.repo.lower()
        and run.get("head_branch") == ci.default_branch
        and run.get("event") in events
    )


def validation_started(jobs: list[dict[str, Any]]) -> bool:
    """Whether the run's validate call started: runs whose select found nothing to test have no such job."""
    return any(job["name"].startswith(VALIDATE_PREFIX) and job.get("conclusion") != "skipped" for job in jobs)


def main_ancestor(github: Gh, ci: CiConfig, sha: str) -> str:
    commit(sha)
    comparison = github.api(f"repos/{github.repo}/compare/{sha}...{quote(ci.default_branch, safe='')}")
    if comparison["status"] not in {"ahead", "identical"}:
        raise BlockedError(f"Commit {sha} is not reachable from {ci.default_branch}")
    return sha


# Full runs: selection and the merge freeze.


def full_runs(github: Gh, ci: CiConfig, created_since: datetime) -> list[dict[str, Any]]:
    """Preview Release runs on the default branch created at or after `created_since`, newest first, deduplicated.

    The history is read repository-wide and filtered by workflow identity, so runs under every recognized file are one
    history and a configured file not yet on the default branch reads as an empty history, not a 404.
    """
    created = quote(f">={created_since.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}", safe="")
    path = f"repos/{github.repo}/actions/runs?branch={quote(ci.default_branch, safe='')}&created={created}"
    seen: set[int] = set()
    runs = []
    # A run created during the scan shifts later pages; its repeat is skipped.
    for run in _pages(github, path, "workflow_runs"):
        if run["id"] not in seen and ci.preview_release.owns(run.get("path")):
            seen.add(run["id"])
            runs.append(run)
    return runs


def full_candidate(
    github: Gh,
    ci: CiConfig,
    sha: str,
    run_id: int,
    event_name: str,
    event: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, str]:
    """The commit this full run validates, or an empty candidate and its reason when it has nothing to do (the CLI
    then cancels the run).

    A dispatch validates its exact commit, with an optional targeted suite subset. An automatic run (a push to the
    default branch or the hourly tick) validates the default-branch head unless it is no longer the head, an
    untargeted full run already tested it (successfully or not), or the last started untargeted full run started
    less than the interval ago. A head declaring a newer agreeing release version bypasses only the interval.
    Other heads rely on a later push or hourly tick, best effort. Selection never waits for the mark.
    """
    commit(sha)
    if run_id <= 0:
        raise BlockedError("A positive full CI run id is required")
    if event_name == "workflow_dispatch":
        suites = str((event.get("inputs") or {}).get("suites") or "")
        exact_suites(suites, ci)
        main_ancestor(github, ci, sha)
        return {"candidate": sha, "suites": suites}
    if event_name == "push":
        if event.get("ref") != f"refs/heads/{ci.default_branch}" or event.get("after") != sha:
            raise BlockedError(f"Full CI push is not the pushed {ci.default_branch} head")
    elif event_name != "schedule":
        raise BlockedError(f"Unknown full CI event {event_name!r}")
    comparison = github.api(f"repos/{github.repo}/compare/{sha}...{quote(ci.default_branch, safe='')}")
    if comparison["status"] not in {"ahead", "identical"}:
        raise BlockedError(f"Full CI candidate is not reachable from {ci.default_branch}")
    if comparison["status"] != "identical":
        return {"candidate": "", "suites": "", "reason": f"{sha} is no longer the {ci.default_branch} head"}
    now = now or datetime.now(UTC)
    committed = _utc(github.api(f"repos/{github.repo}/commits/{sha}")["commit"]["committer"]["date"])
    window = now - ci.full_interval
    runs = [
        run
        for run in full_runs(github, ci, min(committed, window) - FULL_LOOKBACK)
        if run["id"] != run_id
        and run.get("conclusion") != "cancelled"
        and full_subject(github, ci, run, FULL_EVENTS)
        and FULL_TITLE.fullmatch(str(run.get("display_title", "")))
    ]
    jobs: dict[int, list[dict[str, Any]]] = {}

    def jobs_of(run: dict[str, Any]) -> list[dict[str, Any]]:
        if run["id"] not in jobs:
            jobs[run["id"]] = run_jobs(github, run["id"])
        return jobs[run["id"]]

    for run in runs:
        if run["display_title"] == f"Full CI {sha}" and validation_started(jobs_of(run)):
            return {"candidate": "", "suites": "", "reason": f"full run {run['id']} already tested {sha}"}
    for run in runs:
        if run.get("status") == "completed" and _utc(run["updated_at"]) < window:
            continue
        if not validation_started(jobs_of(run)):
            continue
        select = next((job for job in jobs_of(run) if job["name"] == SELECT_JOB and job.get("completed_at")), None)
        if select is not None and _utc(select["completed_at"]) >= window:
            reason = f"full run {run['id']} started at {select['completed_at']}, within the interval"
            if ci.version_files:
                tags = version_tags(github)
                try:
                    release_target(github, ci, sha, tags)
                except BlockedError as error:
                    reason += f"; not a release commit: {error}"
                else:
                    return {"candidate": sha, "suites": ""}
            return {
                "candidate": "",
                "suites": "",
                "reason": reason,
            }
    return {"candidate": sha, "suites": ""}


def cancel_own_run(github: Gh, run_id: int) -> str | None:
    """Cancel this full run when it has nothing to test, so it ends cancelled instead of green with nothing tested;
    the refusal, if any (the run then ends green as before).

    A cancelled run counts as no validation: later selection, the merge freeze and the failure reporter ignore it.
    """
    if os.environ.get("GITHUB_RUN_ID") != str(run_id):
        return f"only run {run_id} itself may cancel it"
    try:
        github.api(f"repos/{github.repo}/actions/runs/{run_id}/cancel", {})
    except BlockedError as error:
        return f"{error}; grant the select job `actions: write`"
    return None


def full_failure_freeze(github: Gh, issues: list[dict[str, Any]], ci: CiConfig) -> dict[str, Any] | None:
    """The open full-failure issue that freezes ordinary merges, if any.

    `issues` are the open full-failure issues, oldest first. Merges freeze when the two most recent completed
    automatic full runs that validated (or failed) on the default branch both failed and the latest finished after
    an issue was filed; that issue is returned. Dispatched runs are diagnosis, not the failure cycle.
    """
    if not issues:
        return None
    try:
        latest_failure: datetime | None = None
        seen: set[int] = set()
        # Repository-wide, so runs under every recognized Preview Release file are read as one history.
        path = f"repos/{github.repo}/actions/runs?branch={quote(ci.default_branch, safe='')}&status=completed"
        page = 1
        while True:
            runs = github.api(f"{path}&per_page=100&page={page}")["workflow_runs"]
            for run in runs:
                if run["id"] in seen:
                    raise BlockedError("Duplicate full run readback; the merge freeze is unknown")
                seen.add(run["id"])
                if not ci.preview_release.owns(run.get("path")):
                    continue
                if run["event"] == "workflow_dispatch":
                    continue
                if (
                    run["event"] not in FULL_AUTOMATIC_EVENTS
                    or run["head_branch"] != ci.default_branch
                    or run["status"] != "completed"
                ):
                    raise BlockedError("Unexpected full run subject; the merge freeze is unknown")
                if run["conclusion"] in {"skipped", "cancelled"}:
                    continue
                if run["conclusion"] == "success":
                    if not validation_started(run_jobs(github, run["id"])):
                        continue
                    return None
                if run["conclusion"] != "failure":
                    raise BlockedError("Unknown full run conclusion; the merge freeze is unknown")
                if latest_failure is None:
                    latest_failure = _utc(run["updated_at"])
                    continue
                frozen = next((issue for issue in issues if latest_failure > _utc(issue["createdAt"])), None)
                return None if frozen is None else {"number": int(frozen["number"]), "createdAt": frozen["createdAt"]}
            if len(runs) < 100:
                return None
            page += 1
    except (KeyError, TypeError, ValueError) as error:
        raise BlockedError(f"Full run history is unreadable: {error}") from error


# Previews and releases.


def version_name(version: tuple[int, int, int]) -> str:
    return "v{}.{}.{}".format(*version)


def bump_version(version: tuple[int, int, int], bump: str) -> tuple[int, int, int]:
    major, minor, patch = version
    if bump == "major":
        return major + 1, 0, 0
    if bump == "minor":
        return major, minor + 1, 0
    if bump == "patch":
        return major, minor, patch + 1
    raise BlockedError(f"Version bump must be one of {', '.join(BUMPS)}")


def version_tags(github: Gh) -> list[dict[str, Any]]:
    """Every release (vX.Y.Z) and preview (vX.Y.Z-preview.N) tag with its commit and annotation."""
    tags: list[dict[str, Any]] = []
    cursor = None
    while True:
        refs = github.graphql(TAGS_QUERY, owner=github.owner, name=github.name, cursor=cursor)["repository"]["refs"]
        for node in refs["nodes"]:
            match = PREVIEW_TAG.fullmatch(node["name"]) or RELEASE_TAG.fullmatch(node["name"])
            if match is None:
                continue
            target = node["target"]
            annotated = target["__typename"] == "Tag"
            pointed = target["target"] if annotated else target
            if pointed["__typename"] != "Commit":
                raise BlockedError(f"Version tag {node['name']} does not point to a commit")
            groups = match.groups()
            tags.append(
                {
                    "name": node["name"],
                    "version": (int(groups[0]), int(groups[1]), int(groups[2])),
                    "preview": int(groups[3]) if len(groups) > 3 else None,
                    "commit": pointed["oid"],
                    "annotated": annotated,
                    "message": (target.get("message") or "") if annotated else "",
                }
            )
        if not refs["pageInfo"]["hasNextPage"]:
            return tags
        next_cursor = refs["pageInfo"]["endCursor"]
        if not next_cursor or next_cursor == cursor:
            raise BlockedError("Incomplete tag pagination")
        cursor = next_cursor


def next_version(tags: list[dict[str, Any]]) -> tuple[int, int, int]:
    """The version after the newest release, by the bump recorded when it was promoted (minor if none); 0.1.0 first."""
    releases = [tag for tag in tags if tag["preview"] is None]
    if not releases:
        return FIRST_VERSION
    newest = max(releases, key=lambda tag: tag["version"])
    match = NEXT_BUMP_LINE.search(newest["message"])
    return bump_version(newest["version"], match[1] if match else "minor")


def newest_release(tags: list[dict[str, Any]]) -> tuple[int, int, int] | None:
    releases = [tag["version"] for tag in tags if tag["preview"] is None]
    return max(releases) if releases else None


def release_target(github: Gh, ci: CiConfig, sha: str, tags: list[dict[str, Any]]) -> tuple[int, int, int]:
    """The release version a commit's previews become. With `ci.versionFiles`, the version those files declare at the
    commit (all agreeing, newer than the newest release); otherwise the version after the newest release."""
    if not ci.version_files:
        return next_version(tags)
    declared = {str(declared_version(github, sha, path, key)) for path, key in ci.version_files}
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", next(iter(declared))) if len(declared) == 1 else None
    if match is None:
        files = ", ".join(f"{path} {key}" for path, key in ci.version_files)
        raise BlockedError(f"{files} do not declare one X.Y.Z version at {sha}: {sorted(declared)}")
    version = (int(match[1]), int(match[2]), int(match[3]))
    newest = newest_release(tags)
    if newest is not None and version <= newest:
        raise BlockedError(
            f"{sha} declares {version_name(version)}, not newer than the release {version_name(newest)}: bump the "
            "version in a PR to preview a new release"
        )
    return version


def latest_preview(tags: list[dict[str, Any]]) -> dict[str, Any] | None:
    previews = [tag for tag in tags if tag["preview"] is not None]
    return max(previews, key=lambda tag: (tag["version"], tag["preview"])) if previews else None


def _not_found(error: BlockedError) -> bool:
    return "(HTTP 404)" in str(error)


def tag_readback(github: Gh, name: str, tag_object: str, sha: str) -> None:
    """Verify the single ref names the created annotated tag object and that object points to the commit.

    A ref or tag object not yet visible (404) is read again within TAG_READBACK_SECONDS; a visible ref or object that
    does not match blocks at once.
    """
    deadline = time.monotonic() + TAG_READBACK_SECONDS
    while True:
        try:
            ref = github.api(f"repos/{github.repo}/git/ref/tags/{quote(name)}")["object"]
            if ref["type"] != "tag" or ref["sha"] != tag_object:
                raise BlockedError(
                    f"Tag {name} readback names {ref['type']} {ref['sha']}, not the created annotated tag object"
                )
            tag = github.api(f"repos/{github.repo}/git/tags/{tag_object}")
            pointed = tag["object"]
            if tag["tag"] != name or pointed["type"] != "commit" or pointed["sha"] != sha:
                raise BlockedError(
                    f"Tag {name} readback is {tag['tag']} at {pointed['type']} {pointed['sha']}, not {name} at {sha}"
                )
            return
        except BlockedError as error:
            if not _not_found(error):
                raise
            if time.monotonic() >= deadline:
                raise BlockedError(
                    f"Tag {name} was written but is not readable after {TAG_READBACK_SECONDS} seconds; "
                    "it is not confirmed"
                ) from None
            time.sleep(TAG_READBACK_POLL_SECONDS)


def create_tag(github: Gh, name: str, sha: str, message: str) -> None:
    """Create a new annotated tag; GitHub refuses an existing ref of that name, so a tag is never moved."""
    _tag(name)
    created = github.api(
        f"repos/{github.repo}/git/tags", {"tag": name, "message": message, "object": sha, "type": "commit"}
    )
    github.api(f"repos/{github.repo}/git/refs", {"ref": f"refs/tags/{name}", "sha": created["sha"]})
    tag_readback(github, name, created["sha"], sha)


def full_validation_jobs(github: Gh, ci: CiConfig, sha: str, run_id: int, attempt: int) -> list[dict[str, Any]]:
    """Jobs of this attempt, verified as a successful untargeted full validation of the exact commit."""
    run = github.api(f"repos/{github.repo}/actions/runs/{run_id}")
    if (
        not full_subject(github, ci, run, FULL_EVENTS)
        or run.get("run_attempt") != attempt
        or run.get("status") not in {"in_progress", "completed"}
        or run.get("conclusion") not in {None, "success"}
        or run.get("display_title") != f"Full CI {sha}"
    ):
        raise BlockedError("Preview tagging requires this repository's untargeted full run of the exact commit")
    jobs = run_jobs(github, run_id, attempt)
    gates = [job for job in jobs if job["name"] == ci.validate_gate]
    if len(gates) != 1 or gates[0].get("conclusion") != "success":
        raise BlockedError("Preview tagging requires a successful exact-commit CI gate")
    # The tagging job itself is still running; the completed validation gate is the verdict available now.
    if any(job.get("conclusion") in {"failure", "cancelled", "timed_out"} for job in jobs):
        raise BlockedError("A failed or cancelled attempt cannot create a preview")
    return jobs


def preview_tag(github: Gh, ci: CiConfig, sha: str, validated: str, run_id: int, attempt: int) -> dict[str, Any]:
    """Tag a green untargeted full validation as the next preview, once per commit."""
    if commit(sha) != commit(validated):
        raise BlockedError("Preview tagging requires the exact validated commit")
    full_validation_jobs(github, ci, sha, run_id, attempt)
    main_ancestor(github, ci, sha)
    tags = version_tags(github)
    existing = [tag for tag in tags if tag["preview"] is not None and tag["commit"] == sha]
    if existing:
        return {"state": "exists", "tag": existing[0]["name"], "commit": sha}
    try:
        version = release_target(github, ci, sha, tags)
    except BlockedError as error:
        # A green full run of a commit that declares no new release version tags nothing; it is not a failure.
        return {"state": "skipped", "reason": str(error), "commit": sha}
    number = 1 + max(
        (tag["preview"] for tag in tags if tag["preview"] is not None and tag["version"] == version), default=0
    )
    name = f"{version_name(version)}-preview.{number}"
    create_tag(
        github,
        name,
        sha,
        f"Preview {name}\n\nCommit: {sha}\nFull CI run: {run_url(github, run_id)}\nAttempt: {attempt}\n",
    )
    return {"state": "created", "tag": name, "commit": sha}


def full_run_line(github: Gh) -> re.Pattern[str]:
    return re.compile(rf"^Full CI run: https://github\.com/{re.escape(github.repo)}/actions/runs/(\d+)$", re.M)


def promote_subject(github: Gh, ci: CiConfig, preview: str, tags: list[dict[str, Any]]) -> dict[str, Any]:
    """The preview's commit, its recorded full run and the release version it becomes."""
    found = [tag for tag in tags if tag["name"] == preview]
    if len(found) != 1 or not found[0]["annotated"] or found[0]["preview"] is None:
        raise BlockedError(f"Preview {preview} is not an existing annotated preview tag")
    tag = found[0]
    sha = tag["commit"]
    recorded = full_run_line(github).search(tag["message"])
    if recorded is None:
        raise BlockedError(f"Preview {preview} records no full CI run")
    main_ancestor(github, ci, sha)
    version = version_name(tag["version"])
    released = [item for item in tags if item["name"] == version]
    if released and released[0]["commit"] != sha:
        raise BlockedError(f"{version} already exists at another commit")
    newest = newest_release(tags)
    if ci.version_files:
        if not released and newest is not None and tag["version"] <= newest:
            raise BlockedError(f"{preview} is not newer than the release {version_name(newest)}")
    elif not released and tag["version"] != next_version(tags):
        raise BlockedError(f"{preview} is not a preview of the next version {version_name(next_version(tags))}")
    problems = version_problems(github, ci, sha, version)
    if problems:
        raise BlockedError(
            f"{preview} cannot become {version}: its commit does not hold that version ({'; '.join(problems)}); "
            "land the version bump through a PR, then promote a preview of that commit"
        )
    return {"preview": preview, "commit": sha, "version": version, "run": int(recorded[1]), "released": bool(released)}


def declared_version(github: Gh, sha: str, path: str, key: str) -> object:
    """The value at a dotted key (list indexes as numbers) of a JSON file at an exact commit; None when absent."""
    try:
        found = github.api(f"repos/{github.repo}/contents/{quote(path)}?ref={sha}")
        value: object = json.loads(base64.b64decode(found["content"]).decode("utf-8"))
    except (BlockedError, KeyError, TypeError, ValueError):
        return None
    for part in key.split("."):
        if isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            return None
    return value


def version_problems(github: Gh, ci: CiConfig, sha: str, version: str) -> list[str]:
    """Each configured version file that does not already hold `version` at the commit."""
    wanted = version.removeprefix("v")
    return [
        f"{path} {key} is {found!r}, not {wanted!r}"
        for path, key in ci.version_files
        if (found := declared_version(github, sha, path, key)) != wanted
    ]


def every_suite_passed(jobs: list[dict[str, Any]], ci: CiConfig) -> bool:
    """Whether the validation gate passed and no validation job failed or was cancelled.

    An untargeted full run selects every full suite, and its gate requires every job of every one of them (and their
    per-suite verdicts); jobs of suites without a full stage skip. No validation job may fail, be cancelled or time
    out, or lack a conclusion.
    """
    validation = [job for job in jobs if job["name"].startswith(VALIDATE_PREFIX)]
    gates = [job for job in validation if job["name"] in ci.recorded_gates]
    if len(gates) != 1 or gates[0].get("conclusion") != "success" or len(validation) < 2:
        return False
    return all(job.get("conclusion") in {"success", "skipped"} for job in validation)


def preview_qualifies(github: Gh, ci: CiConfig, subject: dict[str, Any]) -> bool:
    """Whether the preview's own full run validated its commit untargeted and passed every suite."""
    run = github.api(f"repos/{github.repo}/actions/runs/{subject['run']}")
    if (
        not full_subject(github, ci, run, FULL_EVENTS)
        or run.get("display_title") != f"Full CI {subject['commit']}"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
    ):
        return False
    return every_suite_passed(run_jobs(github, subject["run"]), ci)


def newest_qualifying_preview(github: Gh, ci: CiConfig, tags: list[dict[str, Any]], refused: str) -> str | None:
    previews = sorted(
        (tag for tag in tags if tag["preview"] is not None and tag["name"] != refused),
        key=lambda tag: (tag["version"], tag["preview"]),
        reverse=True,
    )
    for tag in previews:
        try:
            subject = promote_subject(github, ci, tag["name"], tags)
        except BlockedError:
            continue
        if preview_qualifies(github, ci, subject):
            return str(tag["name"])
    return None


def qualified_subject(github: Gh, ci: CiConfig, preview: str) -> dict[str, Any]:
    """A preview whose own full run passed every suite; promotion runs nothing and refuses any other preview."""
    if PREVIEW_TAG.fullmatch(preview) is None:
        raise BlockedError("Promote requires a preview tag named vX.Y.Z-preview.N")
    tags = version_tags(github)
    subject = promote_subject(github, ci, preview, tags)
    if preview_qualifies(github, ci, subject):
        return subject
    newest = newest_qualifying_preview(github, ci, tags, preview)
    hint = f"the newest preview that qualifies is {newest}" if newest else "no preview qualifies yet"
    raise BlockedError(
        f"Preview {preview} cannot be promoted: its full CI run did not pass every suite, full-only suites "
        f"included; {hint}"
    )


def promote_candidate(github: Gh, ci: CiConfig, preview: str) -> dict[str, str]:
    subject = qualified_subject(github, ci, preview)
    return {"candidate": subject["commit"], "version": subject["version"]}


def promote(
    github: Gh,
    ci: CiConfig,
    preview: str,
    bump: str,
    run_id: int,
    *,
    before_publish: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Tag a qualified preview's exact commit as its release version and publish the GitHub Release."""
    bump_version(FIRST_VERSION, bump)
    if run_id <= 0:
        raise BlockedError("A positive promote run id is required")
    subject = qualified_subject(github, ci, preview)
    version, sha = subject["version"], subject["commit"]
    existing = [
        release for release in _pages(github, f"repos/{github.repo}/releases") if release["tag_name"] == version
    ]
    if before_publish is not None:
        before_publish()
    if not subject["released"]:
        create_tag(
            github,
            version,
            sha,
            f"Release {version}\n\nCommit: {sha}\nPreview: {preview}\nNext version bump: {bump}\n"
            f"Promote run: {run_url(github, run_id)}\n",
        )
    published = (
        existing[0]
        if existing
        else github.api(
            f"repos/{github.repo}/releases", {"tag_name": version, "name": version, "generate_release_notes": True}
        )
    )
    return {"state": "promoted", "version": version, "commit": sha, "preview": preview, "url": published["html_url"]}


# Full-run failure contracts.


def issue_text(value: str) -> str:
    """Render an external name as one inert Markdown line, never as contract structure or mentions."""
    text = re.sub(r"([\\`*_{}\[\]()#+.!|~<>-])", r"\\\1", " ".join(str(value).split()))
    return html.escape(text, quote=True).replace("@", "&#64;")


def failure_candidates(
    github: Gh, ci: CiConfig, base: str, head: str, tests: list[dict[str, str]] | None = None
) -> tuple[int, list[str]]:
    """First-parent commits in base..head with the PR suites their diffs select and their merged PRs. With failing
    tests, only the commits whose diffs select a failing suite or touch a failing test's file."""
    if not is_ancestor(base, head):
        raise BlockedError(f"{base} is not an ancestor of {head}; the range is not a forward range")
    commits = git("rev-list", "--first-parent", "--reverse", f"{base}..{head}").split()
    failing = {test["suite"] for test in tests or []}
    files = {test["file"] for test in tests or [] if test["file"]}
    lines = []
    for sha in commits[-CANDIDATE_LIMIT:]:
        commit(sha)
        parent = git("rev-parse", f"{sha}^1")
        paths = _diff_paths(parent, sha, merge_base=False)
        selection = select_suites(paths, ci)
        if tests and not (
            failing & set(selection["selected"])
            or any(
                path == file or path.endswith("/" + file) or file.endswith("/" + path)
                for path in paths
                for file in files
            )
        ):
            continue
        pulls = _pages(github, f"repos/{github.repo}/commits/{sha}/pulls")
        merged = [pr for pr in pulls if pr.get("merge_commit_sha") == sha and pr["base"]["ref"] == ci.default_branch]
        links = ", ".join(f"#{int(pr['number'])}" for pr in merged) or "no associated pull request"
        lines.append(f"- `{sha}` ({links}); suites: {', '.join(selection['suites']) or 'none'}")
    if len(commits) > CANDIDATE_LIMIT:
        lines.insert(0, f"- {len(commits) - CANDIDATE_LIMIT} older commits omitted; see the range.")
    if tests and not lines:
        lines = ["- No commit in the range selects the failing suites or touches the failing tests; inspect the range."]
    return len(commits), lines


def job_names(ci: CiConfig) -> dict[str, str]:
    """Each PR Merge job id's display name (`name:`, else the id), as GitHub names the job in a run."""
    from delivery import plan

    path = Path(ci.pr_merge.path)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    names = {}
    for job, body in plan._blocks(plan._blocks(lines, 0).get("jobs", [])[1:], 2).items():
        named = next(
            (m.group(1) for line in body if (m := re.match(r"^ {4}name:\s*[\"']?(.+?)[\"']?\s*$", line))), None
        )
        names[job] = named or job
    return names


def junit_failures(github: Gh, ci: CiConfig, run: dict[str, Any], failed: list[str]) -> list[dict[str, str]]:
    """The failing tests of this attempt: every JUnit XML file in the artifacts a failed job uploads (its suite's
    `junit` patterns), uploaded since the attempt started, each failing or erroring testcase with its suite and the
    job that produced the report. `failed` are the failed jobs' run names (`validate / <job name>`)."""
    names = job_names(ci)

    def did_fail(job: str) -> bool:
        shown = f"{VALIDATE_PREFIX}{names.get(job, job)}"
        return any(name == shown or name.startswith(shown + " (") for name in failed)

    patterns = [
        (suite.name, job, pattern)
        for suite in ci.plan.values()
        for job, globs in suite.junit
        if did_fail(job)
        for pattern in globs
    ]
    if not patterns:
        return []
    started = str(run.get("run_started_at") or "")
    failures: list[dict[str, str]] = []
    for artifact in _pages(github, f"repos/{github.repo}/actions/runs/{run['id']}/artifacts", "artifacts"):
        owner = next(((s, j) for s, j, pattern in patterns if fnmatch.fnmatchcase(artifact["name"], pattern)), None)
        if owner is None or str(artifact.get("created_at") or "") < started:
            continue
        if artifact.get("expired"):
            raise BlockedError(f"Test artifact {artifact['name']} expired; its failing tests are unavailable")
        data = github.download(f"repos/{github.repo}/actions/artifacts/{int(artifact['id'])}/zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                if name.endswith(".xml"):
                    failures += junit_cases(archive.read(name), *owner)
    return failures


def junit_cases(data: bytes, suite: str, job: str) -> list[dict[str, str]]:
    """Failing or erroring testcases of one JUnit XML report; a DTD or entity declaration is refused."""
    text = data.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise BlockedError("JUnit reports must not contain DTDs or entity declarations")
    root = ElementTree.fromstring(text)
    return [
        {
            "suite": suite,
            "job": job,
            "file": case.get("file") or case.get("classname") or "",
            "name": case.get("name") or "(unnamed test)",
        }
        for case in root.iter("testcase")
        if case.find("failure") is not None or case.find("error") is not None
    ]


def revert_rule(ci: CiConfig) -> str:
    """The failure contract's revert rule: the project's deadline (`ci.revertAfterMinutes`), else the default."""
    if ci.revert_after is None:
        return "Revert the culprit once it is identified unless a local, obvious fix-forward is ready."
    return (
        f"Revert the culprit when it is identified and no fix-forward is merged within {ci.revert_after} minutes of "
        "identification. Fix forward only for a local, obvious cause or a test, infrastructure or flaky cause."
    )


def failure_profile(ci: CiConfig) -> str:
    """The failure contract's Tier and Budget section, which every contract declares.

    The tier is `standard` when configured, else the first configured tier; the Budget is that tier's budget maximum.
    Without execution profiles: `standard` and its starting maximum.
    """
    try:
        known = tiers(ci.execution_profiles)
    except ValueError as error:
        raise BlockedError(f"executionProfiles in config.json is invalid: {error}") from error
    if known is None:
        return f"\n### Tier and Budget\n\n{FAILURE_TIER}, {DEFAULT_TIERS[FAILURE_TIER][1]}\n"
    tier = known.get(FAILURE_TIER) or next(iter(known.values()))
    if tier.budget_range is None:
        raise BlockedError(
            f"executionProfiles tier {tier.name!r} needs a budget range to set the failure contract's Budget"
        )
    return f"\n### Tier and Budget\n\n{tier.name}, {tier.budget_range[1]}\n"


def validate_failure_contract(body: str, ci: CiConfig) -> None:
    """Refuse a rendered failure contract the Factory Assistant's own validation would refuse."""
    try:
        contract = validate_contract(body, ci.default_branch, research_root=None)
        kind = classification(contract)
        known = tiers(ci.execution_profiles)
        contract_mode(contract, kind.relation, known)
        if known is not None:
            execution_profile(contract, known, kind.relation)
        else:
            tier_budget(contract, DEFAULT_TIERS)
    except (ContractError, ValueError) as error:
        raise BlockedError(f"The failure contract template is not a valid contract: {error}") from error
    late = post_merge_criteria(contract)
    owned = workflow_owned_criteria(contract, ci.default_branch)
    if late or owned:
        raise BlockedError(
            "The failure contract template has required criteria proven only after merge or by workflow gates: "
            + ", ".join(dict.fromkeys((*late, *owned)))
        )


def full_failure(
    github: Gh, ci: CiConfig, head: str, run_id: int, attempt: int, template: Path = FAILURE_TEMPLATE
) -> dict[str, Any]:
    """File the full-failure contract, or comment on the open one, for a failed automatic full run attempt."""
    commit(head)
    if run_id <= 0 or attempt <= 0:
        raise BlockedError("A positive full CI run and attempt are required")
    run = github.api(f"repos/{github.repo}/actions/runs/{run_id}")
    if not full_subject(github, ci, run, FULL_AUTOMATIC_EVENTS) or run.get("head_sha") != head:
        raise BlockedError(f"Failure reporting requires this repository's automatic {ci.default_branch} full run")
    if run.get("run_attempt") != attempt or run.get("status") != "completed" or run.get("conclusion") != "failure":
        return {"state": "ignored", "run": run_id, "attempt": attempt}
    errors: list[str] = []
    failed: list[str] = []
    # Unreadable evidence is named in the report; it never suppresses it.
    try:
        failed = sorted(
            job["name"] for job in run_jobs(github, run_id, attempt) if job.get("conclusion") in FAILED_JOB_CONCLUSIONS
        )
        failures = [f"- {issue_text(name)}" for name in failed] or [
            "- No failed job reported by the jobs API; inspect the linked run."
        ]
    except (BlockedError, KeyError, TypeError) as error:
        errors.append(f"failed jobs: {error}")
        failures = [f"- Failed jobs unavailable: {issue_text(str(error))}. Inspect the linked run."]
    tests: list[dict[str, str]] = []
    try:
        tests = junit_failures(github, ci, run, failed)
    except (
        BlockedError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        zipfile.BadZipFile,
        ElementTree.ParseError,
    ) as error:
        errors.append(f"failing tests: {error}")
        failures.append(f"- Failing tests unavailable: {issue_text(str(error))}. Inspect the linked run.")
    failures += [
        f"- Test ({issue_text(test['suite'])}, job {issue_text(test['job'])}): "
        f"{issue_text(test['file'])}: {issue_text(test['name'])}"
        for test in tests
    ]
    base: str | None = None
    try:
        preview = latest_preview(version_tags(github))
        if preview is None:
            base = commit(git("rev-parse", f"{head}^1"))
            baseline = "No preview exists yet, so the range is the failed commit only."
        else:
            base = commit(preview["commit"])
            baseline = f"The newest preview is `{preview['name']}` at `{base}`."
    except (BlockedError, KeyError, TypeError) as error:
        errors.append(f"newest preview: {error}")
        baseline = "The newest preview could not be read, so the range is unknown."
    count: int | None = None
    candidates = ["- Unknown: the range could not be established. Inspect the linked run."]
    if base is not None:
        try:
            count, candidates = failure_candidates(github, ci, base, head, tests)
        except (BlockedError, KeyError, TypeError, subprocess.SubprocessError) as error:
            errors.append(f"candidate commits: {error}")
            candidates = [f"- Candidates unavailable: {issue_text(str(error))}. Inspect the range."]
    span = (
        "unknown"
        if base is None
        else f"`{base}..{head}`" + (f" ({count} first-parent commits)" if count is not None else "")
    )
    url = run_url(github, run_id)
    # One contract per newest preview: a failure since the same preview is the same contract. Without a readable
    # preview, and for contracts filed before the key existed, the open contract is reused.
    key = (preview["name"] if preview is not None else "none") if base is not None else None
    marker = FAILURE_KEY.format(preview=key) if key is not None else ""
    issues = [
        issue
        for issue in _pages(
            github,
            f"repos/{github.repo}/issues?labels={quote(ci.full_failure_label, safe='')}"
            "&state=open&sort=created&direction=asc",
        )
        if "pull_request" not in issue
        and (key is None or marker in (issue.get("body") or "") or FAILURE_KEY_PREFIX not in (issue.get("body") or ""))
    ]
    degraded = {"evidence": "; ".join(errors)} if errors else {}
    if issues:
        details = "\n".join(
            [
                "Full CI failed again.",
                "",
                f"- Run: {url} (attempt {attempt})",
                f"- Tested commit: `{head}`",
                f"- Range: {span}",
                "",
                "**Failed jobs:**",
                *failures,
                "",
                "**Candidate commits:**",
                *(candidates or ["- None in the range."]),
            ]
        )
        github.api(f"repos/{github.repo}/issues/{issues[0]['number']}/comments", {"body": details + "\n"})
        return {"state": "commented", "issue": issues[0]["html_url"], **degraded}
    body = (marker + "\n" if marker else "") + template.read_text(encoding="utf-8").format(
        default_branch=ci.default_branch,
        run_id=run_id,
        run_url=url,
        attempt=attempt,
        head=head,
        baseline=baseline,
        range=span,
        failures="\n".join(failures),
        candidates="\n".join(candidates or ["- None in the range."]),
        label=ci.full_failure_label,
        execution_profile=failure_profile(ci),
        revert_rule=revert_rule(ci),
    )
    validate_failure_contract(body, ci)
    labels = {label["name"] for label in _pages(github, f"repos/{github.repo}/labels")}
    if ci.full_failure_label not in labels:
        github.api(
            f"repos/{github.repo}/labels",
            {"name": ci.full_failure_label, "color": "b60205", "description": "Failed full CI run to fix"},
        )
    created = github.api(
        f"repos/{github.repo}/issues",
        {
            "title": f"[CI] Full CI failed on {ci.default_branch}",
            "body": body,
            "labels": [ci.full_failure_label, ci.intake_label],
        },
    )
    return {"state": "created", "issue": created["html_url"], "number": int(created["number"]), **degraded}


def failure_ready(issue: int, run_id: int) -> dict[str, Any]:
    """Approve a just-filed failure contract as its reporter, Draft → Approved, with a project-scoped token in
    GH_TOKEN: it puts the issue on the delivery Project, then records the approval. Without such a token, or when its
    account is not a trusted author, nothing is written and the Factory Assistant approves the contract on pickup."""
    from delivery import lifecycle
    from delivery.github import DRAFT

    ctx = lifecycle.cli_context(str(Path.cwd()), issue, "assistant")
    gh = ctx.gh
    login = gh.viewer()
    if login not in ctx.settings.trusted_authors:
        return {"state": "skipped", "reason": f"{login} is not in delivery.trustedAuthors; the Assistant approves it"}
    observed = lifecycle.observe(gh, issue)
    if ctx.settings.failure_label not in observed.issue.labels:
        raise BlockedError(f"Issue #{issue} is not a {ctx.settings.failure_label} contract")
    if not observed.issue.has_item:
        gh.add_to_project(issue)
    if observed.issue.lane is None:
        gh.set_lane(issue, DRAFT)
    outcome = lifecycle.execute(
        ctx,
        "approve",
        lambda: lifecycle.approve(
            ctx, lifecycle.observe(gh, issue).revision, run_url(Gh(gh.settings.repository), run_id), REPORTER, None
        ),
    )
    if not outcome["ok"]:
        raise BlockedError(f"Approving failure contract #{issue} failed: {outcome['refusal']['reason']}")
    return {"state": "ready", "issue": issue}


# Command line.

# Actions whose failure must be visible on the run itself, not only in its log.
ANNOTATED_ACTIONS = {
    "full-candidate": "Full CI selection failed; no validation started",
    "preview-tag": "Preview tagging failed",
    "promote-candidate": "Preview cannot be promoted",
    "promote": "Promote failed",
    "full-failure": "Full CI run {run} failed and was not reported",
    "failure-ready": "The failure contract of run {run} was filed but not set Approved",
}


def annotate(level: str, title: str, message: str) -> None:
    """Surface a message as a workflow annotation and, in GitHub Actions, in the job summary."""
    text = " ".join(message.split()).replace("%", "%25")
    heading = title.replace("%", "%25").replace(",", "%2C").replace(":", "%3A")
    print(f"::{level} title={heading}::{text}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(f"### {title}\n\n{' '.join(message.split())}\n")


def _output(values: dict[str, str]) -> None:
    if path := os.environ.get("GITHUB_OUTPUT"):
        with Path(path).open("a", encoding="utf-8") as output:
            output.write("".join(f"{key}={value}\n" for key, value in values.items()))


def _event() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH")
    return dict(json.loads(Path(path).read_text(encoding="utf-8"))) if path else {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="splice.py ci", description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "scope",
            "aggregate",
            "full-candidate",
            "preview-tag",
            "promote-candidate",
            "promote",
            "full-failure",
            "failure-ready",
            "kit-check",
            "release-ready",
        ),
    )
    parser.add_argument("--base", default="", help="The pull request's base commit (kit-check)")
    parser.add_argument("--ref", default="", help="Exact commit: tested, candidate or failed head")
    parser.add_argument("--suites", default="", help="Comma-separated suite subset for a targeted exact run (scope)")
    parser.add_argument("--validated-ref", default="", help="Commit the CI gate validated (preview-tag)")
    parser.add_argument("--run", type=int, help="Workflow run id")
    parser.add_argument("--attempt", type=int, default=1, help="Workflow run attempt")
    parser.add_argument("--tag", help="Preview tag vX.Y.Z-preview.N (promote-candidate, manual promote)")
    parser.add_argument("--bump", default="minor", choices=BUMPS, help="Version later previews count toward (promote)")
    parser.add_argument("--issue", type=int, help="The failure contract the reporter filed (failure-ready)")
    args = parser.parse_args(argv)
    try:
        if args.action == "kit-check":
            # Run by the base's SPLICE, or by an upgrade's own, so the checkout's pin may differ from this code's.
            if not args.base:
                raise BlockedError("kit-check requires --base")
            from delivery.kit import base_check

            print(json.dumps(base_check(Path.cwd(), args.base)))
            return 0
        config = load_config(required=True)
        ci = CiConfig(config)
        if args.action == "scope":
            result: dict[str, Any] = scope(_event(), args.ref, ci, args.suites)
            summary = result.pop("summary", "")
            if "GITHUB_OUTPUT" not in os.environ:
                raise BlockedError("scope runs in GitHub Actions and writes GITHUB_OUTPUT")
            _output(result)
            if summary and os.environ.get("GITHUB_STEP_SUMMARY"):
                with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as step_summary:
                    step_summary.write(summary)
        elif args.action == "aggregate":
            aggregate(json.loads(os.environ["CI_NEEDS"]), ci, os.environ.get("CI_SELF", ""))
            result = {"state": "passed"}
        elif args.run is None and args.action in {
            "full-candidate",
            "preview-tag",
            "promote",
            "full-failure",
            "failure-ready",
            "release-ready",
        }:
            raise BlockedError(f"{args.action} requires --run")
        elif args.action == "full-candidate":
            event_name = os.environ.get("GITHUB_EVENT_NAME", "")
            github = Gh(repository())
            result = full_candidate(github, ci, args.ref, args.run, event_name, _event())
            _output({"candidate": result["candidate"], "suites": result["suites"]})
            if not result["candidate"]:
                refused = cancel_own_run(github, args.run)
                result["state"] = "not-cancelled" if refused else "cancelled"
                if refused:
                    annotate(
                        "warning", "Full CI tested nothing and was not cancelled", f"{result['reason']}; {refused}"
                    )
                else:
                    annotate("warning", "Full CI cancelled; nothing tested", result["reason"])
        elif args.action == "preview-tag":
            result = preview_tag(Gh(repository()), ci, args.ref, args.validated_ref, args.run, args.attempt)
            _output({"tag": result.get("tag", "")})
        elif args.action == "promote-candidate":
            result = promote_candidate(Gh(repository()), ci, args.tag or "")
            _output(result)
        elif args.action == "promote" and args.tag is not None:
            result = promote(Gh(repository()), ci, args.tag, args.bump, args.run)
        elif args.action in {"release-ready", "promote"}:
            from delivery import release_ready
            from delivery.github import Settings

            github = Gh(repository())
            settings = Settings.from_config(config, github.repo)
            result = (
                release_ready.notify(github, ci, args.run)
                if args.action == "release-ready"
                else release_ready.promote(
                    github,
                    ci,
                    settings,
                    _event(),
                    args.run,
                    publisher=Gh(github.repo, token=os.environ["SPLICE_RELEASE_TOKEN"])
                    if os.environ.get("SPLICE_RELEASE_TOKEN")
                    else None,
                )
            )
        elif args.action == "failure-ready":
            if args.issue is None:
                raise BlockedError("failure-ready requires --issue")
            result = failure_ready(args.issue, args.run)
            if result["state"] == "skipped":
                annotate("warning", "Failure contract left for the Factory Assistant to approve", result["reason"])
        else:
            result = full_failure(Gh(repository()), ci, args.ref, args.run, args.attempt)
            _output({"issue": str(result.get("number", ""))})
            if "evidence" in result:
                annotate("warning", "Full CI failure reported without full evidence", result["evidence"])
        print(json.dumps(result, sort_keys=True))
        return 0
    except (BlockedError, KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
        if args.action in ANNOTATED_ACTIONS:
            annotate("error", ANNOTATED_ACTIONS[args.action].format(run=args.run), str(error))
        print(json.dumps({"blocked": str(error)}))
        print(f"BLOCKED: {error}", file=sys.stderr)
        return 2
