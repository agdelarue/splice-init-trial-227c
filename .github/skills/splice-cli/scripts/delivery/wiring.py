"""Adoption wiring: whether a repository's PR Merge workflow and default-branch rules are wired to SPLICE.

`splice.py doctor` reports each part: the gate depends on every suite job (`gate-needs`), every suite job runs only
when scope selects its suite (`scope-control`), suite jobs test the exact candidate (`candidate-checkout`), the plan
names only real jobs and commands (`plan-references`), and the default branch requires exactly the gate
(`required-check`)."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from delivery.ci import CiConfig
from delivery.plan import _blocks, _list

# A call of SPLICE's reusable workflows: the installed local file, or a remote call before SPLICE's workflows were
# installed.
SPLICE_CALL = re.compile(
    r"/\.github/workflows/splice-[\w-]+\.ya?ml@|uses:\s*\./\.github/workflows/splice-[\w-]+\.ya?ml"
)
CANDIDATE = re.compile(r"inputs\.ref\s*\|\|\s*github\.sha|needs\.[\w-]+\.outputs\.candidate")


def jobs(text: str) -> dict[str, list[str]]:
    """The workflow's jobs: id -> the lines of its block."""
    return _blocks(_blocks(text.splitlines(), 0).get("jobs", [])[1:], 2)


def needs(body: list[str]) -> list[str]:
    """A job's `needs`, as a scalar or a list."""
    for line in body:
        match = re.match(r"^\s{4}needs\s*:\s*([\w-]+)\s*(#.*)?$", line)
        if match:
            return [match.group(1)]
    return _list(body, "needs")


def calling(workflow: dict[str, list[str]], reusable: str) -> str | None:
    """The job calling SPLICE's `reusable` workflow."""
    from delivery.kit import splice_calls

    return next(
        (job for job, body in workflow.items() if any(m["file"] == reusable for m in splice_calls("\n".join(body)))),
        None,
    )


def _condition(body: list[str]) -> str:
    """A job's `if:` expression, folded across continuation lines."""
    block = _blocks(body[1:], 4).get("if", [])
    return " ".join(line.strip() for line in block).removeprefix("if:").strip()


def _reaches(job: str, target: str, workflow: dict[str, list[str]], seen: frozenset[str] = frozenset()) -> bool:
    """Whether `job` needs `target`, directly or through jobs it needs."""
    direct = needs(workflow.get(job, []))
    return target in direct or any(
        _reaches(other, target, workflow, seen | {job}) for other in direct if other not in seen | {job}
    )


def gate_needs(ci: CiConfig, text: str) -> tuple[bool, str]:
    """Every job of every suite (and scope) is in the gate's `needs` and in the workflow."""
    workflow = jobs(text)
    gate = calling(workflow, "splice-gate.yml")
    if gate is None:
        return False, "no gate job calls SPLICE's splice-gate.yml"
    wanted = sorted(ci.all_jobs)
    absent = [job for job in wanted if job not in workflow]
    unwired = [job for job in wanted if job in workflow and job not in needs(workflow[gate])]
    problems = []
    if unwired:
        problems.append(f"suite jobs missing from the gate's needs (the gate refuses every run): {', '.join(unwired)}")
    if absent:
        problems.append(f"suite jobs not in the workflow: {', '.join(absent)}")
    return (False, "; ".join(problems)) if problems else (True, f"the gate needs every suite job ({len(wanted)})")


def scope_control(ci: CiConfig, text: str) -> tuple[bool, str]:
    """Every suite job needs scope and runs only when scope selected one of its suites: its `if:` tests its suite name
    in `needs.<scope>.outputs.suites`. A job a suite declares `skippable` or `exemptWhenTargeted` may skip on its own
    condition instead, but still depends on scope."""
    workflow = jobs(text)
    scope = calling(workflow, "splice-scope.yml")
    if scope is None:
        return False, "no scope job calls SPLICE's splice-scope.yml"
    owners: dict[str, list[str]] = {}
    for name, suite in ci.plan.items():
        for job in suite.jobs:
            owners.setdefault(job, []).append(name)
    may_skip = {job for suite in ci.plan.values() for job in suite.skippable | suite.exempt_when_targeted}
    pattern = re.compile(rf"needs\.{re.escape(scope)}\.outputs\.suites\s*\)\s*,\s*['\"]([^'\"]+)['\"]")
    problems = []
    for job, suites in sorted(owners.items()):
        if job not in workflow:
            continue
        if not _reaches(job, scope, workflow):
            problems.append(f"{job} does not need {scope}")
            continue
        condition = _condition(workflow[job])
        named = pattern.findall(condition)
        unknown = sorted(set(named) - ci.plan.keys())
        if unknown:
            problems.append(f"{job} tests unknown suites {', '.join(unknown)} (never selected, so it never runs)")
        elif not set(named) & set(suites) and job not in may_skip:
            problems.append(
                f"{job} runs on every PR: its `if:` does not test its suite "
                f"(contains(fromJSON(needs.{scope}.outputs.suites), '{suites[0]}'))"
            )
    return (False, "; ".join(problems)) if problems else (True, "every suite job runs only when scope selects it")


def candidate_checkout(ci: CiConfig, text: str) -> tuple[bool, str]:
    """Each project suite job checks out the exact candidate, `${{ inputs.ref || github.sha }}` or scope's
    `candidate`, so a full run tests the commit it tags. A job calling a project reusable workflow passes it."""
    workflow = jobs(text)
    problems = []
    for job in sorted({job for suite in ci.plan.values() for job in suite.jobs}):
        body = workflow.get(job)
        if body is None or SPLICE_CALL.search("\n".join(body)):
            continue
        if re.search(r"(?m)^\s{4}uses:", "\n".join(body)):
            if not CANDIDATE.search("\n".join(body)):
                problems.append(f"{job} passes no candidate ref to its reusable workflow")
            continue
        for step in _steps(body):
            joined = "\n".join(step)
            if "actions/checkout@" not in joined or re.search(r"(?m)^\s+repository\s*:", joined):
                continue
            if not re.search(r"(?m)^\s+ref\s*:", joined) or not CANDIDATE.search(joined):
                problems.append(f"{job} checks out the event's commit, not the candidate")
    detail = "ref: ${{ inputs.ref || github.sha }}"
    return (False, "; ".join(problems) + f" (use {detail})") if problems else (True, "suite jobs test the candidate")


def _steps(body: list[str]) -> list[list[str]]:
    steps: list[list[str]] = []
    indent: int | None = None
    inside = False
    for line in body:
        if re.match(r"^\s{4}steps\s*:", line):
            inside = True
            continue
        if not inside or not line.strip():
            continue
        depth = len(line) - len(line.lstrip(" "))
        if depth <= 4:
            inside = False
            continue
        if line.lstrip().startswith("- ") and (indent is None or depth == indent):
            indent = depth
            steps.append([line])
        elif steps:
            steps[-1].append(line)
    return steps


def plan_references(ci: CiConfig, text: str, root: Path) -> tuple[bool, str]:
    """The names the plan holds are real: `skippable` and `exemptWhenTargeted` name jobs of the suite and of the
    workflow, and `ci.scopeCommand`'s program exists."""
    workflow = jobs(text)
    problems = []
    for suite in ci.plan.values():
        for key, names in (("skippable", suite.skippable), ("exemptWhenTargeted", suite.exempt_when_targeted)):
            stray = sorted(job for job in names if job not in workflow)
            if stray:
                problems.append(f"{suite.name}.{key} names jobs missing from the workflow: {', '.join(stray)}")
    if ci.scope_command is not None:
        program = shlex.split(ci.scope_command)[0]
        if not ((root / program).exists() if "/" in program else shutil.which(program)):
            problems.append(f"ci.scopeCommand `{program}` not found")
    return (False, "; ".join(problems)) if problems else (True, "every named job and command exists")


# The default-branch rules, read through gh.


class RulesetPlanUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__(
            "the GitHub plan does not offer rulesets on this private repository: upgrade the plan or make the "
            "repository public; GitHub does not enforce the gate, so only SPLICE's queue does"
        )


def gh_json(*args: str, cwd: Path | None = None) -> Any:
    """JSON or None on failure; GitHub's explicit ruleset plan-limit 403 is reported separately."""
    ran = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, timeout=60, check=False)
    if ran.returncode:
        if (
            "HTTP 403" in ran.stderr
            and "Upgrade to GitHub Pro or make this repository public to enable this feature" in ran.stderr
        ):
            raise RulesetPlanUnavailable
        return None
    return json.loads(ran.stdout) if ran.stdout.strip() else None


def required_checks(repo: str, branch: str, cwd: Path | None = None) -> dict[str, Any] | None:
    """The status checks the default branch requires: by every active ruleset (`rulesets`: id, name, source type
    and contexts) and by classic branch protection (`classic`); None when the rules are unreadable."""
    rules = gh_json("api", f"repos/{repo}/rules/branches/{branch}", cwd=cwd)
    if not isinstance(rules, list):
        return None
    rulesets: dict[int, dict[str, Any]] = {}
    for rule in rules:
        if rule.get("type") != "required_status_checks":
            continue
        entry = rulesets.setdefault(
            int(rule["ruleset_id"]),
            {
                "id": int(rule["ruleset_id"]),
                "source": rule.get("ruleset_source_type", "Repository"),
                "contexts": [],
            },
        )
        checks = (rule.get("parameters") or {}).get("required_status_checks") or []
        entry["contexts"] += [check["context"] for check in checks if check.get("context")]
    classic = gh_json("api", f"repos/{repo}/branches/{branch}/protection/required_status_checks", cwd=cwd)
    contexts = list((classic or {}).get("contexts") or []) if isinstance(classic, dict) else []
    return {"rulesets": list(rulesets.values()), "classic": contexts}


def required_check(gate: str, found: dict[str, Any] | None) -> tuple[bool, str]:
    """The default branch requires exactly the gate: a missing requirement leaves merges unprotected, and any other
    required check (such as an old gate name) blocks every PR, since no SPLICE job reports it."""
    if found is None:
        return False, "the default branch's rules are unreadable: check gh auth and repository access"
    contexts = {context for ruleset in found["rulesets"] for context in ruleset["contexts"]} | set(found["classic"])
    problems = []
    if gate not in contexts:
        problems.append(f"the default branch does not require {gate!r}: merges are unprotected")
    extra = sorted(contexts - {gate})
    if extra:
        problems.append(
            f"it also requires {', '.join(map(repr, extra))}: SPLICE requires only the gate, and a check no job "
            "reports (such as an old gate name) blocks every PR"
        )
    if problems:
        return False, "; ".join(problems) + " (splice.py github-setup ruleset previews the fix)"
    return True, f"requires exactly {gate!r}"
