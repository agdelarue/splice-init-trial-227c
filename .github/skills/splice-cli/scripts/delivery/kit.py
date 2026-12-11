"""SPLICE-owned files: what a release installs into a repository, compared byte for byte.

A release's `kit/.github/` tree is exactly the SPLICE-owned files of a repository pinning it: every skill
(`.github/skills/splice-*`, with all SPLICE code and the seed templates in splice-cli), the reusable workflows
`.github/workflows/splice-*.yml`, the Factory Assistant agent, the always-on instructions and the contract form. Install
writes them, upgrade replaces them (deleting stale ones), and the repository's thin workflows call the installed
reusable workflows locally. Doctor compares them with the default branch's, the CI scope job with the pull request's
base, premerge with the default branch, and an upgrade Lead's proof with the release its pin names: only an upgrade
changes them.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import tarfile
from pathlib import Path

from delivery.common import COMMIT_KEY, CONFIG_PATH, PIN_KEY, owned

GITHUB = ".github"
WORKFLOWS = ".github/workflows"
# Folders whose `splice*` entries SPLICE owns (directories for skills, files for the rest).
OWNED_FOLDERS = (".github/skills", ".github/agents", ".github/instructions", ".github/ISSUE_TEMPLATE", WORKFLOWS)
# A `uses:` calling one of SPLICE's reusable workflows: local (`./.github/workflows/splice-<name>.yml`) or remote
# (`<owner>/<repo>/.github/workflows/splice-<name>.yml@<ref>`, before SPLICE's workflows were installed).
CALL = re.compile(
    r"""(?m)^(?P<lead>[ \t]*(?:-[ \t]+)?uses:[ \t]*["']?)"""
    r"""(?:(?P<repo>[\w.-]+/[\w.-]+)/|\./)\.github/workflows/(?P<file>splice-[\w.-]+\.ya?ml)(?:@(?P<ref>[\w./-]+))?"""
)


def _ignored(path: Path) -> bool:
    return "__pycache__" in path.parts or path.suffix == ".pyc"


def _walk(base: Path, folder: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    if folder.is_file():
        return {folder.relative_to(base).as_posix(): folder.read_bytes()}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and not _ignored(path.relative_to(base)):
            files[path.relative_to(base).as_posix()] = path.read_bytes()
    return files


def kit_files(kit: Path) -> dict[str, bytes]:
    """A kit's SPLICE-owned files, keyed by their repository path (`.github/...`)."""
    files = _walk(kit, kit / GITHUB) if (kit / GITHUB).is_dir() else {}
    stray = sorted(path for path in files if not owned(path))
    if stray:
        raise ValueError(f"the kit holds files outside SPLICE's owned paths: {', '.join(stray)}")
    return files


def owned_files(root: Path) -> dict[str, bytes]:
    """The SPLICE-owned files a checkout holds, keyed by repository path."""
    files: dict[str, bytes] = {}
    for name in OWNED_FOLDERS:
        folder = root / name
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir()):
            relative = entry.relative_to(root).as_posix()
            if owned(relative):
                files.update(_walk(root, entry))
    return files


def compare(wanted: dict[str, bytes], present: dict[str, bytes]) -> list[str]:
    """How `present` SPLICE-owned files differ from `wanted`: missing, differing and stale paths."""
    problems = [f"missing {path}" for path in sorted(set(wanted) - set(present))]
    problems += [f"differs {path}" for path in sorted(set(wanted) & set(present)) if wanted[path] != present[path]]
    problems += [f"stale {path}" for path in sorted(set(present) - set(wanted))]
    return problems


def differences(root: Path, kit: Path) -> list[str]:
    """How a checkout's SPLICE-owned files differ from a kit's: missing, differing and stale paths."""
    return compare(kit_files(kit), owned_files(root))


def splice_calls(text: str) -> list[re.Match[str]]:
    """Every call of SPLICE's reusable workflows in a workflow's text, local or remote."""
    return list(CALL.finditer(text))


def calling_job(text: str, position: int) -> str:
    """The id of the job whose body holds `position`, from the job keys preceding it."""
    jobs = re.findall(r"""(?m)^  ['"]?([\w-]+)['"]?\s*:""", text[:position])
    return jobs[-1] if jobs else "?"


def localized(text: str) -> tuple[str, list[dict[str, str]]]:
    """A workflow with every remote call of SPLICE's reusable workflows rewritten to the installed
    `./.github/workflows/splice-<name>.yml`, changing nothing else, and each rewrite (job, from, to)."""
    rewrites: list[dict[str, str]] = []

    def local(match: re.Match[str]) -> str:
        if match["repo"] is None:
            return match[0]
        new = f"./{WORKFLOWS}/{match['file']}"
        rewrites.append({"job": calling_job(text, match.start()), "from": match[0][len(match["lead"]) :], "to": new})
        return match["lead"] + new

    return CALL.sub(local, text), rewrites


def workflow_files(root: Path) -> list[Path]:
    folder = root / WORKFLOWS
    return sorted(path for path in folder.glob("*.y*ml") if path.is_file()) if folder.is_dir() else []


def remote_calls(root: Path) -> list[str]:
    """Calls of SPLICE's reusable workflows naming a repository or a tag instead of the installed workflow."""
    found = []
    for path in workflow_files(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in splice_calls(text):
            if match["repo"] is not None or match["ref"] is not None:
                call = match[0][len(match["lead"]) :]
                found.append(f"{path.name} job {calling_job(text, match.start())} calls {call}")
    return found


def bytecode(paths: object) -> list[str]:
    """Committed Python bytecode under SPLICE's owned paths: Python may run it instead of SPLICE's code, and every
    comparison of SPLICE's files ignores bytecode, so it is refused wherever it appears."""
    return sorted(f"bytecode {path}" for path in paths if owned(str(path)) and _ignored(Path(str(path))))


def tracked_bytecode(root: Path) -> list[str]:
    listing = _git(root, "ls-files", "-z", "--", *OWNED_FOLDERS)
    return bytecode(path for path in listing.stdout.decode().split("\0") if path)


def remote_problems(root: Path) -> list[str]:
    return [f"remote call: {call}" for call in remote_calls(root)]


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=300, check=False)


def tree_owned_files(root: Path, ref: str) -> dict[str, bytes]:
    """The SPLICE-owned files a Git tree holds, keyed by repository path, read with Git."""
    listing = _git(root, "ls-tree", "-r", "--name-only", ref, "--", *OWNED_FOLDERS)
    paths = [line for line in listing.stdout.decode().splitlines() if owned(line) and not _ignored(Path(line))]
    if listing.returncode or not paths:
        return {}
    archive = _git(root, "archive", "--format=tar", ref, "--", *paths)
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as bundle:
        for member in bundle.getmembers():
            handle = bundle.extractfile(member) if member.isfile() else None
            if handle is not None:
                files[member.name] = handle.read()
    return files


def tree_config(root: Path, ref: str) -> dict[str, object] | None:
    """The SPLICE configuration a Git tree holds, or None when it is unreadable."""
    shown = _git(root, "show", f"{ref}:{CONFIG_PATH.as_posix()}")
    try:
        data = json.loads(shown.stdout) if shown.returncode == 0 else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def pin_of(config: dict[str, object] | None) -> tuple[object, object]:
    return (None, None) if config is None else (config.get(PIN_KEY), config.get(COMMIT_KEY))


def local_problems(root: Path) -> list[str]:
    """`lead proof` and `lead queue`'s check: how this worktree's SPLICE differs from the release its pin names. When
    the pin equals the default branch's, that branch's SPLICE files are the reference, read with Git, and every call of
    SPLICE's reusable workflows must be local. When the worktree moves the pin (an upgrade), its pin is taken as text
    and the target release decides: fetched at its tag, verified against `spliceCommit`, kept for doctor, and its own
    `install --check` run on the worktree, never the worktree's installed copy or this release's rules. Raises
    BlockedError when the reference cannot be read."""
    from delivery import release
    from delivery.common import BlockedError, default_config, moves_pin

    try:
        config = json.loads((root / CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BlockedError(f"{CONFIG_PATH} is unreadable: {error}") from error
    if not isinstance(config, dict):
        raise BlockedError(f"{CONFIG_PATH} is not a JSON object")
    pin, commit = pin_of(config)
    default, branch = default_config(root, config)
    if not moves_pin(config, default):
        return (
            compare(tree_owned_files(root, f"origin/{branch}"), owned_files(root))
            + tracked_bytecode(root)
            + remote_problems(root)
        )
    if not isinstance(pin, str) or not isinstance(commit, str):
        return [f"{CONFIG_PATH} pins no SPLICE release (spliceVersion and spliceCommit)"]
    with release.release_checkout(pin, commit) as (source, sha):
        release.keep_release(root, source, sha)
        _passed, lines = release.install_check(source, root, sha)
    return release.failing(lines)


def base_check(root: Path, base: str) -> dict[str, object]:
    """CI's check of a pull request's SPLICE against its base (`splice.py ci kit-check --base`). A head keeping the
    base's pin must hold the base's SPLICE-owned files, compared by the base's SPLICE. A head moving the pin (an
    upgrade) must only name, in its installed `version.json`, the release version of its pin, compared as text; its
    files, pin and workflow calls are left to the upgrade Lead's verification by the target release's own checks."""
    from delivery.common import BlockedError, manifest, moves_pin, release_version

    try:
        head = json.loads((root / CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BlockedError(f"{CONFIG_PATH} is unreadable: {error}") from error
    before = tree_config(root, base)
    if before is None:
        present = _git(root, "cat-file", "-e", f"{base}:{CONFIG_PATH.as_posix()}").returncode == 0
        if present or tree_owned_files(root, base):
            raise BlockedError(f"the base {base} holds no readable {CONFIG_PATH}")
        # The setup pull request installing SPLICE: its pin moves from none.
        before = {}
    if not moves_pin(head, before):
        problems = compare(tree_owned_files(root, base), owned_files(root)) + tracked_bytecode(root)
        if problems:
            shown = "; ".join(problems[:10]) + (f"; and {len(problems) - 10} more" if len(problems) > 10 else "")
            raise BlockedError(
                f"This pull request changes SPLICE's files, which equal the base's pinned release: {shown}. Move "
                "SPLICE only with `splice.py upgrade <version> --apply`, and contribute any other change to SPLICE "
                "itself (fix_owner: splice)"
            )
        return {"state": "passed", "files": len(owned_files(root))}
    installed, pin = manifest(root / ".github/skills/splice-cli").get("version"), head.get(PIN_KEY)
    if not isinstance(pin, str) or installed != release_version(pin):
        raise BlockedError(
            f"the installed SPLICE is {installed or 'missing'} but {CONFIG_PATH} pins {pin or 'nothing'}: "
            f"`splice.py upgrade {pin} --apply` installs that release's files with the pin, in one change"
        )
    if not before:
        return {"state": "passed", "install": pin, "detail": f"installs SPLICE {pin}, its files naming that release"}
    return {
        "state": "passed",
        "upgrade": {"from": before.get(PIN_KEY), "to": pin},
        "detail": f"the pin moves from {before.get(PIN_KEY)} to {pin}: the upgrade Lead's proof verifies it with that "
        "release's own checks",
    }
