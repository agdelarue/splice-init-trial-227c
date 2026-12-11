"""The repository's one SPLICE (K1), and fetching a SPLICE release by tag and commit (install and upgrade only).

A repository runs one SPLICE version, the pin on its default branch: SPLICE is installed in the repository itself
(`.github/skills/splice-cli/scripts/`), so each checkout holds the code of its commit. `splice.py` compares its own
version with the default branch's pin: equal runs; an older checkout refuses until pulled; a newer one (only an upgrade
Lead's worktree, after `splice.py upgrade`) runs the default branch's copy, extracted locally with git. Only `install`
(run as the fetched release by `/splice-init` and `splice.py upgrade`), `upgrade` and the upgrade Lead's `lead proof`
and `lead queue` ever fetch SPLICE.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from delivery import common
from delivery.common import (
    CONFIG_PATH,
    DISPATCHED,
    KIT,
    MANIFEST,
    SKILL_ROOT,
    BlockedError,
    manifest,
    own_source,
    pin_skew,
    release_version,
    running_version,
    version_key,
)

ENTRY_PATH = Path(".github/skills/splice-cli/scripts/splice.py")
# An optional Git source to fetch releases from instead of SPLICE's repository on GitHub (tests, mirrors).
SOURCE = "SPLICE_SOURCE"
# Commands that run as the copy invoked: `install` is run by /splice-init and `upgrade` as the fetched release, which
# is the version it installs.
UNPINNED_COMMANDS = frozenset({"install"})
RELEASE = common.RELEASE_VERSION
PREVIEW = common.PREVIEW_VERSION


def repository(skill_root: Path = SKILL_ROOT) -> str:
    """SPLICE's source repository (owner/name), from the release manifest."""
    url = str(manifest(skill_root).get("repository", ""))
    match = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?", url)
    if match is None:
        raise BlockedError(f"{MANIFEST} repository must be a https://github.com/owner/repo URL")
    return match[1]


def git(*args: str, cwd: Path | None = None, binary: bool = False) -> subprocess.CompletedProcess:  # type: ignore[type-arg]
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=not binary, timeout=300, check=False)


def checkout_root(directory: Path) -> Path | None:
    result = git("-C", str(directory), "rev-parse", "--show-toplevel")
    return Path(result.stdout.strip()) if result.returncode == 0 else None


def target_directory(arguments: list[str]) -> Path:
    """The checkout a command works on: its `--target`, else the current directory."""
    for index, argument in enumerate(arguments):
        if argument == "--target" and index + 1 < len(arguments):
            return Path(arguments[index + 1])
        if argument.startswith("--target="):
            return Path(argument.split("=", 1)[1])
    return Path.cwd()


def read_config(root: Path) -> dict[str, object] | None:
    try:
        data = json.loads((root / CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def default_engine(root: Path, branch: str, pin: str) -> Path:
    """The default branch's splice.py, extracted with git from origin/<branch> into the clone's Git directory (once per
    tree) and checked against the pin."""
    tree = git("-C", str(root), "rev-parse", f"origin/{branch}:{ENTRY_PATH.parents[1].as_posix()}")
    if tree.returncode:
        raise BlockedError(f"origin/{branch} holds no SPLICE ({ENTRY_PATH.parents[1]}): pull {branch} and retry")
    common = Path(git("-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
    folder = common / "splice" / "engines" / tree.stdout.strip()
    entry = folder / ENTRY_PATH
    if not entry.is_file():
        archive = git(
            "-C",
            str(root),
            "archive",
            "--format=tar",
            f"origin/{branch}",
            ENTRY_PATH.parents[1].as_posix(),
            binary=True,
        )
        if archive.returncode:
            raise BlockedError(f"Cannot extract SPLICE from origin/{branch}")
        folder.parent.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix=".extract-", dir=folder.parent))
        try:
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as bundle:
                bundle.extractall(scratch, filter="data")
            try:
                scratch.rename(folder)
            except OSError:
                if not entry.is_file():
                    raise
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    if manifest(entry.parents[1]).get("version") != release_version(pin):
        raise BlockedError(f"origin/{branch} pins SPLICE {pin} but holds another version's files: run splice.py doctor")
    return entry


def dispatch(command: str, arguments: list[str]) -> Path | None:
    """The splice.py that must run this command instead of this one (K1), or None to run here. Raises when this
    checkout's SPLICE is older than the default branch's pin."""
    if command in UNPINNED_COMMANDS or os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get(DISPATCHED):
        return None
    root = checkout_root(target_directory(arguments))
    if root is None or own_source(root):
        return None
    config = read_config(root)
    if config is None:
        return None
    default_config, branch = common.default_config(root, config)
    default = (default_config or {}).get(common.PIN_KEY)
    own = config.get(common.PIN_KEY)
    pin = default if isinstance(default, str) and default else own
    if not isinstance(pin, str) or not (RELEASE.fullmatch(pin) or PREVIEW.fullmatch(pin)):
        return None
    # The checkout's SPLICE: its own pin when this code holds that pin's release, so its form is never judged here.
    running = running_version(own)
    if running == pin and not common.moves_pin(config, default_config):
        return None
    if version_key(running) < version_key(pin):
        raise BlockedError(str(pin_skew(pin, running, default=pin, branch=branch)))
    return default_engine(root, branch, pin)


def hand_over(entry: Path, command: str, arguments: list[str]) -> None:
    """Replace this process with `entry` running the same command."""
    environment = {**os.environ, DISPATCHED: "1", "PYTHONDONTWRITEBYTECODE": "1"}
    os.execve(sys.executable, [sys.executable, str(entry), command, *arguments], environment)


def tag_commit(version: str, source: str) -> str:
    """The commit SPLICE's tag v<version> points to, peeled, from `source` (a Git URL)."""
    result = git("ls-remote", source, f"refs/tags/v{version}", f"refs/tags/v{version}^{{}}")
    refs = dict(reversed(line.split("\t", 1)) for line in result.stdout.splitlines() if "\t" in line)
    sha = refs.get(f"refs/tags/v{version}^{{}}") or refs.get(f"refs/tags/v{version}")
    if result.returncode:
        detail = (result.stderr or result.stdout).replace(source, "<splice>").strip().splitlines()[-1:] or [""]
        raise BlockedError(f"Cannot fetch SPLICE {version}: SPLICE's repository is unreachable ({detail[0]})")
    if not sha:
        raise BlockedError(f"SPLICE has no release tag v{version}")
    return sha


def source_url(repo: str) -> str:
    if os.environ.get(SOURCE):
        return os.environ[SOURCE]
    token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=30, check=False)
    if token.returncode == 0 and token.stdout.strip():
        return f"https://x-access-token:{token.stdout.strip()}@github.com/{repo}.git"
    return f"https://github.com/{repo}.git"


@contextmanager
def release_checkout(version: str, commit: str | None = None, *, repo: str | None = None) -> Iterator[tuple[Path, str]]:
    """(SPLICE `version`'s source tree, its commit), fetched from its tag `v<version>` into a temporary folder removed
    afterwards. `version` is taken as text, a release or a preview release: the tag must hold its release version
    (`<version>` for `v<version>` and `v<version>-preview.<n>`), and `commit` when given (a pin's spliceCommit)."""
    if not version or version.startswith("-") or any(char.isspace() or char in "~^:?*[\\" for char in version):
        raise BlockedError(f"SPLICE version {version!r} cannot name a tag")
    url = source_url(repo or repository())
    sha = tag_commit(version, url)
    if commit is not None and sha != commit:
        raise BlockedError(f"SPLICE's tag v{version} points to {sha}, not the pinned commit {commit}")
    scratch = Path(tempfile.mkdtemp(prefix="splice-release-"))
    try:
        clone = scratch / "release"
        result = git("clone", "--quiet", "--depth", "1", "--branch", f"v{version}", url, str(clone))
        if result.returncode:
            detail = (result.stderr or result.stdout).replace(url, "<splice>").strip().splitlines()[-1:] or [""]
            raise BlockedError(f"Cannot fetch SPLICE {version}: {detail[0]}")
        head = git("-C", str(clone), "rev-parse", "HEAD").stdout.strip()
        if head != sha:
            raise BlockedError(f"SPLICE's tag v{version} points to {head}, not {sha}")
        expected = release_version(version)
        if manifest(clone / KIT / ".github/skills/splice-cli").get("version") != expected:
            raise BlockedError(f"SPLICE's tag v{version} does not hold version {expected}")
        yield clone, sha
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def releases_folder(root: Path) -> Path:
    """Where `lead proof` and `lead queue` keep the releases they fetched and verified, for doctor (PIN-EQUAL-6)."""
    common_dir = git("-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    if not common_dir:
        raise BlockedError(f"{root} is not a Git checkout")
    return Path(common_dir) / "splice" / "releases"


def keep_release(root: Path, source: Path, commit: str) -> Path:
    """Keep a fetched and verified release's source tree at `<git-common-dir>/splice/releases/<commit>/`."""
    folder = releases_folder(root) / commit
    folder.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=".keep-", dir=folder.parent))
    try:
        shutil.copytree(source, scratch / "tree", ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        shutil.rmtree(folder, ignore_errors=True)
        (scratch / "tree").rename(folder)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return folder


def kept_release(root: Path, commit: object) -> Path | None:
    """The release kept for `commit` by a `lead proof` or `lead queue`, or None."""
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    folder = releases_folder(root) / commit
    return folder if (folder / KIT / ENTRY_PATH).is_file() else None


def install_check(source: Path, root: Path, commit: str) -> tuple[bool, list[dict[str, object]]]:
    """Run release `source`'s own `install --check` on the checkout `root` for `commit`: (passed, its JSON lines).
    It is that release's code deciding, never this one's rules."""
    entry = source / KIT / ENTRY_PATH
    environment = {key: value for key, value in os.environ.items() if key != DISPATCHED}
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    ran = subprocess.run(
        [sys.executable, str(entry), "install", "--check", "--target", str(root), "--commit", commit],
        env=environment,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    lines: list[dict[str, object]] = []
    for line in ran.stdout.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            lines.append(value)
    if ran.returncode and not any(line.get("ok") is False for line in lines):
        detail = (ran.stderr or ran.stdout).strip().splitlines()[-1:] or [f"exit {ran.returncode}"]
        lines.append({"check": "install-check", "ok": False, "detail": detail[0]})
    return ran.returncode == 0, lines


def failing(lines: list[dict[str, object]]) -> list[str]:
    """The failing lines of a release's `install --check`, as `<check>: <detail>`."""
    return [f"{line.get('check')}: {line.get('detail')}" for line in lines if line.get("ok") is not True]
