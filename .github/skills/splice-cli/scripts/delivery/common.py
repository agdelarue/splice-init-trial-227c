"""Shared helpers for the SPLICE CLIs: configuration, the SPLICE version pin, repository identity and GitHub access."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(".splice/config.json")
# The splice-cli skill folder this code runs from (delivery -> scripts -> splice-cli): `.github/skills/splice-cli` in a
# SPLICE repository, locally and in its CI alike, and `kit/.github/skills/splice-cli` in SPLICE's source.
SKILL_ROOT = Path(__file__).resolve().parents[2]
# The release manifest beside the code: SPLICE's name, version and source repository.
MANIFEST = "version.json"
# The kit: SPLICE's source folder holding exactly what a release installs into a repository (`kit/.github/...`), the
# reusable workflows and the templates setup seeds (`kit/.github/skills/splice-cli/templates/...`) included.
KIT = Path("kit")
PIN_KEY = "spliceVersion"
COMMIT_KEY = "spliceCommit"
# SPLICE-owned files in a repository: byte for byte the pinned release's kit/.github tree (doctor and CI check it).
OWNED_PREFIXES = (
    ".github/skills/splice-",
    ".github/workflows/splice-",
    ".github/agents/splice-",
    ".github/instructions/splice",
    ".github/ISSUE_TEMPLATE/splice-",
)
# Set by splice.py when it runs the default branch's SPLICE for a checkout whose own copy is newer (K1).
DISPATCHED = "SPLICE_DISPATCHED"
LANES = ("Draft", "Approved", "Working", "Input needed", "Merging", "Done")
RECORD_PREFIX = "splice-record"

DEFAULTS: dict[str, Any] = {
    "schemaVersion": 1,
    "defaultBranch": "main",
    "branchPrefix": "agents/",
    "issueBindingKey": "splice-issue",
    "labels": {
        "intake": "agent-intake",
        "ready": "agent-ready",
        "taken": "agent-taken",
        "queued": "queued-for-ci",
        "fullFailure": "ci-full-failure",
        "runnerFailure": "ci-runner-failure",
        "dependencies": "dependencies",
        "security": "security",
        "learningsDigest": "learnings-digest",
        "learningsCollected": "learnings-collected",
        # A SPLICE upgrade contract (K2): dispatched only when no other issue is active, and alone while it runs.
        "upgrade": "splice-upgrade",
    },
    "project": None,
    "delivery": {
        # GitHub logins whose checkpoint comments and statuses the engine trusts. Empty: the repository owner.
        "trustedAuthors": [],
        # Commit status contexts: <prefix>/queue, <prefix>/slot, <prefix>/premerge.
        "statusPrefix": "splice/delivery",
    },
    # Optional execution profiles: each contract names a tier; the tier fixes the Lead's model and a budget range in
    # AI credits. None disables only the model check; Tier and Budget still apply. Shape:
    # {"tiers": {"routine": {"model": "...", "budget": {"minimum": 25, "maximum": 200}, "use": "..."}}}
    "executionProfiles": None,
    # Specs (splice.py specs): the docs root holding the constitution, the root index and the overview-specs/,
    # product-specs/ and technical-specs/ trees, and the root domain cross-domain documents declare. A null domain
    # is the repository name in kebab-case.
    "specs": {"root": "docs", "domain": None},
    # The sweep (splice.py clean): an optional project command run for each issue of a done delivery before its
    # worktree and branches are removed, as `<command> <issue> <worktree path> <branch>`; a failure keeps the target.
    "cleanup": {"command": None},
    # Research (splice.py specs): one `<root>/<date>-<slug>/` folder per piece of research, never edited. None turns
    # the research rules off.
    "research": "research",
    "ci": {
        "workflow": ".github/workflows/pr-merge.yml",
        "fullWorkflow": ".github/workflows/preview-release.yml",
        # Other files recognized as the same workflow while it is renamed (see Workflow); empty otherwise.
        "workflowAliases": [],
        "fullWorkflowAliases": [],
        # The CI gate's job as GitHub names it: the caller job `gate` running SPLICE's reusable gate job `CI gate`.
        # The runner of SPLICE's reusable workflows and the seeded jobs: a label, or a list of labels for self-hosted
        # runners. Setup renders it into the seeded workflows; doctor checks every SPLICE call passes it.
        "runsOn": "ubuntu-latest",
        "gateJob": "gate / CI gate",
        "alwaysJobs": ["scope"],
        # The test plan: suite -> {"jobs", "stages" (local, pr, full), "local" command, "narrow" command}, or the
        # earlier job list with fullOnlySuites and localCommands; see docs/ci.md, Test plan.
        "suites": {"checks": ["test"]},
        # Suites that run only in full runs on the default branch, never in the PR fast gate.
        "fullOnlySuites": [],
        # A full run validates the default branch head at most once per this many hours.
        "fullRunIntervalHours": 4,
        "areas": {"docs": [], "full": ["*"]},
        "areaRules": [
            {"area": "full", "paths": [".github/", ".splice/"]},
            {"area": "docs", "paths": ["docs/", "*.md", "LICENSE"]},
        ],
    },
}


class BlockedError(RuntimeError):
    """A precondition failed; nothing was changed on the caller's behalf beyond what is reported."""


class VersionSkewError(BlockedError):
    """This SPLICE is not the repository's pinned one; the message names what to do."""


def manifest(skill_root: Path = SKILL_ROOT) -> dict[str, Any]:
    """A splice-cli folder's release manifest (version.json); empty when unreadable."""
    try:
        data = json.loads((skill_root / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def splice_version() -> str:
    """The version of the running SPLICE: its version.json."""
    return str(manifest()["version"])


# A release version and a preview release version: `<major>.<minor>.<patch>` and `<major>.<minor>.<patch>-preview.<n>`.
RELEASE_VERSION = re.compile(r"\d+\.\d+\.\d+")
PREVIEW_VERSION = re.compile(r"(\d+\.\d+\.\d+)-preview\.(\d+)")


def release_version(version: str) -> str:
    """The release version a pin names: the pin without a `-preview.<n>` suffix, what a `version.json` holding that
    pin declares."""
    match = PREVIEW_VERSION.fullmatch(version)
    return match[1] if match else version


def version_key(version: str) -> tuple[int, ...]:
    """Ordering of versions: a preview release `<version>-preview.<n>` comes after every earlier release and every
    preview release of `<version>` with a lower `<n>`, and before release `<version>`."""
    match = PREVIEW_VERSION.fullmatch(version)
    if match:
        return (*(int(part) for part in match[1].split(".")), 0, int(match[2]))
    parts = [int(part) for part in re.findall(r"\d+", version)[:3]]
    return (*parts, *[0] * (3 - len(parts)), 1, 0)


def running_version(pin: object, default: object = None) -> str:
    """The SPLICE this code is, named as a pin: the default branch's pin when splice.py handed the command over to
    the default branch's copy, else the checkout's own pin, when this code's `version.json` names that pin's release
    version (so a preview release pin is told apart from its release), and otherwise its `version.json` version."""
    version = splice_version()
    if os.environ.get(DISPATCHED) and isinstance(default, str) and release_version(default) == version:
        return default
    if isinstance(pin, str) and release_version(pin) == version:
        return pin
    return version


def owned(path: str) -> bool:
    """Whether a repository path is a SPLICE-owned file (the pinned release's kit/.github tree)."""
    return path.startswith(OWNED_PREFIXES)


def default_config(root: Path, config: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
    """(the configuration on origin/<default branch>, the default branch); None when unreadable, such as before
    SPLICE's setup PR merged."""
    branch = str((config or {}).get("defaultBranch") or DEFAULTS["defaultBranch"])
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"origin/{branch}:{CONFIG_PATH.as_posix()}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    try:
        data = json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        data = None
    return (data if isinstance(data, dict) else None), branch


def default_pin(root: Path, config: dict[str, Any] | None = None) -> tuple[str | None, str]:
    """(the pin on origin/<default branch>, the default branch): the one SPLICE version a repository runs (K1). None
    when the default branch's configuration is unreadable, such as before SPLICE's setup PR merged."""
    data, branch = default_config(root, config)
    pin = (data or {}).get(PIN_KEY)
    return (pin if isinstance(pin, str) and pin else None), branch


def moves_pin(config: dict[str, Any], default: dict[str, Any] | None) -> bool:
    """Whether a checkout's pin (`spliceVersion` and `spliceCommit`) differs from the default branch's: an upgrade
    not merged yet, decided only by its target release's own checks. False when the default branch's is unreadable."""
    if default is None:
        return False
    return (config.get(PIN_KEY), config.get(COMMIT_KEY)) != (default.get(PIN_KEY), default.get(COMMIT_KEY))


def pin_skew(
    pinned: object, running: str, *, default: str | None = None, branch: str = "main", ci: bool = False
) -> str | None:
    """Why SPLICE `running` cannot work on a checkout pinning `pinned`; None when it can.

    A repository runs one SPLICE version, the pin on its default branch (`default`, else the checkout's own): a
    checkout whose SPLICE is older refuses until pulled, and splice.py runs a newer checkout's commands (an upgrade
    Lead's worktree) with the default branch's SPLICE. In CI the release version of the checkout's pin must equal the
    version of the code running, the release the workflows call.
    """
    if ci:
        if isinstance(pinned, str) and release_version(pinned) == running:
            return None
        return (
            f"the installed SPLICE is {running} but {CONFIG_PATH} pins {pinned or 'no version'}: `splice.py upgrade "
            f"{pinned} --apply` installs that release's files with the pin, in one change"
        )
    reference = default or pinned
    if not isinstance(reference, str) or not reference:
        return f"{CONFIG_PATH} pins no SPLICE version: install SPLICE with /splice-init"
    if version_key(running) < version_key(reference):
        return (
            f"this checkout has SPLICE {running} but {branch} pins {reference}: pull {branch} and start a new chat, "
            "so the instructions and the code are the pinned release's"
        )
    if running != reference:
        return (
            f"this is SPLICE {running} and {branch} pins {reference}: run it through splice.py, which runs the "
            "default branch's SPLICE"
        )
    return None


def platform_problem(system: str | None = None, release: str | None = None) -> str | None:
    """Why SPLICE cannot run on this platform (K5: Linux, macOS and WSL2 only); None when it can."""
    import platform

    system = system if system is not None else platform.system()
    release = release if release is not None else platform.release()
    if system == "Darwin" or (system == "Linux" and not release.endswith("-Microsoft")):
        return None
    if system == "Linux":
        return "SPLICE runs on Linux, macOS and WSL2; this is WSL 1: convert the distribution with wsl --set-version"
    return f"SPLICE runs on Linux, macOS and WSL2, not {system or 'this platform'}: use WSL2 on Windows"


def splice_source(root: Path) -> bool:
    """Whether the checkout holds SPLICE's source (SPLICE's own repository, or a fork publishing SPLICE), whose `v*`
    tags /splice-init and upgrades fetch releases by."""
    return manifest(root / KIT / ".github/skills/splice-cli").get("name") == "splice"


def own_source(root: Path) -> bool:
    """Whether the checkout is SPLICE's own source at this running version: SPLICE checking its own changes (its
    tests, spec check and canary CI), whose kit is newer than the release its factory pins."""
    source = root / KIT / ".github/skills/splice-cli"
    return SKILL_ROOT.parents[2].name == KIT.name and manifest(source).get("version") == splice_version()


def check_pin(config: dict[str, Any], root: Path | None = None) -> None:
    """Refuse unless this SPLICE is the repository's one version: in CI the checkout's pin, locally the default
    branch's pin (K1). SPLICE's own source checked by its own code (`own_source`) is exempt: the pin governs its
    factory, not its PRs."""
    if root is not None and own_source(root):
        return
    ci = os.environ.get("GITHUB_ACTIONS") == "true"
    default, branch = (None, str(config.get("defaultBranch") or "main"))
    if not ci and root is not None:
        default, branch = default_pin(root, config)
    pin = config.get(PIN_KEY)
    running = splice_version() if ci else running_version(pin, default)
    problem = pin_skew(pin, running, default=default, branch=branch, ci=ci)
    if problem:
        raise VersionSkewError(problem)


@dataclass(frozen=True)
class Workflow:
    """A delivery workflow's identity: its current file plus the files a rename still recognizes as the same workflow.

    Renaming a workflow file takes three steps: list the new path in the aliases (announce), rename the file and swap
    the configured path with that alias (rename), then drop the old path once no run under it matters (retire).
    """

    path: str
    aliases: tuple[str, ...] = ()

    @property
    def file(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def paths(self) -> frozenset[str]:
        return frozenset((self.path, *self.aliases))

    def owns(self, path: object) -> bool:
        """Whether a run's `path` (optionally suffixed `@ref`) belongs to this workflow."""
        return isinstance(path, str) and path.split("@", 1)[0] in self.paths


def workflows(config: dict[str, Any]) -> tuple[Workflow, Workflow]:
    """The PR merge workflow and the full (preview release) workflow, as configured."""
    ci = config["ci"]
    return (
        Workflow(str(ci["workflow"]), tuple(str(path) for path in ci.get("workflowAliases") or ())),
        Workflow(str(ci["fullWorkflow"]), tuple(str(path) for path in ci.get("fullWorkflowAliases") or ())),
    )


def git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=False, text=True, capture_output=True, timeout=60)
    if result.returncode:
        raise BlockedError(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def repo_root(cwd: Path | None = None) -> Path:
    return Path(git("rev-parse", "--show-toplevel", cwd=cwd))


# Maps a repository declares whole: its test plan's suites and areas replace the defaults instead of extending them,
# so a project can rename or drop the default `checks` suite.
WHOLE = frozenset({("ci", "suites"), ("ci", "areas")})


def _merge(base: dict[str, Any], override: dict[str, Any], path: tuple[str, ...] = ()) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        here = (*path, key)
        if isinstance(value, dict) and isinstance(merged.get(key), dict) and here not in WHOLE:
            merged[key] = _merge(merged[key], value, here)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def merged_config(data: dict[str, Any]) -> dict[str, Any]:
    """A repository configuration merged over the defaults, without the pin check."""
    from delivery.contract import canonical_profiles

    merged = _merge(DEFAULTS, data)
    merged["executionProfiles"] = canonical_profiles(merged["executionProfiles"])
    return merged


def load_config(root: Path | None = None, *, required: bool = False) -> dict[str, Any]:
    """Return the repository configuration merged over defaults. `required` (every CLI working on a SPLICE
    repository) also refuses a missing configuration and a SPLICE version other than the repository's pin."""
    root = root if root is not None else repo_root()
    path = root / CONFIG_PATH
    if not path.is_file():
        if required:
            raise BlockedError(f"{CONFIG_PATH} is missing; install SPLICE with /splice-init")
        return copy.deepcopy(DEFAULTS)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schemaVersion") != 1:
        raise BlockedError(f"{CONFIG_PATH} must be a JSON object with schemaVersion 1")
    if required:
        check_pin(data, root)
    return merged_config(data)


def origin_repository(url: str) -> str:
    match = re.fullmatch(
        r"(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?", url.strip()
    )
    if match is None:
        raise BlockedError("An unambiguous GitHub origin repository is required")
    return match[1]


def repository(cwd: Path | None = None) -> str:
    """owner/name from GitHub Actions, otherwise from the origin remote; never from issue or PR text."""
    value = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if value:
        return value
    return origin_repository(git("remote", "get-url", "origin", cwd=cwd))


def commit(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise BlockedError("An exact lowercase 40-character commit SHA is required")
    return value


def record_marker(key: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9:._-]*", key):
        raise BlockedError("Record keys use lowercase letters, digits and : . _ -")
    return f"<!-- {RECORD_PREFIX}:{key} -->"


class Gh:
    """Thin authenticated `gh api` wrapper; failures raise instead of returning partial success."""

    def __init__(self, repo: str, *, token: str | None = None) -> None:
        self.repo = repo
        self.owner, self.name = repo.split("/", 1)
        self._env = {**os.environ, "GH_TOKEN": token} if token else None

    def api(self, path: str, data: dict[str, Any] | None = None, *, method: str | None = None) -> Any:
        args = ["gh", "api", path, "--method", method or ("POST" if data is not None else "GET")]
        if data is not None:
            args += ["--input", "-"]
        result = subprocess.run(
            args,
            input=json.dumps(data) if data is not None else None,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
            env=self._env,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip().splitlines()[:1]
            raise BlockedError(f"GitHub {path} failed (exit {result.returncode}): {' '.join(detail)}")
        response = json.loads(result.stdout) if result.stdout.strip() else {}
        if isinstance(response, dict) and response.get("errors"):
            raise BlockedError(f"GitHub returned errors for {path}: {response['errors']}")
        return response

    def graphql(self, query: str, **variables: Any) -> dict[str, Any]:
        return dict(self.api("graphql", {"query": query, "variables": variables})["data"])

    def download(self, path: str) -> bytes:
        """A binary `gh api` response, such as an artifact archive."""
        result = subprocess.run(["gh", "api", path], capture_output=True, timeout=120, check=False, env=self._env)
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip().splitlines()[:1]
            raise BlockedError(f"GitHub {path} failed (exit {result.returncode}): {' '.join(detail)}")
        return result.stdout

    def set_draft(self, number: int, draft: bool) -> None:
        """Mark a PR draft or ready for review with the native `gh pr ready` command."""
        args = ["gh", "pr", "ready", str(number), "--repo", self.repo, *(["--undo"] if draft else [])]
        result = subprocess.run(args, text=True, capture_output=True, timeout=60, check=False, env=self._env)
        if result.returncode:
            state = "draft" if draft else "ready"
            raise BlockedError(f"Marking PR #{number} {state} failed (exit {result.returncode}); state is unconfirmed")

    def comments(self, number: int) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self.api(f"repos/{self.repo}/issues/{number}/comments?per_page=100&page={page}")
            found.extend(batch)
            if len(batch) < 100:
                return found
            page += 1

    def _records(self, number: int, key: str) -> list[dict[str, Any]]:
        marker = record_marker(key)
        return [c for c in self.comments(number) if (c.get("body") or "").startswith(marker + "\n")]

    def read_record(self, number: int, key: str) -> dict[str, Any] | None:
        matches = self._records(number, key)
        if len(matches) > 1:
            raise BlockedError(f"Duplicate {key} records on issue #{number}; reconcile them first")
        if not matches:
            return None
        body = matches[0]["body"]
        match = re.search(r"```json\n(.*)\n```", body, flags=re.DOTALL)
        if match is None:
            raise BlockedError(f"Unreadable {key} record on issue #{number}")
        return dict(json.loads(match[1]))

    def record(self, number: int, key: str, value: dict[str, Any]) -> None:
        """Create or replace one keyed JSON record comment on an issue."""
        body = f"{record_marker(key)}\n```json\n{json.dumps(value, sort_keys=True, indent=2)}\n```\n"
        matches = self._records(number, key)
        if len(matches) > 1:
            raise BlockedError(f"Duplicate {key} records on issue #{number}; reconcile them first")
        if matches:
            self.api(f"repos/{self.repo}/issues/comments/{matches[0]['id']}", {"body": body}, method="PATCH")
        else:
            self.api(f"repos/{self.repo}/issues/{number}/comments", {"body": body})
        if self.read_record(number, key) != json.loads(json.dumps(value)):
            raise BlockedError(f"{key} record on issue #{number} was not confirmed by readback")
