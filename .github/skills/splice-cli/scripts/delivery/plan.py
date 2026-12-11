"""The test plan for a diff: which suites must pass where, the exact local commands a Lead runs before `proof`, and
the PR checks CI will run (`splice.py plan`). The lifecycle requires the same local commands, each with a recorded
passing result for the exact head and base, before `proof`, `queue` and `complete`.

`splice.py plan --propose` drafts a test plan from an existing repository's workflows for the human to review, and
`splice.py plan --explain [PATH ...]` shows what the plan selects for sample paths, before any PR."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from delivery.ci import CiConfig, Suite, select_suites
from delivery.common import BlockedError, load_config, repo_root

FILES = "{files}"


def local_commands(
    ci: CiConfig, root: str, paths: list[str], base: str, head: str | None, issue: int | None
) -> list[dict[str, str]]:
    """The local commands a diff requires: for each selected suite with a local stage, its local command, or what its
    `narrow` command selects (commands, or test files for the `{files}` of its local command). An empty diff
    requires none."""
    if not paths:
        return []
    entries: list[dict[str, str]] = []
    selection = select_suites(paths, ci)
    context = {
        "areas": {path: area for area, items in selection["areas"].items() for path in items},
        "suites": selection["selected"],
    }
    for name in selection["local"]:
        suite = ci.plan[name]
        command = str(suite.local)
        if suite.narrow is None:
            entries.append({"suite": name, "command": command})
            continue
        lines = narrowed(suite, root, paths, base, head, issue, context)
        if FILES in command:
            if lines:
                entries.append({"suite": name, "command": command.replace(FILES, shlex.join(lines))})
        else:
            entries.extend({"suite": name, "command": line} for line in lines)
    seen: set[str] = set()
    return [entry for entry in entries if not (entry["command"] in seen or seen.add(entry["command"]))]


def narrowed(
    suite: Suite,
    root: str,
    paths: list[str],
    base: str,
    head: str | None,
    issue: int | None,
    context: dict[str, Any] | None = None,
) -> list[str]:
    """Run a suite's `narrow` command in the checkout: the changed paths on stdin, one per line, and SPLICE_BASE,
    SPLICE_HEAD, SPLICE_ISSUE, SPLICE_SUITE, SPLICE_AREAS (JSON: path -> area, `unmapped` for none) and SPLICE_SUITES
    (JSON: every suite the diff selects) in its environment. It prints the commands (or, for a `{files}` local
    command, the test files) to run, one per line."""
    context = context or {}
    environment = {
        **os.environ,
        "SPLICE_BASE": base,
        "SPLICE_HEAD": head or "",
        "SPLICE_ISSUE": "" if issue is None else str(issue),
        "SPLICE_SUITE": suite.name,
        "SPLICE_AREAS": json.dumps(context.get("areas", {}), sort_keys=True),
        "SPLICE_SUITES": json.dumps(context.get("suites", [])),
    }
    try:
        ran = subprocess.run(
            str(suite.narrow),
            shell=True,
            cwd=root,
            input="".join(f"{path}\n" for path in paths),
            env=environment,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BlockedError(f"ci.suites.{suite.name}.narrow failed: {error}") from error
    if ran.returncode:
        detail = (ran.stderr or ran.stdout).strip().splitlines()[-1:] or [""]
        raise BlockedError(f"ci.suites.{suite.name}.narrow exited {ran.returncode}: {detail[0]}")
    return [line.strip() for line in ran.stdout.splitlines() if line.strip()]


def missing_results(required: list[str], results: list[Any], base: str, head: str) -> list[str]:
    """Each required local command needs a recorded result for exactly this head and base, with at least one passed
    check and none failed."""
    passed = {
        item.get("command")
        for item in results
        if isinstance(item, dict)
        and item.get("head") == head
        and item.get("base") == base
        and isinstance(item.get("passed"), int)
        and not isinstance(item.get("passed"), bool)
        and item["passed"] > 0
        and item.get("failed") == 0
    }
    return [
        f"local proof `{command}`: no passing result recorded for head {head} over base {base} (see splice.py plan)"
        for command in required
        if command not in passed
    ]


def template(commands: list[dict[str, str]], base: str, head: str) -> list[dict[str, Any]]:
    """The `commands` entries of a proof results file, to fill in once each command has run."""
    return [
        {**entry, "head": head, "base": base, "passed": 0, "failed": 0, "duration_seconds": 0} for entry in commands
    ]


def plan(ci: CiConfig, root: str, paths: list[str], base: str, head: str, issue: int | None) -> dict[str, Any]:
    selection = select_suites(paths, ci)
    commands = local_commands(ci, root, paths, base, head, issue)
    return {
        "base": base,
        "head": head,
        "areas": {area: len(items) for area, items in sorted(selection["areas"].items())},
        "local": commands,
        "pr": {
            "suites": selection["suites"],
            "jobs": sorted({job for suite in selection["suites"] for job in ci.suites[suite]}),
        },
        "full": {"suites": list(ci.full_suites)},
        "proof_commands": template(commands, base, head),
    }


# Dry run: what the plan selects for sample paths.

UNMAPPED_SAMPLE = "splice-explain/unmapped.sample"


def sample_path(pattern: str) -> str:
    """A path an area-rule pattern matches: a file under a prefix, a glob's wildcards filled in, an exact path."""
    if pattern.endswith("/"):
        return pattern + "example"
    if not any(char in pattern for char in "*?["):
        return pattern
    filled = re.sub(r"\[!?([^\]])[^\]]*\]", r"\1", pattern).replace("**", "a").replace("*", "example")
    return filled.replace("?", "x")


def default_samples(ci: CiConfig) -> list[dict[str, str]]:
    """A docs file, an unmapped path, and one path per area rule and per rule adding suites."""
    samples = [{"path": "README.md", "sample": "a docs file"}, {"path": UNMAPPED_SAMPLE, "sample": "an unmapped path"}]
    samples += [{"path": sample_path(patterns[0]), "sample": f"area rule {area}"} for area, patterns in ci.rules]
    samples += [
        {"path": sample_path(patterns[0]), "sample": f"rule adding {', '.join(add)}"} for patterns, add in ci.additions
    ]
    return samples


def explain(ci: CiConfig, samples: list[dict[str, str]]) -> dict[str, Any]:
    """For each sample path: its area and the suites, PR jobs, full jobs and local commands it selects. A full run
    always runs every full suite; per sample, `full` lists the selected suites that also run in full runs."""

    def jobs(suites: list[str]) -> list[str]:
        return sorted({job for suite in suites for job in ci.plan[suite].jobs})

    explained = []
    for sample in samples:
        selection = select_suites([sample["path"]], ci)
        full = [suite for suite in selection["selected"] if suite in ci.full_suites]
        local = [
            {
                "suite": suite,
                "command": str(ci.plan[suite].local),
                **({"narrow": ci.plan[suite].narrow} if ci.plan[suite].narrow else {}),
            }
            for suite in selection["local"]
        ]
        explained.append(
            {
                **sample,
                "area": next(iter(selection["areas"])),
                "pr": {"suites": selection["suites"], "jobs": jobs(selection["suites"])},
                "full": {"suites": full, "jobs": jobs(full)},
                "local": local,
            }
        )
    every = list(ci.full_suites)
    return {"samples": explained, "full_run": {"suites": every, "jobs": jobs(every)}}


# Proposal: a draft test plan from the repository's existing workflows.

SPLICE_CALL = re.compile(r"/\.github/workflows/splice-[\w-]+\.ya?ml@")
CONTROL_JOBS = {"scope", "gate", "select", "tag-preview", "dashboard", "digest"}
SUITE_CONDITION = re.compile(
    r"(?<!!)\bcontains\(\s*(?:fromJSON\(\s*)?needs\.[\w-]+\.outputs\.suites\s*\)?\s*,\s*['\"]([^'\"]+)['\"]\s*\)",
    re.IGNORECASE,
)
TEST_COMMAND = re.compile(
    r"\b(?:tests?|pytest|unittest|tox|nox|jest|vitest|mocha|playwright|cypress|ctest|rspec|"
    r"lint|ruff|eslint|check|verify|specs?|unit|integration|e2e|smoke|scale)\b",
    re.IGNORECASE,
)
REPORT_COMMAND = re.compile(
    r"\b(?:telemetry|reports?|reporting|upload|publish|summary|coverage|metrics|usage)\b", re.IGNORECASE
)
TEST_RUNNER = re.compile(
    r"^\s*(?:(?:uv|poetry|pipenv)\s+run\s+)?(?:python[\d.]*\s+-m\s+)?"
    r"(pytest|unittest|tox|nox|jest|vitest|mocha|playwright|cypress|ctest|rspec)\b"
)


def _blocks(lines: list[str], indent: int) -> dict[str, list[str]]:
    """The keys at exactly `indent` spaces and the lines nested under each (a small block-YAML reader)."""
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        depth = len(line) - len(line.lstrip(" "))
        match = re.match(r"^\s*([\w.-]+|\"[^\"]+\"|'[^']+')\s*:", line)
        if depth == indent and match:
            current = match.group(1).strip("'\"")
            blocks[current] = [line]
        elif depth > indent and current is not None:
            blocks[current].append(line)
        elif depth < indent:
            current = None
    return blocks


def _list(lines: list[str], key: str) -> list[str]:
    """The items of a `key:` list, in block (`- item`) or flow (`[a, b]`) form."""
    for index, line in enumerate(lines):
        match = re.match(rf"^(\s*){re.escape(key)}\s*:\s*(.*)$", line)
        if not match:
            continue
        rest = match.group(2).strip()
        if rest.startswith("["):
            return [item.strip().strip("'\"") for item in rest.strip("[]").split(",") if item.strip()]
        items, depth = [], len(match.group(1))
        for following in lines[index + 1 :]:
            item = re.match(r"^(\s*)-\s*(.+)$", following)
            if not item or len(item.group(1)) < depth:
                break
            items.append(item.group(2).strip().strip("'\""))
        return items
    return []


def _rule_pattern(pattern: str) -> str:
    """A GitHub path filter as a SPLICE path pattern: `dir/**` becomes the prefix `dir/`."""
    return pattern[:-2] if pattern.endswith("/**") else pattern


def _value(block: list[str]) -> str:
    """A scalar or block scalar, without its key or YAML quotes."""
    if not block:
        return ""
    value = block[0].split(":", 1)[1].strip()
    if value in {"|", "|-", "|+", ">", ">-", ">+"}:
        separator = " " if value.startswith(">") else "\n"
        return separator.join(line.strip() for line in block[1:])
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _without_comment(line: str) -> str:
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote and (quote == "'" or index == 0 or line[index - 1] != "\\"):
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index].rstrip()
    return line


def _candidate_commands(body: list[str]) -> list[str]:
    from delivery.wiring import _steps

    commands = []
    for step in _steps(body):
        first = step[0]
        indent = len(first) - len(first.lstrip()) + 2
        fields = _blocks([" " * indent + first.lstrip()[2:], *step[1:]], indent)
        command = _value(fields.get("run", []))
        name = _value(fields.get("name", []))
        # A report step can mention tests in its arguments; that does not make it a test run.
        if (
            command
            and not REPORT_COMMAND.search(name)
            and (
                (re.match(r"^(?:run\s+)?tests?\b", name, re.IGNORECASE) and not REPORT_COMMAND.search(command))
                or any(_test_invocation(line) for line in command.splitlines())
            )
        ):
            commands.append(command)
    return commands


def _test_invocation(line: str) -> bool:
    runner = TEST_RUNNER.search(line)
    if runner:
        if runner.group(1) in {"playwright", "cypress"}:
            subcommand = "test" if runner.group(1) == "playwright" else "run"
            return bool(re.match(rf"\s+{subcommand}\b", line[runner.end() :]))
        return True
    # Inspect the invoked task/script, not arguments such as `echo pytest` or `report.py tests/unit`.
    match = re.match(
        r"^\s*(?:(?:make|npm|pnpm|yarn|bun|cargo|go|dotnet|gradle|mvn)\s+(?:run\s+)?|"
        r"(?:python[\d.]*|node|bash|sh)\s+(?:-m\s+)?)?([^\s;&|]+)",
        line,
    )
    target = match.group(1) if match else ""
    return bool(TEST_COMMAND.search(target) and not REPORT_COMMAND.search(target))


def propose(root: Path) -> dict[str, Any]:
    """Draft test suites, preserving explicit grouping, stages, filters and literal runner labels.
    Commands remain reviewable candidates, never executed or adopted."""
    suites: dict[str, Any] = {}
    areas: dict[str, list[str]] = {}
    rules: list[dict[str, Any]] = []
    notes: list[str] = []
    runners: list[str | list[str]] = []
    unresolved_runner = False
    folder = root / ".github/workflows"
    for path in sorted(folder.glob("*.y*ml")) if folder.is_dir() else []:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        top = _blocks(lines, 0)
        triggers = top.get("on") or top.get("true") or []
        events = set(_blocks(triggers[1:], 2)) | set(_list(triggers, "on")) | {_value(triggers)}
        if not (events & {"pull_request", "push", "schedule", "workflow_call", "merge_group"}):
            continue
        stages = (["pr"] if events & {"pull_request", "merge_group", "workflow_call"} else []) + ["full"]
        names: list[str] = []
        jobs = _blocks(top.get("jobs", [])[1:], 2)
        filters = _list(_blocks(triggers[1:], 2).get("pull_request", []), "paths")
        for job, body in jobs.items():
            fields = _blocks(body[1:], 4)
            uses = _value(fields.get("uses", []))
            if job in CONTROL_JOBS or SPLICE_CALL.search(uses) or uses.startswith("./.github/workflows/splice-"):
                continue
            # Reusable project workflows are opaque here, not evidence of a test-running job.
            runs = _candidate_commands(body)
            condition = _value(fields.get("if", []))
            grouped = list(dict.fromkeys(SUITE_CONDITION.findall(condition)))
            if grouped and re.search(r"!\s*(?:contains\s*\(|\()", condition, re.IGNORECASE):
                notes.append(f"{path.name}/{job}: negated suite condition; review membership by hand")
                grouped = []
            if not runs and not grouped:
                notes.append(f"{path.name}/{job}: no recognizable test command or suite condition; review by hand")
                continue
            membership = grouped or [job if job not in suites else f"{path.stem}-{job}"]
            for name in membership:
                suite = suites.setdefault(name, {"jobs": [], "stages": []})
                if job not in suite["jobs"]:
                    suite["jobs"].append(job)
                suite["stages"] = [stage for stage in ("pr", "full") if stage in suite["stages"] or stage in stages]
                if name not in names:
                    names.append(name)
            if runs:
                for command in runs:
                    notes.append(
                        f"{', '.join(membership)} ({path.name}/{job}): candidate local command `{command}`; "
                        "add it as `local` with a local stage"
                    )
            else:
                notes.append(f"{path.name}/{job}: suite membership preserved; review its local test command by hand")
            runner_block = [_without_comment(line) for line in fields.get("runs-on", [])]
            runner: str | list[str] = _list(runner_block, "runs-on") or _value(runner_block)
            if runner and not _blocks(runner_block[1:], 6) and "${{" not in str(runner):
                if runner not in runners:
                    runners.append(runner)
            else:
                unresolved_runner = True
                notes.append(f"{path.name}/{job}: runs-on is absent or not literal labels; choose ci.runsOn by hand")
        if names and filters:
            areas[path.stem] = names
            rules.append({"area": path.stem, "paths": [_rule_pattern(item) for item in filters]})
            notes.append(f"{path.stem}: its pull_request path filters became the `{path.stem}` area rule")
        if names and not filters:
            for job, body in jobs.items():
                fields = _blocks(body[1:], 4)
                if (job in {"scope", "select"} or "suites" in "\n".join(fields.get("outputs", []))) and re.search(
                    r"(?m)^\s+(?:-\s+)?run:\s*(?:(?:python[\d.]*|node|bash|sh)\s+)?"
                    r"(?:\./|[\w.-]+/)[\w./-]+",
                    "\n".join(body),
                ):
                    notes.append(
                        f"{path.name}/{job}: calls repository code for suite selection without workflow path filters; "
                        "path-based rules, if any, live in that code. Review the selector before declaring area rules"
                    )
    if not suites:
        notes.append("No workflow job was found; declare the suites by hand")
    proposal = {"suites": suites, "areas": areas, "areaRules": rules}
    if len(runners) == 1 and not unresolved_runner:
        proposal["runsOn"] = runners[0]
    elif runners:
        notes.append(f"Workflow runners differ or need review: {json.dumps(runners)}; choose ci.runsOn by hand")
    notes.append("Review with the human; then put the draft in ci.suites, ci.areas, ci.areaRules and ci.runsOn")
    return {"proposal": proposal, "notes": notes}


# Command line.


def _git(root: str, *args: str) -> str:
    result = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=120, check=False)
    if result.returncode:
        raise BlockedError(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


def narrow_problems(ci: CiConfig, root: Path) -> list[str]:
    """Each named narrowing command whose program exists: a repository path, else an executable on PATH."""
    problems = []
    for suite in ci.plan.values():
        if suite.narrow is None:
            continue
        program = shlex.split(suite.narrow)[0]
        found = (root / program).exists() if "/" in program else shutil.which(program) is not None
        if not found:
            problems.append(f"{suite.name}: narrowing command `{program}` not found")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="splice.py plan", description=__doc__)
    parser.add_argument("--base", help="Base revision (default: the merge base with origin/<default branch>)")
    parser.add_argument("--issue", type=int, help="The issue the diff delivers (default: this worktree's binding)")
    parser.add_argument("--propose", action="store_true", help="Draft a test plan from the existing workflows")
    parser.add_argument("--target", type=Path, help="Repository root (--propose; default: this checkout)")
    parser.add_argument(
        "--explain",
        nargs="*",
        metavar="PATH",
        help="Show what the plan selects for these paths (default: a docs file, an unmapped path, one per rule)",
    )
    args = parser.parse_args(argv)
    try:
        if args.propose:
            print(json.dumps(propose(args.target or repo_root()), indent=2))
            return 0
        config = load_config(required=True)
        if args.explain is not None:
            ci = CiConfig(config)
            given = [{"path": path, "sample": "given"} for path in args.explain]
            print(json.dumps(explain(ci, given or default_samples(ci)), indent=2))
            return 0
        root = str(repo_root())
        ci = CiConfig(config)
        from delivery.github import GitRepo

        default = str(config["defaultBranch"])
        subprocess.run(["git", "-C", root, "fetch", "--quiet", "origin", default], capture_output=True, timeout=120)
        head = _git(root, "rev-parse", "HEAD")
        base = _git(root, "rev-parse", args.base) if args.base else _git(root, "merge-base", f"origin/{default}", head)
        issue = args.issue
        if issue is None:
            current = _git(root, "branch", "--show-current")
            bound = subprocess.run(
                ["git", "-C", root, "config", f"branch.{current}.{config['issueBindingKey']}"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
            issue = int(bound) if bound.isdigit() else None
        paths = GitRepo(root).changed_paths(base, head)
        result = {**plan(ci, root, paths, base, head, issue), "issue": issue}
        status = _git(root, "status", "--porcelain").splitlines()
        untracked = [line[3:] for line in status if line.startswith("??")]
        if status:
            # The plan, like proof, covers the committed diff only: results bind to the exact head.
            result["warning"] = (
                f"{len(status) - len(untracked)} uncommitted change(s) and {len(untracked)} untracked file(s) are "
                "not in the plan: commit what belongs to the delivery, then plan again"
            )
            result["untracked"] = untracked
    except (BlockedError, KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({"state": "blocked", "reason": str(error)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0
