"""Install, set up, upgrade and check SPLICE in a Git repository (`splice.py install|setup|upgrade|doctor`).

SPLICE lives in the repository: its SPLICE-owned files (the release's kit/.github tree: skills with all SPLICE code and
the seed templates, the reusable workflows, the Factory Assistant agent, the always-on instructions and the contract
form) are byte for byte the release its configuration pins (`spliceVersion`, `spliceCommit` in .splice/config.json).
- `install` runs as a fetched release (/splice-init, `upgrade`): it writes that release's SPLICE-owned files, deletes
  stale ones, sets the pin and rewrites remote calls of SPLICE's reusable workflows to the installed ones; on a
  repository set up by an earlier layout it also migrates it (previewed).
- `setup` seeds the project-owned files (thin workflows, spec and research indexes, PR template, dependency upkeep)
  from the installed templates; they are then the project's.
- `upgrade <version>` is the one command that runs another release: that release's `install` on this checkout.
- `doctor` reports readiness and keeps this clone's post-checkout hook current.
Every command previews unless --apply."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from delivery import common as splice_common
from delivery import github_setup, release
from delivery import kit as splice_kit
from delivery.contract import DEFAULT_TIERS

SKILL = splice_common.SKILL_ROOT
# The kit this code runs from when it is a release's source tree (kit/.github/skills/splice-cli -> kit).
KIT_ROOT = SKILL.parents[2]
# The seed templates, installed beside SPLICE's code (`.github/skills/splice-cli/templates/`).
TEMPLATES_PATH = Path(".github/skills/splice-cli/templates")
TEMPLATES = SKILL / "templates"

CONFIG = splice_common.CONFIG_PATH
PIN = splice_common.PIN_KEY
COMMIT = splice_common.COMMIT_KEY
HOOK_MARKER = "splice-clean-hook"
ADOPTION_GUIDANCE = (
    "Preserving default: keep this asset alongside SPLICE with its existing responsibility; nothing is removed "
    "and no integration question is needed"
)
WORKFLOWS = Path(".github/workflows")
CONTRACT_FORM = Path(".github/ISSUE_TEMPLATE/splice-contract.yml")
INSTRUCTIONS_FILE = Path(".github/instructions/splice.instructions.md")
# The layout of SPLICE 0.27 and earlier (a user-level plugin; configuration under .github/splice/, a managed block in
# .github/copilot-instructions.md, the contract form as contract.yml, a plugin recommendation in the Copilot
# settings), which install migrates.
LEGACY_CONFIG = Path(".github/splice/config.json")
LEGACY_KIT = Path(".github/splice")
LEGACY_INSTRUCTIONS = Path(".github/copilot-instructions.md")
LEGACY_FORM = Path(".github/ISSUE_TEMPLATE/contract.yml")
LEGACY_SETTINGS = Path(".github/copilot/settings.json")
BLOCK_BEGIN = "<!-- splice:begin"
BLOCK_END = "<!-- splice:end -->"
LEGACY_SCRIPTS = ".github/splice/scripts/"


def hook_wrapper() -> str:
    """This clone's .git/hooks/post-checkout (never committed): chains post-checkout.pre-splice, then on linked-worktree
    creation starts the primary checkout's delivery sweep (`splice.py clean --apply`) detached in the background, with
    the primary checkout's own splice.py resolved when it runs. It never fails or delays the checkout."""
    return f"""#!/bin/sh
# {HOOK_MARKER}: written for this clone by SPLICE's `splice.py doctor`; it runs the primary checkout's SPLICE.
[ "$SPLICE_POST_CHECKOUT_ACTIVE" != 1 ] || exit 0
status=0
chained="$(dirname "$0")/post-checkout.pre-splice"
if [ -x "$chained" ]; then
    SPLICE_POST_CHECKOUT_ACTIVE=1 "$chained" "$@"
    status=$?
fi

# Only a branch checkout from the all-zero ref, which is how `git worktree add` creates a worktree.
case "$1" in
    "" | *[!0]*) exit "$status" ;;
esac
[ "$3" = 1 ] || exit "$status"

(
    git_dir=$(git rev-parse --path-format=absolute --git-dir) || exit 0
    common=$(git rev-parse --path-format=absolute --git-common-dir) || exit 0
    [ "$git_dir" != "$common" ] || exit 0
    [ "$(basename "$common")" = .git ] || exit 0
    primary=$(dirname "$common")
    entry="$primary/{release.ENTRY_PATH.as_posix()}"
    [ -f "$entry" ] || exit 0
    command -v python3 >/dev/null 2>&1 || exit 0
    unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \\
        GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX GIT_CONFIG_PARAMETERS
    log="$common/splice-clean.log"
    if [ -f "$log" ] && [ "$(wc -c <"$log")" -gt 1048576 ]; then
        mv -f "$log" "$log.1"
    fi
    detach=
    if command -v setsid >/dev/null 2>&1; then
        detach=setsid
    fi
    cd "$primary" || exit 0
    # shellcheck disable=SC2016
    nohup $detach sh -c 'printf "== %s delivery sweep (worktree created)\\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
exec python3 "$1" clean --apply' sh "$entry" >>"$log" 2>&1 </dev/null &
) >/dev/null 2>&1 </dev/null

exit "$status"
"""


# The spec indexes setup seeds under the configured docs root (`specs.root`, written here as `docs/`).
SPEC_INDEXES = (
    Path("docs/README.md"),
    Path("docs/overview-specs/README.md"),
    Path("docs/product-specs/README.md"),
    Path("docs/technical-specs/README.md"),
)
# The research rules' root README, under the configured research root (`research`, written here as `research/`).
RESEARCH_README = Path("research/README.md")
PR_MERGE = WORKFLOWS / "pr-merge.yml"
PREVIEW_RELEASE = WORKFLOWS / "preview-release.yml"
UPKEEP = (WORKFLOWS / "dependency-dashboard.yml", Path(".github/renovate.json"))
# Setup writes seeded files only when absent; upgrade makes their SPLICE calls local and migrates release names.
SEEDED = (
    PR_MERGE,
    PREVIEW_RELEASE,
    WORKFLOWS / "preview-release-check.yml",
    WORKFLOWS / "preview-release-manual-promote.yml",
    WORKFLOWS / "preview-release-promote.yml",
    WORKFLOWS / "dependency-dashboard.yml",
    Path(".github/renovate.json"),
    WORKFLOWS / "learnings-digest.yml",
    Path(".github/pull_request_template.md"),
    *SPEC_INDEXES,
    RESEARCH_README,
)
# Seeded files earlier versions installed under another name; they are yours, so setup only points them out.
SUPERSEDED = {
    WORKFLOWS / "nightly.yml": str(PREVIEW_RELEASE),
    WORKFLOWS / "release.yml": str(WORKFLOWS / "preview-release-manual-promote.yml"),
    WORKFLOWS / "ci.yml": str(PR_MERGE),
    WORKFLOWS / "full-ci.yml": str(PREVIEW_RELEASE),
    WORKFLOWS / "full-ci-failure.yml": str(WORKFLOWS / "preview-release-check.yml"),
    WORKFLOWS / "bless.yml": str(WORKFLOWS / "preview-release-manual-promote.yml"),
}
# Starting budget ranges in AI credits per tier; the Assistant sizes each contract's Budget within its tier's range.
TIER_USES = {
    "routine": "Low-complexity, low-risk wording, guidance and small changes",
    "standard": "Usual features and fixes",
    "critical": "Key decisions, hard problems, high stakes and every hitl- contract",
}
TIER_DEFAULTS = {name: (*DEFAULT_TIERS[name], use) for name, use in TIER_USES.items()}
DEFAULT_LABELS = {
    "intake": "agent-intake",
    "ready": "agent-ready",
    "taken": "agent-taken",
    "queued": "queued-for-ci",
    "fullFailure": "ci-full-failure",
}
# The delivery engine validates the PR CI run name, and the preview release calls the PR merge workflow with `suites`.
CI_RUN_NAME = "format('#{0} · PR {1} · {2}/{3}'"
GATE_NAME = "CI gate"


def splice_calls(text: str) -> list[tuple[str, str]]:
    """(reusable workflow file, ref or "" for a local call) for each call of SPLICE's reusable workflows."""
    return [(match["file"], match["ref"] or "") for match in splice_kit.splice_calls(text)]


def calls(text: str, reusable: str) -> bool:
    """Whether a workflow calls SPLICE's `reusable` workflow, locally or remotely."""
    return any(file == reusable for file, _ref in splice_calls(text))


def calling_job(text: str, reusable: str) -> str | None:
    """The id of the job that calls SPLICE's `reusable` workflow, from the job keys preceding its `uses:`."""
    match = next((match for match in splice_kit.splice_calls(text) if match["file"] == reusable), None)
    if match is None:
        return None
    jobs = re.findall(r"(?m)^  ([\w-]+):\s*$", text[: match.start()])
    return jobs[-1] if jobs else None


def ci_problems(text: str, config: dict[str, Any] | None = None) -> list[str]:
    """What an existing PR merge workflow lacks for this SPLICE version; empty when it is compatible."""
    problems = []
    if not calls(text, "splice-scope.yml"):
        problems.append("the `scope` job calling SPLICE's splice-scope.yml")
    gate = calling_job(text, "splice-gate.yml")
    if gate is None or "toJSON(needs)" not in text:
        problems.append("the gate job calling SPLICE's splice-gate.yml with `needs: ${{ toJSON(needs) }}`")
    elif config is not None:
        configured = str(((config.get("ci") or {}).get("gateJob")) or "")
        if configured != f"{gate} / {GATE_NAME}":
            problems.append(f"ci.gateJob {configured!r} in {CONFIG} naming its gate check {gate} / {GATE_NAME!r}")
    if CI_RUN_NAME not in text:
        problems.append("the run-name `#<issue> · PR <pr> · <head>/<base>` the queue step validates")
    if not re.search(r"(?m)^\s+suites:\s*$", text):
        problems.append("the workflow_call `suites` input full CI passes")
    return problems


def full_problems(text: str) -> list[str]:
    """What an existing Preview Release workflow lacks for this SPLICE version; empty when it is compatible."""
    problems = []
    if not calls(text, "splice-full-select.yml"):
        problems.append("the `select` job calling SPLICE's splice-full-select.yml")
    elif not re.search(r"(?m)^\s+actions:\s*write\s*(#.*)?$", text):
        problems.append(
            "`actions: write` on its select job, so a run with nothing to test cancels itself instead of ending green"
        )
    if not calls(text, "splice-preview-tag.yml"):
        problems.append("the `tag-preview` job calling SPLICE's splice-preview-tag.yml")
    return problems


def legacy_paths(root: Path) -> list[str]:
    """What an earlier SPLICE layout left in the repository, which install migrates: its configuration and copied
    code under .github/splice/, the managed block in .github/copilot-instructions.md, the contract form as
    contract.yml, the plugin recommendation in the Copilot settings, and workflows running copied SPLICE code."""
    found = []
    if (root / LEGACY_KIT).exists():
        found.append(f"{LEGACY_KIT}/")
    if BLOCK_BEGIN in read(root / LEGACY_INSTRUCTIONS):
        found.append(f"the SPLICE block in {LEGACY_INSTRUCTIONS}")
    if (root / LEGACY_FORM).is_file() and "splice" in read(root / LEGACY_FORM).lower():
        found.append(str(LEGACY_FORM))
    if "splice@splice" in read(root / LEGACY_SETTINGS):
        found.append(f"the SPLICE plugin in {LEGACY_SETTINGS}")
    found += [str(path.relative_to(root)) for path in workflow_files(root) if LEGACY_SCRIPTS in read(path)]
    return found


def workflow_files(root: Path) -> list[Path]:
    folder = root / WORKFLOWS
    return sorted(path for path in folder.glob("*.y*ml") if path.is_file()) if folder.is_dir() else []


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def cleanup_hook(root: Path) -> Path | None:
    """Inspect the hook and repository-local helpers without executing them."""
    hooks = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
    hook = hooks / "post-checkout"
    if HOOK_MARKER in read(hook):
        return None
    pending, seen = [hook], set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        text = re.sub(r"(?m)^\s*#.*$", "", read(path))
        if re.search(
            r"(?:^|[;&|]|\b(?:exec|then|do|if))\s*git\s+(?:-[^\n;|]+\s+)?worktree\s+(?:prune|remove)\b"
            r"""|["']worktree["']\s*,\s*["'](?:prune|remove)["']""",
            text,
            re.M,
        ):
            return hook
        # A deletion must consume worktree paths, not just coexist with worktree inspection in the same file.
        for statement in re.split(r"[;\n]|&&|\|\|", text.replace("\\\n", " ").replace("|\n", "| ")):
            deletion = re.search(
                r"\brm\s+(?:-[a-z]+\s+)*-(?:[a-z]*r|-recursive)\S*\s*(.*)|\b(?:rmtree|rmdir)\s*\((.*)",
                statement,
            )
            if deletion and (
                any("worktree" in (target or "").lower() for target in deletion.groups())
                or ("worktree" in statement.lower() and "|" in statement[: deletion.start()])
            ):
                return hook
        for reference in re.findall(r"[\w./-]+", text):
            for base in (root, path.parent):
                helper = (base / reference).resolve()
                if helper.is_relative_to(root) or helper.is_relative_to(hooks):
                    if helper.is_file() and not helper.is_symlink():
                        pending.append(helper)
    return None


def cleanup_hook_choice(hook: Path) -> str:
    return (
        f"{hook} already sweeps worktrees; preserving default: keep it as post-checkout.pre-splice, "
        "running before SPLICE's hook with its exit status preserved. Doctor applies this chain only when "
        "no file would be overwritten; setup leaves hooks unchanged. No integration question is needed"
    )


def competing_assets(root: Path) -> list[dict[str, str]]:
    """Inventory delivery responsibilities in project assets, not merely similarly named project files."""
    assets = []
    configs: dict[str, str] = {}
    referenced_configs: set[str] = set()
    paths = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    own_source = splice_common.splice_source(root)
    for name in sorted(set(paths) - {""}):
        path = Path(name)
        if (
            path.parts[0] in {"tests", "docs", "research", ".splice"}
            or (own_source and path.parts[0] == "kit")
            or splice_common.owned(name)
        ):
            continue
        skill = name.startswith(".github/skills/") and path.name == "SKILL.md"
        agent = name.startswith(".github/agents/") and path.suffix == ".md"
        form = name.startswith(".github/ISSUE_TEMPLATE/") and path.suffix in {".md", ".yml", ".yaml"}
        instructions = (name.startswith(".github/instructions/") and path.suffix == ".md") or name in {
            ".github/copilot-instructions.md",
            "AGENTS.md",
            "CLAUDE.md",
        }
        config = path.suffix in {".json", ".toml", ".yml", ".yaml"} and len(path.parts) > 1
        cli = path.suffix in {"", ".py", ".sh", ".js", ".mjs", ".ts"} and not name.startswith(".github/workflows/")
        if not any((skill, agent, form, instructions, config, cli)) or (root / path).is_symlink():
            continue
        content = read(root / path)
        text = content.lower()
        delivery = re.search(
            r"\b(?:delivery|contract|issue)[ -](?:lifecycle|process|workflow)\b"
            r"|\b(?:delivery|factory)[ -](?:lead|assistant)\b",
            text,
        ) or ("contract" in text and re.search(r"\b(?:dispatch|proof|queue)\b", text))
        responsibility = ""
        if (skill or agent) and delivery:
            responsibility = "delivery process skills and agents"
        elif form and (delivery or "contract" in path.stem.lower() or "acceptance criteria" in text):
            responsibility = "issue contract authoring"
        elif instructions and delivery:
            responsibility = f"delivery instructions overlapping {INSTRUCTIONS_FILE}"
        elif config and not name.startswith(".github/workflows/"):
            configs[name] = text
        elif cli and delivery:
            responsibility = "delivery lifecycle CLI"
            for reference in re.findall(r"[\w./-]+\.(?:json|toml|yml|yaml)\b", content):
                referenced = (root / reference).resolve()
                if referenced.is_relative_to(root):
                    referenced_configs.add(referenced.relative_to(root).as_posix())
        if responsibility:
            asset = {
                "path": name,
                "responsibility": responsibility,
                "guidance": ADOPTION_GUIDANCE,
            }
            if asset not in assets:
                assets.append(asset)
    for name, text in configs.items():
        keys = set(re.findall(r"""["']?([\w-]+)["']?\s*[:=]""", text))
        delivery_config = (
            name in referenced_configs
            or re.search(r"\b(?:delivery|contract|issue)[ -](?:lifecycle|process|workflow)\b", text)
            or ("contract" in text and re.search(r"\b(?:dispatch|proof|queue)\b", text))
            or ("delivery" in keys and keys & {"lanes", "contracts", "queue", "labels", "statusfield", "branchprefix"})
        )
        if delivery_config:
            asset = {
                "path": str(Path(name).parent) + "/",
                "responsibility": "delivery configuration",
                "guidance": ADOPTION_GUIDANCE,
            }
            if asset not in assets:
                assets.append(asset)
    hook = cleanup_hook(root)
    if hook is not None:
        assets.append(
            {
                "path": str(hook),
                "responsibility": "post-checkout worktree cleanup",
                "guidance": cleanup_hook_choice(hook),
            }
        )
    return assets


def research_root(target: Path) -> str | None:
    """The research root: the existing config's `research`, else `research`; None when the rules are off."""
    value = existing_config(target).get("research", "research")
    return str(value).rstrip("/") if value else None


def spec_index(text: str) -> bool:
    """Whether a root index already follows the spec schema (frontmatter declaring `type: index`)."""
    head = text.split("\n---", 1)[0] if text.startswith("---\n") else ""
    return re.search(r"(?m)^type:\s*index\s*$", head) is not None


class InstallError(RuntimeError):
    """The target cannot be installed safely."""


def git(target: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(target), *args], capture_output=True, text=True, timeout=60, check=False)
    if check and result.returncode:
        raise InstallError(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip() if result.returncode == 0 else ""


def splice_repository() -> str:
    """SPLICE's repository (owner/name), whose reusable workflows and releases this SPLICE comes from."""
    try:
        return release.repository()
    except splice_common.BlockedError as error:
        raise InstallError(str(error)) from error


def check_target(target: Path) -> Path:
    """The checkout's root: the primary checkout, or a Lead's worktree, where a SPLICE upgrade moves that branch's pin.
    Hooks are shared by every worktree of a clone, so doctor writes the same hook from either."""
    root = Path(git(target, "rev-parse", "--show-toplevel")).resolve()
    if root != target.resolve():
        raise InstallError(f"--target must be the repository root ({root})")
    return root


def default_branch(target: Path) -> str:
    """The repository's default branch: origin/HEAD, else the remote's HEAD; refused rather than guessed."""
    head = git(target, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    if head.startswith("origin/"):
        return head.removeprefix("origin/")
    match = re.search(
        r"(?m)^ref: refs/heads/(\S+)\s+HEAD$", git(target, "ls-remote", "--symref", "origin", "HEAD", check=False)
    )
    if match:
        return match[1]
    raise InstallError("cannot read the repository's default branch from origin: pass --default-branch NAME")


def trusted_author() -> str:
    """The authenticated GitHub login as a JSON string list item, or nothing when unavailable."""
    try:
        result = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    login = result.stdout.strip()
    return json.dumps(login) if result.returncode == 0 and re.fullmatch(r"[A-Za-z0-9-]+", login) else ""


def _steps(*lines: str) -> str:
    return "\n".join(f"      {line}" for line in lines)


def detect_tests(target: Path, test_command: str | None = None) -> tuple[str, str, str]:
    """(kind, CI setup steps, test command) inferred from the repository's own tooling."""
    package = target / "package.json"
    if package.is_file():
        scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts", {})
        if "test" in scripts and "no test specified" not in scripts["test"]:
            node = (
                "- uses: actions/setup-node@v7",
                "  with:",
                "    node-version: lts/*",
                "    package-manager-cache: false",
            )
            if (target / "pnpm-lock.yaml").is_file():
                return (
                    "pnpm",
                    _steps("- uses: pnpm/action-setup@v6", *node, "- run: pnpm install --frozen-lockfile"),
                    test_command or "pnpm test",
                )
            if (target / "yarn.lock").is_file():
                return "yarn", _steps(*node, "- run: yarn install --frozen-lockfile"), test_command or "yarn test"
            install = "npm ci" if (target / "package-lock.json").is_file() else "npm install"
            return "npm", _steps(*node, f"- run: {install}"), test_command or "npm test"
    if (target / "uv.lock").is_file():
        return (
            "uv",
            _steps(
                "- uses: astral-sh/setup-uv@v10.4.2",
                "  with:",
                "    prune-cache: true",
                "    save-cache: true",
                "- run: uv sync --all-extras --dev",
            ),
            test_command or "uv run pytest",
        )
    if (target / "go.mod").is_file():
        return (
            "go",
            _steps("- uses: actions/setup-go@v7", "  with:", "    go-version-file: go.mod"),
            test_command or "go test ./...",
        )
    if (target / "Cargo.toml").is_file():
        return "cargo", "", test_command or "cargo test --all-targets"
    makefile = target / "Makefile"
    if makefile.is_file() and re.search(r"(?m)^test\s*:", makefile.read_text(encoding="utf-8", errors="replace")):
        return "make", "", test_command or "make test"
    if test_command:
        return "custom", "", test_command
    tests = []
    for folder, directories, files in os.walk(target):
        directories[:] = [
            name for name in directories if not name.startswith(".") and name not in {"node_modules", "vendor"}
        ]
        tests += [
            str((Path(folder) / name).relative_to(target))
            for name in directories + files
            if name in {"test", "tests", "__tests__"} or re.search(r"(?:^test_|[._]test[._]|[._]spec[._])", name)
        ]
    if tests:
        raise InstallError(
            "existing project tests have no inferable test command; step 2.1 needs their command "
            "(--test-command CMD) before writing the test plan: " + ", ".join(tests)
        )
    return "none", "", 'python3 .github/skills/splice-cli/scripts/splice.py specs --base ""'


def existing_config(target: Path) -> dict[str, Any]:
    path = target / CONFIG
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def spec_settings(target: Path) -> tuple[str, str]:
    """The docs root and root domain: the existing config's, else `docs` and the repository name in kebab-case."""
    specs = existing_config(target).get("specs") or {}
    root = str(specs.get("root") or "docs").rstrip("/")
    domain = specs.get("domain")
    if not domain:
        url = git(target, "remote", "get-url", "origin", check=False)
        name = re.sub(r"\.git$", "", re.split(r"[/:]", url.rstrip("/"))[-1]) if url else target.name
        domain = "-".join(re.findall(r"[a-z0-9]+", name.lower()))
    return root, domain if re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", str(domain)) else "project"


def render(text: str, values: dict[str, str]) -> str:
    if values.get("TEST_SETUP", "") == "":
        text = text.replace("{{TEST_SETUP}}\n", "")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", text)
    if leftover:
        raise InstallError(f"Unrendered template placeholders: {sorted(set(leftover))}")
    return text


def without_block(existing: str) -> str:
    """.github/copilot-instructions.md without the block earlier SPLICE versions managed in it."""
    begin, end = existing.find(BLOCK_BEGIN), existing.find(BLOCK_END)
    if begin == -1 and end == -1:
        return existing
    if begin == -1 or end < begin:
        raise InstallError(f"{LEGACY_INSTRUCTIONS} has an unbalanced splice block; repair it manually")
    rest = existing[:begin].rstrip("\n") + "\n\n" + existing[end + len(BLOCK_END) :].lstrip("\n")
    return rest.strip("\n") + "\n" if rest.strip() else ""


def execution_profiles(spec: str | None) -> dict[str, Any] | None:
    """`routine=MODEL,standard=MODEL,critical=MODEL` as executionProfiles; None leaves profiles off."""
    if not spec:
        return None
    models: dict[str, str] = {}
    for part in spec.split(","):
        tier, _, model = part.partition("=")
        tier, model = tier.strip(), model.strip()
        if tier not in TIER_DEFAULTS or not model or tier in models:
            raise InstallError(f"--execution-profiles takes routine=MODEL,standard=MODEL,critical=MODEL, not {spec!r}")
        models[tier] = model
    missing = [tier for tier in TIER_DEFAULTS if tier not in models]
    if missing:
        raise InstallError(f"--execution-profiles needs a model for {', '.join(missing)}")
    return {
        "tiers": {
            tier: {"model": models[tier], "budget": {"minimum": low, "maximum": high}, "use": use}
            for tier, (low, high, use) in TIER_DEFAULTS.items()
        }
    }


def pinned(config_text: str, key: str = PIN) -> str | None:
    match = re.search(rf'"{key}"\s*:\s*"([^"]*)"', config_text)
    return match[1] if match else None


def with_pin(config_text: str, version: str, commit: str) -> str:
    """The configuration text pinning SPLICE `version` at `commit`, keeping the rest of the file as written."""
    pin, sha = f'"{PIN}": "{version}"', f'"{COMMIT}": "{commit}"'
    if pinned(config_text) is None:
        config_text = re.sub(r"\{\n?", lambda _match: "{\n  " + pin + ",\n", config_text, count=1)
    config_text = re.sub(rf'"{PIN}"\s*:\s*"[^"]*"', lambda _match: pin, config_text, count=1)
    if pinned(config_text, COMMIT) is None:
        return config_text.replace(pin + ",", pin + ",\n  " + sha + ",", 1)
    return re.sub(rf'"{COMMIT}"\s*:\s*"[^"]*"', lambda _match: sha, config_text, count=1)


def promotion_workflow(text: str) -> tuple[str, list[dict[str, str]]]:
    """Migrate release calls and their job references without reserializing project YAML."""
    from delivery.plan import _blocks

    renames: list[dict[str, str]] = []

    def renamed(old: str, new: str) -> str:
        if old != new and {"from": old, "to": new} not in renames:
            renames.append({"from": old, "to": new})
        return new

    jobs = _blocks(_blocks(text.splitlines(), 0).get("jobs", [])[1:], 2)
    release_jobs = {
        name
        for name, body in jobs.items()
        if any(
            workflow in {"splice-bless.yml", "splice-release-promote.yml", "splice-promote.yml"}
            for workflow, _ref in splice_calls("\n".join(body))
        )
    }
    if "bless" in release_jobs:
        if "promote" in jobs:
            raise InstallError("Release naming migration: jobs.bless conflicts with existing jobs.promote")
        text = re.sub(
            r"(?m)^(  )(['\"]?)bless\2(\s*:)",
            lambda match: match[1] + match[2] + renamed("bless", "promote") + match[2] + match[3],
            text,
        )
        text = re.sub(
            r"\b(needs|jobs)\.bless(?![\w-])",
            lambda match: renamed(match[0], match[1] + ".promote"),
            text,
        )
        text = re.sub(
            r"""\b(needs|jobs)\[(\s*['"])bless(['"]\s*)\]""",
            lambda match: renamed(match[0], match[1] + "[" + match[2] + "promote" + match[3] + "]"),
            text,
        )
        lines, needs_depth = [], None
        for line in text.splitlines(keepends=True):
            depth = len(line) - len(line.lstrip())
            if line.strip() and not line.lstrip().startswith("#"):
                if needs_depth is not None and (
                    depth < needs_depth or (depth == needs_depth and not line.lstrip().startswith("- "))
                ):
                    needs_depth = None
                if re.match(r"\s+needs\s*:", line):
                    needs_depth = depth
                if needs_depth is not None:
                    line = re.sub(r"(?<![\w-])bless(?![\w-])", lambda _match: renamed("bless", "promote"), line)
            lines.append(line)
        text = "".join(lines)
    if release_jobs:
        # Only release metadata changes; project job bodies remain byte for byte.
        lines, current_job = [], None
        migrated_jobs = {"promote" if job == "bless" else job for job in release_jobs}
        for line in text.splitlines(keepends=True):
            job = re.match(r"""^  ['"]?([\w-]+)['"]?\s*:""", line)
            if job:
                current_job = job[1]
            if re.match(r"^(?:name|run-name):", line) or (
                current_job in migrated_jobs and re.match(r"^    name:", line)
            ):
                field = re.match(r"^(\s*(?:name|run-name):[ \t]*)(.*?)(\r?\n)?$", line)
                assert field is not None
                raw = field[2]
                scalar = YAML_TOKEN.match(raw) if raw.startswith(("'", '"')) else None
                value = scalar[0] if scalar else re.split(r"[ \t]+#", raw, maxsplit=1)[0].rstrip()
                old_name = yaml_scalar(value)
                new_name = re.sub(
                    r"\b[Bb]less\b",
                    lambda match: "Promote" if match[0][0].isupper() else "promote",
                    old_name,
                )
                if line.startswith("name:"):
                    new_name = {
                        "Preview Release Promote": "Preview Release Manual Promote",
                        "Preview Release Comment": "Preview Release Comment Promote",
                    }.get(new_name, new_name)
                if new_name != old_name:
                    renamed(old_name, new_name)
                    if value.startswith("'"):
                        new_name = "'" + new_name.replace("'", "''") + "'"
                    elif value.startswith('"'):
                        new_name = json.dumps(new_name)
                    line = field[1] + new_name + raw[len(value) :] + (field[3] or "")
            lines.append(line)
        text = "".join(lines)
        if "group: bless-release" in text:
            text = text.replace("group: bless-release", renamed("group: bless-release", "group: promote-release"))
    text = re.sub(
        r"(?<![\w.-])preview-release-bless\.yml(?![\w.-])",
        lambda _match: renamed("preview-release-bless.yml", "preview-release-manual-promote.yml"),
        text,
    )
    text = splice_kit.CALL.sub(
        lambda match: (
            match[0].replace("/splice-bless.yml", "/" + renamed("splice-bless.yml", "splice-release-promote.yml"), 1)
            if match["file"] == "splice-bless.yml"
            else match[0]
        ),
        text,
    )
    text = re.sub(
        r"(\bsplice\.py\s+ci\s+)bless(-candidate)?\b",
        lambda match: match[1] + renamed("bless" + (match[2] or ""), "promote" + (match[2] or "")),
        text,
    )
    return text, renames


YAML_TOKEN = re.compile(
    r""""(?:\\[\s\S]|[^"\\])*"|'(?:''|[^'])*'|(?m:^[ \t]*-\s+)|[{}\[\]:,]|[^\s{}\[\]:,#][^{}\[\]:,#\n]*|\#[^\n]*"""
)
YAML_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}


def yaml_scalar(text: str) -> str:
    text = text.strip()
    quoted = text.startswith(("'", '"'))
    value = text[1:-1] if quoted else text
    if text.startswith('"'):
        value = re.sub(r"(?<!\\)((?:\\\\)*)\\\r?\n[ \t]*", r"\1", value)
    value = re.sub(
        r"[ \t]*(?:\r?\n[ \t]*)+",
        lambda match: " " if match[0].count("\n") == 1 else "\n" * (match[0].count("\n") - 1),
        value,
    )
    if text.startswith("'"):
        return value.replace("''", "'")
    if not text.startswith('"'):
        return value

    def unescape(match: re.Match[str]) -> str:
        escaped = match[1]
        if escaped in YAML_ESCAPES:
            return YAML_ESCAPES[escaped]
        digits = {"x": 2, "u": 4, "U": 8}.get(escaped[0])
        if digits is not None and len(escaped) == digits + 1:
            return chr(int(escaped[1:], 16))
        raise InstallError(f"Invalid YAML escape in workflow name: {match[0]}")

    return re.sub(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[\s\S])", unescape, value)


def workflow_name(text: str) -> str | None:
    match = re.search(r"(?m)^name:[ \t]*", text)
    if match is None:
        return None
    if not text[match.end() :].startswith(("'", '"')):
        return re.split(r"[ \t]+#", text[match.end() :].splitlines()[0], maxsplit=1)[0].strip()
    value = YAML_TOKEN.match(text, match.end())
    return yaml_scalar(value[0]) if value is not None else None


def with_workflow_names(text: str, names: dict[str, str]) -> str:
    """Follow changed display names only in workflow_run workflow selectors."""
    events = re.search(r"""(?m)^['"]?on['"]?[ \t]*:""", text)
    if events is None or not names:
        return text
    end = re.search(r"(?m)^[^\s#][^\n]*:", text[events.end() :])
    stop = events.end() + end.start() if end else len(text)
    tokens = [
        match
        for match in YAML_TOKEN.finditer(text, events.end(), stop)
        if not match[0].startswith("#") and match[0].strip() != "-"
    ]
    changes = []
    in_run, in_selectors = False, False
    run_indent, selectors_indent = None, None
    for index, token in enumerate(tokens):
        raw = token[0].strip()
        line_start = text.rfind("\n", 0, token.start()) + 1
        prefix = text[line_start : token.start()]
        indent = len(prefix) if not prefix.strip() else None
        if raw == "}":
            in_run, in_selectors = False, False
        is_key = index + 1 < len(tokens) and tokens[index + 1][0] == ":"
        if is_key:
            if indent is not None:
                if run_indent is not None and indent <= run_indent:
                    in_run, in_selectors = False, False
                if selectors_indent is not None and indent <= selectors_indent:
                    in_selectors = False
            key = yaml_scalar(raw)
            if key == "workflow_run":
                in_run, run_indent = True, indent
            if in_run:
                in_selectors = key == "workflows"
                if in_selectors:
                    selectors_indent = indent
            continue
        if in_selectors and raw not in {":", "[", "]", "{", "}", ","}:
            old = yaml_scalar(raw)
            if old in names:
                new = names[old]
                if raw.startswith("'"):
                    new = "'" + new.replace("'", "''") + "'"
                elif raw.startswith('"'):
                    new = json.dumps(new)
                changes.append((token.start(), token.end(), new))
    for start, end, new in reversed(changes):
        text = text[:start] + new + text[end:]
    return text


def kit_root() -> Path:
    """The kit of the release this code runs from; only a release's source tree (fetched by /splice-init or
    `splice.py upgrade`, or SPLICE's own source) has one."""
    if KIT_ROOT.name != "kit" or not (TEMPLATES / CONFIG).is_file():
        raise InstallError("install runs as a fetched SPLICE release: use /splice-init, or splice.py upgrade <version>")
    return KIT_ROOT


def config_values(
    root: Path,
    *,
    branch: str | None,
    test_command: str | None,
    profiles: dict[str, Any] | None,
    seed_tests: bool = True,
) -> dict[str, str]:
    """The placeholders of the seeded configuration and workflows."""
    if not seed_tests or (not test_command and (root / CONFIG).is_file() and (root / PR_MERGE).is_file()):
        # Neither the existing test plan nor its workflow is seeded again.
        kind, setup, command = "existing", "", ""
    else:
        kind, setup, command = detect_tests(root, test_command)
    runner = runner_setting(existing_config(root))
    return {
        "DEFAULT_BRANCH": branch or str(existing_config(root).get("defaultBranch") or default_branch(root)),
        "SPEC_DOMAIN": spec_settings(root)[1],
        "TRUSTED_AUTHORS": trusted_author(),
        "SPLICE_REPOSITORY": splice_repository(),
        "TEST_KIND": kind,
        "TEST_SETUP": setup,
        # A JSON string is a valid YAML double-quoted scalar, so any command renders safely.
        "TEST_COMMAND": json.dumps(test_command or command),
        "RUNS_ON_CONFIG": json.dumps(runner),
        # A reusable workflow's `runs-on` input is a string: a label, or a JSON list of labels.
        "RUNS_ON": runner_input(runner),
        "RUNS_ON_JOB": json.dumps(runner),
        # The test plan's first suite: the detected (or given) test command also runs locally before proof.
        "CHECKS_SUITE": json.dumps({"jobs": ["test"], "stages": ["local", "pr", "full"], "local": command}),
        "EXECUTION_PROFILES": json.dumps(profiles, indent=2).replace("\n", "\n  ") if profiles else "null",
    }


def without_plugin(text: str) -> str:
    """The Copilot settings without the SPLICE plugin recommendation earlier versions seeded; empty when nothing
    else remains."""
    settings = json.loads(text)
    (settings.get("extraKnownMarketplaces") or {}).pop("splice", None)
    (settings.get("enabledPlugins") or {}).pop("splice@splice", None)
    settings = {key: value for key, value in settings.items() if value not in ({}, None)}
    return json.dumps(settings, indent=2) + "\n" if settings else ""


def legacy_actions(root: Path) -> list[dict[str, Any]]:
    """The migration of an earlier SPLICE layout (see legacy_paths), previewed like every install change."""
    actions: list[dict[str, Any]] = []
    note = "earlier SPLICE layout"
    if (root / LEGACY_KIT).exists():
        actions.append(
            {
                "path": f"{LEGACY_KIT}/",
                "kind": "migrate",
                "action": "remove",
                "note": f"{note}: the configuration is now {CONFIG}",
            }
        )
    text = read(root / LEGACY_INSTRUCTIONS)
    if BLOCK_BEGIN in text:
        rest = without_block(text)
        actions.append(
            {
                "path": str(LEGACY_INSTRUCTIONS),
                "kind": "migrate",
                "action": "update" if rest else "remove",
                "content": rest,
                "note": f"{note}: SPLICE's rules are now {INSTRUCTIONS_FILE}; the rest of the file stays yours",
            }
        )
    if (root / LEGACY_FORM).is_file() and "splice" in read(root / LEGACY_FORM).lower():
        actions.append(
            {
                "path": str(LEGACY_FORM),
                "kind": "migrate",
                "action": "remove",
                "note": f"{note}: the form is now {CONTRACT_FORM}",
            }
        )
    text = read(root / LEGACY_SETTINGS)
    if "splice@splice" in text:
        rest = without_plugin(text)
        actions.append(
            {
                "path": str(LEGACY_SETTINGS),
                "kind": "migrate",
                "action": "update" if rest else "remove",
                "content": rest,
                "note": f"{note}: SPLICE is no longer a user-level plugin; it lives in the repository",
            }
        )
    renovate = read(root / ".github/renovate.json")
    if "\\\\.github/splice/config\\\\.json" in renovate:
        updated = renovate.replace("\\\\.github/splice/config\\\\.json", "\\\\.splice/config\\\\.json").replace(
            ".github/splice/config.json", ".splice/config.json"
        )
        actions.append(
            {
                "path": ".github/renovate.json",
                "kind": "migrate",
                "action": "update",
                "content": updated,
                "note": f"{note}: Renovate reads the pin from {CONFIG}",
            }
        )
    for path in workflow_files(root):
        if LEGACY_SCRIPTS in read(path):
            actions.append(
                {
                    "path": str(path.relative_to(root)),
                    "kind": "migrate",
                    "action": "keep",
                    "note": f"runs {LEGACY_SCRIPTS}, which no longer exists: replace those steps with the "
                    "template's calls of SPLICE's reusable workflows",
                }
            )
    return actions


def install_actions(root: Path, kit: Path, values: dict[str, str]) -> list[dict[str, Any]]:
    """What installing the release at `kit` writes: its SPLICE-owned files (stale ones removed), its reusable workflows
    included, the pin, and the migrations of the project's workflows: remote calls of SPLICE's reusable workflows
    rewritten to the installed ones, and release names. A fresh repository gets its configuration, leaving project
    files alone."""
    version, commit = values["SPLICE_VERSION"], values["SPLICE_COMMIT"]
    actions: list[dict[str, Any]] = []
    wanted, present = splice_kit.kit_files(kit), splice_kit.owned_files(root)
    for path, data in wanted.items():
        if present.get(path) == data:
            continue
        state = "update" if path in present else "create"
        mode = 0o755 if os.access(kit / path, os.X_OK) else 0o644
        actions.append({"path": path, "kind": "splice", "action": state, "data": data, "mode": mode})
    for path in sorted(set(present) - set(wanted)):
        actions.append({"path": path, "kind": "splice", "action": "remove", "note": f"not part of SPLICE {version}"})
    if (root / CONFIG).is_file():
        text = read(root / CONFIG)
        updated = migrate_lane_config(migrate_tier_config(with_pin(text, version, commit)))
        if updated != text:
            note = f"pins SPLICE {version} at {commit[:12]} (was {pinned(text) or 'unpinned'})"
            actions.append({"path": str(CONFIG), "kind": "pin", "action": "update", "content": updated, "note": note})
    elif (root / LEGACY_CONFIG).is_file():
        text = migrate_lane_config(migrate_tier_config(with_pin(read(root / LEGACY_CONFIG), version, commit))).replace(
            '"' + LEGACY_KIT.as_posix() + '/"', '".splice/"'
        )
        note = f"moved from {LEGACY_CONFIG}; pins SPLICE {version} at {commit[:12]}"
        actions.append({"path": str(CONFIG), "kind": "migrate", "action": "create", "content": text, "note": note})
    else:
        content = render((TEMPLATES / CONFIG).read_text(encoding="utf-8"), values)
        actions.append({"path": str(CONFIG), "kind": "config", "action": "create", "content": content})
        return actions
    return actions + workflow_actions(root) + legacy_actions(root)


def workflow_actions(root: Path) -> list[dict[str, Any]]:
    """What installing this release writes in the checkout's own workflows: every remote call of SPLICE's reusable
    workflows rewritten to the installed one, and the release naming migrations."""
    actions: list[dict[str, Any]] = []
    migrated = {
        path: promotion_workflow(text) if splice_calls(text := read(path)) else (text, [])
        for path in workflow_files(root)
        if not splice_common.owned(path.relative_to(root).as_posix())
    }
    names = {}
    for path, (updated, _renames) in migrated.items():
        old, new = workflow_name(read(path)), workflow_name(updated)
        if old is not None and new is not None and old != new:
            if old in names and names[old] != new:
                raise InstallError(f"Release naming migration: conflicting destinations for workflow {old}")
            names[old] = new
    for path, (updated, renames) in migrated.items():
        text = read(path)
        referenced = with_workflow_names(updated, names)
        if referenced != updated:
            renames.extend({"from": old, "to": new} for old, new in names.items() if old in updated)
        updated, rewrites = splice_kit.localized(referenced)
        relative = path.relative_to(root)
        destination = relative
        if relative == WORKFLOWS / "preview-release-bless.yml" and calls(updated, "splice-release-promote.yml"):
            destination = WORKFLOWS / "preview-release-manual-promote.yml"
            if (root / destination).exists():
                raise InstallError(f"Release naming migration: {relative} conflicts with existing {destination}")
            renames.append({"from": str(relative), "to": str(destination)})
            actions.append(
                {"path": str(relative), "kind": "migrate", "action": "remove", "note": f"moves to {destination}"}
            )
        if updated != text or destination != relative:
            action: dict[str, Any] = {
                "path": str(destination),
                "kind": "migrate",
                "action": "create" if destination != relative else "update",
                "content": updated,
                "note": "calls SPLICE's installed reusable workflows locally"
                if rewrites
                else "migrates SPLICE's release names",
            }
            if rewrites:
                action["rewrites"] = rewrites
            if renames:
                action["renames"] = renames
            actions.append(action)
    return actions


def setup_actions(root: Path, templates: Path, values: dict[str, str]) -> list[dict[str, Any]]:
    """The seeded project files setup writes when absent, with notes on existing ones SPLICE needs changed."""
    actions: list[dict[str, Any]] = []
    spec_root, _domain = spec_settings(root)
    research = research_root(root)
    config = existing_config(root)
    for path in SEEDED:
        if path == RESEARCH_README and research is None:
            continue
        content = render((templates / path).read_text(encoding="utf-8"), values)
        if path in SPEC_INDEXES:
            shown = Path(spec_root) / path.relative_to("docs")
        elif path == RESEARCH_README:
            shown = Path(str(research)) / "README.md"
        else:
            shown = path
        current = root / shown
        state = "keep" if current.exists() else "create"
        action: dict[str, Any] = {"path": str(shown), "kind": "seeded", "action": state, "content": content}
        notes = []
        text = read(current)
        if state == "keep" and path in {PR_MERGE, PREVIEW_RELEASE}:
            problems = ci_problems(text, config) if path == PR_MERGE else full_problems(text)
            if problems:
                notes.append(f"existing {shown.name} lacks {'; '.join(problems)}: adopt them from the template")
            if path == PR_MERGE and not calls(text, "splice-specs.yml"):
                notes.append("add the template's Spec check job (`specs`, calling splice-specs.yml) and its gate need")
        if state == "keep" and path == SPEC_INDEXES[0] and not spec_index(text):
            notes.append(
                f"{shown} is not a spec index yet: the spec check skips index coverage until you convert it "
                "(frontmatter with type: index and the root domain, one line per tree index; see the "
                "splice-spec-authoring skill) when you adopt specs"
            )
        if notes:
            action["note"] = "; ".join(notes)
        actions.append(action)
    if not (config.get("delivery") or {}).get("trustedAuthors"):
        actions.append(
            {
                "path": str(CONFIG),
                "kind": "config",
                "action": "keep",
                "note": "no delivery.trustedAuthors: add the gh logins that run the lifecycle CLIs (otherwise only the "
                "repository owner is trusted)",
            }
        )
    if "specs" not in ((config.get("ci") or {}).get("suites") or {}):
        actions.append(
            {
                "path": str(CONFIG),
                "kind": "config",
                "action": "keep",
                "note": 'no specs suite: add the template\'s "specs" suite, its "specs" area and the "docs/" area '
                "rule, so docs changes run the Spec check",
            }
        )
    for path, successor in SUPERSEDED.items():
        # An earlier SPLICE workflow names SPLICE; a project's own workflow of the same name is not flagged.
        if (root / path).exists() and "splice" in read(root / path).lower():
            note = f"superseded by {successor}; remove it once you have adopted the new file"
            actions.append({"path": str(path), "kind": "seeded", "action": "keep", "note": note})
    return actions


def apply_files(target: Path, actions: list[dict[str, Any]]) -> None:
    for action in actions:
        path = target / action["path"]
        if action["action"] == "remove":
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
            continue
        if action["action"] not in {"create", "update"}:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if "data" in action:
            path.write_bytes(action["data"])
            path.chmod(action.get("mode", 0o644))
        else:
            path.write_text(action["content"], encoding="utf-8")
    for folder in (target / ".github/skills", target / LEGACY_SETTINGS.parent):
        if folder.is_dir():
            for empty in sorted((d for d in folder.rglob("*") if d.is_dir()), reverse=True):
                if not any(empty.iterdir()):
                    empty.rmdir()
    if (target / LEGACY_SETTINGS.parent).is_dir() and not any((target / LEGACY_SETTINGS.parent).iterdir()):
        (target / LEGACY_SETTINGS.parent).rmdir()


def report(actions: list[dict[str, Any]], apply: bool, summary: dict[str, Any]) -> None:
    for action in actions:
        shown = {key: value for key, value in action.items() if key not in {"content", "data", "mode"}}
        print(json.dumps({**shown, "applied": apply and action["action"] in {"create", "update", "remove"}}))
    print(json.dumps({"summary": "applied" if apply else "preview (rerun with --apply)", **summary}))


def install(
    target: Path,
    *,
    apply: bool,
    commit: str,
    branch: str | None = None,
    test_command: str | None = None,
    profiles_spec: str | None = None,
    status_prefix: str | None = None,
    issue_binding_key: str | None = None,
    version: str | None = None,
) -> int:
    """Install this release (run from its fetched source tree) into the checkout `target`, pinned as `version`: this
    release's own version, or a preview release of it."""
    root = check_target(target)
    kit = kit_root()
    try:
        commit = splice_common.commit(commit)
    except splice_common.BlockedError as error:
        raise InstallError(f"--commit: {error}") from error
    pin = own_pin(version)
    fresh = not (root / CONFIG).is_file() and not (root / LEGACY_CONFIG).is_file()
    values = config_values(
        root, branch=branch, test_command=test_command, profiles=execution_profiles(profiles_spec), seed_tests=fresh
    )
    values.update(SPLICE_VERSION=pin, SPLICE_COMMIT=commit)
    actions = install_actions(root, kit, values)
    configuration = None
    unresolved: list[str] = []
    if fresh:
        action = next(action for action in actions if action["path"] == str(CONFIG))
        configuration, unresolved = record_keys(
            root,
            json.loads(action["content"]),
            status_prefix=status_prefix,
            issue_binding_key=issue_binding_key,
            infer=True,
        )
        action["content"] = json.dumps(configuration, indent=2) + "\n"
    if apply and unresolved:
        raise InstallError(f"resolve record keys before --apply: {', '.join(unresolved)}")
    configuration_path = root / (CONFIG if (root / CONFIG).is_file() else LEGACY_CONFIG)
    prior_configuration = json.loads(read(configuration_path)) if configuration_path.is_file() else {}
    migrate_project_tiers(prior_configuration, apply=apply)
    if apply:
        apply_files(root, actions)
    report(
        actions,
        apply,
        {
            "spliceVersion": values["SPLICE_VERSION"],
            "spliceCommit": commit,
            "defaultBranch": values["DEFAULT_BRANCH"],
            **({"configuration": configuration} if configuration is not None else {}),
            "next": "/splice-init merges these files in its setup PR, then requires the gate and runs doctor; no "
            "follow-on setup contract"
            if fresh
            else "commit these files with the change that moves the pin",
        },
    )
    return 0


def own_pin(version: str | None) -> str:
    """The pin this release writes: its own version, or `--version`, which must be that version or a preview release
    of it (`<version>-preview.<n>`)."""
    own = splice_common.splice_version()
    if version is None or version == own:
        return own
    match = splice_common.PREVIEW_VERSION.fullmatch(version)
    if match is None or match[1] != own:
        raise InstallError(
            f"--version {version}: SPLICE {own} installs only as {own} or a preview release {own}-preview.<n>"
        )
    return version


def check(target: Path, *, commit: str) -> int:
    """`install --check`: whether the checkout's SPLICE-owned files (by this release's own owned paths), its pin and
    its workflow calls are what this release's `install --apply` writes for `commit`, accepting as `spliceVersion`
    this release's version or a preview release of it. One JSON line per check; writes nothing."""
    root = check_target(target)
    kit = kit_root()
    try:
        commit = splice_common.commit(commit)
    except splice_common.BlockedError as error:
        raise InstallError(f"--commit: {error}") from error
    own = splice_common.splice_version()
    text = read(root / CONFIG)
    pin = pinned(text)
    checks: list[tuple[str, bool, str]] = []
    problems = splice_kit.differences(root, kit) + splice_kit.tracked_bytecode(root)
    shown = ", ".join(problems[:8]) + (f" and {len(problems) - 8} more" if len(problems) > 8 else "")
    checks.append(
        (
            "splice-files",
            not problems,
            f"SPLICE {own}'s files, byte for byte" if not problems else f"not SPLICE {own}'s files: {shown}",
        )
    )
    try:
        wanted = own_pin(pin) if pin is not None else None
    except InstallError:
        wanted = None
    if not text:
        checks.append(("pin", False, f"{CONFIG} is missing"))
    elif wanted is None:
        checks.append(("pin", False, f"spliceVersion {pin or 'missing'} is neither {own} nor a preview release of it"))
    elif migrate_lane_config(migrate_tier_config(with_pin(text, wanted, commit))) != text:
        recorded = pinned(text, COMMIT)
        detail = (
            f"spliceCommit {recorded or 'missing'} is not {commit}"
            if recorded != commit
            else f"{CONFIG} lacks the configuration migrations SPLICE {own} writes"
        )
        checks.append(("pin", False, detail))
    else:
        checks.append(("pin", True, f"SPLICE {wanted} at {commit[:12]}"))
    if wanted is not None:
        pending = [action["path"] for action in workflow_actions(root)]
        checks.append(
            (
                "workflow-calls",
                not pending,
                "every call of SPLICE's reusable workflows is local (./.github/workflows/splice-*.yml)"
                if not pending
                else f"not what SPLICE {own} writes: {', '.join(pending)}",
            )
        )
    else:
        checks.append(("workflow-calls", False, "needs the pin first"))
    for name, passed, detail in checks:
        print(json.dumps({"check": name, "ok": passed, "detail": detail}))
    return 0 if all(passed for _, passed, _ in checks) else 1


def migrate_lane_config(text: str) -> str:
    from delivery import lane_migration

    try:
        updated = lane_migration.additive_config(text)
    except github_setup.SetupError as error:
        raise InstallError(str(error)) from error
    options = ((json.loads(text).get("project") or {}).get("statusField") or {}).get("options") or {}
    if any(name in options for name, target in lane_migration.UPGRADE_LANES.items() if name != target):
        print(
            json.dumps(
                {
                    "laneMigration": lane_migration.UPGRADE_LANES,
                    "configuration": "add current keys alongside earlier keys, with identical option ids",
                    "sharedMigration": "deferred: after merge, new-release close previews board and all records, "
                    "including this upgrade; human go required",
                }
            )
        )
    return updated


def migrate_tier_config(text: str) -> str:
    from delivery.contract import canonical_profiles, canonical_tier

    config = json.loads(text)
    try:
        profiles = canonical_profiles(config.get("executionProfiles"))
    except ValueError as error:
        raise InstallError(str(error)) from error
    if profiles == config.get("executionProfiles"):
        return text
    entries = config["executionProfiles"]["tiers"]
    print(
        json.dumps(
            {
                "tierMigration": {name: canonical_tier(name) for name in entries if canonical_tier(name) != name},
                "removeStoredEffort": [name for name, tier in entries.items() if "effort" in tier],
            }
        )
    )
    config["executionProfiles"] = profiles
    return json.dumps(config, indent=2) + "\n"


def migrate_project_tiers(config: dict[str, Any], *, apply: bool) -> None:
    from delivery import github_setup

    try:
        github_setup.migrate_project_tiers(config, apply=apply)
    except github_setup.SetupError as error:
        raise InstallError(f"Project Tier migration: {error}") from error


def templates_of(root: Path) -> Path:
    """The templates setup seeds from: those installed in the checkout (`.github/skills/splice-cli/templates/`), or
    this source tree's own when SPLICE checks its own source. Nothing is read from SPLICE's repository."""
    if splice_common.own_source(root):
        return TEMPLATES
    templates = root / TEMPLATES_PATH
    if not (templates / CONFIG).is_file():
        raise InstallError(f"{TEMPLATES_PATH} is missing: splice.py upgrade <pin> --apply restores SPLICE's files")
    return templates


def record_keys(
    root: Path,
    config: dict[str, Any],
    *,
    status_prefix: str | None,
    issue_binding_key: str | None,
    infer: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Resolve explicit or observed keys, using defaults only when no candidates are observed."""
    from delivery.github_setup import SetupError, gh

    delivery = dict(config.get("delivery") or {})
    prefix = status_prefix if status_prefix is not None else None if infer else delivery.get("statusPrefix")
    binding = issue_binding_key if issue_binding_key is not None else None if infer else config.get("issueBindingKey")
    candidates: dict[str, set[str]] = {"delivery.statusPrefix": set(), "issueBindingKey": set()}
    if prefix is None:
        try:
            pulls = gh("pr", "list", "--state", "all", "--limit", "100", "--json", "headRefOid", cwd=root)
            for sha in dict.fromkeys(pull["headRefOid"] for pull in pulls):
                repo = splice_common.repository(root)
                for page in gh("api", f"repos/{repo}/commits/{sha}/statuses?per_page=100", "--paginate", "--slurp"):
                    for status in page:
                        if match := re.fullmatch(r"(.+)/(queue|slot|premerge)", status["context"]):
                            candidates["delivery.statusPrefix"].add(match[1])
        except SetupError as error:
            raise InstallError(f"cannot inspect existing status prefixes: {error}") from error
        if len(candidates["delivery.statusPrefix"]) == 1:
            prefix = next(iter(candidates["delivery.statusPrefix"]))
        elif not candidates["delivery.statusPrefix"]:
            prefix = splice_common.DEFAULTS["delivery"]["statusPrefix"]
    if binding is None:
        for line in git(root, "config", "--get-regexp", r"^branch\..*\.", check=False).splitlines():
            key, _, value = line.partition(" ")
            if re.fullmatch(r"[1-9]\d*", value):
                candidates["issueBindingKey"].add(key.rsplit(".", 1)[-1])
        if len(candidates["issueBindingKey"]) == 1:
            binding = next(iter(candidates["issueBindingKey"]))
        elif not candidates["issueBindingKey"]:
            binding = splice_common.DEFAULTS["issueBindingKey"]
    if prefix is not None and (not isinstance(prefix, str) or not prefix.strip("/") or prefix != prefix.strip()):
        raise InstallError("--status-prefix must be a nonempty commit status prefix")
    if binding is not None and (not isinstance(binding, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", binding)):
        raise InstallError("--issue-binding-key must be a Git configuration variable name")
    unresolved = []
    for key, value, option in (
        ("delivery.statusPrefix", prefix.rstrip("/") if prefix is not None else None, "--status-prefix"),
        ("issueBindingKey", binding, "--issue-binding-key"),
    ):
        print(
            json.dumps(
                {
                    "recordKey": key,
                    "proposed": value,
                    "candidates": sorted(candidates[key]),
                    "applied": False,
                    **(
                        {"question": f"Which {key} should be retained? Rerun with {option}=VALUE."}
                        if value is None
                        else {}
                    ),
                }
            )
        )
        if value is None:
            unresolved.append(key)
        if key == "delivery.statusPrefix":
            delivery.pop("statusPrefix", None)
            if value is not None:
                delivery["statusPrefix"] = value
        else:
            config.pop("issueBindingKey", None)
            if value is not None:
                config["issueBindingKey"] = value
    config["delivery"] = delivery
    return config, unresolved


def setup(
    target: Path,
    *,
    apply: bool,
    test_command: str | None = None,
    status_prefix: str | None = None,
    issue_binding_key: str | None = None,
) -> int:
    """Seed the project-owned files from the installed templates during installation or an ordinary repair."""
    root = check_target(target)
    config = existing_config(root)
    if not config.get(PIN):
        raise InstallError("SPLICE is not installed here: run /splice-init first")
    updated, unresolved = record_keys(
        root, json.loads(json.dumps(config)), status_prefix=status_prefix, issue_binding_key=issue_binding_key
    )
    updated = json.loads(migrate_tier_config(json.dumps(updated)))
    if apply and unresolved:
        raise InstallError(f"resolve record keys before --apply: {', '.join(unresolved)}")
    templates = templates_of(root)
    values = config_values(root, branch=None, test_command=test_command, profiles=None)
    values.update(SPLICE_VERSION=str(config[PIN]), SPLICE_COMMIT=str(config.get(COMMIT) or ""))
    actions = setup_actions(root, templates, values)
    if updated != config:
        actions.append(
            {
                "path": str(CONFIG),
                "kind": "config",
                "action": "update",
                "content": json.dumps(updated, indent=2) + "\n",
                "note": "approved record keys and canonical tiers without stored effort",
            }
        )
    actions += [
        {
            "path": asset["path"],
            "kind": "adoption",
            "action": "keep",
            "note": f"{asset['responsibility']}: {asset['guidance']}",
        }
        for asset in competing_assets(root)
    ]
    migrate_project_tiers(config, apply=apply)
    if apply:
        apply_files(root, actions)
    report(
        actions,
        apply,
        {
            "spliceVersion": values["SPLICE_VERSION"],
            "tests": values["TEST_KIND"],
            "testCommand": json.loads(values["TEST_COMMAND"]),
        },
    )
    return 0


def upgrade(target: Path, version: str, *, apply: bool) -> int:
    """Move this checkout to SPLICE `version`, a release or a preview release: run that release's install on it,
    fetched from its tag. The one command that runs another release; every other command keeps running the default
    branch's SPLICE."""
    preview = splice_common.PREVIEW_VERSION.fullmatch(version)
    if not splice_common.RELEASE_VERSION.fullmatch(version) and preview is None:
        raise InstallError(
            f"SPLICE installs only releases and preview releases: {version!r} is neither <major>.<minor>.<patch> nor "
            "<major>.<minor>.<patch>-preview.<n> (no branch, commit or other tag)"
        )
    root = check_target(target)
    with release.release_checkout(version) as (source, sha):
        entry = source / splice_common.KIT / release.ENTRY_PATH
        command = [sys.executable, str(entry), "install", "--target", str(root), "--commit", sha]
        if preview is not None:
            command += ["--version", version]
        environment = {key: value for key, value in os.environ.items() if key != splice_common.DISPATCHED}
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run([*command, *(["--apply"] if apply else [])], env=environment, timeout=600, check=False)
    return result.returncode


def runner_setting(config: dict[str, Any]) -> str | list[str]:
    """The configured runner (`ci.runsOn`): a label or a list of labels; ubuntu-latest by default."""
    value = (config.get("ci") or {}).get("runsOn", "ubuntu-latest")
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, list) and value and all(isinstance(label, str) and label for label in value):
        return list(value)
    raise InstallError('ci.runsOn must be a runner label or a list of labels, such as ["self-hosted", "linux"]')


def runner_input(runner: str | list[str]) -> str:
    """The `runs-on` input value of a call of SPLICE's reusable workflows, as a YAML scalar."""
    return json.dumps(runner) if isinstance(runner, str) else "'" + json.dumps(runner) + "'"


def runner_problems(root: Path, runner: str | list[str]) -> list[str]:
    """Calls of SPLICE's reusable workflows whose `runs-on` input is not the configured runner."""
    from delivery import plan

    problems = []
    for path in workflow_files(root):
        text = read(path)
        jobs = plan._blocks(plan._blocks(text.splitlines(), 0).get("jobs", [])[1:], 2)
        for job, body in jobs.items():
            joined = "\n".join(body)
            if not splice_calls(joined):
                continue
            match = re.search(r"(?m)^ {6}runs-on:\s*(.+?)\s*$", joined)
            raw = match.group(1).strip().strip("'\"") if match else "ubuntu-latest"
            try:
                value: object = json.loads(raw) if raw.startswith("[") else raw
            except ValueError:
                value = raw
            if value != runner:
                problems.append(f"{path.name} job {job} runs on {raw}")
    return problems


def test_plan_status(root: Path, config: dict[str, Any], pr_workflow: str) -> tuple[bool, str]:
    """The test plan (ci.suites with their stages): valid, at least one suite run locally before proof, every job the
    gate depends on in a suite, and every narrowing command present. `splice.py plan --propose` drafts one."""
    from delivery import plan
    from delivery.ci import CiConfig

    if not (config.get("ci") or {}).get("suites"):
        return False, "ci.suites is missing: declare the test plan (splice.py plan --propose drafts one)"
    try:
        ci = CiConfig(splice_common.merged_config(config))
    except (splice_common.BlockedError, KeyError, TypeError, ValueError) as error:
        return False, f"invalid: {error}"
    problems = []
    if not ci.local_suites:
        problems.append("no suite runs locally: give the suites a Lead runs before proof a local stage and command")
    gate = calling_job(pr_workflow, "splice-gate.yml")
    if gate is not None:
        jobs = plan._blocks(plan._blocks(pr_workflow.splitlines(), 0).get("jobs", [])[1:], 2)
        stray = sorted(set(plan._list(jobs.get(gate, []), "needs")) - set(ci.all_jobs))
        if stray:
            problems.append(f"gate jobs in no suite: {', '.join(stray)}")
    problems += plan.narrow_problems(ci, root)
    if problems:
        return False, "; ".join(problems) + " (splice.py plan --propose drafts a plan from your workflows)"
    stages = {stage: [n for n, s in ci.plan.items() if stage in s.stages] for stage in ("local", "pr", "full")}
    return True, "; ".join(f"{stage}: {', '.join(names) or 'none'}" for stage, names in stages.items())


def wiring_checks(root: Path, config: dict[str, Any], pr_workflow: str) -> list[tuple[str, bool, str]]:
    """How the PR Merge workflow wires the test plan: gate-needs, scope-control, candidate-checkout and
    plan-references (see delivery.wiring)."""
    from delivery import wiring
    from delivery.ci import CiConfig

    names = ("gate-needs", "scope-control", "candidate-checkout", "plan-references")
    try:
        ci = CiConfig(splice_common.merged_config(config))
    except (splice_common.BlockedError, KeyError, TypeError, ValueError):
        return [(name, False, "needs a valid test plan first (see test-plan)") for name in names]
    return [
        ("gate-needs", *wiring.gate_needs(ci, pr_workflow)),
        ("scope-control", *wiring.scope_control(ci, pr_workflow)),
        ("candidate-checkout", *wiring.candidate_checkout(ci, pr_workflow)),
        ("plan-references", *wiring.plan_references(ci, pr_workflow, root)),
    ]


def required_check_status(root: Path, config: dict[str, Any]) -> tuple[bool, str]:
    """The default branch requires exactly ci.gateJob, read from its active rulesets and classic protection."""
    from delivery import wiring

    view = wiring.gh_json("repo", "view", "--json", "nameWithOwner", cwd=root)
    if not isinstance(view, dict):
        return False, "the repository is unreadable through gh"
    gate = str((config.get("ci") or {}).get("gateJob") or splice_common.DEFAULTS["ci"]["gateJob"])
    branch = str(config.get("defaultBranch") or splice_common.DEFAULTS["defaultBranch"])
    return wiring.required_check(gate, wiring.required_checks(view["nameWithOwner"], branch, cwd=root))


def cleanup_status(root: Path, config: dict[str, Any]) -> tuple[bool, str]:
    """The optional project cleanup command the sweep runs for each done issue: when named, its program exists."""
    command = (config.get("cleanup") or {}).get("command")
    if command is None:
        return True, "no project cleanup command (optional)"
    if not isinstance(command, str) or not command.strip():
        return False, "cleanup.command must be a shell command or null"
    program = shlex.split(command)[0]
    found = (root / program).exists() if "/" in program else shutil.which(program) is not None
    return (True, f"runs `{command} <issue> <worktree> <branch>`") if found else (False, f"`{program}` not found")


def pin_status(root: Path, config: dict[str, Any]) -> tuple[bool, str]:
    """The pin (spliceVersion and spliceCommit) and this SPLICE against the default branch's: a repository runs one
    SPLICE (K1). A checkout moving the pin (an upgrade) is told apart without judging its pin's form, which only the
    target release's own checks decide (`upgrade-release`)."""
    pin, commit = config.get(PIN), config.get(COMMIT)
    default_config, branch = splice_common.default_config(root, config)
    default = (default_config or {}).get(PIN)
    if splice_common.moves_pin(config, default_config):
        if isinstance(pin, str) and isinstance(default, str):
            if splice_common.version_key(pin) < splice_common.version_key(default):
                problem = splice_common.pin_skew(pin, pin, default=default, branch=branch)
                if problem:
                    return False, problem
        return (
            False,
            f"this worktree pins SPLICE {pin} ({str(commit)[:12]}) but {branch} pins {default}: the worktree's target "
            "release is expected until the upgrade merges",
        )
    if not isinstance(pin, str) or not (
        splice_common.RELEASE_VERSION.fullmatch(pin) or splice_common.PREVIEW_VERSION.fullmatch(pin)
    ):
        return False, f"{CONFIG} pins no SPLICE release or preview release: install with /splice-init"
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return (
            False,
            f"{CONFIG} pins SPLICE {pin} without its release commit (spliceCommit): run splice.py upgrade {pin}",
        )
    running = splice_common.running_version(pin, default)
    problem = splice_common.pin_skew(pin, running, default=default, branch=branch)
    if problem:
        return False, problem
    return True, f"SPLICE {pin} at {commit[:12]}"


def upgrade_release_status(root: Path, config: dict[str, Any]) -> tuple[bool, str]:
    """An upgrade worktree's SPLICE-owned files, pin and workflow calls, decided by the target release's own
    `install --check`, run from the release `lead proof` or `lead queue` fetched, verified and kept. Fetches nothing."""
    pin, commit = config.get(PIN), config.get(COMMIT)
    kept = release.kept_release(root, commit)
    if kept is None:
        return (
            False,
            f"SPLICE {pin} at {str(commit)[:12]} is not verified yet: the upgrade Lead's lead proof (or lead queue) "
            "fetches and verifies it",
        )
    passed, lines = release.install_check(kept, root, str(commit))
    if passed:
        return True, f"SPLICE {pin}'s own checks pass: {', '.join(str(line.get('check')) for line in lines)}"
    return False, f"SPLICE {pin}'s own checks fail: {'; '.join(release.failing(lines))}"


def splice_files_status(root: Path, config: dict[str, Any]) -> tuple[bool, str]:
    """The SPLICE-owned files equal the default branch's, byte for byte, read with Git (never fetched from SPLICE's
    repository), in a checkout keeping the default branch's pin."""
    pin, commit = config.get(PIN), config.get(COMMIT)
    if not isinstance(pin, str) or not isinstance(commit, str):
        return False, "needs the pin first (see version-pin)"
    branch = str(config.get("defaultBranch") or splice_common.DEFAULTS["defaultBranch"])
    reference = f"origin/{branch}"
    if not git(root, "rev-parse", "--verify", "--quiet", f"{reference}^{{commit}}", check=False):
        return False, f"cannot read {reference}: fetch {branch} and rerun doctor"
    default = splice_kit.tree_config(root, reference)
    if default is None or not default.get(PIN):
        return (
            True,
            f"{reference} holds no SPLICE yet: the setup pull request installs it; afterwards SPLICE's files are "
            f"compared with {branch}'s",
        )
    try:
        problems = splice_kit.compare(splice_kit.tree_owned_files(root, reference), splice_kit.owned_files(root))
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return False, f"cannot compare with {reference}: {error}"
    if problems:
        shown = ", ".join(problems[:8]) + (f" and {len(problems) - 8} more" if len(problems) > 8 else "")
        return False, f"not SPLICE {pin}'s files: {shown}; run splice.py upgrade {pin} --apply to restore them"
    return True, f"SPLICE {pin}'s files, byte for byte"


def git_hook(root: Path) -> tuple[bool, str]:
    """Write or refresh this clone's post-checkout hook (it runs the primary checkout's splice.py); (ok, detail)."""
    hooks = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
    hook, chained = hooks / "post-checkout", hooks / "post-checkout.pre-splice"
    legacy = hooks / "post-checkout.legacy"
    wanted = hook_wrapper()
    current = read(hook)
    chained_exists = chained.exists() or chained.is_symlink()
    repaired = HOOK_MARKER in current and legacy.exists() and not chained_exists
    if repaired:
        shutil.move(legacy, chained)
    if current == wanted and not repaired:
        return True, "current"
    preserved = None
    if (hook.exists() or hook.is_symlink()) and HOOK_MARKER not in current:
        competing = cleanup_hook(root)
        if chained_exists:
            return False, f"{hook} and {chained} both exist; preserve both and chain them by hand, then rerun doctor"
        shutil.move(hook, chained)
        if competing is not None:
            preserved = f"; existing worktree sweep preserved at {chained}, running before SPLICE's hook"
    state = "refreshed" if HOOK_MARKER in current else "written"
    hooks.mkdir(parents=True, exist_ok=True)
    hook.write_text(wanted, encoding="utf-8")
    hook.chmod(0o755)
    return True, state + (preserved or "")


def doctor(target: Path) -> int:
    """Readiness report for a SPLICE repository; it writes only this clone's (uncommitted) post-checkout hook."""
    root = check_target(target)
    checks: list[tuple[str, bool, str]] = []
    warnings: set[str] = set()
    assets = competing_assets(root)
    if assets:
        checks.append(
            (
                "competing-delivery-assets",
                True,
                "; ".join(f"{asset['path']}: {asset['responsibility']}; {asset['guidance']}" for asset in assets),
            )
        )
    if not (root / CONFIG).is_file():
        auth = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=30, check=False)
        checks.append(("installed", False, f"SPLICE is not installed: no {CONFIG}; run /splice-init"))
        checks.append(
            ("gh-auth", auth.returncode == 0, "authenticated" if auth.returncode == 0 else "run gh auth login")
        )
        for name, passed, detail in checks:
            print(json.dumps({"check": name, "ok": passed, "detail": detail}))
        return 1
    config: dict[str, Any] = {}
    try:
        config = json.loads((root / CONFIG).read_text(encoding="utf-8"))
        checks.append(("config", config.get("schemaVersion") == 1, str(CONFIG)))
    except (OSError, ValueError) as error:
        checks.append(("config", False, f"unreadable: {error}"))
    pin = config.get(PIN)
    problem = splice_common.platform_problem()
    checks.append(("platform", problem is None, problem or "supported"))
    checks.append(("version-pin", *pin_status(root, config)))
    calling = [
        path
        for path in workflow_files(root)
        if not splice_common.owned(path.relative_to(root).as_posix()) and splice_calls(read(path))
    ]
    remote = splice_kit.remote_calls(root)
    if splice_common.moves_pin(config, splice_common.default_config(root, config)[0]):
        # An upgrade not merged yet: only its target release's own checks judge SPLICE's files and workflow calls.
        checks.append(("upgrade-release", *upgrade_release_status(root, config)))
    elif not calling:
        checks.append(("splice-files", *splice_files_status(root, config)))
        checks.append(
            ("workflow-calls", False, "no workflow calls SPLICE's installed reusable workflows (.github/workflows/)")
        )
    else:
        checks.append(("splice-files", *splice_files_status(root, config)))
        checks.append(
            (
                "workflow-calls",
                not remote,
                "every call of SPLICE's reusable workflows is local (./.github/workflows/splice-*.yml)"
                if not remote
                else f"not the installed workflows: {'; '.join(remote)}; splice.py upgrade {pin} --apply makes "
                "them local",
            )
        )
    legacy = legacy_paths(root)
    checks.append(
        (
            "legacy-layout",
            not legacy,
            "no earlier SPLICE layout left"
            if not legacy
            else f"left by an earlier SPLICE: {', '.join(legacy)}; splice.py upgrade {pin} --apply migrates them",
        )
    )
    ci = root / str((config.get("ci") or {}).get("workflow") or PR_MERGE)
    problems = ci_problems(read(ci), config) if ci.is_file() else ["the whole workflow"]
    checks.append(("pr-workflow", not problems, "compatible" if not problems else f"lacks {'; '.join(problems)}"))
    full = root / str((config.get("ci") or {}).get("fullWorkflow") or PREVIEW_RELEASE)
    problems = full_problems(read(full)) if full.is_file() else ["the whole workflow"]
    checks.append(
        ("preview-release-workflow", not problems, "compatible" if not problems else f"lacks {'; '.join(problems)}")
    )
    try:
        runner = runner_setting(config)
        stray = runner_problems(root, runner)
        checks.append(
            (
                "workflow-runners",
                not stray,
                f"SPLICE jobs run on {json.dumps(runner)}"
                if not stray
                else f"not the configured runner {json.dumps(runner)} (ci.runsOn): {', '.join(stray)}",
            )
        )
    except InstallError as error:
        checks.append(("workflow-runners", False, str(error)))
    checks.append(("test-plan", *test_plan_status(root, config, read(ci))))
    checks += wiring_checks(root, config, read(ci))
    checks.append(("cleanup", *cleanup_status(root, config)))
    authors = (config.get("delivery") or {}).get("trustedAuthors") or []
    checks.append(
        (
            "trusted-authors",
            bool(authors),
            ", ".join(authors) if authors else "delivery.trustedAuthors is empty: add the gh logins that run the CLIs",
        )
    )
    from delivery.contract import tiers as configured_tiers

    tier_error = None
    try:
        known = configured_tiers(config.get("executionProfiles"))
    except ValueError as error:
        tier_error = str(error)
        known = {}
    tiers = {name: {"model": tier.model} for name, tier in (known or {}).items()}
    if tier_error:
        checks.append(("tiers", False, tier_error))
    elif not tiers:
        checks.append(("tiers", True, "default tiers: routine 25-200, standard 150-800, critical 250-3500 AI credits"))
    elif "critical" in tiers:
        checks.append(("tiers", True, ", ".join(tiers)))
    else:
        checks.append(
            ("tiers", False, "executionProfiles.tiers has no `critical`: every hitl- contract is Tier critical")
        )
    print(
        json.dumps(
            {
                "recommendation": "execution-profiles",
                "enabled": bool(tiers),
                "detail": ", ".join(f"{name}: {tier.get('model')}" for name, tier in tiers.items())
                if tiers
                else "off: no model per tier (Tier and Budget still apply); rerun install with --execution-profiles",
            }
        )
    )
    missing = [str(path) for path in UPKEEP if not (root / path).is_file()]
    checks.append(
        ("dependency-upkeep", not missing, "dashboard seeded" if not missing else f"missing {', '.join(missing)}")
    )
    spec_root = spec_settings(root)[0]
    gaps = [
        str(Path(spec_root) / path.relative_to("docs"))
        for path in SPEC_INDEXES
        if not (root / spec_root / path.relative_to("docs")).is_file()
    ]
    if not calls(read(ci), "splice-specs.yml"):
        gaps.append(f"the Spec check job in {ci.relative_to(root)}")
    checks.append(("specs", not gaps, "indexes and Spec check present" if not gaps else f"missing {', '.join(gaps)}"))
    project = config.get("project")
    has_project = isinstance(project, dict) and bool(project.get("id")) and "statusField" in project
    checks.append(("git-hook", *git_hook(root)))
    auth = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=30, check=False)
    checks.append(("gh-auth", auth.returncode == 0, "authenticated" if auth.returncode == 0 else "run gh auth login"))
    if auth.returncode == 0:
        labels = subprocess.run(
            ["gh", "label", "list", "--limit", "200", "--json", "name"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        configured = config.get("labels") or {}
        wanted = {configured.get(key, default) for key, default in DEFAULT_LABELS.items()}
        present = {label["name"] for label in json.loads(labels.stdout or "[]")} if labels.returncode == 0 else set()
        absent = sorted(wanted - present)
        checks.append(("labels", not absent, "present" if not absent else f"missing: {', '.join(absent)}"))
        from delivery.wiring import RulesetPlanUnavailable

        try:
            checks.append(("required-check", *required_check_status(root, config)))
        except RulesetPlanUnavailable as error:
            checks.append(("required-check", True, str(error)))
            warnings.add("required-check")
        from delivery.github_setup import auto_add_subissues_guidance, project_status, usage_field_status

        checks.append(("project", *project_status(config)))
        checks.append(("usage-fields", *usage_field_status(config)))
        if has_project:
            guidance = auto_add_subissues_guidance(project)
            if guidance is not None:
                print(json.dumps(guidance))
            checks.append(("contract-intake", *contract_intake_status(root, config)))
        if splice_common.splice_source(root):
            from delivery.github_setup import SetupError, release_tag_status, repo_of

            try:
                checks.append(("release-tags", *release_tag_status(root, repo_of(root))))
            except SetupError as error:
                checks.append(("release-tags", False, f"unreadable: {error}"))
    else:
        checks.append(("project", False, "GitHub authentication required to verify the Project and Status board"))
    for name, passed, detail in checks:
        record = {"check": name, "ok": passed, "detail": detail}
        if name in warnings:
            record["warning"] = True
        print(json.dumps(record))
    return 0 if all(passed for _, passed, _ in checks) else 1


def contract_intake_status(root: Path, config: dict[str, Any]) -> tuple[bool, str]:
    from delivery.github import GhClient, Settings, UnavailableError
    from delivery.lifecycle import unboarded_contracts

    try:
        client = GhClient(Settings.from_config(config, splice_common.repository(root)))
        missing = unboarded_contracts(client)
    except (UnavailableError, splice_common.BlockedError) as error:
        return False, f"unreadable: {error}"
    if missing:
        return False, "; ".join(f"#{item['number']}: run {item['command']}" for item in missing)
    return True, "every open contract has a delivery Project item"


def install_main(argv: list[str] | None = None) -> int:
    """`splice.py install`: run as a fetched SPLICE release (by /splice-init and `splice.py upgrade`), write its SPLICE
    files, reusable workflows included, and pin into a checkout, make remote SPLICE workflow calls local and migrate an
    earlier layout."""
    parser = argparse.ArgumentParser(prog="splice.py install", description=install_main.__doc__)
    parser.add_argument("--target", type=Path, default=Path.cwd())
    parser.add_argument("--commit", required=True, help="This release's commit, which the pin records")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Write the changes (default: preview)")
    mode.add_argument(
        "--check", action="store_true", help="Write nothing: check the checkout is what --apply writes for --commit"
    )
    parser.add_argument("--version", help="The pin: this release's version (default) or a preview release of it")
    parser.add_argument("--default-branch")
    parser.add_argument("--test-command")
    parser.add_argument("--status-prefix", help="Approved delivery.statusPrefix")
    parser.add_argument("--issue-binding-key", help="Approved branch-binding Git configuration key")
    parser.add_argument(
        "--execution-profiles",
        metavar="routine=MODEL,standard=MODEL,critical=MODEL",
        help="Recommended: each contract Tier runs on its own model (Tier and Budget apply either way)",
    )
    args = parser.parse_args(argv)
    try:
        if args.check:
            return check(args.target, commit=args.commit)
        return install(
            args.target,
            apply=args.apply,
            commit=args.commit,
            branch=args.default_branch,
            test_command=args.test_command,
            profiles_spec=args.execution_profiles,
            status_prefix=args.status_prefix,
            issue_binding_key=args.issue_binding_key,
            version=args.version,
        )
    except (InstallError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}))
        return 2


def setup_main(argv: list[str] | None = None) -> int:
    """`splice.py setup`: seed the project-owned files (thin workflows, spec and research indexes, PR template and
    dependency upkeep) from the installed templates; existing files are kept, with notes."""
    parser = argparse.ArgumentParser(prog="splice.py setup", description=setup_main.__doc__)
    parser.add_argument("--target", type=Path, default=Path.cwd())
    parser.add_argument("--apply", action="store_true", help="Write the changes (default: preview)")
    parser.add_argument("--test-command")
    parser.add_argument("--status-prefix", help="Approved delivery.statusPrefix")
    parser.add_argument("--issue-binding-key", help="Approved branch-binding Git configuration key")
    args = parser.parse_args(argv)
    try:
        return setup(
            args.target,
            apply=args.apply,
            test_command=args.test_command,
            status_prefix=args.status_prefix,
            issue_binding_key=args.issue_binding_key,
        )
    except (InstallError, splice_common.BlockedError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}))
        return 2


def upgrade_main(argv: list[str] | None = None) -> int:
    """`splice.py upgrade <version>`: move this checkout to another SPLICE release or preview release (an upgrade
    Lead's worktree): that release writes its SPLICE files, reusable workflows included, and pin. Previews unless
    --apply."""
    parser = argparse.ArgumentParser(prog="splice.py upgrade", description=upgrade_main.__doc__)
    parser.add_argument("version", help="A release X.Y.Z or a preview release X.Y.Z-preview.N")
    parser.add_argument("--target", type=Path, default=Path.cwd())
    parser.add_argument("--apply", action="store_true", help="Write the changes (default: preview)")
    args = parser.parse_args(argv)
    try:
        return upgrade(args.target, args.version, apply=args.apply)
    except (InstallError, splice_common.BlockedError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}))
        return 2


def doctor_main(argv: list[str] | None = None) -> int:
    """`splice.py doctor`: one JSON line per readiness check; exit 1 when any fails. Writes only this clone's hook."""
    parser = argparse.ArgumentParser(prog="splice.py doctor", description=doctor_main.__doc__)
    parser.add_argument("--target", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        return doctor(args.target)
    except (InstallError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}))
        return 2
