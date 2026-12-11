"""Hard-gated sweep of done deliveries' linked worktrees and topic branches. Previews unless --apply.

An optional project cleanup command (config `cleanup.command`) runs for each issue of a target the sweep judges done,
before anything of it is removed, for example to remove that issue's disposable test stack. A failing command keeps
the target and reports it."""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from delivery.common import BlockedError, Gh, load_config, origin_repository, repo_root

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

REMOTE = "origin"
DONE_LANE = "Done"
LOCK_NAME = "splice-clean.lock"
# A project cleanup call (e.g. tearing down a disposable test stack) may take minutes, never forever.
CLEANUP_SECONDS = 900
REPOSITORY_SELECTORS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
)
GRAPHQL_CHUNK = 20
ISSUE_FIELDS = """number state stateReason repository{nameWithOwner}
projectItems(first:20){nodes{project{id} fieldValueByName(name:"Status"){
... on ProjectV2ItemFieldSingleSelectValue{name}}}}"""


class SweepError(RuntimeError):
    """The sweep cannot evaluate or act on a target safely."""


@dataclass(frozen=True)
class Worktree:
    path: str
    head: str
    branch: str | None
    locked: bool = False
    prunable: bool = False


@dataclass(frozen=True)
class Issue:
    number: int
    state: str
    reason: str | None
    lane: str | None
    has_item: bool
    repository: str


@dataclass(frozen=True)
class PullRequest:
    number: int
    head: str
    issues: tuple[Issue, ...]


@dataclass
class Target:
    branch: str | None
    worktree: Worktree | None
    record: dict[str, Any] = field(default_factory=dict)


def done_reason(issue: Issue) -> str | None:
    """Why an issue is not done, or None when its resources may be removed."""
    if issue.state != "CLOSED":
        return f"issue #{issue.number} is {issue.state.lower()}"
    if issue.reason == "NOT_PLANNED" or issue.lane == DONE_LANE or not issue.has_item:
        return None
    return f"issue #{issue.number} is closed but its Project lane is {issue.lane or 'unset'}"


def repository_environment(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environment is None else environment
    return {key: value for key, value in source.items() if key not in REPOSITORY_SELECTORS}


class Git:
    def __init__(self, cwd: Path, branch_prefix: str) -> None:
        self.cwd = cwd
        self.branch_prefix = branch_prefix
        self.environment = repository_environment()

    def run(self, *arguments: str, cwd: Path | str | None = None, check: bool = True) -> str:
        result = subprocess.run(
            ["git", *arguments],
            cwd=cwd or self.cwd,
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if check and result.returncode:
            raise SweepError(f"git {arguments[0]} failed: {(result.stderr or result.stdout).strip()}")
        return result.stdout

    def worktrees(self) -> list[Worktree]:
        entries: list[Worktree] = []
        for block in self.run("worktree", "list", "--porcelain", "-z").split("\0\0"):
            fields = [line for line in block.split("\0") if line]
            if not fields or not fields[0].startswith("worktree "):
                continue
            values = {line.partition(" ")[0]: line.partition(" ")[2] for line in fields}
            if "bare" in values:
                continue
            branch = values.get("branch", "").removeprefix("refs/heads/") or None
            entries.append(
                Worktree(
                    str(Path(values["worktree"]).resolve()),
                    values.get("HEAD", ""),
                    branch,
                    "locked" in values,
                    "prunable" in values,
                )
            )
        return entries

    def branches(self) -> dict[str, str]:
        output = self.run("for-each-ref", "--format=%(refname:lstrip=2)%00%(objectname)", "refs/heads/")
        return dict(line.split("\0", 1) for line in output.splitlines() if line)

    def remote_tip(self, branch: str) -> str | None:
        output = self.run("ls-remote", "--heads", REMOTE, f"refs/heads/{branch}")
        tips = [line.split("\t", 1)[0] for line in output.splitlines() if line.endswith(f"\trefs/heads/{branch}")]
        return tips[0] if tips else None

    def dirty(self, worktree: str) -> bool:
        return bool(self.run("status", "--porcelain", "--untracked-files=all", cwd=worktree).strip())

    def branch_config(self) -> dict[str, dict[str, list[str]]]:
        """Repository-local `[branch "<name>"]` sections as name -> variable -> values."""
        result = subprocess.run(
            ["git", "config", "--local", "-z", "--get-regexp", r"^branch\."],
            cwd=self.cwd,
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        # Exit 1 means no matching key; any other failure leaves bindings unknown rather than empty.
        if result.returncode not in (0, 1):
            raise SweepError(f"git config failed: {(result.stderr or result.stdout).strip()}")
        sections: dict[str, dict[str, list[str]]] = {}
        for entry in result.stdout.split("\0"):
            key, _, value = entry.partition("\n")
            branch, _, variable = key.removeprefix("branch.").rpartition(".")
            if branch:
                sections.setdefault(branch, {}).setdefault(variable, []).append(value)
        return sections

    def branch_exists(self, branch: str) -> bool:
        ref = f"refs/heads/{branch}"
        return ref in self.run("for-each-ref", "--format=%(refname)", ref).splitlines()

    def remove_branch_config(self, branch: str) -> None:
        if not branch.startswith(self.branch_prefix):
            raise SweepError(f"refusing to remove config outside {self.branch_prefix}: branch.{branch}")
        self.run("config", "--local", "--remove-section", f"branch.{branch}")


def binding(values: Mapping[str, Sequence[str]], key: str) -> int | None:
    """The bound issue number, None when unbound; raise when the binding is not one positive number."""
    bound = set(values.get(key, ()))
    if not bound:
        return None
    if len(bound) != 1 or re.fullmatch(r"[1-9][0-9]*", next(iter(bound)).strip()) is None:
        raise SweepError(f"{key} is not one positive issue number")
    return int(next(iter(bound)).strip())


class GitHub(Protocol):
    def protected_patterns(self) -> tuple[str, ...]: ...

    def merged_pulls(self, branches: Sequence[str]) -> dict[str, list[PullRequest]]: ...

    def issues(self, numbers: Iterable[int]) -> dict[int, Issue]: ...

    def contains(self, ancestor: str, descendant: str) -> bool: ...

    def closure_pending(self, number: int, trusted: frozenset[str]) -> bool: ...


class GhClient:
    def __init__(self, repository: str, project_id: str | None) -> None:
        self.owner, self.name = repository.split("/", 1)
        self.repository = repository
        self.project_id = project_id

    def _graphql(
        self, query: str, variables: Mapping[str, str] | None = None, *, partial: bool = False
    ) -> dict[str, Any]:
        command = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-f",
            f"owner={self.owner}",
            "-f",
            f"name={self.name}",
        ]
        for key, value in (variables or {}).items():
            command += ["-f", f"{key}={value}"]
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
        try:
            payload = json.loads(result.stdout or "{}")
        except ValueError as error:
            raise SweepError("GitHub returned unreadable data") from error
        repository = (payload.get("data") or {}).get("repository")
        if repository is None or (not partial and (result.returncode or payload.get("errors"))):
            detail = payload.get("errors") or result.stderr.strip()
            raise SweepError(f"GitHub query unavailable: {detail}")
        return dict(repository)

    def _issue(self, node: Mapping[str, Any]) -> Issue:
        lanes = [
            (item.get("fieldValueByName") or {}).get("name")
            for item in node["projectItems"]["nodes"]
            if self.project_id is not None and item["project"]["id"] == self.project_id
        ]
        return Issue(
            int(node["number"]),
            str(node["state"]),
            node.get("stateReason"),
            lanes[0] if lanes else None,
            bool(lanes),
            str(node["repository"]["nameWithOwner"]).lower(),
        )

    def protected_patterns(self) -> tuple[str, ...]:
        data = self._graphql(
            """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){
            defaultBranchRef{name} branchProtectionRules(first:100){nodes{pattern}}
            rulesets(first:100){nodes{target enforcement conditions{refName{include}}}}}}"""
        )
        patterns = [str(data["defaultBranchRef"]["name"])]
        patterns += [str(rule["pattern"]) for rule in data["branchProtectionRules"]["nodes"]]
        for ruleset in data["rulesets"]["nodes"]:
            if ruleset["target"] != "BRANCH" or ruleset["enforcement"] == "DISABLED":
                continue
            for include in ((ruleset.get("conditions") or {}).get("refName") or {}).get("include", []):
                if include == "~ALL":
                    patterns.append("*")
                elif include != "~DEFAULT_BRANCH":
                    patterns.append(str(include).removeprefix("refs/heads/"))
        return tuple(patterns)

    def merged_pulls(self, branches: Sequence[str]) -> dict[str, list[PullRequest]]:
        found: dict[str, list[PullRequest]] = {}
        for start in range(0, len(branches), GRAPHQL_CHUNK):
            chunk = list(branches[start : start + GRAPHQL_CHUNK])
            declarations = "".join(f",$b{index}:String!" for index in range(len(chunk)))
            selections = "".join(
                f"""b{index}:pullRequests(headRefName:$b{index},states:MERGED,first:20){{nodes{{
                number headRefName headRefOid isCrossRepository
                closingIssuesReferences(first:20){{nodes{{{ISSUE_FIELDS}}}}}}}}}"""
                for index in range(len(chunk))
            )
            data = self._graphql(
                f"query($owner:String!,$name:String!{declarations}){{repository(owner:$owner,name:$name){{{selections}}}}}",
                {f"b{index}": branch for index, branch in enumerate(chunk)},
            )
            for index, branch in enumerate(chunk):
                found[branch] = [
                    PullRequest(
                        int(node["number"]),
                        str(node["headRefOid"]),
                        tuple(self._issue(issue) for issue in node["closingIssuesReferences"]["nodes"]),
                    )
                    for node in data[f"b{index}"]["nodes"]
                    if node["headRefName"] == branch and not node["isCrossRepository"]
                ]
        return found

    def contains(self, ancestor: str, descendant: str) -> bool:
        """Whether GitHub has `ancestor` in the history of `descendant`; an unknown commit is not contained."""
        result = subprocess.run(
            ["gh", "api", f"repos/{self.repository}/compare/{ancestor}...{descendant}", "--jq", ".status"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if result.returncode:
            if "404" in result.stderr or "Not Found" in result.stderr or "No commit found" in result.stderr:
                return False
            raise SweepError(f"GitHub compare unavailable: {result.stderr.strip()}")
        return result.stdout.strip() in {"ahead", "identical"}

    def closure_pending(self, number: int, trusted: frozenset[str]) -> bool:
        """Whether the issue's delivery records, read by the engine, hold a completion whose Lead has not yet run
        `close` (which records the completion report) and that no Assistant `ack` settled."""
        from delivery.github import Comment
        from delivery.lifecycle import closure_pending, read_records

        try:
            listed = Gh(self.repository).comments(number)
        except BlockedError as error:
            raise SweepError(str(error)) from error
        comments = [
            Comment(
                int(item["id"]),
                str(item.get("html_url") or ""),
                str(item.get("body") or ""),
                str((item.get("user") or {}).get("login") or ""),
                str(item.get("created_at") or ""),
            )
            for item in listed
        ]
        records, _malformed = read_records(comments, number, trusted)
        return closure_pending(records)

    def issues(self, numbers: Iterable[int]) -> dict[int, Issue]:
        selected = sorted(set(numbers))
        found: dict[int, Issue] = {}
        for start in range(0, len(selected), GRAPHQL_CHUNK):
            chunk = selected[start : start + GRAPHQL_CHUNK]
            selections = "".join(f"i{number}:issue(number:{int(number)}){{{ISSUE_FIELDS}}}" for number in chunk)
            data = self._graphql(
                f"query($owner:String!,$name:String!){{repository(owner:$owner,name:$name){{{selections}}}}}",
                partial=True,
            )
            for number in chunk:
                node = data.get(f"i{number}")
                if node is not None:
                    found[number] = self._issue(node)
        return found


def processes_inside(path: str) -> list[int]:
    """Processes whose working directory is inside the worktree; raise when that cannot be verified."""
    root = os.path.realpath(path)
    found: list[int] = []
    proc = Path("/proc")
    if proc.is_dir() and (proc / "self/cwd").exists():
        for entry in proc.iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                cwd = os.readlink(entry / "cwd")
            except OSError:
                continue
            if cwd == root or cwd.startswith(root + os.sep):
                found.append(int(entry.name))
        return sorted(found)
    try:
        result = subprocess.run(["lsof", "-a", "-d", "cwd", "-F", "pn"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise SweepError("process working directories cannot be inspected") from error
    pid = 0
    for line in result.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid != os.getpid():
            cwd = os.path.realpath(line[1:])
            if cwd == root or cwd.startswith(root + os.sep):
                found.append(pid)
    return sorted(set(found))


class Sweep:
    def __init__(
        self,
        cwd: Path,
        github: GitHub | None = None,
        *,
        apply: bool = False,
        issue: int | None = None,
        config: dict[str, Any] | None = None,
        processes: Callable[[str], list[int]] = processes_inside,
        emit: Callable[[dict[str, Any]], None] | None = None,
        repository: str | None = None,
    ) -> None:
        # Fail closed: without the configured Project, closed issues would lose their lane protection.
        self.config = config if config is not None else load_config(repo_root(cwd), required=True)
        self.default_branch = str(self.config["defaultBranch"])
        self.binding_key = str(self.config["issueBindingKey"])
        self.git = Git(cwd, str(self.config["branchPrefix"]))
        self.common = Path(self.git.run("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        self.invoking = str(Path(self.git.run("rev-parse", "--show-toplevel").strip()).resolve())
        self.primary = ""
        named = repository or origin_repository(self.git.run("remote", "get-url", REMOTE))
        self.repository = named.lower()
        # The engine trusts delivery records only from these authors; empty configuration means the owner.
        listed = (self.config.get("delivery") or {}).get("trustedAuthors") or []
        self.trusted = frozenset(str(login) for login in listed if str(login).strip()) or frozenset(
            {named.split("/", 1)[0]}
        )
        self.pending_closure: dict[int, bool] = {}
        project = self.config.get("project") if isinstance(self.config.get("project"), dict) else {}
        self.github = github or GhClient(self.repository, project.get("id"))
        self.apply = apply
        self.issue = issue
        self.processes = processes
        self.emit = emit or (lambda record: print(json.dumps(record), flush=True))
        self.failed = False
        self.retire: list[dict[str, Any]] = []
        self.sections: dict[str, dict[str, list[str]]] = {}
        self.bound: dict[int, Issue] = {}
        cleanup = self.config.get("cleanup") if isinstance(self.config.get("cleanup"), dict) else {}
        command = cleanup.get("command")
        if command is not None and not (isinstance(command, str) and command.strip()):
            raise SweepError("cleanup.command must be a shell command or null")
        self.cleanup_command: str | None = command

    def run(self) -> int:
        if not self.apply:
            return self._sweep()
        lock = os.open(self.common / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.emit({"result": "skipped", "reason": "another delivery sweep is running"})
                return 0
            return self._sweep()
        finally:
            os.close(lock)

    def _sweep(self) -> int:
        worktrees = self.git.worktrees()
        primary = worktrees[0].path if worktrees else ""
        self.primary = primary
        branches = self.git.branches()
        checked_out = {worktree.branch for worktree in worktrees if worktree.branch}
        targets = [Target(worktree.branch, worktree) for worktree in worktrees]
        targets += [Target(branch, None) for branch in sorted(branches) if branch not in checked_out]
        try:
            self.sections = self.git.branch_config()
        except SweepError as error:
            self.emit({"result": "failed", "reason": f"branch config unavailable: {error}"})
            return 1
        try:
            protected = (self.default_branch, "release-*", *self.github.protected_patterns())
            candidates = sorted(
                {target.branch for target in targets if target.branch and not self._protected(target.branch, protected)}
            )
            numbers = set()
            for branch in candidates:
                try:
                    number = binding(self.sections.get(branch, {}), self.binding_key)
                except SweepError:
                    continue
                if number is not None:
                    numbers.add(number)
            # Queued work is pushed to the remote branch named after its issue number.
            pulls = self.github.merged_pulls(sorted(set(candidates) | {str(number) for number in numbers}))
            self.bound = self.github.issues(numbers) if numbers else {}
        except SweepError as error:
            self.emit({"result": "failed", "reason": f"GitHub mapping unavailable: {error}"})
            return 1
        for target in targets:
            self._target(target, primary, protected, branches, pulls)
        self._orphan_config()
        self.emit({"retire-lead-chats": self.retire, "apply": self.apply})
        return int(self.failed)

    def _hook_dependents(self, worktree: str) -> list[str]:
        hooks = Path(self.git.run("rev-parse", "--path-format=absolute", "--git-path", "hooks").strip())
        prefix = os.path.realpath(worktree) + os.sep
        dependents = []
        for hook in sorted(hooks.glob("*")) if hooks.is_dir() else []:
            if hook.is_file() and not hook.name.endswith(".sample"):
                try:
                    if prefix in hook.read_text(encoding="utf-8", errors="replace"):
                        dependents.append(hook.name)
                except OSError:
                    continue
        return dependents

    def _closure_pending(self, number: int) -> bool:
        if number not in self.pending_closure:
            self.pending_closure[number] = self.github.closure_pending(number, self.trusted)
        return self.pending_closure[number]

    @staticmethod
    def _protected(branch: str, patterns: Sequence[str]) -> bool:
        return any(fnmatch.fnmatchcase(branch, pattern) for pattern in patterns)

    def _target(
        self,
        target: Target,
        primary: str,
        protected: Sequence[str],
        branches: Mapping[str, str],
        pulls: Mapping[str, list[PullRequest]],
    ) -> dict[str, Any]:
        worktree = target.worktree
        record: dict[str, Any] = {
            "worktree": worktree.path if worktree else None,
            "branch": f"refs/heads/{target.branch}" if target.branch else None,
        }
        target.record = record

        def report(result: str, reason: str | None = None, **values: Any) -> dict[str, Any]:
            record.update(values, result=result)
            if reason:
                record["reason"] = reason
            if self.issue is None or self.issue in record.get("issues", ()):
                self.emit(record)
            return record

        if worktree is not None and worktree.path == primary:
            return report("skipped", "primary checkout")
        if target.branch is None:
            return report("unmapped", "detached HEAD has no branch to map")
        if self._protected(target.branch, protected):
            return report("skipped", "protected branch")
        if worktree is not None and worktree.path == self.invoking:
            return report("skipped", "invoking worktree")
        tip = worktree.head if worktree else branches[target.branch]
        try:
            bound = binding(self.sections.get(target.branch, {}), self.binding_key)
        except SweepError as error:
            return report("unmapped", f"branch.{target.branch}.{error}")
        remote_branch = str(bound) if bound is not None and pulls.get(str(bound)) else target.branch
        if self._protected(remote_branch, protected):
            return report("skipped", "protected remote branch")
        merged = pulls.get(remote_branch, [])
        pull: PullRequest | None = None
        if merged:
            record["prs"] = [pull.number for pull in merged]
            try:
                # The queue step may merge the default branch into the PR on GitHub, past the local tip.
                matching = [pull for pull in merged if pull.head == tip or self.github.contains(tip, pull.head)]
            except SweepError as error:
                return report("skipped", f"merged PR history unavailable: {error}")
            if not matching:
                issues = {issue.number for pull in merged for issue in pull.issues}
                issues |= {bound} if bound is not None else set()
                return report("skipped", "local branch tip differs from the merged PR head", issues=sorted(issues))
            pull = matching[0]
            record["pr"] = pull.number
        elif bound is None:
            return report("unmapped", f"no {self.binding_key} binding or merged pull request for this branch")
        closing = pull.issues if pull else ()
        closed = [issue.number for issue in closing]
        if (
            bound is not None
            and pull is not None
            and closing
            and not any(issue.number == bound and issue.repository == self.repository for issue in closing)
        ):
            record["issues"] = sorted({bound, *closed})
            if self.issue is not None and self.issue not in record["issues"]:
                return record
            conflict = f"{self.binding_key} binding #{bound} conflicts with merged PR #{pull.number} closing {closed}"
            return report("skipped", conflict)
        record["issues"] = closed or ([bound] if bound is not None else [])
        if self.issue is not None and self.issue not in record["issues"]:
            return record
        if pull is not None and (closing or bound is None):
            own = [issue for issue in closing if issue.repository == self.repository]
            if not own:
                return report("unmapped", f"merged PR #{pull.number} closes no issue in this repository")
            if len(own) != len(closing):
                return report("unmapped", f"merged PR #{pull.number} also closes issues outside this repository")
        elif bound is not None and bound in self.bound:
            own = [self.bound[bound]]
        else:
            return report("skipped", f"issue #{bound} state unavailable")
        reasons = [reason for issue in own if (reason := done_reason(issue))]
        if reasons:
            return report("skipped", "; ".join(reasons))
        try:
            # The Lead closes its completion from this worktree and binding; keep them until `close` or an `ack`.
            held = [f"#{issue.number}" for issue in own if self._closure_pending(issue.number)]
        except SweepError as error:
            return report("skipped", f"closure state unavailable: {error}")
        if held:
            reason = f"closure-pending: {', '.join(held)} awaits the Lead's close or the Assistant's ack"
            return report("skipped", reason)
        if worktree is not None and worktree.locked:
            return report("skipped", "worktree is locked")
        # An unlocked registration whose directory is gone holds no work; only its admin entry and refs remain.
        if worktree is not None and Path(worktree.path).is_dir():
            try:
                if self.git.dirty(worktree.path):
                    return report("skipped", "worktree has uncommitted or untracked changes")
                users = self.processes(worktree.path)
            except SweepError as error:
                return report("skipped", f"worktree inspection unavailable: {error}")
            if users:
                record["processes"] = users
            hooks = self._hook_dependents(worktree.path)
            if hooks:
                reason = f"installed Git hooks {hooks} run from this worktree; reinstall them from the primary checkout"
                return report("skipped", reason)
        try:
            remote = self.git.remote_tip(remote_branch)
        except SweepError as error:
            return report("skipped", f"remote branch state unavailable: {error}")
        remote_expected = pull.head if pull else tip
        if remote is not None and remote != remote_expected:
            anchor = "the merged PR head" if pull else "the local branch tip"
            return report("skipped", f"remote branch tip differs from {anchor}")
        config = target.branch.startswith(self.git.branch_prefix) and target.branch in self.sections
        plan: dict[str, Any] = {
            "remote": f"{REMOTE}/{remote_branch}" if remote else None,
            "config": f"branch.{target.branch}" if config else None,
        }
        calls = self._cleanup_calls(record["issues"], worktree, target.branch)
        if calls:
            plan["cleanup"] = [call["command"] for call in calls]
        retire = {"issues": record["issues"], "worktree": record["worktree"], "branch": record["branch"]}
        if not self.apply:
            self.retire.append(retire)
            return report("would-remove", **plan)
        failure = self._run_cleanup(calls)
        if failure:
            # Nothing is removed: the project's cleanup and the sweep both retry on the next run.
            self.failed = True
            return report("kept", failure, **plan)
        remaining = self._remove(
            target.branch,
            worktree,
            tip,
            remote,
            config=config,
            remote_branch=remote_branch,
            remote_head=remote_expected,
        )
        if remaining:
            self.failed = True
            return report("partial", "; ".join(remaining), **plan)
        self.retire.append(retire)
        return report("removed", **plan)

    def _cleanup_calls(self, issues: Sequence[int], worktree: Worktree | None, branch: str) -> list[dict[str, Any]]:
        """The project cleanup command for each issue of a done target: `<command> <issue> <worktree> <branch>` (the
        worktree path is empty for a branch without one), with SPLICE_ISSUE, SPLICE_WORKTREE and SPLICE_BRANCH set."""
        if self.cleanup_command is None:
            return []
        path = worktree.path if worktree is not None else ""
        return [
            {
                "command": f"{self.cleanup_command} {number} {shlex.quote(path)} {shlex.quote(branch)}",
                "environment": {"SPLICE_ISSUE": str(number), "SPLICE_WORKTREE": path, "SPLICE_BRANCH": branch},
            }
            for number in issues
        ]

    def _run_cleanup(self, calls: Sequence[dict[str, Any]]) -> str | None:
        """Run each cleanup call from the primary checkout; the first failure, or None when every call succeeded."""
        for call in calls:
            try:
                ran = subprocess.run(
                    call["command"],
                    shell=True,
                    cwd=self.primary or self.invoking,
                    env={**repository_environment(), **call["environment"]},
                    capture_output=True,
                    text=True,
                    timeout=CLEANUP_SECONDS,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as error:
                return f"cleanup command failed for #{call['environment']['SPLICE_ISSUE']}: {error}"
            if ran.returncode:
                detail = (ran.stderr or ran.stdout).strip().splitlines()[-1:] or [""]
                issue = call["environment"]["SPLICE_ISSUE"]
                return f"cleanup command failed for #{issue} (exit {ran.returncode}): {detail[0]}"
        return None

    def _remove(
        self,
        branch: str,
        worktree: Worktree | None,
        head: str,
        remote: str | None,
        *,
        config: bool,
        remote_branch: str,
        remote_head: str,
    ) -> list[str]:
        # The local branch is the discovery anchor, so it is deleted last to keep every retry able to find the target.
        local = f"refs/heads/{branch}"
        if remote is not None:
            try:
                remote_ref = f"refs/heads/{remote_branch}"
                self.git.run("push", f"--force-with-lease={remote_ref}:{remote_head}", REMOTE, f":{remote_ref}")
            except SweepError as error:
                kept = [f"worktree {worktree.path}"] if worktree is not None else []
                return [f"{REMOTE}/{remote_branch}: {error}", *kept, local]
        if worktree is not None:
            try:
                self.git.run("worktree", "remove", worktree.path)
            except SweepError as error:
                return [f"worktree {worktree.path}: {error}", local]
        try:
            self.git.run("update-ref", "-d", local, head)
        except SweepError as error:
            return [f"{local}: {error}"]
        self.git.run("update-ref", "-d", f"refs/remotes/{REMOTE}/{remote_branch}", check=False)
        # `update-ref -d` keeps the branch's config section; an unremoved one is retried as an orphan.
        if config:
            try:
                self.git.remove_branch_config(branch)
            except SweepError as error:
                return [f"branch.{branch} config: {error}"]
        return []

    def _orphan_config(self) -> None:
        """Remove agent-branch config sections whose local branch no longer exists."""
        try:
            sections = self.git.branch_config()
            branches = self.git.branches()
        except SweepError as error:
            self.failed = True
            self.emit({"target": "config", "result": "skipped", "reason": f"branch config unavailable: {error}"})
            return
        for branch, values in sorted(sections.items()):
            if not branch.startswith(self.git.branch_prefix) or branch in branches:
                continue
            try:
                bound = binding(values, self.binding_key)
            except SweepError:
                bound = None
            record: dict[str, Any] = {"config": f"branch.{branch}", "issues": [bound] if bound else []}
            if self.issue is not None and self.issue not in record["issues"]:
                continue
            if not self.apply:
                self.emit({**record, "result": "would-remove"})
                continue
            try:
                # A branch created since the inventory owns its section again.
                if self.git.branch_exists(branch):
                    self.emit({**record, "result": "skipped", "reason": "local branch exists"})
                    continue
                self.git.remove_branch_config(branch)
            except SweepError as error:
                self.failed = True
                self.emit({**record, "result": "partial", "reason": str(error)})
                continue
            self.emit({**record, "result": "removed"})


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="splice.py clean", description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Remove eligible targets (default: preview)")
    parser.add_argument("--issue", type=int, help="Limit the sweep to one issue's targets")
    arguments = parser.parse_args(argv)
    if arguments.issue is not None and arguments.issue < 1:
        parser.error("--issue must be a positive issue number")
    try:
        return Sweep(Path.cwd(), apply=arguments.apply, issue=arguments.issue).run()
    except (SweepError, BlockedError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps({"result": "failed", "reason": str(error)}), flush=True)
        return 1
