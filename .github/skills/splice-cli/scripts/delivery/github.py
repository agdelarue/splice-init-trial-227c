"""GitHub and Git access for the delivery lifecycle: models, protocols and the real `gh`/`git` implementations.

Commands and the queue step depend only on the `GitHub` and `Repo` protocols, so tests drive them with fakes.
Repository facts come from `Settings`, read once per CLI invocation from `.splice/config.json`; "main"
in names and comments means the configured default branch.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from delivery.common import Workflow, workflows
from delivery.contract import Tier, tiers
from delivery.specs import Layout, git_files, layout_from

DRAFT, APPROVED, WORKING, INPUT_NEEDED, MERGING, DONE = (
    "Draft",
    "Approved",
    "Working",
    "Input needed",
    "Merging",
    "Done",
)
LANES = (DRAFT, APPROVED, WORKING, INPUT_NEEDED, MERGING, DONE)
# Bound for GitHub's asynchronous update-branch to show the merged head; a later queue event reconciles a slower
# update (the new head is a main-only merge), so this bounds one invocation, not progress. Provisional.
UPDATE_BRANCH_SECONDS = 60
UPDATE_BRANCH_POLL_SECONDS = 2
# Wait before retrying a rate-limited request that names no reset or retry-after (GitHub's minimum for that case).
RATE_LIMIT_RETRY_SECONDS = 60
# Bound for `git push`, which runs the repository's pre-push hook: long enough for slow hooks, finite so a hung hook
# cannot block the Lead forever. Any other git command has GIT_SECONDS.
PUSH_SECONDS = 30 * 60
GIT_SECONDS = 60
# Git commands that reach the remote: they run without prompts, so a credential, passphrase or host-key question
# fails instead of waiting for input.
NETWORK_COMMANDS = frozenset({"fetch", "push", "ls-remote"})
API_ERROR_CHARS = 500
# Project field values: text, number or a single-select option name; None clears a field.
FieldValue = str | float | None


class UnavailableError(RuntimeError):
    """A failed, incomplete or ambiguous read or write: never success, never a freed or granted slot."""


class MergeConflictError(RuntimeError):
    """The default branch cannot merge into the PR head without conflicts."""


PROJECT_SETUP = "run the splice-setup skill's project step to record the delivery Project and its Status field"


@dataclass(frozen=True)
class Settings:
    """The repository facts one CLI invocation reads from `.splice/config.json` and its origin."""

    repository: str
    default_branch: str
    binding_key: str
    trusted_authors: frozenset[str]
    ready_label: str
    taken_label: str
    queue_label: str
    failure_label: str
    runner_failure_label: str
    upgrade_label: str
    queue_context: str
    slot_context: str
    premerge_context: str
    pr_workflow: Workflow
    ci_gate: str
    project: dict[str, Any] | None
    config: dict[str, Any] = field(compare=False, repr=False)
    # The configured execution tiers; None turns execution profiles (Tier/Model/Budget, model check, usage) off.
    tiers: dict[str, Tier] | None = field(default=None, compare=False)
    # Where the product and technical specs live (config `specs`).
    specs: Layout = field(default_factory=Layout, compare=False)

    @classmethod
    def from_config(cls, config: dict[str, Any], repository: str) -> Settings:
        """Settings from a merged configuration (see `splice_common.load_config`) and the `owner/name` repository."""
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
            raise UnavailableError(f"Repository {repository!r} is not an exact owner/name")
        labels, delivery, ci = config["labels"], config["delivery"], config["ci"]
        prefix = str(delivery["statusPrefix"]).rstrip("/")
        trusted = frozenset(str(login) for login in delivery.get("trustedAuthors") or [] if str(login).strip())
        project = config.get("project")
        return cls(
            repository=repository,
            default_branch=str(config["defaultBranch"]),
            binding_key=str(config["issueBindingKey"]),
            trusted_authors=trusted or frozenset({repository.split("/", 1)[0]}),
            ready_label=str(labels["ready"]),
            taken_label=str(labels["taken"]),
            queue_label=str(labels["queued"]),
            failure_label=str(labels["fullFailure"]),
            runner_failure_label=str(labels["runnerFailure"]),
            upgrade_label=str(labels.get("upgrade") or "splice-upgrade"),
            queue_context=f"{prefix}/queue",
            slot_context=f"{prefix}/slot",
            premerge_context=f"{prefix}/premerge",
            pr_workflow=workflows(config)[0],
            ci_gate=str(ci["gateJob"]),
            project=project if isinstance(project, dict) else None,
            config=config,
            tiers=tiers(config.get("executionProfiles")),
            specs=layout_from(config, repository.split("/", 1)[1]),
        )

    @property
    def owner(self) -> str:
        return self.repository.split("/", 1)[0]

    @property
    def name(self) -> str:
        return self.repository.split("/", 1)[1]

    def lane_field(self) -> tuple[str, str, dict[str, str]]:
        """Project id, Status field id and lane-to-option ids; an incomplete record is unavailable, not guessed."""
        project = self.project
        status = project.get("statusField") if project else None
        options = status.get("options") if isinstance(status, dict) else None
        if (
            not project
            or not isinstance(project.get("id"), str)
            or not isinstance(status, dict)
            or not isinstance(status.get("id"), str)
            or not isinstance(options, dict)
        ):
            raise UnavailableError(f"No delivery Project is configured; {PROJECT_SETUP}")
        missing = [lane for lane in LANES if not isinstance(options.get(lane), str)]
        if missing:
            raise UnavailableError(f"The configured Status field lacks lanes {', '.join(missing)}; {PROJECT_SETUP}")
        return project["id"], status["id"], {lane: str(options[lane]) for lane in LANES}


def load_settings(cwd: str) -> Settings:
    """Settings for the checkout at `cwd`: its installed configuration and origin (or GITHUB_REPOSITORY)."""
    from delivery import common as splice_common

    try:
        root = splice_common.repo_root(Path(cwd))
        return Settings.from_config(splice_common.load_config(root, required=True), splice_common.repository(root))
    except splice_common.VersionSkewError:
        raise
    except (splice_common.BlockedError, KeyError, TypeError, ValueError) as error:
        raise UnavailableError(f"Delivery configuration is unreadable: {error}") from error


def remote_matches(url: str, repository: str) -> bool:
    return (
        re.fullmatch(
            rf"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/){re.escape(repository)}(?:\.git)?/?",
            url,
        )
        is not None
    )


@dataclass(frozen=True)
class Issue:
    number: int
    url: str
    title: str
    body: str
    state: str
    labels: frozenset[str]
    lane: str | None
    blocked_by: tuple[int, ...] = ()
    reason: str | None = None  # lower-case native close reason: completed, not_planned, duplicate or reopened
    has_item: bool = True  # an item in the configured Project exists, with or without a Status
    # Native sub-issues as (number, state, reason), lower-case like `state` and `reason`: an issue with any is a
    # grouping parent.
    sub_issues: tuple[tuple[int, str, str | None], ...] = ()
    milestone: str | None = None


# The queue lease (K3): a ref on GitHub, so one queue step runs at a time per repository across every machine.
LEASE_REF = "refs/splice/queue-lease"
ZERO_SHA = "0" * 40
UPDATE_REFS = (
    "mutation($repository: ID!, $updates: [RefUpdate!]!) "
    "{ updateRefs(input: {repositoryId: $repository, refUpdates: $updates}) { clientMutationId } }"
)


@dataclass(frozen=True)
class Comment:
    id: int
    url: str
    body: str
    author: str
    created_at: str


@dataclass(frozen=True)
class Lease:
    """The repository's queue lease (K3): one commit the ref `refs/splice/queue-lease` points to, whose message names
    its holder and when it expires."""

    sha: str
    holder: str
    expires: float


@dataclass(frozen=True)
class Pull:
    number: int
    url: str
    state: str
    draft: bool
    head_ref: str
    head_sha: str
    base_ref: str
    created_at: str
    labels: frozenset[str]
    closing_issues: tuple[int, ...]
    body: str = ""
    merge_commit: str | None = None


@dataclass(frozen=True)
class Status:
    context: str
    state: str
    description: str
    target_url: str
    creator: str
    created_at: str = ""


@dataclass(frozen=True)
class Run:
    id: int
    url: str
    head_sha: str
    status: str
    conclusion: str | None
    actor: str
    event: str
    path: str
    title: str
    gate: str | None = None
    pr: int | None = None
    created_at: str = ""
    attempt: int = 1


@dataclass(frozen=True)
class Job:
    """One job of one run attempt; `runner` is empty while no runner has claimed it."""

    name: str
    status: str
    conclusion: str | None
    runner: str
    labels: frozenset[str]
    created_at: str


@dataclass(frozen=True)
class Runner:
    """A self-hosted runner registered to the repository: its labels and whether it is online."""

    labels: frozenset[str]
    online: bool


@dataclass(frozen=True)
class Freeze:
    issue: int
    since: str


class GitHub(Protocol):
    """Authoritative GitHub reads and writes. Every read raises UnavailableError instead of returning partial data."""

    settings: Settings

    def viewer(self) -> str: ...
    def issue(self, number: int) -> Issue: ...
    def open_issue_bodies(self) -> list[tuple[int, str]]: ...
    def comments(self, number: int) -> list[Comment]: ...
    def open_pulls(self) -> list[Pull]: ...
    def pull(self, number: int) -> Pull: ...
    def branch_pulls(self, branch: str) -> list[Pull]: ...
    def pull_files(self, number: int) -> list[str]: ...
    def statuses(self, sha: str) -> dict[str, Status]: ...
    def runs(self, sha: str) -> list[Run]: ...
    def run(self, run_id: int) -> Run: ...
    def active_runs(self) -> list[Run]: ...
    def jobs(self, run_id: int, attempt: int) -> list[Job]: ...
    def runners(self) -> list[Runner]: ...
    def runner_failures(self) -> list[tuple[int, str]]: ...
    def main_sha(self) -> str: ...  # the configured default branch's head
    def branch_head(self, branch: str) -> str | None: ...
    def commit_tree(self, sha: str) -> str: ...
    def lease(self) -> Lease | None: ...
    def swap_lease(self, before: str | None, holder: str | None, expires: float = 0) -> str | None: ...
    def lane_issues(self, lane: str) -> list[int]: ...
    def failure_issues(self) -> set[int]: ...
    def freeze(self) -> Freeze | None: ...
    def comment(self, number: int, body: str) -> Comment: ...
    def edit_body(self, number: int, body: str) -> None: ...
    def set_lane(self, number: int, lane: str) -> None: ...
    def add_to_project(self, number: int) -> None: ...
    def add_label(self, number: int, label: str) -> None: ...
    def remove_label(self, number: int, label: str) -> None: ...
    def set_status(self, sha: str, context: str, state: str, description: str, target_url: str) -> None: ...
    def create_pull(self, branch: str, title: str, body: str) -> Pull: ...
    def set_draft(self, number: int, draft: bool) -> None: ...
    def cancel_run(self, run_id: int) -> None: ...
    def rerun(self, run_id: int) -> None: ...
    def create_issue(self, title: str, body: str, label: str | None = None) -> int: ...
    def update_branch(self, number: int, expected_head: str) -> str: ...
    def merge(self, number: int, head: str) -> str: ...
    def close_issue(self, number: int) -> None: ...
    def project_fields(self, number: int) -> dict[str, FieldValue]: ...
    def set_project_fields(self, number: int, values: dict[str, FieldValue]) -> list[str]: ...
    def project_field_types(self) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class Worktree:
    path: str
    branch: str | None


class Repo(Protocol):
    """Local Git facts and the merge/diff computations behind proof identity."""

    def toplevel(self) -> str: ...
    def git_dir(self) -> str: ...
    def common_dir(self) -> str: ...
    def worktrees(self) -> list[Worktree]: ...
    def branch(self) -> str | None: ...
    def config_values(self, key: str) -> list[str]: ...
    def set_config(self, key: str, value: str, *, cwd: str | None = None) -> None: ...
    def remote_url(self) -> str: ...
    def dirty(self) -> bool: ...
    def rev_parse(self, ref: str) -> str: ...
    def fetch(self, *refs: str) -> None: ...
    def fast_forward(self, commit: str) -> None: ...
    def push(self, branch: str) -> None: ...
    def merge_base(self, first: str, second: str) -> str | None: ...
    def is_ancestor(self, ancestor: str, descendant: str) -> bool: ...
    def parents(self, sha: str) -> tuple[str, ...]: ...
    def tree(self, sha: str) -> str: ...
    def merge_tree(self, first: str, second: str) -> str | None: ...
    def changed_paths(self, base: str, tip: str | None) -> list[str]: ...
    def diff_digest(self, base: str, tip: str) -> str: ...
    def files(self, sha: str, paths: tuple[str, ...] = ()) -> dict[str, str]: ...


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def split_response(raw: str) -> tuple[int | None, dict[str, str], str]:
    """Status, lower-cased headers and body of `gh api --include` output; output without a status line is body."""
    if not raw.startswith("HTTP/"):
        return None, {}, raw
    head, _, body = raw.replace("\r\n", "\n").partition("\n\n")
    status_line, *lines = head.split("\n")
    parts = status_line.split()
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
    return status, headers, body


def api_error(response: Any, body: str, stderr: str) -> str:
    """GitHub's error message and details as one bounded line; request headers and tokens are never included."""
    if isinstance(response, dict) and (response.get("message") or response.get("errors")):
        text = json.dumps({key: response[key] for key in ("message", "errors", "status") if key in response})
    else:
        text = body.strip() or stderr.strip() or "no response body"
    text = " ".join(text.split())
    return text if len(text) <= API_ERROR_CHARS else f"{text[:API_ERROR_CHARS]}..."


def rate_limit_delay(status: int | None, headers: dict[str, str], response: Any) -> float | None:
    """Seconds to wait before retrying a primary or secondary rate-limited GitHub response; None if not limited."""
    errors = response.get("errors") if isinstance(response, dict) else None
    failed = bool(errors) or (status is not None and status >= 400)
    messages = [str(response.get("message", ""))] if isinstance(response, dict) else []
    typed = False
    for error in errors if isinstance(errors, list) else []:
        if isinstance(error, dict):
            typed |= error.get("type") in {"RATE_LIMIT", "RATE_LIMITED"}
            messages.append(str(error.get("message", "")))
    remaining = headers.get("x-ratelimit-remaining")
    if not failed or not (
        typed
        or status == 429
        or (status == 403 and remaining == "0")
        or "retry-after" in headers
        or any("rate limit" in message.lower() for message in messages)
    ):
        return None
    if headers.get("retry-after", "").isdigit():
        return float(headers["retry-after"])
    if remaining == "0" and headers.get("x-ratelimit-reset", "").isdigit():
        return max(int(headers["x-ratelimit-reset"]) - time.time(), 0.0) + 1
    return float(RATE_LIMIT_RETRY_SECONDS)


def wait_for_rate_limit(delay: float) -> None:
    """Rate limiting is waiting, never a blocked or failed read; the request is retried afterwards."""
    until = datetime.fromtimestamp(time.time() + delay, UTC).isoformat(timespec="seconds")
    print(f"GitHub rate limit: retrying after {until}", file=sys.stderr, flush=True)
    time.sleep(delay)


def _lane(node: dict[str, Any], field_id: str, options: dict[str, str]) -> str | None:
    """A Project item's lane: its single-select value of the configured Status field, by option id."""
    values = node.get("fieldValues") or {}
    if (values.get("pageInfo") or {}).get("hasNextPage"):
        raise UnavailableError("A delivery-project item's field values are incomplete")
    for value in values.get("nodes") or []:
        if (value.get("field") or {}).get("id") == field_id:
            lanes = [lane for lane, option in options.items() if option == value.get("optionId")]
            if not lanes or value.get("name") != lanes[0]:
                raise UnavailableError(
                    f"Invalid Status option {value.get('name')!r}; preview the explicit lane migration"
                )
            return lanes[0]
    return None


_PULL_FIELDS = """number url state isDraft headRefName headRefOid baseRefName createdAt body mergeCommit{oid}
  labels(first:100){nodes{name} pageInfo{hasNextPage}}
  closingIssuesReferences(first:20){nodes{number repository{nameWithOwner}} pageInfo{hasNextPage}}"""


@dataclass
class GhClient:
    """`gh api` with the human's own `gh` authentication for every read and write: lanes, labels, statuses,
    ready-for-review, branch update, merge and comments. No app, workflow or Project token is used."""

    settings: Settings
    _ids: dict[int, str] = field(default_factory=dict)
    _field_name: str | None = None
    _node_id: str | None = None

    @property
    def _repo(self) -> str:
        return self.settings.repository

    def api(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        missing_ok: bool = False,
        forbidden_ok: bool = False,
    ) -> Any:
        verb = method or ("POST" if data is not None else "GET")
        args = ["gh", "api", path, "--include", "--method", verb]
        if data is not None:
            args += ["--input", "-"]
        while True:
            try:
                result = subprocess.run(
                    args,
                    input=json.dumps(data) if data is not None else None,
                    text=True,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                raise UnavailableError(f"GitHub {verb} {path} did not complete: {error}") from error
            status, headers, body = split_response(result.stdout)
            try:
                response = json.loads(body) if body.strip() else {}
            except json.JSONDecodeError:
                response = None
            if (delay := rate_limit_delay(status, headers, response)) is None:
                break
            wait_for_rate_limit(delay)
        if result.returncode:
            if (missing_ok and status == 404) or (forbidden_ok and status == 403):
                return None
            if status == 422 and "conflict" in api_error(response, body, result.stderr).lower():
                raise MergeConflictError(api_error(response, body, result.stderr))
            raise UnavailableError(
                f"GitHub {verb} {path} failed (HTTP {status or 'unknown'}: {api_error(response, body, result.stderr)})"
            )
        if response is None or (isinstance(response, dict) and response.get("errors")):
            raise UnavailableError(f"GitHub {verb} {path} returned an unreadable or partial response")
        return response

    def graphql(self, query: str, **variables: Any) -> dict[str, Any]:
        response = self.api("graphql", {"query": query, "variables": variables})
        return dict(response["data"])

    def viewer(self) -> str:
        return str(self.api("user")["login"])

    def _pages(self, path: str, key: str | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        separator = "&" if "?" in path else "?"
        while True:
            response = self.api(f"{path}{separator}per_page=100&page={page}")
            batch = response[key] if key else response
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def issue(self, number: int) -> Issue:
        project, status, options = self.settings.lane_field()
        data = self.graphql(
            """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
              issue(number:$number){number url title body state stateReason milestone{title}
              labels(first:100){nodes{name} pageInfo{hasNextPage}}
              blockedBy(first:100){nodes{number state} pageInfo{hasNextPage}}
              subIssues(first:100){nodes{number state stateReason} pageInfo{hasNextPage}}
              projectItems(first:20){nodes{project{id} fieldValues(first:100){nodes{
              ... on ProjectV2ItemFieldSingleSelectValue{name optionId field{... on ProjectV2SingleSelectField{id}}}}
              pageInfo{hasNextPage}}} pageInfo{hasNextPage}}}}}""",
            owner=self.settings.owner,
            name=self.settings.name,
            number=number,
        )
        item = data["repository"]["issue"]
        connections = ("labels", "blockedBy", "subIssues", "projectItems")
        if item is None or any(item[key]["pageInfo"]["hasNextPage"] for key in connections):
            raise UnavailableError(
                f"Issue #{number} is missing or its labels, blockers, sub-issues or lanes are incomplete"
            )
        nodes = [node for node in item["projectItems"]["nodes"] if node["project"]["id"] == project]
        if len(nodes) > 1:
            raise UnavailableError(f"Issue #{number} has several delivery-project items")
        lanes = [_lane(node, status, options) for node in nodes]
        return Issue(
            number=int(item["number"]),
            url=item["url"],
            title=item["title"],
            body=item["body"],
            state=item["state"].lower(),
            labels=frozenset(label["name"] for label in item["labels"]["nodes"]),
            lane=lanes[0] if lanes else None,
            blocked_by=tuple(node["number"] for node in item["blockedBy"]["nodes"] if node["state"] == "OPEN"),
            reason=(item.get("stateReason") or "").lower() or None,
            has_item=bool(nodes),
            sub_issues=tuple(
                (int(node["number"]), node["state"].lower(), (node.get("stateReason") or "").lower() or None)
                for node in item["subIssues"]["nodes"]
            ),
            milestone=item["milestone"]["title"] if item.get("milestone") else None,
        )

    def open_issue_bodies(self) -> list[tuple[int, str]]:
        return [
            (int(item["number"]), item.get("body") or "")
            for item in self._pages(f"repos/{self._repo}/issues?state=open")
            if "pull_request" not in item
        ]

    def comments(self, number: int) -> list[Comment]:
        return [
            Comment(int(c["id"]), c["html_url"], c["body"] or "", c["user"]["login"], c["created_at"])
            for c in self._pages(f"repos/{self._repo}/issues/{number}/comments")
        ]

    def _pull(self, node: dict[str, Any]) -> Pull:
        if node["labels"]["pageInfo"]["hasNextPage"] or node["closingIssuesReferences"]["pageInfo"]["hasNextPage"]:
            raise UnavailableError(f"PR #{node['number']} labels or closing issues are incomplete")
        self._ids[int(node["number"])] = node.get("id", "")
        return Pull(
            number=int(node["number"]),
            url=node["url"],
            state=node["state"].lower(),
            draft=bool(node["isDraft"]),
            head_ref=node["headRefName"],
            head_sha=node["headRefOid"],
            base_ref=node["baseRefName"],
            created_at=node["createdAt"],
            labels=frozenset(label["name"] for label in node["labels"]["nodes"]),
            closing_issues=tuple(
                ref["number"]
                for ref in node["closingIssuesReferences"]["nodes"]
                if ref["repository"]["nameWithOwner"] == self._repo
            )
            + tuple(
                0
                for ref in node["closingIssuesReferences"]["nodes"]
                if ref["repository"]["nameWithOwner"] != self._repo
            ),
            body=node.get("body") or "",
            merge_commit=(node.get("mergeCommit") or {}).get("oid"),
        )

    def open_pulls(self) -> list[Pull]:
        pulls: list[Pull] = []
        cursor = None
        while True:
            data = self.graphql(
                """query($owner:String!,$name:String!,$base:String!,$cursor:String){
                  repository(owner:$owner,name:$name){
                  pullRequests(first:50,after:$cursor,baseRefName:$base,states:OPEN){nodes{id """
                + _PULL_FIELDS
                + "} pageInfo{hasNextPage endCursor}}}}",
                owner=self.settings.owner,
                name=self.settings.name,
                base=self.settings.default_branch,
                cursor=cursor,
            )["repository"]["pullRequests"]
            pulls.extend(self._pull(node) for node in data["nodes"])
            if not data["pageInfo"]["hasNextPage"]:
                return pulls
            if not data["pageInfo"]["endCursor"] or data["pageInfo"]["endCursor"] == cursor:
                raise UnavailableError("Incomplete PR pagination")
            cursor = data["pageInfo"]["endCursor"]

    def pull(self, number: int) -> Pull:
        node = self.graphql(
            """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
              pullRequest(number:$number){id """
            + _PULL_FIELDS
            + "}}}",
            owner=self.settings.owner,
            name=self.settings.name,
            number=number,
        )["repository"]["pullRequest"]
        if node is None:
            raise UnavailableError(f"PR #{number} was not found")
        return self._pull(node)

    def branch_pulls(self, branch: str) -> list[Pull]:
        listed = self._pages(f"repos/{self._repo}/pulls?state=all&head={self.settings.owner}:{branch}")
        return [self.pull(int(item["number"])) for item in listed]

    def pull_files(self, number: int) -> list[str]:
        files = self._pages(f"repos/{self._repo}/pulls/{number}/files")
        return [name for item in files for name in (item["filename"], item.get("previous_filename")) if name]

    def statuses(self, sha: str) -> dict[str, Status]:
        latest: dict[str, Status] = {}
        for item in self._pages(f"repos/{self._repo}/commits/{sha}/statuses"):
            if item["context"] not in latest:
                latest[item["context"]] = Status(
                    item["context"],
                    item["state"],
                    item.get("description") or "",
                    item.get("target_url") or "",
                    (item.get("creator") or {}).get("login", ""),
                    item.get("created_at") or "",
                )
        return latest

    def _run(self, item: dict[str, Any]) -> Run:
        gate = None
        if item["status"] == "completed":
            jobs = self._pages(f"repos/{self._repo}/actions/runs/{item['id']}/jobs?filter=latest", "jobs")
            gates = [job["conclusion"] for job in jobs if job["name"] == self.settings.ci_gate]
            gate = gates[0] if len(gates) == 1 else None
        pulls = item.get("pull_requests") or []
        return Run(
            id=int(item["id"]),
            url=item["html_url"],
            head_sha=item["head_sha"],
            status=item["status"],
            conclusion=item.get("conclusion"),
            actor=(item.get("actor") or {}).get("login", ""),
            event=item["event"],
            path=item["path"],
            title=item.get("display_title", ""),
            gate=gate,
            pr=int(pulls[0]["number"]) if len(pulls) == 1 else None,
            created_at=item.get("created_at") or "",
            attempt=int(item.get("run_attempt") or 1),
        )

    def runs(self, sha: str) -> list[Run]:
        """PR CI runs of this head under any file of the configured PR workflow. The repository-wide list needs no
        workflow registered on the default branch, so a run under a renamed file is found before and after the rename
        merges."""
        listed = self._pages(f"repos/{self._repo}/actions/runs?head_sha={sha}&event=pull_request", "workflow_runs")
        return [self._run(item) for item in listed if self.settings.pr_workflow.owns(item.get("path"))]

    def run(self, run_id: int) -> Run:
        return self._run(self.api(f"repos/{self._repo}/actions/runs/{run_id}"))

    def active_runs(self) -> list[Run]:
        """Every unfinished PR CI run, whatever its head, so no run outside the slot goes unseen."""
        runs: dict[int, Run] = {}
        for state in ("requested", "waiting", "pending", "queued", "in_progress"):
            listed = self._pages(f"repos/{self._repo}/actions/runs?event=pull_request&status={state}", "workflow_runs")
            owned = [item for item in listed if self.settings.pr_workflow.owns(item.get("path"))]
            runs.update({int(item["id"]): self._run(item) for item in owned})
        return list(runs.values())

    def jobs(self, run_id: int, attempt: int) -> list[Job]:
        listed = self._pages(f"repos/{self._repo}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
        return [
            Job(
                name=item["name"],
                status=item["status"],
                conclusion=item.get("conclusion"),
                runner=item.get("runner_name") or "",
                labels=frozenset(item.get("labels") or ()),
                created_at=item.get("created_at") or "",
            )
            for item in listed
        ]

    def runners(self) -> list[Runner]:
        """Every self-hosted runner registered to this repository. An account that may not list them (403) or a
        repository without the endpoint (404) reads as none registered, so no cancellation is taken for an outage."""
        found: list[Runner] = []
        page = 1
        while True:
            response = self.api(
                f"repos/{self._repo}/actions/runners?per_page=100&page={page}", missing_ok=True, forbidden_ok=True
            )
            if response is None:
                return []
            batch = response["runners"]
            found.extend(
                Runner(frozenset(label["name"] for label in item.get("labels") or ()), item.get("status") == "online")
                for item in batch
            )
            if len(batch) < 100:
                return found
            page += 1

    def runner_failures(self) -> list[tuple[int, str]]:
        """Open runner-failure issues, oldest first, with their bodies."""
        label = urllib.parse.quote(self.settings.runner_failure_label, safe="")
        listed = self._pages(f"repos/{self._repo}/issues?state=open&labels={label}")
        return sorted((int(item["number"]), item.get("body") or "") for item in listed if "pull_request" not in item)

    def main_sha(self) -> str:
        return str(self.api(f"repos/{self._repo}/git/ref/heads/{self.settings.default_branch}")["object"]["sha"])

    def lease(self) -> Lease | None:
        ref = self.api(f"repos/{self._repo}/git/ref/{LEASE_REF.removeprefix('refs/')}", missing_ok=True)
        if not isinstance(ref, dict):
            return None
        sha = str(ref["object"]["sha"])
        try:
            data = json.loads(self.api(f"repos/{self._repo}/git/commits/{sha}")["message"])
            return Lease(sha, str(data["holder"]), float(data["expires"]))
        except (KeyError, TypeError, ValueError):
            # An unreadable lease is treated as expired, so it can never block the queue for good.
            return Lease(sha, "unreadable", 0.0)

    def swap_lease(self, before: str | None, holder: str | None, expires: float = 0) -> str | None:
        """Move the lease ref atomically from `before` (None: absent) to a new lease for `holder` (None: delete it):
        GitHub's updateRefs compares and swaps, so of two concurrent takers exactly one wins. The new lease commit
        (or None after a delete), or None when another holder moved the ref first."""
        after = ZERO_SHA
        if holder is not None:
            tree = self.commit_tree(self.main_sha())
            message = json.dumps({"holder": holder, "expires": expires})
            commit = {"message": message, "tree": tree, "parents": [before] if before else []}
            after = str(self.api(f"repos/{self._repo}/git/commits", commit)["sha"])
        if self._node_id is None:
            self._node_id = str(self.api(f"repos/{self._repo}")["node_id"])
        update = {"name": LEASE_REF, "beforeOid": before or ZERO_SHA, "afterOid": after}
        try:
            self.graphql(UPDATE_REFS, repository=self._node_id, updates=[update])
        except UnavailableError:
            pass  # A lost race and an outage read the same: the readback below decides.
        current = self.lease()
        if holder is None:
            return None if current is None or current.sha != before else before
        return after if current is not None and current.sha == after else None

    def branch_head(self, branch: str) -> str | None:
        ref = self.api(f"repos/{self._repo}/git/ref/heads/{branch}", missing_ok=True)
        return None if ref is None else str(ref["object"]["sha"])

    def commit_tree(self, sha: str) -> str:
        return str(self.api(f"repos/{self._repo}/git/commits/{sha}")["tree"]["sha"])

    def _lane_search(self, field_id: str) -> str:
        """The Project item search prefix for the Status field; empty (filter locally) for unsearchable names."""
        if self._field_name is None:
            node = self.graphql(
                "query($field:ID!){node(id:$field){... on ProjectV2SingleSelectField{name}}}", field=field_id
            ).get("node")
            if not node or not node.get("name"):
                raise UnavailableError(f"The configured Status field is unreadable; {PROJECT_SETUP}")
            self._field_name = str(node["name"])
        name = self._field_name
        return name.lower() if re.fullmatch(r"[\w-]+", name) else ""

    def lane_issues(self, lane: str) -> list[int]:
        project_id, field_id, options = self.settings.lane_field()
        prefix = self._lane_search(field_id)
        numbers: list[int] = []
        cursor = None
        while True:
            data = self.graphql(
                """query($project:ID!,$cursor:String,$search:String!){node(id:$project){... on ProjectV2{
                  items(first:100,after:$cursor,query:$search){nodes{fieldValues(first:100){nodes{
                  ... on ProjectV2ItemFieldSingleSelectValue{name optionId
                  field{... on ProjectV2SingleSelectField{id}}}} pageInfo{hasNextPage}}
                  content{... on Issue{number repository{nameWithOwner}}}} pageInfo{hasNextPage endCursor}}}}}""",
                project=project_id,
                cursor=cursor,
                search=f'{prefix}:"{lane}"' if prefix else "",
            )
            project = data.get("node")
            if project is None or "items" not in project:
                raise UnavailableError(f"Delivery project lanes are unreadable; {PROJECT_SETUP}")
            for node in project["items"]["nodes"]:
                content = node.get("content") or {}
                if (
                    _lane(node, field_id, options) == lane
                    and (content.get("repository") or {}).get("nameWithOwner") == self._repo
                ):
                    numbers.append(int(content["number"]))
            info = project["items"]["pageInfo"]
            if not info["hasNextPage"]:
                return numbers
            if not info["endCursor"] or info["endCursor"] == cursor:
                raise UnavailableError("Incomplete Project item pagination")
            cursor = info["endCursor"]

    def _failure_items(self) -> list[dict[str, Any]]:
        label = urllib.parse.quote(self.settings.failure_label, safe="")
        listed = self._pages(f"repos/{self._repo}/issues?state=open&labels={label}")
        return [item for item in listed if "pull_request" not in item]

    def failure_issues(self) -> set[int]:
        return {int(item["number"]) for item in self._failure_items()}

    def freeze(self) -> Freeze | None:
        """The merge freeze, computed by the scheduled full-run CI tooling (`splice_ci`) that owns failure cycles."""
        from delivery import ci as splice_ci
        from delivery import common as splice_common

        nodes = [
            {"number": int(item["number"]), "createdAt": str(item["created_at"])}
            for item in sorted(self._failure_items(), key=lambda item: (item["created_at"], int(item["number"])))
        ]
        if not nodes:
            return None
        try:
            frozen = splice_ci.full_failure_freeze(
                splice_common.Gh(self._repo), nodes, splice_ci.CiConfig(self.settings.config)
            )
        except splice_common.BlockedError as error:
            raise UnavailableError(str(error)) from error
        return None if frozen is None else Freeze(int(frozen["number"]), str(frozen["createdAt"]))

    def comment(self, number: int, body: str) -> Comment:
        item = self.api(f"repos/{self._repo}/issues/{number}/comments", {"body": body})
        return Comment(int(item["id"]), item["html_url"], item["body"], item["user"]["login"], item["created_at"])

    def edit_body(self, number: int, body: str) -> None:
        self.api(f"repos/{self._repo}/issues/{number}", {"body": body}, method="PATCH")

    def set_lane(self, number: int, lane: str) -> None:
        project_id, field_id, options = self.settings.lane_field()
        if lane not in options:
            raise UnavailableError(f"Unknown lane {lane!r}")
        data = self.graphql(
            """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
              issue(number:$number){projectItems(first:20){nodes{id project{id}} pageInfo{hasNextPage}}}}}""",
            owner=self.settings.owner,
            name=self.settings.name,
            number=number,
        )
        issue = data["repository"]["issue"]
        if issue is None or issue["projectItems"]["pageInfo"]["hasNextPage"]:
            raise UnavailableError(f"Issue #{number} or the delivery project is unreadable; lane not set")
        item = next((node for node in issue["projectItems"]["nodes"] if node["project"]["id"] == project_id), None)
        if item is None:
            raise UnavailableError(f"Issue #{number} has no delivery-project item; lane {lane!r} not set")
        self.graphql(
            """mutation($project:ID!,$item:ID!,$field:ID!,$option:String!){updateProjectV2ItemFieldValue(
              input:{projectId:$project,itemId:$item,fieldId:$field,value:{singleSelectOptionId:$option}}){
              projectV2Item{id}}}""",
            project=project_id,
            item=item["id"],
            field=field_id,
            option=options[lane],
        )

    def add_to_project(self, number: int) -> None:
        """Add the issue to the configured delivery Project; a GitHub token needs project scope to do it."""
        project_id, _field, _options = self.settings.lane_field()
        node = self.api(f"repos/{self._repo}/issues/{number}")["node_id"]
        self.graphql(
            """mutation($project:ID!,$content:ID!){addProjectV2ItemById(input:{projectId:$project,contentId:$content}){
              item{id}}}""",
            project=project_id,
            content=node,
        )

    def add_label(self, number: int, label: str) -> None:
        self.api(f"repos/{self._repo}/issues/{number}/labels", {"labels": [label]})

    def remove_label(self, number: int, label: str) -> None:
        name = urllib.parse.quote(label, safe="")
        self.api(f"repos/{self._repo}/issues/{number}/labels/{name}", method="DELETE", missing_ok=True)

    def set_status(self, sha: str, context: str, state: str, description: str, target_url: str) -> None:
        self.api(
            f"repos/{self._repo}/statuses/{sha}",
            {"state": state, "context": context, "description": description, "target_url": target_url},
        )

    def create_pull(self, branch: str, title: str, body: str) -> Pull:
        item = self.api(
            f"repos/{self._repo}/pulls",
            {"head": branch, "base": self.settings.default_branch, "title": title, "body": body, "draft": True},
        )
        return self.pull(int(item["number"]))

    def set_draft(self, number: int, draft: bool) -> None:
        if not self._ids.get(number):
            self.pull(number)
        node = self._ids[number]
        mutation = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
        self.graphql(
            f"mutation($id:ID!){{{mutation}(input:{{pullRequestId:$id}}){{pullRequest{{isDraft}}}}}}",
            id=node,
        )

    def cancel_run(self, run_id: int) -> None:
        self.api(f"repos/{self._repo}/actions/runs/{run_id}/cancel", {})

    def rerun(self, run_id: int) -> None:
        """`gh run rerun`: every job of the same run again, as its next attempt."""
        self.api(f"repos/{self._repo}/actions/runs/{run_id}/rerun", {})

    def create_issue(self, title: str, body: str, label: str | None = None) -> int:
        item = self.api(
            f"repos/{self._repo}/issues", {"title": title, "body": body, "labels": [label] if label else []}
        )
        return int(item["number"])

    def update_branch(self, number: int, expected_head: str) -> str:
        self.api(
            f"repos/{self._repo}/pulls/{number}/update-branch",
            {"expected_head_sha": expected_head},
            method="PUT",
        )
        deadline = time.monotonic() + UPDATE_BRANCH_SECONDS
        while time.monotonic() < deadline:
            head = self.pull(number).head_sha
            if head != expected_head:
                return head
            time.sleep(UPDATE_BRANCH_POLL_SECONDS)
        raise UnavailableError(f"PR #{number} branch update was accepted but its new head was not observed")

    def merge(self, number: int, head: str) -> str:
        result = self.api(
            f"repos/{self._repo}/pulls/{number}/merge",
            {"sha": head, "merge_method": "squash"},
            method="PUT",
        )
        if not result.get("merged"):
            raise UnavailableError(f"PR #{number} merge was not confirmed")
        return str(result["sha"])

    def close_issue(self, number: int) -> None:
        self.api(
            f"repos/{self._repo}/issues/{number}", {"state": "closed", "state_reason": "completed"}, method="PATCH"
        )

    def _project_item(self, number: int) -> tuple[str, str, list[dict[str, Any]]]:
        """The configured Project's id, the issue's item id there, and that item's field values."""
        project_id, _field, _options = self.settings.lane_field()
        data = self.graphql(
            """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
              issue(number:$number){projectItems(first:20){nodes{id project{id}
              fieldValues(first:100){nodes{
                ... on ProjectV2ItemFieldTextValue{text field{... on ProjectV2FieldCommon{name}}}
                ... on ProjectV2ItemFieldNumberValue{number field{... on ProjectV2FieldCommon{name}}}
                ... on ProjectV2ItemFieldSingleSelectValue{name field{... on ProjectV2FieldCommon{name}}}}
                pageInfo{hasNextPage}}}
              pageInfo{hasNextPage}}}}}""",
            owner=self.settings.owner,
            name=self.settings.name,
            number=number,
        )
        issue = data["repository"]["issue"]
        if issue is None or issue["projectItems"]["pageInfo"]["hasNextPage"]:
            raise UnavailableError(f"Issue #{number} project items are unreadable")
        items = [node for node in issue["projectItems"]["nodes"] if node["project"]["id"] == project_id]
        if len(items) != 1 or items[0]["fieldValues"]["pageInfo"]["hasNextPage"]:
            raise UnavailableError(f"Issue #{number} needs exactly one readable delivery-project item")
        return project_id, items[0]["id"], items[0]["fieldValues"]["nodes"]

    def project_fields(self, number: int) -> dict[str, FieldValue]:
        """The issue's configured-Project field values by field name (text, number or single-select option name)."""
        _project, _item, nodes = self._project_item(number)
        values: dict[str, FieldValue] = {}
        for node in nodes:
            name = (node.get("field") or {}).get("name")
            if name:
                values[name] = node.get("text", node.get("number", node.get("name")))
        return values

    def project_field_types(self) -> list[dict[str, Any]]:
        """The configured Project's fields: name, dataType and (single select) options, each `{"name": ...}`."""
        project = self.settings.lane_field()[0]
        data = self.graphql(
            """query($project:ID!){node(id:$project){... on ProjectV2{fields(first:100){nodes{
              ... on ProjectV2FieldCommon{name dataType}
              ... on ProjectV2SingleSelectField{options{name}}} pageInfo{hasNextPage}}}}}""",
            project=project,
        )
        node = data.get("node") or {}
        if "fields" not in node or node["fields"]["pageInfo"]["hasNextPage"]:
            raise UnavailableError(f"Delivery project fields are unreadable; {PROJECT_SETUP}")
        return [{**f, "options": f.get("options") or []} for f in node["fields"]["nodes"] if f.get("name")]

    def set_project_fields(self, number: int, values: dict[str, FieldValue]) -> list[str]:
        """Set or clear (None) the named fields of the issue's configured-Project item, looked up by name at runtime.
        Returns the names skipped because the Project has no such field, or no option or type for the value."""
        project, item, _nodes = self._project_item(number)
        data = self.graphql(
            """query($project:ID!){node(id:$project){... on ProjectV2{fields(first:100){nodes{
              ... on ProjectV2FieldCommon{id name dataType}
              ... on ProjectV2SingleSelectField{options{id name}}} pageInfo{hasNextPage}}}}}""",
            project=project,
        )
        node = data.get("node") or {}
        if "fields" not in node or node["fields"]["pageInfo"]["hasNextPage"]:
            raise UnavailableError(f"Delivery project fields are unreadable; {PROJECT_SETUP}")
        fields = {str(f["name"]): f for f in node["fields"]["nodes"] if f.get("name")}
        skipped: list[str] = []
        for name, value in values.items():
            found = fields.get(name)
            kind = (found or {}).get("dataType")
            if found is None:
                skipped.append(name)
                continue
            if value is None:
                self.graphql(
                    """mutation($project:ID!,$item:ID!,$field:ID!){clearProjectV2ItemFieldValue(
                      input:{projectId:$project,itemId:$item,fieldId:$field}){projectV2Item{id}}}""",
                    project=project,
                    item=item,
                    field=found["id"],
                )
                continue
            if kind == "SINGLE_SELECT":
                option = next((o["id"] for o in found.get("options") or [] if o["name"] == str(value)), None)
                if option is None:
                    skipped.append(name)
                    continue
                key, variable, typed = "singleSelectOptionId", option, "String!"
            elif kind == "NUMBER" and isinstance(value, int | float):
                key, variable, typed = "number", float(value), "Float!"
            elif kind == "TEXT":
                key, variable, typed = "text", str(value), "String!"
            else:
                skipped.append(name)
                continue
            self.graphql(
                f"""mutation($project:ID!,$item:ID!,$field:ID!,$value:{typed}){{updateProjectV2ItemFieldValue(
                  input:{{projectId:$project,itemId:$item,fieldId:$field,value:{{{key}:$value}}}}){{
                  projectV2Item{{id}}}}}}""",
                project=project,
                item=item,
                field=found["id"],
                value=variable,
            )
        return skipped


def _ssh_command(cwd: str) -> str | None:
    """The ssh command git would use, in batch mode; None when legacy GIT_SSH selects a program we cannot extend."""
    configured = os.environ.get("GIT_SSH_COMMAND")
    if not configured:
        if os.environ.get("GIT_SSH"):
            return None
        try:
            read = _run_git(cwd, "config", "--get", "core.sshCommand")
        except UnavailableError:
            read = None
        configured = str(read.stdout).strip() if read is not None and not read.returncode else "ssh"
    return f"{configured} -o BatchMode=yes"


def _noninteractive_env(cwd: str) -> dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    ssh = _ssh_command(cwd)
    if ssh is not None:
        env["GIT_SSH_COMMAND"] = ssh
    return env


def _run_git(cwd: str, *args: str, binary: bool = False) -> Any:
    network = args[0] in NETWORK_COMMANDS
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotePath=false", *args],
            cwd=cwd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=_noninteractive_env(cwd) if network else {**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            text=not binary,
            timeout=PUSH_SECONDS if args[0] == "push" else GIT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise UnavailableError(f"git {' '.join(args)} did not complete: {error}") from error
    return result


@dataclass
class GitRepo:
    """The real local checkout or worktree at `cwd`."""

    cwd: str

    def _out(self, *args: str) -> str:
        result = _run_git(self.cwd, *args)
        if result.returncode:
            raise UnavailableError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return str(result.stdout).strip()

    def toplevel(self) -> str:
        return str(Path(self._out("rev-parse", "--show-toplevel")).resolve())

    def git_dir(self) -> str:
        return str(Path(self._out("rev-parse", "--absolute-git-dir")).resolve())

    def common_dir(self) -> str:
        return str(Path(self.cwd, self._out("rev-parse", "--git-common-dir")).resolve())

    def worktrees(self) -> list[Worktree]:
        entries: list[Worktree] = []
        path: str | None = None
        branch: str | None = None
        for line in [*self._out("worktree", "list", "--porcelain").splitlines(), ""]:
            if line.startswith("worktree "):
                path, branch = str(Path(line.removeprefix("worktree ")).resolve()), None
            elif line.startswith("branch "):
                branch = line.removeprefix("branch ").removeprefix("refs/heads/")
            elif not line and path is not None:
                entries.append(Worktree(path, branch))
                path = None
        return entries

    def branch(self) -> str | None:
        result = _run_git(self.cwd, "symbolic-ref", "-q", "--short", "HEAD")
        return str(result.stdout).strip() or None if not result.returncode else None

    def config_values(self, key: str) -> list[str]:
        result = _run_git(self.cwd, "config", "--get-all", key)
        if result.returncode not in (0, 1):
            raise UnavailableError(f"git config {key} is unreadable")
        return [line for line in str(result.stdout).splitlines() if line]

    def set_config(self, key: str, value: str, *, cwd: str | None = None) -> None:
        result = _run_git(cwd or self.cwd, "config", key, value)
        if result.returncode:
            raise UnavailableError(f"git config {key} was not written")

    def remote_url(self) -> str:
        return self._out("remote", "get-url", "origin")

    def dirty(self) -> bool:
        return bool(self._out("status", "--porcelain", "--untracked-files=normal"))

    def rev_parse(self, ref: str) -> str:
        return self._out("rev-parse", "--verify", f"{ref}^{{commit}}")

    def fetch(self, *refs: str) -> None:
        self._out("fetch", "--quiet", "--no-tags", "origin", *refs)

    def fast_forward(self, commit: str) -> None:
        self._out("merge", "--ff-only", commit)

    def push(self, branch: str) -> None:
        """Push HEAD to origin's `branch` and track it, waiting up to PUSH_SECONDS for the pre-push hook and never
        prompting. A failed or timed-out push whose remote branch nevertheless holds HEAD counts as pushed; any other
        failure reports git's own message."""
        args = ("push", "--set-upstream", "origin", f"HEAD:refs/heads/{branch}")
        try:
            result = _run_git(self.cwd, *args)
        except UnavailableError as error:
            failure = str(error)
        else:
            if not result.returncode:
                return
            failure = f"git {' '.join(args)} failed: {str(result.stderr).strip()}"
        head = self.rev_parse("HEAD")
        remote = _run_git(self.cwd, "ls-remote", "origin", f"refs/heads/{branch}")
        if remote.returncode or str(remote.stdout).split()[:1] != [head]:
            raise UnavailableError(failure)
        local = self.branch()
        if local is not None:
            self.set_config(f"branch.{local}.remote", "origin")
            self.set_config(f"branch.{local}.merge", f"refs/heads/{branch}")

    def merge_base(self, first: str, second: str) -> str | None:
        result = _run_git(self.cwd, "merge-base", first, second)
        if result.returncode == 1:
            return None
        if result.returncode:
            raise UnavailableError(
                f"git merge-base {first} {second} failed: {str(result.stderr).strip()}. "
                "If a commit is missing locally, run `git fetch origin` and retry."
            )
        return str(result.stdout).strip()

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        result = _run_git(self.cwd, "merge-base", "--is-ancestor", ancestor, descendant)
        if result.returncode not in (0, 1):
            raise UnavailableError("git ancestry is unreadable")
        return not result.returncode

    def parents(self, sha: str) -> tuple[str, ...]:
        return tuple(self._out("rev-list", "--parents", "-n", "1", sha).split()[1:])

    def tree(self, sha: str) -> str:
        return self._out("rev-parse", f"{sha}^{{tree}}")

    def merge_tree(self, first: str, second: str) -> str | None:
        result = _run_git(self.cwd, "merge-tree", "--write-tree", "--no-messages", first, second)
        if result.returncode == 1:
            return None
        if result.returncode:
            raise UnavailableError(f"git merge-tree failed: {str(result.stderr).strip()}")
        return str(result.stdout).split()[0]

    def files(self, sha: str, paths: tuple[str, ...] = ()) -> dict[str, str]:
        """Path -> text of the commit `sha` (binary files as a digest), limited to `paths` when given."""
        try:
            return git_files(Path(self.toplevel()), sha, paths)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise UnavailableError(f"Cannot read the files of {sha}: {error}") from error

    def changed_paths(self, base: str, tip: str | None) -> list[str]:
        """Paths changed from `base` to `tip`; with no tip, to the working tree, untracked files included."""
        refs = (base,) if tip is None else (base, tip)
        raw = self._out("diff", "--name-status", "-z", "--find-renames", *refs, "--")
        fields = [item for item in raw.split("\0") if item]
        paths: list[str] = []
        index = 0
        while index < len(fields):
            status = fields[index]
            count = 2 if status[:1] in {"R", "C"} else 1
            paths.extend(fields[index + 1 : index + 1 + count])
            index += 1 + count
        if tip is None:
            paths.extend(
                path for path in self._out("ls-files", "--others", "--exclude-standard", "-z").split("\0") if path
            )
        return sorted(set(paths))

    def diff_digest(self, base: str, tip: str) -> str:
        """sha256 of the canonical own-diff manifest: sorted raw entries (paths, statuses, modes) then the full
        binary patch bytes, both without rename detection, external diff drivers or text conversion."""
        common = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--full-index")
        raw = _run_git(self.cwd, *common, "--raw", "-z", base, tip, binary=True)
        patch = _run_git(self.cwd, *common, "--binary", base, tip, binary=True)
        if raw.returncode or patch.returncode:
            raise UnavailableError("git diff for the own-diff digest failed")
        entries = [entry.strip(b"\0").lstrip(b":") for entry in bytes(raw.stdout).split(b"\0:")]
        manifest = b"\0".join(sorted(entry for entry in entries if entry))
        return "sha256:" + hashlib.sha256(b"raw\0" + manifest + b"\0patch\0" + bytes(patch.stdout)).hexdigest()
