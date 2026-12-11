"""Native work-contract parsing, exact revision, typed classification, execution profile, criterion gates, proof
results and completion evaluation.

New and amended contracts use the contract form: Goal, Kind, Boundaries, Acceptance criteria, References, and Tier
and Budget. The legacy work form (Outcome, Spec relation and its payload, Gates, PR target) still parses so contracts
approved before the contract form keep moving, but validation refuses it."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from delivery.specs import Catalog

CONTRACT_FIELDS = (
    ("work", "Work"),
    ("outcome", "Outcome"),
    ("spec_relation", "Spec relation"),
    ("boundaries", "Boundaries"),
    ("verifiable_outcome", "Verifiable outcome"),
    ("gates", "Gates"),
    ("references_and_dependencies", "References and dependencies"),
    ("pr_target", "PR target"),
)
# Execution profile fields: parsed when present, required and checked only when the repository configures execution
# profiles (`execution_profile`).
PROFILE_FIELDS = (
    ("tier", "Tier"),
    ("model", "Model"),
    ("budget", "Budget (AI credits)"),
)
# The legacy work form's Mode (`HITL` or `AFK`); the contract form's Kind prefix carries the mode instead.
MODE_FIELD = ("mode", "Mode")
MODES = ("HITL", "AFK")
# The contract form: these sections, in this order. Tier and Budget is required when a contract is validated
# (`tier_budget`); contracts approved before it was required keep moving without it.
FORM_SECTIONS = (
    ("goal", "Goal"),
    ("kind", "Kind"),
    ("boundaries", "Boundaries"),
    ("criteria", "Acceptance criteria"),
    ("references", "References"),
    ("tier_budget", "Tier and Budget"),
)
FORM_NAME = "the contract form: " + ", ".join(label for _key, label in FORM_SECTIONS)
# The Kind's prefix is the mode: `hitl-` works with the human in the Lead's chat, `afk-` works alone.
KINDS = ("afk-research", "hitl-decide", "hitl-spec", "afk-spec", "afk-deliver", "afk-fix")
# Kinds whose contract traces to something the human already accepted: the Factory Assistant approves them itself.
TRACED_KINDS = frozenset({"afk-spec", "afk-deliver", "afk-fix"})
BOUNDARY_PARTS = ("Decided", "In scope", "Out of scope")
CRITERIA_HEADER = ("ac", "criterion", "judged by", "evidence")
JUDGE = re.compile(r"(hard|agentic|human):\s*\S")
JUDGE_PREFIX = re.compile(r"^(?:hard|agentic|human):\s*")
NO_BEHAVIOR_CHANGE = re.compile(r"\bno specified behaviou?r changes?\b", re.IGNORECASE)
DECIDE_TIER = "critical"
# Tier names and starting Budget ranges in AI credits when the repository configures no execution profiles; the
# Assistant sizes each contract's Budget within its tier's range. `hitl-` contracts are Tier critical.
DEFAULT_TIERS: dict[str, tuple[int, int]] = {"routine": (25, 200), "standard": (150, 800), "critical": (250, 3500)}
TIER_ALIASES = {"low": "routine", "medium": "standard", "high": "critical"}
RESERVED_TIERS = frozenset({"low", "medium", "high", "xhigh", "max", "minor", "major", "patch"})
# The Spec relation's payload fields: parsed when present; `classification` requires exactly the relation's payload.
PAYLOAD_FIELDS = (
    ("requirement_ids", "Requirement IDs"),
    ("spec_references", "Spec references"),
    ("spec_delta", "Spec delta"),
    ("symptom", "Symptom and reproduction"),
    ("no_spec_reason", "No-spec reason"),
    ("questions", "Questions to answer"),
)
# `evidence` closes with criterion-level proof and no PR; `pull-request` merges one closing PR.
OUTCOMES = ("evidence", "pull-request")
# The Spec relations each Outcome allows.
RELATIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {"evidence": ("none",), "pull-request": ("specifies", "delivers", "changes", "fixes", "no-spec")}
)
NO_SPEC_REASONS = (
    "refactor",
    "tests-only",
    "dependency",
    "message-wording",
    "non-spec-docs",
    "ci-repair",
    "structure-only",
)
# Per Spec relation: (required payload fields, optional payload fields); every other payload field must be empty.
PAYLOAD: Mapping[str, tuple[frozenset[str], frozenset[str]]] = MappingProxyType(
    {
        "specifies": (frozenset({"spec_references"}), frozenset()),
        "delivers": (frozenset({"requirement_ids"}), frozenset({"spec_references"})),
        "changes": (frozenset({"spec_delta", "requirement_ids"}), frozenset({"spec_references"})),
        "fixes": (frozenset({"symptom"}), frozenset({"spec_references"})),
        "no-spec": (frozenset({"no_spec_reason"}), frozenset()),
        "none": (frozenset({"questions"}), frozenset()),
    }
)
REQUIREMENT_ID = r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+"
# The hard gate a `delivers` contract proves its requirements with: spec check plus passing spec-marked tests.
SPEC_CONFORMANCE = re.compile(r"hard:\s*spec-conformance", re.IGNORECASE)
# The execution tier a `specifies` contract needs when execution profiles configure it.
SPECIFIES_TIER = "critical"
# A human gate names the GitHub account whose own comment on the issue decides it, never a role.
HUMAN_GATE = re.compile(r"human:\s*@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))(?![A-Za-z0-9-])", re.IGNORECASE)
GATE_HEADER = ("criterion", "consequence", "evaluator", "subject/inputs", "pass rule", "evidence")
VERDICTS = frozenset({"passed", "failed", "inconclusive", "canceled", "timed-out", "skipped"})
EMPTY_RESPONSES = frozenset({"", "_no response_", "no response", "tbd", "todo"})


class ContractError(ValueError):
    """An incomplete or ambiguous work contract or evidence record."""


@dataclass(frozen=True)
class Gate:
    criterion: str
    required: bool
    evaluator: str
    inputs: str
    pass_rule: str
    evidence: str

    @property
    def key(self) -> tuple[str, str]:
        return self.criterion, self.evaluator


@dataclass(frozen=True)
class WorkContract:
    revision: str
    fields: Mapping[str, str]
    gates: tuple[Gate, ...]
    # `contract` for the contract form, `legacy` for a contract approved in the legacy work form.
    form: str = "legacy"


@dataclass(frozen=True)
class Subject:
    contract_revision: str
    candidate: str
    base: str | None
    environment: str
    oracle: str

    def __post_init__(self) -> None:
        if not all(value.strip() for value in (self.contract_revision, self.candidate, self.environment, self.oracle)):
            raise ContractError("Evidence subject requires contract, candidate, environment and oracle identities")
        if self.base is not None and not self.base.strip():
            raise ContractError("Base identity must be explicit or absent, not blank")


@dataclass(frozen=True)
class GateResult:
    criterion: str
    evaluator: str
    subject: Subject
    verdict: str
    sources: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ContractError("Unknown gate verdict")
        if not self.criterion.strip() or not self.evaluator.strip():
            raise ContractError("Gate evidence requires criterion and evaluator identities")

    @property
    def key(self) -> tuple[str, str]:
        return self.criterion, self.evaluator


@dataclass(frozen=True)
class GateDecision:
    blockers: tuple[str, ...]

    @property
    def delivery_ready(self) -> bool:
        return not self.blockers


@dataclass(frozen=True)
class CompletionFacts:
    actor: str
    assigned_issue: int
    closing_issue: int
    repository_changed: bool
    pr: int | None = None
    checks_passed: bool = False
    merged_to_main: bool = False
    blocked: bool = False

    def __post_init__(self) -> None:
        for number in (self.assigned_issue, self.closing_issue):
            if type(number) is not int or number < 1:
                raise ContractError("Completion requires exact positive issue identities")
        if self.pr is not None and (type(self.pr) is not int or self.pr < 1):
            raise ContractError("Completion PR identity must be positive or absent")
        for value in (self.repository_changed, self.checks_passed, self.merged_to_main, self.blocked):
            if type(value) is not bool:
                raise ContractError("Completion requires explicit observed outcome-path facts")


def _meaningful(value: str) -> bool:
    return re.sub(r"<!--.*?-->", "", value, flags=re.DOTALL).strip().casefold() not in EMPTY_RESPONSES


def _sections(body: str) -> dict[str, str]:
    labels = {label: key for key, label in CONTRACT_FIELDS}
    optional = {label: key for key, label in (*PROFILE_FIELDS, MODE_FIELD, *PAYLOAD_FIELDS)}
    sections: dict[str, list[str]] = {}
    active: str | None = None
    level: int | None = None
    fence: tuple[str, int] | None = None
    for line in body.splitlines():
        fenced = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", line)
        if fenced:
            marker = fenced.group(1)
            if fence is None:
                fence = (marker[0], len(marker))
            elif marker[0] == fence[0] and len(marker) >= fence[1] and not fenced.group(2).strip():
                fence = None
            if active:
                sections[active].append(line)
            continue
        heading = re.fullmatch(r"(#{1,6})\s+(.+?)\s*#*\s*", line) if fence is None else None
        if heading:
            depth, label = len(heading.group(1)), heading.group(2)
            if label in labels:
                if depth not in (2, 3) or (level is not None and depth != level):
                    raise ContractError("Contract fields must use consistent level-two or level-three headings")
                level = depth
                active = labels[label]
                if active in sections:
                    raise ContractError(f"Duplicate contract field: {label}")
                sections[active] = []
                continue
            if label in optional and depth == (level or depth) and depth in (2, 3):
                level = depth
                active = optional[label]
                if active in sections:
                    raise ContractError(f"Duplicate contract field: {label}")
                sections[active] = []
                continue
            if level is not None and depth <= level:
                active = None
        if active:
            sections[active].append(line)
    if fence is not None:
        raise ContractError("Unclosed fenced code block in work contract")
    fields = {key: "\n".join(lines).strip() for key, lines in sections.items()}
    missing = [label for key, label in CONTRACT_FIELDS if not _meaningful(fields.get(key, ""))]
    if missing:
        raise ContractError("Missing required contract fields: " + ", ".join(missing))
    return fields


def _table_rows(text: str, header: tuple[str, ...]) -> list[tuple[str, ...]]:
    """Pipe-table rows outside fences, without the header and delimiter rows."""
    rows: list[tuple[str, ...]] = []
    fence: tuple[str, int] | None = None
    for line in text.splitlines():
        fenced = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", line)
        if fenced:
            marker = fenced.group(1)
            if fence is None:
                fence = (marker[0], len(marker))
            elif marker[0] == fence[0] and len(marker) >= fence[1] and not fenced.group(2).strip():
                fence = None
            continue
        if fence is not None or "|" not in line:
            continue
        row = line.strip()
        if row.startswith("|"):
            row = row[1:]
        if row.endswith("|") and not row.endswith(r"\|"):
            row = row[:-1]
        cells = tuple(cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", row))
        if tuple(cell.casefold() for cell in cells) == header:
            continue
        if cells and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        rows.append(cells)
    return rows


def _gates(text: str) -> tuple[Gate, ...]:
    gates: list[Gate] = []
    keys: set[tuple[str, str]] = set()
    for cells in _table_rows(text, GATE_HEADER):
        if len(cells) != 6 or not all(_meaningful(cell) for cell in cells):
            raise ContractError(
                "Each gate needs six nonempty cells: criterion, consequence, evaluator, inputs, rule, evidence"
            )
        criterion, consequence, evaluator, inputs, pass_rule, evidence = cells
        if consequence not in {"required", "advisory"}:
            raise ContractError("Gate consequence must be required or advisory")
        if evaluator.casefold().startswith("human:") and not HUMAN_GATE.match(evaluator):
            raise ContractError(
                f"{criterion}: a human gate names the GitHub account that decides (human: @login), not a role"
            )
        gate = Gate(criterion, consequence == "required", evaluator, inputs, pass_rule, evidence)
        if gate.key in keys:
            raise ContractError("Duplicate criterion/evaluator gate")
        keys.add(gate.key)
        gates.append(gate)
    if not gates or not any(gate.required for gate in gates):
        raise ContractError("At least one required gate definition is necessary")
    return tuple(gates)


def revision(body: str) -> str:
    """Digest of the exact UTF-8 native body, without normalization or an added newline."""
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def kit_default_branch() -> str:
    """SPLICE's default `defaultBranch`, for callers without a loaded configuration."""
    from delivery import common as splice_common

    return str(splice_common.DEFAULTS["defaultBranch"])


def _headings(body: str) -> list[str]:
    """Level-two and level-three heading labels outside fenced blocks."""
    found: list[str] = []
    fence: tuple[str, int] | None = None
    for line in body.splitlines():
        fenced = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", line)
        if fenced:
            marker = fenced.group(1)
            if fence is None:
                fence = (marker[0], len(marker))
            elif marker[0] == fence[0] and len(marker) >= fence[1] and not fenced.group(2).strip():
                fence = None
            continue
        heading = re.fullmatch(r"(#{2,3})\s+(.+?)\s*#*\s*", line) if fence is None else None
        if heading:
            found.append(heading.group(2))
    return found


def is_contract_form(body: str) -> bool:
    """Whether the body uses the contract form rather than the legacy work form."""
    return bool(set(_headings(body)) & {"Goal", "Kind", "Acceptance criteria", "Tier and Budget"})


def _form_sections(body: str) -> dict[str, str]:
    """The contract-form sections, in order; any other section at their level is refused."""
    keys = {label: key for key, label in FORM_SECTIONS}
    legacy = {label for _key, label in (*CONTRACT_FIELDS, *PROFILE_FIELDS, *PAYLOAD_FIELDS)} - {"Boundaries"}
    sections: dict[str, list[str]] = {}
    order: list[str] = []
    active: str | None = None
    level: int | None = None
    fence: tuple[str, int] | None = None
    for line in body.splitlines():
        fenced = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", line)
        if fenced:
            marker = fenced.group(1)
            if fence is None:
                fence = (marker[0], len(marker))
            elif marker[0] == fence[0] and len(marker) >= fence[1] and not fenced.group(2).strip():
                fence = None
            if active:
                sections[active].append(line)
            continue
        heading = re.fullmatch(r"(#{1,6})\s+(.+?)\s*#*\s*", line) if fence is None else None
        if heading and (level is None or len(heading.group(1)) <= level):
            depth, label = len(heading.group(1)), heading.group(2)
            known = label in keys or label in legacy or label == MODE_FIELD[1]
            if level is None and not known:
                continue
            if depth not in (2, 3) or (level is not None and depth != level):
                raise ContractError(f"Contract sections need consistent level-two or level-three headings: {FORM_NAME}")
            level = depth
            if label == MODE_FIELD[1]:
                raise ContractError("Mode is not a section: the Kind's prefix is the mode (hitl- or afk-)")
            if label not in keys:
                reason = "is a legacy work-form section" if label in legacy else "is not a contract section"
                raise ContractError(f"{label} {reason}; use {FORM_NAME}")
            active = keys[label]
            if active in sections:
                raise ContractError(f"Duplicate contract section: {label}")
            sections[active] = []
            order.append(active)
            continue
        if active:
            sections[active].append(line)
    if fence is not None:
        raise ContractError("Unclosed fenced code block in work contract")
    fields = {key: "\n".join(lines).strip() for key, lines in sections.items()}
    missing = [label for key, label in FORM_SECTIONS[:-1] if not _meaningful(fields.get(key, ""))]
    if missing:
        raise ContractError("Missing contract sections: " + ", ".join(missing) + f"; use {FORM_NAME}")
    if order != [key for key, _label in FORM_SECTIONS if key in order]:
        raise ContractError(f"Contract sections are out of order; use {FORM_NAME}")
    return fields


def _criteria(text: str) -> tuple[Gate, ...]:
    """The Acceptance criteria table: every criterion is required and judged by hard:, agentic: or human: @login.
    A criterion's statement is also its proof subject."""
    gates: list[Gate] = []
    for cells in _table_rows(text, CRITERIA_HEADER):
        if len(cells) != 4 or not all(_meaningful(cell) for cell in cells):
            raise ContractError(
                "Each acceptance criterion needs four nonempty cells: AC, Criterion, Judged by, Evidence"
            )
        criterion, statement, judged, evidence = cells
        if not JUDGE.match(judged):
            raise ContractError(f"{criterion}: Judged by must start with hard:, agentic: or human: @login")
        if judged.casefold().startswith("human:") and not HUMAN_GATE.match(judged):
            raise ContractError(
                f"{criterion}: a human criterion names the GitHub account that decides (human: @login), not a role"
            )
        if any(gate.criterion == criterion for gate in gates):
            raise ContractError(f"Duplicate acceptance criterion {criterion}")
        gates.append(Gate(criterion, True, judged, statement, statement, evidence))
    if not gates:
        raise ContractError("Acceptance criteria need a table AC | Criterion | Judged by | Evidence with one row")
    return tuple(gates)


def judge(gate: Gate) -> str | None:
    """Who judges a criterion: hard, agentic or human."""
    match = JUDGE.match(gate.evaluator)
    return match.group(1) if match else None


def conformance_ids(gates: Sequence[Gate]) -> tuple[str, ...]:
    """Requirement IDs named by `hard: spec-conformance` criteria, in order."""
    ids: list[str] = []
    for gate in gates:
        if re.match(r"hard:\s*`?spec-conformance\b", gate.evaluator, re.IGNORECASE):
            text = " ".join((gate.evaluator, gate.inputs))
            ids.extend(rid for rid in re.findall(rf"\b{REQUIREMENT_ID}\b", text) if rid not in ids)
    return tuple(ids)


def research_folder(research_root: str | None) -> re.Pattern[str] | None:
    """A new research folder, `<research root>/<date>-<slug>/`; None when the research rules are off."""
    if research_root is None:
        return None
    return re.compile(rf"{re.escape(research_root)}/\d{{4}}-\d{{2}}-\d{{2}}-[a-z0-9]+(?:-[a-z0-9]+)*/")


def research_folders(gates: Sequence[Gate], research_root: str | None = "research") -> tuple[str, ...]:
    """The research folders the criteria name."""
    pattern = research_folder(research_root)
    if pattern is None:
        return ()
    found = (pattern.findall(" ".join((g.inputs, g.evidence, g.evaluator))) for g in gates)
    return tuple(dict.fromkeys(folder for group in found for folder in group))


def _kind_problems(kind: str, gates: Sequence[Gate], research_root: str | None) -> list[str]:
    """The acceptance criteria each Kind requires."""
    if kind == "afk-research" and not research_folders(gates, research_root):
        if research_root is None:
            return ["afk-research needs the research rules on (config `research`)"]
        return [f"afk-research needs a criterion naming its {research_root}/<date>-<slug>/ folder"]
    if kind == "hitl-decide" and not any(
        judge(g) == "human" and re.search(r"decision record", g.inputs, re.IGNORECASE) for g in gates
    ):
        return ["hitl-decide needs a criterion judged by human: @login accepting the decision record"]
    if kind == "hitl-spec" and not any(
        judge(g) == "human" and re.search(r"\bspec diff\b", g.inputs, re.IGNORECASE) for g in gates
    ):
        return ["hitl-spec needs a criterion judged by human: @login accepting the final spec diff on the proven head"]
    if kind == "afk-spec" and not any(
        judge(g) == "agentic" and re.search(r"\bspecs?\b", g.inputs, re.IGNORECASE) for g in gates
    ):
        return ["afk-spec needs a criterion judged by agentic: that the spec matches its source"]
    if kind == "afk-deliver" and not (
        conformance_ids(gates) or any(NO_BEHAVIOR_CHANGE.search(g.inputs) for g in gates)
    ):
        return [
            "afk-deliver needs a criterion judged by hard: spec-conformance naming the requirement IDs, "
            "or one stating that no specified behavior changes"
        ]
    if kind == "afk-fix" and not any(
        re.search(r"regression test", g.inputs, re.IGNORECASE) and re.search(r"fails?\b.*\bbefore", g.inputs, re.I)
        for g in gates
    ):
        return ["afk-fix needs a criterion requiring a regression test that fails before the fix and passes after"]
    return []


def _form_contract(body: str, research_root: str | None) -> WorkContract:
    fields = _form_sections(body)
    kind = _enum(fields["kind"]) or ""
    if kind not in KINDS:
        raise ContractError(f"Unknown Kind {kind!r}; use one of {', '.join(KINDS)}")
    absent = [
        part
        for part in BOUNDARY_PARTS
        if not re.search(rf"(?im)^\s*(?:[-*]\s*)?(?:\*\*|#{{4,6}}\s*)?{part}\b", fields["boundaries"])
    ]
    if absent:
        raise ContractError("Boundaries need Decided, In scope and Out of scope parts; missing: " + ", ".join(absent))
    gates = _criteria(fields["criteria"])
    problems = _kind_problems(kind, gates, research_root)
    if problems:
        raise ContractError("; ".join(problems))
    return WorkContract(revision(body), MappingProxyType({**fields, "kind": kind}), gates, "contract")


def parse_contract(
    body: str, default_branch: str | None = None, *, research_root: str | None = "research"
) -> WorkContract:
    """Either form: contracts approved in the legacy work form keep moving through status, proof, queue, complete
    and shelve."""
    if is_contract_form(body):
        return _form_contract(body, research_root)
    return _legacy_contract(body, default_branch)


def validate_contract(
    body: str, default_branch: str | None = None, *, research_root: str | None = "research"
) -> WorkContract:
    """A new or amended contract: the contract form only. `default_branch` checks a legacy body's PR target."""
    if not is_contract_form(body):
        raise ContractError(f"The legacy work form is no longer accepted; use {FORM_NAME}")
    return _form_contract(body, research_root)


def _legacy_contract(body: str, default_branch: str | None = None) -> WorkContract:
    """A legacy work-form contract; its PR target must be exactly the configured default branch (None means the kit
    default)."""
    default_branch = default_branch if default_branch is not None else kit_default_branch()
    fields = _sections(body)
    if fields["pr_target"] != default_branch:
        raise ContractError(f"PR target must be exactly {default_branch}; put explanatory prose in Work or Boundaries")
    outcome = _enum(fields["outcome"])
    if outcome not in OUTCOMES:
        raise ContractError(f"Unknown Outcome {outcome!r}; use evidence or pull-request")
    relation = _enum(fields["spec_relation"])
    if relation not in RELATIONS[outcome]:
        allowed = " or ".join(RELATIONS[outcome])
        raise ContractError(f"A {outcome} Outcome needs Spec relation {allowed}, not {relation!r}")
    return WorkContract(revision(body), MappingProxyType(fields), _gates(fields["gates"]))


def _enum(value: str | None) -> str | None:
    return None if value is None else value.strip().strip("`").strip()


def _typed(contract: WorkContract, key: str) -> str | None:
    value = contract.fields.get(key, "")
    return value.strip() if _meaningful(value) else None


def declared_kind(contract: WorkContract | None) -> str | None:
    """The Kind of a contract-form contract; None for a legacy one or without a contract."""
    return contract.fields["kind"] if contract is not None and contract.form == "contract" else None


def declared_outcome(contract: WorkContract | None) -> str | None:
    """`evidence` (no PR: `hitl-decide`, or a legacy evidence Outcome) or `pull-request`; None without a contract."""
    if contract is None:
        return None
    kind = declared_kind(contract)
    if kind is not None:
        return "evidence" if kind == "hitl-decide" else "pull-request"
    return _enum(_typed(contract, "outcome"))


def declared_relation(contract: WorkContract | None) -> str | None:
    """A legacy contract's Spec relation; None for a contract-form contract or without a contract."""
    return None if contract is None or contract.form == "contract" else _enum(_typed(contract, "spec_relation"))


def contract_mode(contract: WorkContract, relation: str | None, known: Mapping[str, Tier] | None = None) -> str:
    """The mode: a contract-form Kind's prefix (`hitl-` or `afk-`), or a legacy contract's required Mode, `HITL` or
    `AFK` with no default. Legacy `HITL` only defines work, Outcome `evidence` or Spec relation `specifies`, and needs
    Tier critical when execution profiles configure it."""
    kind = declared_kind(contract)
    if kind is not None:
        return "HITL" if kind.startswith("hitl-") else "AFK"
    mode = _enum(_typed(contract, MODE_FIELD[0]))
    if mode is None:
        raise ContractError("The contract needs a Mode: HITL or AFK")
    if mode not in MODES:
        raise ContractError(f"Unknown Mode {mode!r}; use HITL or AFK")
    if mode == "HITL":
        if declared_outcome(contract) != "evidence" and relation != "specifies":
            raise ContractError("Mode HITL needs Outcome evidence or Spec relation specifies")
        tier = canonical_tier(_enum(_typed(contract, "tier")) or "")
        if known is not None and SPECIFIES_TIER in known and tier != SPECIFIES_TIER:
            raise ContractError(f"Mode HITL needs Tier {SPECIFIES_TIER}, not {tier}")
    return mode


@dataclass(frozen=True)
class Classification:
    """The typed classification: the contract-form Kind, or a legacy Outcome, Spec relation and its payload."""

    outcome: str
    relation: str
    requirement_ids: tuple[str, ...] = ()
    spec_references: tuple[str, ...] = ()
    spec_delta: str | None = None
    no_spec_reason: str | None = None
    kind: str | None = None

    @property
    def summary(self) -> dict[str, str]:
        if self.kind is not None:
            return {"kind": self.kind}
        return {"outcome": self.outcome, "relation": self.relation}


def _list(value: str, label: str, pattern: str) -> tuple[str, ...]:
    items = tuple(item.strip("`") for item in re.split(r"[\s,;]+", value) if item.strip("`"))
    if not items or len(set(items)) != len(items):
        raise ContractError(f"{label} must be distinct and nonempty")
    invalid = [item for item in items if not re.fullmatch(pattern, item)]
    if invalid:
        raise ContractError(f"{label} has invalid entries: {', '.join(invalid)}")
    return items


def delta_text(value: str) -> str:
    """The spec delta without the single fenced block the work form renders around it."""
    lines = value.strip().splitlines()
    opening = re.fullmatch(r"\s{0,3}(`{3,}|~{3,})[\w-]*\s*", lines[0]) if lines else None
    if opening and len(lines) > 1 and lines[-1].strip() == opening.group(1):
        return "\n".join(lines[1:-1]).strip() + "\n"
    return value.strip() + "\n"


def _specs_root(specs_root: str | None) -> str:
    from delivery import common as splice_common

    return specs_root if specs_root is not None else str(splice_common.DEFAULTS["specs"]["root"])


def _delta_ids(delta: str, specs_root: str) -> tuple[str, ...]:
    from delivery import specs as splice_specs

    document, errors = splice_specs.delta_document(delta, splice_specs.Layout(specs_root))
    if errors or document is None:
        raise ContractError("Spec delta is not a valid spec feature: " + "; ".join(errors))
    ids = tuple(r.id for feature in document.features for r in feature.requirements)
    if not document.features or not ids:
        raise ContractError("Spec delta needs at least one feature with requirement IDs")
    return ids


def classification(
    contract: WorkContract,
    catalog: Catalog | Callable[[], Catalog] | None = None,
    *,
    specs_root: str | None = None,
) -> Classification:
    """Validate the typed classification; delivered requirement IDs (`afk-deliver`, legacy `delivers`) are checked on
    the default branch's spec catalog (or a callable reading it), which only they read."""
    kind = declared_kind(contract)
    if kind is not None:
        ids = conformance_ids(contract.gates) if kind == "afk-deliver" else ()
        if ids:
            owned = catalog() if callable(catalog) else catalog
            if owned is None or owned.errors:
                raise ContractError("The default branch's spec catalog is unavailable or invalid")
            for rid in ids:
                definition = owned.requirements.get(rid)
                if (
                    definition is None
                    or definition[0].legacy
                    or definition[1].status not in {"approved", "implemented"}
                ):
                    raise ContractError(f"{rid} must exist on the default branch in an approved or implemented feature")
        return Classification(declared_outcome(contract) or "pull-request", kind, ids, kind=kind)
    outcome = _enum(_typed(contract, "outcome"))
    relation = _enum(_typed(contract, "spec_relation"))
    if outcome not in OUTCOMES or relation is None or relation not in RELATIONS[outcome]:
        raise ContractError("The contract needs one Outcome and a Spec relation that Outcome allows")
    root = _specs_root(specs_root)
    required, optional = PAYLOAD[relation]
    labels = dict(PAYLOAD_FIELDS)
    present = {key for key, _label in PAYLOAD_FIELDS if _typed(contract, key) is not None}
    missing = [labels[key] for key, _label in PAYLOAD_FIELDS if key in required and key not in present]
    if missing:
        raise ContractError(f"Spec relation {relation} requires: {', '.join(missing)}")
    forbidden = [labels[key] for key, _label in PAYLOAD_FIELDS if key in present - required - optional]
    if forbidden:
        raise ContractError(f"Spec relation {relation} must leave empty: {', '.join(forbidden)}")
    ids = (
        _list(_typed(contract, "requirement_ids") or "", "Requirement IDs", REQUIREMENT_ID)
        if "requirement_ids" in present
        else ()
    )
    reference = rf"{re.escape(root)}/(?:product|technical)-specs/[^#\s]+\.md#[^\s#]+"
    references = (
        _list(_typed(contract, "spec_references") or "", "Spec references", reference)
        if "spec_references" in present
        else ()
    )
    reason = _enum(_typed(contract, "no_spec_reason"))
    if relation == "no-spec" and reason not in NO_SPEC_REASONS:
        raise ContractError(f"Unknown no-spec reason {reason!r}; use one of {', '.join(NO_SPEC_REASONS)}")
    delta = delta_text(_typed(contract, "spec_delta") or "") if relation == "changes" else None
    if delta is not None and set(_delta_ids(delta, root)) != set(ids):
        raise ContractError("Requirement IDs must be exactly the requirement IDs in the spec delta's features")
    if relation == "delivers":
        if callable(catalog):
            catalog = catalog()
        if catalog is None or catalog.errors:
            raise ContractError("The default branch's spec catalog is unavailable or invalid")
        for rid in ids:
            definition = catalog.requirements.get(rid)
            if definition is None or definition[0].legacy or definition[1].status not in {"approved", "implemented"}:
                raise ContractError(f"{rid} must exist on the default branch in an approved or implemented feature")
    gated: dict[str, tuple[tuple[str, ...], str, Callable[[Gate], bool]]] = {
        "delivers": (ids, "hard: spec-conformance", lambda g: SPEC_CONFORMANCE.fullmatch(g.evaluator) is not None),
        "specifies": (references, "human: @login", lambda g: human_handle(g) is not None),
    }
    if relation in gated:
        subjects, label, kind = gated[relation]
        gates = [gate for gate in contract.gates if gate.required and kind(gate)]
        if not any(all(s in re.split(r"[\s,;`]+", gate.inputs) for s in subjects) for gate in gates):
            raise ContractError(f"{relation} needs a required {label} gate naming every subject in Subject/inputs")
    return Classification(outcome, relation, ids, references, delta, reason)


@dataclass(frozen=True)
class Tier:
    """One configured execution tier: the model a Lead runs on and a budget range (guidance only)."""

    name: str
    model: str
    budget_range: tuple[int, int] | None
    use: str | None


@dataclass(frozen=True)
class ExecutionProfile:
    """The declared tier, the tier's model (None without execution profiles) and the Budget in AI credits."""

    tier: str
    model: str | None
    budget: int


def _positive(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def canonical_tier(name: str) -> str:
    return TIER_ALIASES.get(name, name)


def canonical_profiles(profiles: object) -> dict[str, Any] | None:
    """Resolve stored tier aliases and discard stored effort without changing model, budget or use."""
    if profiles is None:
        return None
    entries = profiles.get("tiers") if isinstance(profiles, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise ValueError('executionProfiles must be null or {"tiers": {name: {"model": ...}}}')
    result: dict[str, Any] = {}
    for name, value in entries.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("executionProfiles tier names must be nonempty text")
        canonical = canonical_tier(name)
        if canonical.casefold() in RESERVED_TIERS:
            raise ValueError(f"executionProfiles tier {name!r} must describe complexity and criticality")
        if canonical in result:
            raise ValueError(f"executionProfiles has duplicate tier {canonical!r} after resolving aliases")
        if not isinstance(value, dict):
            raise ValueError(f"executionProfiles tier {name!r} needs a model")
        result[canonical] = {key: item for key, item in value.items() if key != "effort"}
    return {**profiles, "tiers": result}


def tiers(profiles: object) -> dict[str, Tier] | None:
    """The configured tier-to-model mapping (config `executionProfiles`); None when execution profiles are off.
    ValueError for a malformed configuration."""
    profiles = canonical_profiles(profiles)
    if profiles is None:
        return None
    entries = profiles["tiers"]
    known: dict[str, Tier] = {}
    for name, value in entries.items():
        if not isinstance(value, dict) or not isinstance(value.get("model"), str) or not value["model"].strip():
            raise ValueError(f"executionProfiles tier {name!r} needs a model")
        use, budget = value.get("use"), value.get("budget")
        if use is not None and not isinstance(use, str):
            raise ValueError(f"executionProfiles tier {name!r} use must be text")
        span = None
        if budget is not None:
            low, high = (budget.get("minimum"), budget.get("maximum")) if isinstance(budget, dict) else (None, None)
            if not (_positive(low) and _positive(high) and low <= high):
                raise ValueError(f"executionProfiles tier {name!r} budget needs positive minimum <= maximum")
            span = (low, high)
        known[str(name)] = Tier(str(name), value["model"].strip(), span, use)
    return known


def _budget(value: str) -> int:
    match = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d+)(?:\s+AI credits?)?", value.strip().strip("`").strip())
    amount = int(match.group(1).replace(",", "")) if match else 0
    if amount < 1:
        raise ContractError(f"Budget (AI credits) must be a positive whole number of AI credits, not {value!r}")
    return amount


def execution_profile(
    contract: WorkContract, known: Mapping[str, Tier], relation: str | None = None
) -> ExecutionProfile:
    """A known Tier, exactly that Tier's model and a positive Budget; the tier's budget range is guidance only. A
    `hitl-decide` (or legacy `specifies`) contract needs Tier critical when that tier is configured. In the contract
    form the model follows the Tier."""
    if contract.form == "contract":
        return _form_profile(contract, known)
    labels = dict(PROFILE_FIELDS)
    missing = [labels[key] for key, _label in PROFILE_FIELDS if _typed(contract, key) is None]
    if missing:
        raise ContractError(f"The contract needs an execution profile; missing: {', '.join(missing)}")
    tier = canonical_tier(_enum(_typed(contract, "tier")) or "")
    if tier not in known:
        raise ContractError(f"Unknown Tier {tier!r}; use one of {', '.join(known)}")
    model = _enum(_typed(contract, "model")) or ""
    if model != known[tier].model:
        raise ContractError(f"Tier {tier} runs on {known[tier].model}, not {model!r}")
    if relation == "specifies" and SPECIFIES_TIER in known and tier != SPECIFIES_TIER:
        raise ContractError(f"A specifies contract needs Tier {SPECIFIES_TIER}, not {tier}")
    return ExecutionProfile(tier, model, _budget(_typed(contract, "budget") or ""))


def tier_budget(contract: WorkContract, names: Iterable[str]) -> tuple[str, int]:
    """A contract-form Tier and Budget, `<tier>, <AI credits>`: required on every contract, a known tier (configured,
    else routine, standard or critical) and a positive Budget; `hitl-` Kinds are Tier critical."""
    value = contract.fields.get("tier_budget", "")
    if not _meaningful(value):
        raise ContractError("The contract needs Tier and Budget: `<tier>, <AI credits>`")
    match = re.fullmatch(r"`?([\w-]+)`?\s*[,;]\s*(.+)", value.strip())
    if match is None:
        raise ContractError(f"Tier and Budget must read `<tier>, <AI credits>`, not {value!r}")
    tier, known = canonical_tier(match.group(1)), list(names)
    if tier not in known:
        raise ContractError(f"Unknown Tier {tier!r}; use one of {', '.join(known)}")
    kind = contract.fields["kind"]
    if kind.startswith("hitl-") and tier != DECIDE_TIER:
        raise ContractError(f"A {kind} contract needs Tier {DECIDE_TIER}, not {tier}")
    return tier, _budget(match.group(2))


def _form_profile(contract: WorkContract, known: Mapping[str, Tier]) -> ExecutionProfile:
    tier, budget = tier_budget(contract, known)
    return ExecutionProfile(tier, known[tier].model, budget)


def declared_profile(contract: WorkContract | None, known: Mapping[str, Tier] | None) -> ExecutionProfile | None:
    """The valid declared profile, or None when execution profiles are off or the contract declares no valid one."""
    if contract is None or known is None:
        return None
    try:
        return execution_profile(contract, known)
    except ContractError:
        return None


def budget_profile(contract: WorkContract | None, known: Mapping[str, Tier] | None) -> ExecutionProfile | None:
    """The contract's Tier and Budget, whether or not execution profiles are configured: the declared profile with
    them, else the contract form's Tier and Budget over the default tiers, with no model. None when none is declared."""
    if known is not None:
        return declared_profile(contract, known)
    if contract is None or contract.form != "contract":
        return None
    try:
        tier, budget = tier_budget(contract, DEFAULT_TIERS)
    except ContractError:
        return None
    return ExecutionProfile(tier, None, budget)


def evaluate_gates(
    contract: WorkContract,
    results: Sequence[GateResult],
    subject: Subject,
) -> GateDecision:
    if subject.contract_revision != contract.revision:
        raise ContractError("Evaluation subject does not match the current contract revision")
    definitions = {gate.key: gate for gate in contract.gates}
    evidence: dict[tuple[str, str], GateResult] = {}
    for result in results:
        if result.key not in definitions:
            raise ContractError("Evidence refers to an undeclared criterion/evaluator")
        if result.key in evidence:
            raise ContractError("Duplicate criterion/evaluator evidence")
        evidence[result.key] = result
    blockers: list[str] = []
    for gate in contract.gates:
        if not gate.required:
            continue
        prefix = f"{gate.criterion} ({gate.evaluator})"
        proof = evidence.get(gate.key)
        if proof is None:
            blockers.append(f"{prefix}: missing evidence")
        elif proof.subject != subject:
            blockers.append(f"{prefix}: stale or mismatched evidence subject")
        elif proof.verdict != "passed":
            blockers.append(f"{prefix}: {proof.verdict}")
        elif not proof.sources or not all(source.strip() for source in proof.sources):
            blockers.append(f"{prefix}: missing evidence source")
    return GateDecision(tuple(blockers))


def evaluate_completion(
    contract: WorkContract,
    results: Sequence[GateResult],
    subject: Subject,
    facts: CompletionFacts,
) -> GateDecision:
    """Check declared facts and gates, not native authority, source readability or GitHub integration."""
    blockers = list(evaluate_gates(contract, results, subject).blockers)
    if facts.actor != "Delivery Lead" or facts.assigned_issue != facts.closing_issue:
        blockers.append("Only the assigned owning Delivery Lead may close its one assigned issue")
    if facts.blocked:
        blockers.append("Unresolved wait or blocker prevents completion")
    if facts.repository_changed:
        if facts.pr is None or not facts.checks_passed or not facts.merged_to_main:
            blockers.append("Repository changes require the issue's PR, current-head checks and main integration")
    elif facts.pr is not None or facts.checks_passed or facts.merged_to_main:
        blockers.append("Evidence-only completion cannot hide a PR or claim inapplicable integration")
    return GateDecision(tuple(blockers))


REVISION = re.compile(r"sha256:[0-9a-f]{64}")
# Wording that makes a required gate's subject, pass rule or evidence exist only after merge.
POST_MERGE = re.compile(r"\b(post[- ]merge|after (?:the )?merg(?:e|ing)|once merged|after integration)\b", re.I)
WORKFLOW_GATE = r"(?:CI|GitHub Actions|fast[- ]gate|pre[- ]?merge|merge|merged)"
WORKFLOW_EVALUATOR = re.compile(rf"{WORKFLOW_GATE}(?:\s*(?:,|and|/|\+)\s*{WORKFLOW_GATE})*", re.I)
WORKFLOW_PROOF = (
    r"\b(?:fast[- ]gate\s+(?:pass(?:es|ed)?|green|success|runs?|evidence|checks?)"
    r"|(?:CI|GitHub Actions)\s+(?:gate|runs?|checks?|pass(?:es|ed)?|green|success|evidence|logs?|results?)"
    r"|pre[- ]?merge\s+(?:pass(?:es|ed)?|green|success|checks?|gate|run|evidence)"
    r"|(?:PR|pull request|branch|changes?)\s+(?:(?:is|are)\s+)?merged"
    r"|merged\s+(?:to|into)\s+{branch}|merge\s+(?:commit|completed|success)"
    r"|integrated\s+(?:into|to)\s+{branch}|check[- ]runs?)\b"
)


def workflow_proof(default_branch: str) -> re.Pattern[str]:
    """Wording that names workflow CI, premerge or integration into the default branch as task proof."""
    branch = rf"(?:the\s+)?(?:default\s+branch|{re.escape(default_branch)})"
    return re.compile(WORKFLOW_PROOF.replace("{branch}", branch), re.I)


PROOF_VERDICTS = frozenset({"pass", "fail", "inconclusive"})


def human_handle(gate: Gate) -> str | None:
    """The GitHub login a human gate names, or None for hard and agentic gates."""
    match = HUMAN_GATE.match(gate.evaluator)
    return match.group(1) if match else None


def required_criteria(contract: WorkContract) -> tuple[str, ...]:
    return tuple(dict.fromkeys(gate.criterion for gate in contract.gates if gate.required))


def post_merge_criteria(contract: WorkContract) -> tuple[str, ...]:
    """Required criteria whose proof would exist only after merge; a repository-changing contract refuses them."""
    return tuple(
        dict.fromkeys(
            gate.criterion
            for gate in contract.gates
            if gate.required and POST_MERGE.search(" ".join((gate.inputs, gate.pass_rule, gate.evidence)))
        )
    )


def workflow_owned_criteria(contract: WorkContract, default_branch: str | None = None) -> tuple[str, ...]:
    """Required task gates cannot require workflow acceptance before they can be queued."""
    proof = workflow_proof(default_branch if default_branch is not None else kit_default_branch())
    return tuple(
        dict.fromkeys(
            gate.criterion
            for gate in contract.gates
            if gate.required
            and (
                any(
                    WORKFLOW_EVALUATOR.fullmatch(JUDGE_PREFIX.sub("", value.strip()))
                    for value in (gate.evaluator, gate.inputs, gate.pass_rule, gate.evidence)
                )
                or proof.search(" ".join((gate.evaluator, gate.inputs, gate.pass_rule, gate.evidence)))
            )
        )
    )


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def proof_problems(contract: WorkContract, proof: object) -> list[str]:
    """Why proof criteria do not give every required criterion a readable pass for an exact subject."""
    if not isinstance(proof, dict) or not isinstance(proof.get("criteria"), list):
        return ["proof needs a criteria list"]
    problems: list[str] = []
    verdicts: dict[str, str] = {}
    subjects: dict[str, set[str]] = {}
    for gate in contract.gates:
        subjects.setdefault(gate.criterion, set()).add(gate.inputs)
    for entry in proof["criteria"]:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"id", "verdict", "subject", "evidence"}
            or not _text(entry["id"])
            or entry["verdict"] not in PROOF_VERDICTS
            or not _text(entry["subject"])
            or not isinstance(entry["evidence"], list)
        ):
            problems.append("proof entries need id, pass/fail/inconclusive verdict, exact subject and evidence list")
            continue
        if entry["id"] not in subjects:
            problems.append(f"{entry['id']} is not a declared criterion")
        elif entry["subject"] not in subjects[entry["id"]]:
            expected = " or ".join(repr(text) for text in sorted(subjects[entry["id"]]))
            problems.append(f"{entry['id']} subject must be its Gates Subject/inputs text verbatim: {expected}")
        elif entry["id"] in verdicts:
            problems.append(f"{entry['id']} has duplicate verdicts")
        elif entry["verdict"] == "pass" and not (entry["evidence"] and all(_text(e) for e in entry["evidence"])):
            problems.append(f"{entry['id']}: pass without readable evidence")
            verdicts[entry["id"]] = "inconclusive"
        else:
            verdicts[entry["id"]] = entry["verdict"]
    for criterion in required_criteria(contract):
        if verdicts.get(criterion) != "pass":
            problems.append(f"{criterion}: {verdicts.get(criterion, 'missing')}")
    return problems
