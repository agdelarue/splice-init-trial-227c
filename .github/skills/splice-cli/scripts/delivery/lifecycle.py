"""States, checkpoint records, state derivation and effect execution shared by the role CLIs and the queue step."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

from delivery import learnings as closure
from delivery import usage as session_usage
from delivery.contract import (
    DEFAULT_TIERS,
    OUTCOMES,
    RELATIONS,
    REVISION,
    TRACED_KINDS,
    Classification,
    ContractError,
    ExecutionProfile,
    WorkContract,
    budget_profile,
    classification,
    contract_mode,
    declared_kind,
    declared_outcome,
    declared_relation,
    execution_profile,
    human_handle,
    parse_contract,
    post_merge_criteria,
    proof_problems,
    required_criteria,
    revision,
    tier_budget,
    validate_contract,
    workflow_owned_criteria,
)
from delivery.contract import (
    KINDS as CONTRACT_KINDS,
)
from delivery.github import (
    APPROVED,
    DONE,
    DRAFT,
    INPUT_NEEDED,
    LANES,
    MERGING,
    WORKING,
    Comment,
    GhClient,
    GitHub,
    GitRepo,
    Issue,
    Job,
    Pull,
    Repo,
    Run,
    Runner,
    Settings,
    Status,
    UnavailableError,
    load_settings,
    remote_matches,
    utc_now,
)
from delivery.specs import (
    Catalog,
    SpecError,
    catalog,
    changed_implemented_features,
    classification_change_errors,
    test_markers,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from delivery.common import Workflow

MARKER = "<!-- splice-delivery:v1 -->"
KINDS = frozenset(
    {
        "approval",
        "dispatch",
        "acknowledgement",
        "amendment",
        "proof",
        "pause",
        "answer",
        "shelve",
        "queue",
        "release",
        "acceptance",
        "report",
        "ack",
        "learnings",
        "usage",
        "learning-outcome",
    }
)
# Project fields a `usage` record mirrors, by usage field; each is looked up by name on the configured Project.
USAGE_PROJECT_FIELDS = (
    ("Tier", "tier"),
    ("Model", "model"),
    ("Budget", "budget_credits"),
    ("AI credits used", "credits_used"),
    ("Agent-min", "active_min"),
    ("Elapsed min", "elapsed_min"),
    ("Resource coverage", "coverage"),
)
BUDGET_FIELDS = ("spent", "budget", "completion_pct", "remaining_credits")
# The five direct-human cases a pause into Input needed names; an agent clarification is none of them.
INTERVENTION_CASES = (
    "intent-change",
    "boundary-expansion",
    "cannot-converge",
    "budget-beyond-delegation",
    "human-signoff",
)
# A delegated Budget extension recorded while Working: only an existing scoped human delegation authorizes it.
BUDGET_AUTHORITIES = frozenset({"delegated-assistant"})
# A legacy answer's budget extension, written before human Budget changes went through amendments.
LEGACY_BUDGET_AUTHORITIES = frozenset({"human", "delegated-assistant"})
# Whether a recorded human response changes the contract: `required` makes resume wait for an approved amendment.
AMENDMENT_NEEDS = ("required", "none")
# `assistant`: the Factory Assistant approves an afk-spec, afk-deliver or afk-fix contract itself, citing what the
# human already accepted (a decision record, approved requirements, a reproduced symptom) as the source.
# `full-failure-reporter`: the failure reporter approving only the full CI failure contract it filed.
APPROVAL_AUTHORITIES = frozenset({"human", "delegated-assistant", "assistant", "full-failure-reporter"})
# What an afk-fix of tests, CI or tooling records instead of restored requirement IDs.
NO_BEHAVIOR_CHANGE = "no-behavior-change"
SPEC_REVIEW_VERDICTS = frozenset({"mirrors", "differs"})
ACTORS = frozenset({"lead", "assistant", "workflow"})
PHASES = ("none", "queued", "ci", "premerge", "finalizing")
# Terminal laneless state of an issue closed as duplicate or not planned with no item in the configured Project.
CLOSED_NOT_DELIVERED = "Closed, not delivered"
UNDELIVERED_REASONS = frozenset({"duplicate", "not_planned"})
# Lanes a grouping parent may close from; Done admits the retry of a closure whose lane write landed.
PARENT_LANES = (DRAFT, APPROVED, DONE)
REPORT_FLAGS = ("pause-unreported", "completion-unreported")
SHA = re.compile(r"[0-9a-f]{40}")
# How long `queue` re-reads a lagging GitHub readback before refusing, and how often.
QUEUE_READBACK_SECONDS = 60
READBACK_POLL_SECONDS = 2
# The commands each role may be offered, by lane, when the observed state is consistent.
ROLE_COMMANDS: dict[str, dict[str, tuple[str, ...]]] = {
    "lead": {
        DRAFT: ("status",),
        APPROVED: ("status", "start"),
        WORKING: ("status", "proof", "queue", "pause", "answer", "complete"),
        INPUT_NEEDED: ("status", "answer", "resume"),
        MERGING: ("status", "pause", "watch"),
        DONE: ("status",),
    },
    "assistant": {
        DRAFT: ("status", "validate", "approve", "amend"),
        APPROVED: ("status", "validate", "dispatch", "shelve"),
        WORKING: ("status",),
        INPUT_NEEDED: ("status", "validate", "amend", "shelve"),
        MERGING: ("status",),
        DONE: ("status",),
    },
}
COMMAND_KIND = {
    "acknowledgement": "start",
    "approval": "approve",
    "queue": "queue",
    "pause": "pause",
    "answer": "resume",
    "shelve": "shelve",
    "release": "release",
}
COMMAND_ROLE = {
    "start": "lead",
    "queue": "lead",
    "pause": "lead",
    "answer": "lead",
    "resume": "lead",
    "complete": "lead",
    "approve": "assistant",
    "shelve": "assistant",
    "amend": "assistant",
    "release": "workflow",
    "merge": "workflow",
}


class RefusalError(Exception):
    def __init__(self, code: str, reason: str, *, retryable: bool = False) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.retryable = retryable


class PartialWriteError(Exception):
    """Some ordered writes happened, or a read failed; the same operation must be retried to finish."""

    def __init__(self, reason: str, remaining: list[str], changed: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.remaining = remaining
        self.changed = changed


def compact(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Record:
    id: int
    url: str
    author: str
    data: dict[str, Any]
    created_at: str = ""

    @property
    def kind(self) -> str:
        return str(self.data["kind"])

    @property
    def operation(self) -> str:
        return str(self.data["operation"])

    @property
    def source(self) -> str:
        return str(self.data["from"])

    @property
    def target(self) -> str:
        return str(self.data["to"])

    @property
    def contract(self) -> str:
        return str(self.data["contract"])

    def ext(self, key: str) -> Any:
        return self.data.get(key)


def format_record(data: dict[str, Any]) -> str:
    return f"{MARKER}\n```json\n{compact(data)}\n```\n"


def _strings(value: object, *, nullable: bool = False) -> bool:
    return (nullable and value is None) or (isinstance(value, str) and bool(value.strip()))


def chat_target(link: str) -> tuple[str, str, tuple[tuple[str, str], ...]] | None:
    """The native chat identity of an exact chat link, or None when it is not one."""
    try:
        parsed = urlsplit(link)
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    fields = dict(pairs)
    if (
        parsed.scheme != "agent-host-session"
        or not parsed.netloc
        or parsed.fragment
        or any(character.isspace() for character in link)
        or len(fields) != len(pairs)
        or any(not value for value in fields.values())
    ):
        return None
    return parsed.netloc, parsed.path, tuple(sorted(pairs))


def _same_chat(source: str | None, chat: str) -> bool:
    """An answer source names this exact native chat."""
    return isinstance(source, str) and chat_target(source) is not None and chat_target(source) == chat_target(chat)


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value >= 0


def _require(condition: object) -> None:
    if not condition:
        raise ValueError("required record field is missing or invalid")


def _check_legacy_answer(answer: dict[str, Any]) -> None:
    """An answer written before direct-human intervention records: quote and source together or both null (an
    amendment alone), and a budget extension of human or delegated authority."""
    _require(set(answer) - {"budget"} == {"revision", "source", "quote"})
    if "budget" in answer:
        extension = answer["budget"]
        _require(isinstance(extension, dict) and set(extension) == {"limit", "authority", "delegation"})
        _require(isinstance(extension["limit"], int) and not isinstance(extension["limit"], bool))
        _require(extension["limit"] > 0 and extension["authority"] in LEGACY_BUDGET_AUTHORITIES)
        _require(_strings(extension["delegation"], nullable=extension["authority"] != "delegated-assistant"))
    _require(_strings(answer["source"], nullable=True) and _strings(answer["quote"], nullable=True))
    _require((answer["source"] is None) == (answer["quote"] is None))


def _check_extension(data: dict[str, Any]) -> None:
    kind = data["kind"]
    if "classification" in data:
        typed = data["classification"]
        _require(isinstance(typed, dict) and set(typed) in ({"outcome", "relation"}, {"kind"}))
        if "kind" in typed:
            _require(typed["kind"] in CONTRACT_KINDS)
        else:
            _require(typed["outcome"] in OUTCOMES and typed["relation"] in RELATIONS[typed["outcome"]])
    if kind == "acknowledgement":
        ack = data["acknowledgement"]
        _require(
            isinstance(ack, dict) and REVISION.fullmatch(str(ack.get("revision"))) and _strings(ack.get("assignment"))
        )
        binding = ack.get("binding")
        _require(isinstance(binding, dict) and set(binding) == {"branch", "worktree"})
        _require(all(_strings(value) for value in binding.values()))
    elif kind == "approval":
        approval = data["approval"]
        _require(isinstance(approval, dict) and REVISION.fullmatch(str(approval.get("revision"))))
        _require(approval.get("decision") == "approved" and _strings(approval.get("source")))
        _require(approval.get("authority") in APPROVAL_AUTHORITIES)
        _require(_strings(approval.get("delegation"), nullable=approval["authority"] != "delegated-assistant"))
        _require(_strings(approval.get("budget_reason"), nullable=True))
    elif kind == "amendment":
        _require(REVISION.fullmatch(str(data["previous_contract"])))
        approval = data["approval"]
        _require(isinstance(approval, dict) and _strings(approval.get("new")))
        _require(_strings(approval.get("previous"), nullable=True))
        _require(_strings(approval.get("budget_reason"), nullable=True))
        _require(isinstance(data["affected"], list))
    elif kind == "proof":
        _require(isinstance(data["criteria"], list) and isinstance(data["commands"], list))
        proof = data["proof"]
        _require(isinstance(proof, dict) and set(proof) == {"base", "tip", "diff"})
    elif kind == "pause":
        _require(_strings(data["reason"]) and _strings(data["next_actor"]))
        # A legacy pause (written before direct-human intervention records) carries no `intervention`.
        if "intervention" in data:
            intervention = data["intervention"]
            _require(
                isinstance(intervention, dict)
                and set(intervention) == {"case", "lead_chat", "question", "notification_required"}
            )
            _require(intervention["case"] in INTERVENTION_CASES and intervention["notification_required"] is True)
            _require(isinstance(intervention["lead_chat"], str) and chat_target(intervention["lead_chat"]) is not None)
            _require(_strings(intervention["question"]))
            _require(("review" in data) == (intervention["case"] == "human-signoff"))
            _require(("budget" in data) == (intervention["case"] == "budget-beyond-delegation"))
        if "review" in data:
            review = data["review"]
            _require(isinstance(review, dict) and set(review) == {"criterion", "login"})
            _require(_strings(review["criterion"]) and _strings(review["login"]))
        if "budget" in data:
            budget = data["budget"]
            # `session_spent` (this session's share of `spent`) is recorded since spend became cumulative.
            _require(isinstance(budget, dict) and set(budget) - {"session_spent"} == set(BUDGET_FIELDS))
            _require(_number(budget.get("session_spent", 0)))
            _require(all(_number(budget[key]) for key in BUDGET_FIELDS) and 0 <= budget["completion_pct"] <= 100)
    elif kind == "usage":
        record = data["usage"]
        _require(data["actor"] == "lead" and data["from"] == data["to"] == DONE and isinstance(record, dict))
        _require(set(record) == {"event", *session_usage.USAGE_FIELDS} and _strings(record["event"]))
        _require(record["schema"] == 1 and record["issue"] == data["issue"] and REVISION.fullmatch(record["contract"]))
        _require(record["coverage"] in {"complete", "partial"})
    elif kind == "answer":
        answer = data["answer"]
        _require(isinstance(answer, dict) and REVISION.fullmatch(str(answer.get("revision"))))
        if "event" not in answer:
            _check_legacy_answer(answer)
            return
        _require(set(answer) - {"budget", "response", "amendment"} == {"revision", "source", "quote", "event"})
        _require(_strings(answer["source"]) and _strings(answer["quote"]) and _strings(answer["event"]))
        lanes = (data["from"], data["to"])
        # A human response (Input needed kept), a resume resolving it, or a delegated extension (Working kept).
        if lanes == (INPUT_NEEDED, INPUT_NEEDED):
            _require(answer.get("amendment") in AMENDMENT_NEEDS and "response" not in answer and "budget" not in answer)
        elif lanes == (INPUT_NEEDED, WORKING):
            _require(_strings(answer.get("response")) and "amendment" not in answer and "budget" not in answer)
        else:
            _require(lanes == (WORKING, WORKING) and "response" not in answer and "amendment" not in answer)
            extension = answer.get("budget")
            _require(isinstance(extension, dict) and set(extension) == {"limit", "authority", "delegation"})
            _require(isinstance(extension["limit"], int) and not isinstance(extension["limit"], bool))
            _require(extension["limit"] > 0 and extension["authority"] in BUDGET_AUTHORITIES)
            _require(_strings(extension["delegation"]))
    elif kind == "report":
        _require(data.get("usage_recorded", True) is True)
        report = data["report"]
        _require(data["actor"] == "lead" and isinstance(report, dict) and _strings(report.get("event")))
        _require(report.get("flag") in REPORT_FLAGS)
        # Pause and completion reports carry their content, never a message link.
        content = report.get("content")
        _require(set(report) - {"notification"} == {"event", "flag", "assistant", "content"})
        _require(isinstance(report["assistant"], str) and chat_target(report["assistant"]) is not None)
        _require(isinstance(content, dict) and _strings(content.get("summary")))
        # A pause report without `notification` is legacy; a new one attests the already-sent notification.
        if "notification" in report:
            notification = report["notification"]
            _require(report["flag"] == "pause-unreported" and isinstance(notification, dict))
            _require(set(notification) == {"source", "lead_chat", "question"})
            _require(all(_strings(value) for value in notification.values()) and _strings(content.get("issue")))
    elif kind == "learnings":
        record = data["learnings"]
        _require(data["actor"] == "lead" and data["from"] == data["to"] == DONE and isinstance(record, dict))
        _require(set(record) == {"event", "entries"} and _strings(record["event"]))
        _require(closure.parse_entries({"entries": record["entries"]}) == record["entries"])
    elif kind == "learning-outcome":
        outcome = data["outcome"]
        _require(data["actor"] == "assistant" and isinstance(outcome, dict))
        _require(set(outcome) == {"learnings", "entry", "result", "source"} and _strings(outcome["learnings"]))
        _require(isinstance(outcome["entry"], int) and not isinstance(outcome["entry"], bool) and outcome["entry"] > 0)
        _require(outcome["result"] in closure.OUTCOMES and _strings(outcome["source"]))
    elif kind == "ack":
        ack = data["ack"]
        _require(data["actor"] == "assistant" and isinstance(ack, dict) and set(ack) == {"event", "source"})
        _require(_strings(ack["event"]) and _strings(ack["source"]))
    elif kind == "shelve":
        shelve = data["shelve"]
        _require(isinstance(shelve, dict) and _strings(shelve.get("source")))
    elif kind in {"queue", "release", "acceptance"}:
        _require(kind == "acceptance" or isinstance(data["pr"], int))
        if kind == "queue":
            _require(_strings(data["queued_at"]) and _strings(data["proof"]))
        if kind == "release":
            refusal = data["refusal"]
            _require(isinstance(refusal, dict) and _strings(refusal.get("code")))
        if kind == "acceptance":
            _require(isinstance(data["criteria"], list))
            if "decision_record" in data:
                record = data["decision_record"]
                _require(isinstance(record, dict) and set(record) == {"url", "text"})
                _require(_strings(record["url"]) and _strings(record["text"]))
    elif kind == "dispatch":
        dispatch = data["dispatch"]
        _require(isinstance(dispatch, dict) and dispatch.get("phase") in {"reservation", "lead"})
        _require(REVISION.fullmatch(str(dispatch.get("revision"))))
        _require(isinstance(dispatch.get("assistant"), str) and chat_target(dispatch["assistant"]) is not None)
        if dispatch["phase"] == "reservation":
            # Only the digest of the single-use start token is recorded.
            _require(REVISION.fullmatch(str(dispatch.get("token"))))
            _require(_strings(dispatch.get("supersedes"), nullable=True))
        else:
            _require(isinstance(dispatch.get("lead"), str) and chat_target(dispatch["lead"]) is not None)


def check_record(data: object, issue: int) -> dict[str, Any]:
    """The record if it has the exact common fields and its kind's extension fields; ValueError otherwise."""
    if not isinstance(data, dict):
        raise ValueError("malformed delivery record: not an object")
    if isinstance(data.get("usage"), dict):
        from delivery.contract import canonical_tier

        usage = {key: value for key, value in data["usage"].items() if key != "effort"}
        if isinstance(usage.get("tier"), str):
            usage["tier"] = canonical_tier(usage["tier"])
        data = {**data, "usage": usage}
    try:
        _require(data.get("schema") == 1 and data.get("kind") in KINDS and data.get("issue") == issue)
        uuid.UUID(str(data.get("operation")))
        _require(data.get("actor") in ACTORS and _strings(data.get("owner"), nullable=True))
        _require(REVISION.fullmatch(str(data.get("contract"))))
        _require(data.get("from") in LANES and data.get("to") in LANES)
        subject = data.get("subject")
        _require(
            subject is None
            or (
                isinstance(subject, dict)
                and set(subject) == {"head", "diff", "proof"}
                and (subject["head"] is None or SHA.fullmatch(str(subject["head"])) is not None)
                and (subject["diff"] is None or REVISION.fullmatch(str(subject["diff"])) is not None)
            )
        )
        evidence = data.get("evidence")
        _require(isinstance(evidence, list) and all(_strings(item) for item in evidence))
        _require(_strings(data.get("reason"), nullable=True))
        _check_extension(data)
    except (ValueError, TypeError, KeyError) as error:
        raise ValueError(f"malformed delivery record: {error}") from error
    return data


def parse_record(comment: Comment, issue: int, trusted: frozenset[str]) -> Record | None:
    """None for an ordinary comment and for any comment of an account outside the trusted authors (K4: only trusted
    accounts count, so an outsider's marked comment is ignored, not malformed); ValueError for a trusted marked
    comment that is not an exact delivery record."""
    if not comment.body.startswith(MARKER) or comment.author not in trusted:
        return None
    match = re.fullmatch(re.escape(MARKER) + r"\n```json\n(.*)\n```\n?", comment.body, re.DOTALL)
    if match is None:
        raise ValueError("marked comment is not an exact delivery record")
    try:
        data = json.loads(match[1])
    except json.JSONDecodeError as error:
        raise ValueError("delivery record JSON is unreadable") from error
    return Record(comment.id, comment.url, comment.author, check_record(data, issue), comment.created_at)


def new_record(
    kind: str,
    *,
    issue: int,
    actor: str,
    owner: str | None,
    contract: str,
    source: str,
    target: str,
    operation: str,
    subject: dict[str, Any] | None = None,
    evidence: list[str] | None = None,
    reason: str | None = None,
    **extension: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": 1,
        "operation": operation,
        "kind": kind,
        "issue": issue,
        "actor": actor,
        "owner": owner,
        "contract": contract,
        "from": source,
        "to": target,
        "subject": subject,
        "evidence": evidence or [],
        "reason": reason,
        **extension,
    }
    return check_record(data, issue)


def result(
    command: str,
    issue: int,
    *,
    ok: bool = True,
    operation: str | None = None,
    state: str | None = None,
    phase: str = "none",
    changed: bool = False,
    allowed: list[str] | tuple[str, ...] = (),
    evidence: list[str] | None = None,
    refusal: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """The one JSON object every CLI prints: exit 0 verified success, 2 refusal, 3 partial/unavailable."""
    return {
        "schema": 1,
        "ok": ok,
        "command": command,
        "issue": issue,
        "operation": operation,
        "state": state,
        "phase": phase,
        "changed": changed,
        "allowed_commands": list(allowed),
        "evidence": evidence or [],
        "refusal": refusal,
        **extra,
    }


def with_final_action(value: dict[str, Any], role: str) -> dict[str, Any]:
    """A Done Lead closes first; the DONE rename and then the completion message, last, come only after `close`
    recorded its closure. Code records content, never sends messages. Assistant results carry the `archive_chat`
    action from `reporting`, which needs the observed records."""
    if role != "lead" or value.get("state") != DONE:
        return value
    close_action = value.get("close_action")
    if close_action is not None:
        then = "Run close; the DONE rename is offered only after it records the closure"
        return {**value, "final_action": {**close_action, "then": then}}
    action = value.get("report_action")
    if action is not None and "pause-unreported" in value.get("flags", []):
        return {**value, "final_action": {**action, "then": "Report the pause; the DONE rename follows"}}
    closed = value.get("closed_action")
    if closed is not None:
        then = "Rename first, then send this report to the Assistant as your last action and end your turn"
        return {**value, "final_action": {**closed, "then": then}}
    return value


def exit_code(value: dict[str, Any]) -> int:
    if value["ok"]:
        return 0
    return 3 if value.get("remaining") is not None or value["refusal"]["code"] == "state-unavailable" else 2


@dataclass
class Observed:
    """Readable source facts for one issue; derivation never guesses a replacement lane."""

    settings: Settings
    issue: Issue
    records: list[Record]
    malformed: list[str]
    revision: str
    contract: WorkContract | None
    pulls: list[Pull]
    pr: Pull | None
    statuses: dict[str, Status] = field(default_factory=dict)
    runs: list[Run] = field(default_factory=list)

    def latest(self, *kinds: str, after: int = 0) -> Record | None:
        """The latest record of these kinds; an acknowledgement other than the issue's start is inert and skipped."""
        start = self.start if "acknowledgement" in kinds else None
        return next(
            (
                r
                for r in reversed(self.records)
                if r.kind in kinds and r.id > after and (r.kind != "acknowledgement" or r == start)
            ),
            None,
        )

    def since(self, record: Record | None) -> list[Record]:
        return [r for r in self.records if record is None or r.id > record.id]

    def _dispatch(self) -> tuple[Record | None, Record | None]:
        """The start and the current reservation since the last shelving. A start counts only when its assignment is
        the reservation current when it was recorded: a start with a token a later re-dispatch voided, or a second
        start that lost a race, is inert. Once a Lead started, a later reservation is void."""
        current: Record | None = None
        for record in self.since(self.latest("shelve")):
            if record.kind == "dispatch" and _phase(record) == "reservation":
                current = record
            elif (
                record.kind == "acknowledgement"
                and current is not None
                and record.data["acknowledgement"]["assignment"] == current.url
            ):
                return record, current
        return None, current

    @property
    def reservation(self) -> Record | None:
        """The current dispatch reservation: the started one, else the latest one not voided by a later shelving."""
        return self._dispatch()[1]

    @property
    def start(self) -> Record | None:
        """The start checkpoint that used the then-current reservation's token since the last shelving."""
        return self._dispatch()[0]

    @property
    def owner(self) -> str | None:
        """The started Lead's identity: its bound worktree and branch."""
        start = self.start
        return None if start is None else str(start.data["owner"])

    @property
    def binding(self) -> dict[str, str] | None:
        start = self.start
        return None if start is None else dict(start.data["acknowledgement"]["binding"])

    @property
    def lead_chat(self) -> str | None:
        """The Lead chat link the Assistant recorded with `dispatch --lead` for the current reservation."""
        reservation = self.reservation
        if reservation is None:
            return None
        chats = [r for r in self.since(reservation) if r.kind == "dispatch" and _phase(r) == "lead"]
        return str(chats[-1].data["dispatch"]["lead"]) if chats else None

    def reservation_for(self, event: Record | None = None) -> Record | None:
        return reservation_for(self.records, event)

    def assistant_for(self, event: Record | None = None) -> str | None:
        """The originating Assistant chat of the latest reservation (before `event`, if given)."""
        return assistant_for(self.records, event)

    def learnings_for(self, acceptance: Record) -> Record | None:
        return next(
            (
                record
                for record in self.since(acceptance)
                if record.kind == "learnings" and record.data["learnings"]["event"] == acceptance.url
            ),
            None,
        )

    def usage_for(self, acceptance: Record) -> Record | None:
        return next(
            (
                record
                for record in self.since(acceptance)
                if record.kind == "usage" and record.data["usage"]["event"] == acceptance.url
            ),
            None,
        )

    def report_for(self, acceptance: Record) -> Record | None:
        """The completion report `close` recorded for this acceptance."""
        return next(
            (
                record
                for record in self.since(acceptance)
                if record.kind == "report"
                and record.data["report"]["event"] == acceptance.url
                and record.data["report"]["flag"] == "completion-unreported"
            ),
            None,
        )

    def closed(self, acceptance: Record) -> bool:
        """`close` recorded every closure checkpoint for this acceptance: learnings, usage and the completion report.
        Only a legacy closure, whose report predates usage on every closure (no `usage_recorded` marker), may lack
        the usage record."""
        report = self.report_for(acceptance)
        if self.learnings_for(acceptance) is None or report is None:
            return False
        return self.usage_for(acceptance) is not None or not report.data.get("usage_recorded")

    def learnings_missing(self, acceptance: Record) -> bool:
        """Closure learnings are required for every acceptance and not yet recorded for this one."""
        return acceptance.kind == "acceptance" and self.learnings_for(acceptance) is None

    @property
    def unreported(self) -> list[tuple[str, Record]]:
        return unreported_events(self.records)

    @property
    def owner_conflict(self) -> bool:
        """An answer by an owner other than the started Lead since the last shelving."""
        answers = {str(r.data["owner"]) for r in self.since(self.latest("shelve")) if r.kind == "answer"}
        return bool(answers - {self.owner})

    @property
    def acknowledged(self) -> str | None:
        """The revision the started Lead last acknowledged, at start or resume."""
        start = self.start
        if start is None:
            return None
        latest = next(
            (
                r
                for r in reversed(self.since(start))
                if r.kind == "answer"
                and r.data["owner"] == start.data["owner"]
                and r.source == INPUT_NEEDED
                and r.target == WORKING
            ),
            start,
        )
        if latest.kind == "acknowledgement":
            return str(latest.data["acknowledgement"]["revision"])
        return str(latest.data["answer"]["revision"])

    def approved(self, digest: str) -> Record | None:
        """The approval or approved amendment of exactly this contract digest since the latest shelving, which voids
        every earlier approval."""
        for record in reversed(self.since(self.latest("shelve"))):
            if record.kind == "approval" and record.data["approval"]["revision"] == digest:
                return record
            if record.kind == "amendment" and record.contract == digest:
                return record
        return None

    @property
    def proof(self) -> Record | None:
        """The started Lead's latest proof checkpoint."""
        start = self.start
        return None if start is None else self.latest("proof", after=start.id)

    @property
    def pause(self) -> Record | None:
        """The unresolved pause: the latest pause not resolved by a resume answer for it or a shelving."""
        current: Record | None = None
        for record in self.records:
            if record.kind == "pause":
                current = record
            elif current is not None and resolves(self.records, record, current):
                current = None
        return current

    def notification(self, pause: Record) -> Record | None:
        return notification_report(self.records, pause)

    def response(self, pause: Record) -> Record | None:
        return human_response(self.records, pause)

    @property
    def pause_request(self) -> Record | None:
        """A Merging pause the workflow has not yet applied by releasing the PR."""
        pause = self.pause
        if pause is None or pause.source != MERGING:
            return None
        return None if self.issue.lane == INPUT_NEEDED else pause

    @property
    def queue(self) -> Record | None:
        """The active queue entry: the latest queue record not superseded by a release, answer or start."""
        latest = self.latest("queue", "release", "answer", "acknowledgement", "acceptance")
        return latest if latest is not None and latest.kind == "queue" else None


def _phase(record: Record) -> str:
    return str(record.data["dispatch"]["phase"])


def read_records(comments: list[Comment], number: int, trusted: frozenset[str]) -> tuple[list[Record], list[str]]:
    """The trusted delivery records among an issue's comments, oldest first, and the malformed marked comments."""
    records: list[Record] = []
    malformed: list[str] = []
    for comment in comments:
        try:
            record = parse_record(comment, number, trusted)
        except ValueError as error:
            malformed.append(f"{comment.url}: {error}")
            continue
        if record is not None:
            records.append(record)
    records.sort(key=lambda record: record.id)
    return records, malformed


def reservation_for(records: list[Record], event: Record | None = None) -> Record | None:
    """The latest dispatch reservation (before `event`, if given)."""
    reservations = [
        record
        for record in records
        if record.kind == "dispatch" and _phase(record) == "reservation" and (event is None or record.id < event.id)
    ]
    return reservations[-1] if reservations else None


def assistant_for(records: list[Record], event: Record | None = None) -> str | None:
    """The originating Assistant chat the latest reservation (before `event`, if given) recorded."""
    reservation = reservation_for(records, event)
    return None if reservation is None else str(reservation.data["dispatch"]["assistant"])


def legacy(record: Record) -> bool:
    """A pause, answer or pause report written before direct-human intervention records: well-formed, settled by
    the earlier rules, never written again."""
    if record.kind == "pause":
        return "intervention" not in record.data
    if record.kind == "answer":
        return "event" not in record.data["answer"]
    if record.kind == "report":
        report = record.data["report"]
        return report["flag"] == "pause-unreported" and "notification" not in report
    return False


def notification_report(records: list[Record], pause: Record) -> Record | None:
    """The pause's owner's report attesting the already-sent notification to the dispatch Assistant, with the
    pause's Lead chat and question."""
    if legacy(pause):
        return None
    intervention = pause.data["intervention"]
    assistant = assistant_for(records, pause)
    return next(
        (
            record
            for record in records
            if record.id > pause.id
            and record.kind == "report"
            and not legacy(record)
            and record.data["owner"] == pause.data["owner"]
            and record.data["report"]["event"] == pause.url
            and record.data["report"]["flag"] == "pause-unreported"
            and record.data["report"]["assistant"] == assistant
            and record.data["report"]["notification"]["lead_chat"] == intervention["lead_chat"]
            and record.data["report"]["notification"]["question"] == intervention["question"]
        ),
        None,
    )


def human_response(records: list[Record], pause: Record) -> Record | None:
    """The latest human response to the pause, recorded Input needed to Input needed by its owner after the verified
    notification report; an answer before that report is out of order and never counts."""
    report = notification_report(records, pause)
    if report is None:
        return None
    responses = [
        record
        for record in records
        if record.id > report.id
        and record.kind == "answer"
        and not legacy(record)
        and record.source == record.target == INPUT_NEEDED
        and record.data["owner"] == pause.data["owner"]
        and record.data["answer"]["event"] == pause.url
    ]
    return responses[-1] if responses else None


def resolves(records: list[Record], record: Record, pause: Record) -> bool:
    """A shelving resolves any pause. A legacy pause is resolved by any later answer; a pause since is resolved only
    by its owner's resume answer, for that pause, after its verified notification report."""
    if record.id <= pause.id:
        return False
    if record.kind == "shelve":
        return True
    if record.kind != "answer":
        return False
    if legacy(pause):
        return True
    report = notification_report(records, pause)
    return (
        not legacy(record)
        and record.source == INPUT_NEEDED
        and record.target == WORKING
        and record.data["answer"]["event"] == pause.url
        and record.data["owner"] == pause.data["owner"]
        and report is not None
        and report.id < record.id
    )


def out_of_order_answers(records: list[Record]) -> list[Record]:
    """Human responses and resume answers recorded without an earlier verified notification report for their pause:
    never valid answers, reported as discrepancies."""
    pauses = {record.url: record for record in records if record.kind == "pause"}
    wrong = []
    for record in records:
        if record.kind != "answer" or legacy(record) or record.source != INPUT_NEEDED:
            continue
        pause = pauses.get(record.data["answer"]["event"])
        report = notification_report(records, pause) if pause is not None else None
        if report is None or report.id > record.id:
            wrong.append(record)
    return wrong


def unreported_events(records: list[Record]) -> list[tuple[str, Record]]:
    """Every direct-human pause and every acceptance not yet settled, oldest first, with its flag. A pause is settled
    only by its owner's report verifying the completed notification to the dispatch Assistant; an acceptance by its
    completion report or an Assistant ack. A legacy pause is flagged only when it named the dispatch Assistant, and
    settled by its owner's report or an answer whose source is that chat. Flags never expire."""
    pending = []
    for event in records:
        assistant = assistant_for(records, event)
        if event.kind == "acceptance":
            flag = "completion-unreported"
        elif event.kind == "pause" and (
            not legacy(event) or (assistant is not None and event.data["next_actor"] == assistant)
        ):
            flag = "pause-unreported"
        else:
            continue
        if flag == "pause-unreported" and not legacy(event):
            if notification_report(records, event) is None:
                pending.append((flag, event))
            continue
        settled = any(
            (
                record.kind == "report"
                and record.data["report"]["event"] == event.url
                and record.data["report"]["flag"] == flag
                and record.data["report"]["assistant"] == assistant
                and record.data["owner"] == event.data["owner"]
            )
            or (flag == "completion-unreported" and record.kind == "ack" and record.data["ack"]["event"] == event.url)
            or (
                flag == "pause-unreported"
                and record.kind == "answer"
                and event.url in record.data["evidence"]
                and assistant is not None
                and _same_chat(record.data["answer"]["source"], assistant)
            )
            for record in records
            if record.id > event.id
        )
        if not settled:
            pending.append((flag, event))
    return pending


def closure_pending(records: list[Record]) -> bool:
    """Whether the latest acceptance still lacks its completion report (recorded by `close`) and an Assistant ack:
    the sweep keeps the Lead's bound worktree until one exists."""
    acceptances = [record for record in records if record.kind == "acceptance"]
    if not acceptances:
        return False
    event = acceptances[-1]
    return not any(
        record.id > event.id
        and (
            (record.kind == "ack" and record.data["ack"]["event"] == event.url)
            or (
                record.kind == "report"
                and record.data["report"]["event"] == event.url
                and record.data["report"]["flag"] == "completion-unreported"
            )
        )
        for record in records
    )


def unaccepted_children(issue: Issue) -> tuple[list[int], list[int]]:
    """A grouping parent's open sub-issues and its cancelled ones: only a sub-issue closed as completed is
    accepted; one closed as not planned or duplicate proves nothing."""
    pending = [number for number, state, _reason in issue.sub_issues if state == "open"]
    cancelled = [number for number, state, reason in issue.sub_issues if state != "open" and reason != "completed"]
    return pending, cancelled


def children_accepted(issue: Issue) -> bool:
    return bool(issue.sub_issues) and unaccepted_children(issue) == ([], [])


def associated_pulls(pulls: list[Pull], number: int, base: str) -> list[Pull]:
    return [pull for pull in pulls if number in pull.closing_issues and pull.base_ref == base]


def observe(gh: GitHub, number: int, pulls: list[Pull] | None = None) -> Observed:
    """Read one issue's facts; `pulls` reuses an open-PR listing the caller already made."""
    settings = gh.settings
    issue = gh.issue(number)
    records, malformed = read_records(gh.comments(number), number, settings.trusted_authors)
    try:
        contract: WorkContract | None = parse_contract(
            issue.body, settings.default_branch, research_root=settings.specs.research
        )
    except ContractError:
        contract = None
    associated = associated_pulls(gh.open_pulls() if pulls is None else pulls, number, settings.default_branch)
    pr = associated[0] if len(associated) == 1 else None
    observed = Observed(settings, issue, records, malformed, revision(issue.body), contract, associated, pr)
    queue = observed.queue
    if pr is None and not pulls and queue is not None:
        observed.pr = gh.pull(int(queue.data["pr"]))
    if observed.pr is not None:
        observed.statuses = gh.statuses(observed.pr.head_sha)
        observed.runs = gh.runs(observed.pr.head_sha)
    return observed


def status_json(status: Status | None) -> dict[str, Any] | None:
    if status is None:
        return None
    try:
        value = json.loads(status.description)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) and value.get("v") == 1 else None


def stamp_record(observed: Observed) -> Record | None:
    """The queue record a trusted current-head stamp authenticates, or None (forged, stale, revoked or missing)."""
    status = observed.statuses.get(observed.settings.queue_context)
    queue = observed.queue
    value = status_json(status)
    if (
        status is None
        or status.state != "success"
        or status.creator not in observed.settings.trusted_authors
        or value is None
        or queue is None
        or observed.pr is None
        or value.get("issue") != observed.issue.number
        or value.get("record") != queue.id
        or queue.data.get("pr") != observed.pr.number
        or status.target_url != queue.url
    ):
        return None
    return queue


def active_runs(observed: Observed) -> list[Run]:
    return [run for run in observed.runs if run.status != "completed"]


def holder_run(runs: list[Run], slot: Status | None, workflow: Workflow) -> Run | None:
    """The slot holder's authorized run: the newest exact-head PR CI run created at or after its slot reservation."""
    since = slot.created_at if slot is not None else ""
    held = [run for run in runs if run.event == "pull_request" and workflow.owns(run.path) and run.created_at >= since]
    return max(held, key=lambda run: run.id) if held else None


def unclaimed_cancellation(jobs: list[Job]) -> list[Job] | None:
    """The cancelled jobs of an attempt when there are some and no runner claimed any of them, else None."""
    cancelled = [job for job in jobs if job.conclusion == "cancelled"]
    return cancelled if cancelled and not any(job.runner for job in cancelled) else None


def stranded(jobs: list[Job], runners: list[Runner]) -> list[Job] | None:
    """The jobs an attempt lost to a runner host outage, or None. Every cancelled job is unclaimed, no online runner
    covers any of their labels, and at least one of them is covered only by registered, offline self-hosted runners;
    those are returned. A cancellation no registered runner could serve (GitHub-hosted labels) is ordinary."""
    cancelled = unclaimed_cancellation(jobs)
    if cancelled is None:
        return None
    labelled = [job for job in cancelled if job.labels]
    if any(runner.online and job.labels <= runner.labels for job in labelled for runner in runners):
        return None
    covered = [job for job in labelled if any(job.labels <= runner.labels for runner in runners)]
    return covered or None


def outage_since(gh: GitHub, run_id: int, attempt: int) -> tuple[list[frozenset[str]], str] | None:
    """Walk back from `attempt` over consecutive attempts lost to a runner host outage: their stranded jobs' label
    sets and the time the earliest of them was queued, or None when `attempt` itself is not one."""
    labels: set[frozenset[str]] = set()
    since = None
    runners: list[Runner] | None = None
    for number in range(attempt, 0, -1):
        jobs = gh.jobs(run_id, number)
        if unclaimed_cancellation(jobs) is None:
            break
        if runners is None:
            runners = gh.runners()
        lost = stranded(jobs, runners)
        if lost is None:
            break
        labels |= {job.labels for job in lost}
        since = min(job.created_at for job in lost)
    return None if since is None else (sorted(labels, key=sorted), since)


def offline_report(run: Run, labels: list[frozenset[str]], since: str) -> dict[str, Any]:
    return {
        "code": "ci-host-offline",
        "labels": sorted({name for group in labels for name in group}),
        "since": since,
        "run": run.url,
    }


def host_offline(gh: GitHub, run: Run | None) -> dict[str, Any] | None:
    """`ci-host-offline` while the holder's rerun after attempts lost to a runner host outage still waits for a
    runner for their labels; every input is read from GitHub."""
    if run is None or run.status == "completed" or run.attempt < 2:
        return None
    chain = outage_since(gh, run.id, run.attempt - 1)
    if chain is None:
        return None
    if any(job.runner and job.labels in chain[0] for job in gh.jobs(run.id, run.attempt)):
        return None
    return offline_report(run, *chain)


def incomplete(observed: Observed) -> tuple[str, Record] | None:
    """The command whose recorded operation has unfinished ordered writes, with its operation record."""
    lane = observed.issue.lane
    latest = observed.latest(*COMMAND_KIND, "acceptance", "amendment")
    if latest is None:
        return None
    if latest.kind == "amendment":
        return ("amend", latest) if observed.revision != latest.contract else None
    if latest.kind == "pause" and latest.source == MERGING:
        return None
    if latest.kind == "release" and lane == INPUT_NEEDED and observed.pause is not None:
        return None
    if latest.kind == "release" and lane == WORKING and observed.pause_request is not None:
        return "release", latest  # the recorded pause is not yet applied
    command = _command(latest)
    if latest.target != lane:
        return (command, latest) if lane == latest.source else None
    if latest.kind == "queue" and observed.pr is not None:
        stamped = stamp_record(observed) is not None
        if not stamped or (observed.pr.draft and observed.settings.queue_label not in observed.pr.labels):
            return command, latest
    if latest.kind == "acceptance" and observed.issue.state != "closed":
        return command, latest
    if latest.kind == "approval" and observed.settings.ready_label not in observed.issue.labels:
        return command, latest
    return None


def _command(record: Record) -> str:
    if record.kind == "answer" and record.source == record.target:
        return "answer"  # a human response or a delegated extension, recorded without a lane change
    return COMMAND_KIND.get(record.kind) or ("complete" if record.data["actor"] == "lead" else "merge")


def derive(observed: Observed, role: str) -> dict[str, Any]:
    """`status`: declared lane, consistency of observed side effects, phase and the role's allowed commands."""
    issue, pr = observed.issue, observed.pr
    lane = issue.lane
    can_intake = (
        role == "assistant"
        and issue.state == "open"
        and lane is None
        and observed.contract is not None
        and not observed.records
        and not observed.malformed
        and not observed.pulls
    )
    undelivered = issue.state == "closed" and issue.reason in UNDELIVERED_REASONS
    if undelivered and not issue.has_item:
        return {
            "state": CLOSED_NOT_DELIVERED,
            "phase": "none",
            "consistent": True,
            "allowed_commands": ["status"],
            "discrepancies": [],
            "facts": _facts(observed),
        }
    problems = list(observed.malformed)
    if undelivered and lane != DONE:
        closure = str(issue.reason).replace("_", " ")
        problems.append(f"undelivered-card: closed as {closure} but on the board; remove it from the Project")
    elif lane not in LANES:
        fix = f"; run assistant intake --issue {issue.number}" if can_intake else ""
        problems.append(f"lane-unavailable: {lane!r}{fix}")
    if len(observed.pulls) > 1:
        problems.append("ambiguous-pr: several open default-branch PRs close this issue")
    if observed.owner_conflict:
        problems.append("owner-conflict: several owners since the last shelving")
    labelled = pr is not None and pr.state == "open" and observed.settings.queue_label in pr.labels
    stamped = stamp_record(observed) is not None
    slot = observed.statuses.get(observed.settings.slot_context)
    reserved = slot is not None and slot.state == "pending"
    runs = active_runs(observed)
    phase = "none"
    if lane in LANES and lane != DONE and issue.state != "open" and not undelivered:
        problems.append("closed-issue: only Done is closed")
    if lane in {WORKING, INPUT_NEEDED, MERGING} and observed.owner is None:
        problems.append("owner-missing: no start checkpoint binds a Lead")
    if lane in {DRAFT, APPROVED, WORKING, INPUT_NEEDED, DONE}:
        authority = [
            name
            for name, present in (
                ("queue-label", labelled),
                ("queue-authorization", stamped),
                ("slot-reservation", reserved),
                ("unauthorized-run", bool(runs)),
                ("non-draft-pr", pr is not None and pr.state == "open" and not pr.draft and lane != DONE),
            )
            if present
        ]
        problems += [f"{name}: {lane} holds no queue authorization or CI" for name in authority]
    if lane == DRAFT and observed.owner is not None:
        problems.append("active-owner: Draft has no active owner")
    if lane == APPROVED and observed.approved(observed.revision) is None:
        problems.append("approval-missing: Approved needs an approval of the current contract")
    if lane == INPUT_NEEDED and observed.pause is None:
        problems.append("pause-missing: Input needed needs an unresolved pause checkpoint")
    problems += [
        f"answer-out-of-order: {record.url} has no earlier verified notification report for its pause"
        for record in out_of_order_answers(observed.records)
    ]
    if lane == WORKING and observed.pause_request is not None:
        problems.append("pause-pending: the workflow applies the recorded pause after release")
    if lane == DONE and observed.latest("acceptance") is None and not children_accepted(issue):
        problems.append("acceptance-missing: Done needs an acceptance checkpoint")
    if lane == MERGING:
        phase = _merging_phase(observed, problems, stamped, reserved)
    pending = incomplete(observed)
    consistent = not problems and pending is None
    if pending is not None:
        problems.append(f"incomplete-operation: {pending[0]} {pending[1].url}")
    if consistent and lane in LANES:
        allowed = list(ROLE_COMMANDS[role][lane])
    else:
        allowed = ["status"] + ([pending[0]] if pending and COMMAND_ROLE.get(pending[0]) == role else [])
    if can_intake:
        allowed = ["status", "validate", "intake"]
    if (
        role == "assistant"
        and lane == APPROVED
        and problems == ["approval-missing: Approved needs an approval of the current contract"]
        and pending is None
        and approval_repairable(observed)
    ):
        allowed = ["status", "validate", "approve"]
    if (
        consistent
        and role == "assistant"
        and lane != APPROVED
        and observed.reservation is not None
        and observed.lead_chat is None
    ):
        allowed.append("dispatch")  # `dispatch --lead LINK` records the Lead chat
    acceptance = observed.latest("acceptance")
    if (
        consistent
        and role == "lead"
        and lane == DONE
        and acceptance is not None
        and observed.owner is not None
        and acceptance.data["owner"] == observed.owner
        and not observed.closed(acceptance)
    ):
        allowed.append("close")
    if consistent and observed.unreported:
        if role == "lead" and observed.owner is not None:
            if any(flag == "pause-unreported" for flag, _event in observed.unreported):
                allowed.append("report")
        elif role == "assistant" and any(flag == "completion-unreported" for flag, _ in observed.unreported):
            allowed.append("ack")
    if issue.sub_issues:
        # A grouping parent never dispatches; it closes once every sub-issue is accepted.
        allowed = [command for command in allowed if command not in ("dispatch", "start")]
        if (
            consistent
            and role == "assistant"
            and issue.state == "open"
            and lane in PARENT_LANES
            and children_accepted(issue)
        ):
            allowed.append("close-parent")
    return {
        "state": lane if lane in LANES else None,
        "phase": phase,
        "consistent": consistent,
        "allowed_commands": allowed,
        "discrepancies": problems,
        "facts": _facts(observed),
    }


def _facts(observed: Observed) -> dict[str, Any]:
    pr, settings = observed.pr, observed.settings
    slot = observed.statuses.get(settings.slot_context)
    return {
        "issue_state": observed.issue.state,
        "owner": observed.owner,
        "contract": observed.revision,
        "acknowledged": observed.acknowledged,
        "pr": None if pr is None else {"number": pr.number, "draft": pr.draft, "head": pr.head_sha},
        "queue_label": pr is not None and pr.state == "open" and settings.queue_label in pr.labels,
        "queue_authorized": stamp_record(observed) is not None,
        "slot": None if slot is None else slot.state,
        "active_runs": [run.url for run in active_runs(observed)],
        "pause": None if observed.pause is None else observed.pause.url,
        "assistant": observed.assistant_for(),
        "lead_chat": observed.lead_chat,
    }


def archive_action(observed: Observed) -> dict[str, str] | None:
    """The Assistant archives only the Lead chat it recorded with `dispatch --lead`, of the started owner of a
    Done issue whose `close` (completion report and learnings) or `ack` is recorded; it never deletes chats and
    archiving has no resource effect."""
    acceptance = observed.latest("acceptance")
    owner, chat = observed.owner, observed.lead_chat
    if observed.issue.lane != DONE or acceptance is None or owner is None or chat is None:
        return None
    if acceptance.data["owner"] != owner:
        return None
    if any(flag == "completion-unreported" for flag, _ in observed.unreported):
        return None
    acked = any(
        record.kind == "ack" and record.data["ack"]["event"] == acceptance.url for record in observed.since(acceptance)
    )
    # `ack` is the path for a Lead that cannot close, so it needs no closure learnings; a closed Lead recorded them.
    if observed.learnings_missing(acceptance) and not acked:
        return None
    return {"archive_chat": chat}


def report_content(observed: Observed, event: Record) -> dict[str, Any]:
    """Attention-only pause notification, or the full completion report."""
    if event.kind == "pause":
        return {"issue": observed.issue.url, "lead_chat": observed.lead_chat}
    pr = observed.pr
    integration = event.data.get("integration")
    merged_pr = event.data.get("pr") if event.kind == "acceptance" else None
    return {
        "issue": observed.issue.url,
        "lead": event.data["owner"],
        "flag": "completion-unreported" if event.kind == "acceptance" else "pause-unreported",
        "reason": event.data["reason"],
        "pr": f"https://github.com/{observed.settings.repository}/pull/{merged_pr}"
        if merged_pr
        else (pr.url if pr is not None else None),
        "merge_commit": integration.rsplit("/", 1)[-1] if integration else None,
        "criteria": event.data.get("criteria", []),
        **({"budget": event.data["budget"]} if "budget" in event.data else {}),
    }


def form_action(observed: Observed) -> dict[str, Any] | None:
    """The next host action of a Lead waiting in Input needed once its Assistant notification is verified and no human
    response is recorded yet: the INPUT rename, then its own native question form. Never claimed as done."""
    pause = observed.pause
    if observed.issue.lane != INPUT_NEEDED or pause is None or legacy(pause):
        return None
    if observed.notification(pause) is None or observed.response(pause) is not None:
        return None
    intervention = pause.data["intervention"]
    return {
        "rename_chat": f"Input needed #{observed.issue.number} {observed.issue.title}",
        "open_form": {
            "chat": intervention["lead_chat"],
            "case": intervention["case"],
            "question": intervention["question"],
            "record": f"splice.py lead --issue {observed.issue.number} answer --answer <FILE>",
        },
        "then": (
            "Rename, then open this native question form in your own chat; it is not open yet. "
            "If unavailable or auto-answered, show the full question and options visibly in your own chat, "
            "explain the host limitation and stay in Input needed; an automatic response is not a human answer. "
            "Ask the human to use interactive mode with auto-reply disabled; do not choose or resume, "
            "and never claim a blocking form or badge that is not open. "
            "Never say a question is open or pending unless the host shows it waiting for the human's input. "
            "While waiting on the human, end every turn, including agent-started turns, with the question "
            'addressed to the human as "you", never a report to the Assistant.'
        ),
    }


def close_command(issue: int) -> str:
    return f"splice.py lead --issue {issue} close --learnings <FILE> --report <FILE>"


def reporting(observed: Observed, role: str) -> dict[str, Any]:
    """`flags` and `report_action` (the oldest pending event's report content and its recording command); a Done
    Lead's `close_action` until `close` recorded its closure, then `closed_action` (the DONE rename, then the report
    message). The Assistant gets `final_action` `archive_chat` once the completion is reported or acknowledged."""
    pending = observed.unreported
    flags = list(dict.fromkeys(flag for flag, _ in pending))
    action: dict[str, Any] | None = None
    if pending:
        flag, event = pending[0]
        assistant = observed.assistant_for(event)
        record = close_command(observed.issue.number) if flag == "completion-unreported" else None
        notify = "" if legacy(event) else " --notification <SENT_MESSAGE>"
        action = {
            "send_message": {"session": assistant, "message": report_content(observed, event)},
            "record": record or f"splice.py lead --issue {observed.issue.number} report --body <FILE>{notify}",
        }
        if assistant is None:
            action["unavailable"] = "Dispatch has no Assistant destination; notify the Assistant for ack --source"
    archive = archive_action(observed) if role == "assistant" else None
    form = form_action(observed) if role == "lead" else None
    acceptance = observed.latest("acceptance")
    closing: dict[str, Any] = {}
    if (
        role == "lead"
        and observed.issue.lane == DONE
        and acceptance is not None
        and acceptance.data["owner"] == observed.owner
    ):
        report = observed.report_for(acceptance)
        if report is None or not observed.closed(acceptance):
            close = {
                "record": close_command(observed.issue.number),
                "learnings": {"entries": [dict.fromkeys(closure.FIELDS, "...")]},
                "categories": list(closure.CATEGORIES),
                "report": {"summary": "..."},
            }
            if observed.assistant_for(acceptance) is None:
                close["unavailable"] = "Dispatch has no Assistant destination; notify the Assistant for ack --source"
            closing["close_action"] = {"close": close}
        else:
            message = report.data["report"]
            closing["closed_action"] = {
                "rename_chat": f"Done #{observed.issue.number} {observed.issue.title}",
                "send_message": {"session": message["assistant"], "message": message["content"]},
            }
    return {
        "flags": flags,
        "report_action": action,
        **closing,
        **({"final_action": archive} if archive else {}),
        **({"final_action": form} if form else {}),
    }


def _merging_phase(observed: Observed, problems: list[str], stamped: bool, reserved: bool) -> str:
    pr = observed.pr
    if observed.acknowledged != observed.revision:
        problems.append("revision-mismatch: Merging needs the acknowledged current contract")
    if pr is None:
        problems.append("pr-missing: Merging needs its PR")
        return "none"
    if pr.state == "merged":
        return "finalizing"
    if not stamped:
        closing_reference = (
            f"; its PR must include `Closes #{observed.issue.number}` as its sole closing reference"
            if pr.closing_issues != (observed.issue.number,)
            else ""
        )
        problems.append(f"stamp-invalid: Merging needs a current-head queue stamp{closing_reference}")
        return "none"
    premerge = observed.statuses.get(observed.settings.premerge_context)
    if pr.draft:
        if observed.settings.queue_label not in pr.labels:
            problems.append("queue-label-missing: a waiting stamped draft carries the queue label")
        if reserved:
            problems.append("slot-reservation: a waiting draft holds no slot")
        return "queued"
    if not reserved:
        problems.append("unreserved-non-draft: a non-draft Merging PR needs a slot reservation")
        return "none"
    if premerge is not None and premerge.state == "success":
        return "finalizing"
    if premerge is not None and premerge.state == "pending":
        return "premerge"
    return "ci"


Step = tuple[str, Callable[[], bool]]


def start_token() -> str:
    """A new single-use start token that never begins with `-`, so no command line reads it as an option."""
    while (token := secrets.token_urlsafe(32)).startswith("-"):
        pass
    return token


@dataclass
class Context:
    """One CLI invocation: its GitHub and Git access, assigned issue and role, and injectable clock/ids."""

    gh: GitHub
    repo: Repo
    issue: int
    role: str
    now: Callable[[], str] = utc_now
    new_id: Callable[[], str] = field(default=lambda: str(uuid.uuid4()))
    # The local-proof policy: the commands an own diff (paths, base, tip or None for the working tree, issue) must
    # record as passed, and the check of recorded command results. None uses the repository's test plan (the local
    # stage of `ci.suites`; `splice.py plan`), whose results must name the exact head and base.
    local_proof: Callable[[list[str], str, str | None, int], list[str]] | None = None
    check_commands: Callable[[list[str], list[Any]], list[str]] | None = None
    # The queue serialization; None takes the repository's queue lease on GitHub.
    queue_lock: Callable[[], AbstractContextManager[object]] | None = None
    # How this worktree's SPLICE differs from the release its pin names; None runs the real comparison
    # (`delivery.kit.local_problems`).
    splice_core: Callable[[], list[str]] | None = None
    # The running Lead's own session usage; None reads nothing, as for the Assistant.
    usage: Callable[[], session_usage.SessionUsage] | None = None
    # A new single-use dispatch token; only its digest is recorded.
    new_token: Callable[[], str] = start_token
    # The clock and sleep of bounded readback re-reads.
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep

    @property
    def settings(self) -> Settings:
        """The repository configuration this invocation loaded once, carried by its GitHub access."""
        return self.gh.settings


Settle = Callable[[Callable[[], bool]], bool]


def once(check: Callable[[], bool]) -> bool:
    return check()


def reread(ctx: Context) -> Settle:
    """Re-read a lagging readback for up to QUEUE_READBACK_SECONDS before it counts as failed."""

    def settle(check: Callable[[], bool]) -> bool:
        deadline = ctx.clock() + QUEUE_READBACK_SECONDS
        while not check():
            if ctx.clock() >= deadline:
                return False
            ctx.sleep(READBACK_POLL_SECONDS)
        return True

    return settle


def run_steps(steps: list[Step]) -> bool:
    """Perform ordered writes; each step skips completed effects and verifies its own readback."""
    changed = False
    for index, (name, step) in enumerate(steps):
        try:
            changed |= step()
        except UnavailableError as error:
            raise PartialWriteError(f"{name}: {error}", [n for n, _ in steps[index:]], changed) from error
    return changed


def find_operation(gh: GitHub, issue: int, operation: str, kind: str) -> Record | None:
    for comment in gh.comments(issue):
        try:
            record = parse_record(comment, issue, gh.settings.trusted_authors)
        except ValueError:
            continue
        if record is not None and record.operation == operation and record.kind == kind:
            return record
    return None


def record_step(gh: GitHub, issue: int, data: dict[str, Any], holder: list[Record], settle: Settle = once) -> Step:
    def step() -> bool:
        existing = find_operation(gh, issue, data["operation"], data["kind"])
        if existing is not None:
            holder.append(existing)
            return False
        gh.comment(issue, format_record(data))
        found: list[Record] = []

        def written() -> bool:
            record = find_operation(gh, issue, data["operation"], data["kind"])
            found[:] = [record] if record is not None else []
            return record is not None

        if not settle(written):
            raise UnavailableError("checkpoint readback failed")
        holder.append(found[0])
        return True

    return f"checkpoint {data['kind']}", step


def existing_step(record: Record, holder: list[Record]) -> Step:
    def step() -> bool:
        holder.append(record)
        return False

    return f"checkpoint {record.kind}", step


def lane_step(gh: GitHub, issue: int, lane: str, settle: Settle = once) -> Step:
    def step() -> bool:
        if gh.issue(issue).lane == lane:
            return False
        gh.set_lane(issue, lane)
        if not settle(lambda: gh.issue(issue).lane == lane):
            raise UnavailableError(f"lane {lane} readback failed")
        return True

    return f"lane {lane}", step


def label_step(
    gh: GitHub, number: int, label: str, present: bool, *, pull: bool = False, settle: Settle = once
) -> Step:
    def labels() -> frozenset[str]:
        return gh.pull(number).labels if pull else gh.issue(number).labels

    def step() -> bool:
        if (label in labels()) == present:
            return False
        (gh.add_label if present else gh.remove_label)(number, label)
        if not settle(lambda: (label in labels()) == present):
            raise UnavailableError(f"label {label} readback failed")
        return True

    return f"{'add' if present else 'remove'} label {label}", step


def status_step(
    gh: GitHub, sha: str, context: str, state: str, value: Callable[[], tuple[str, str]], settle: Settle = once
) -> Step:
    def step() -> bool:
        description, url = value()
        current = gh.statuses(sha).get(context)
        if current is not None and (current.state, current.description, current.target_url) == (
            state,
            description,
            url,
        ):
            return False
        gh.set_status(sha, context, state, description, url)

        def landed() -> bool:
            status = gh.statuses(sha).get(context)
            return status is not None and (status.state, status.description, status.target_url) == (
                state,
                description,
                url,
            )

        if not settle(landed):
            raise UnavailableError(f"status {context} readback failed")
        return True

    return f"status {context}={state}", step


def draft_step(gh: GitHub, number: int, draft: bool) -> Step:
    def step() -> bool:
        if gh.pull(number).draft == draft:
            return False
        gh.set_draft(number, draft)
        if gh.pull(number).draft != draft:
            raise UnavailableError(f"PR #{number} draft={draft} readback failed")
        return True

    return f"{'draft' if draft else 'ready'} PR #{number}", step


def close_step(gh: GitHub, issue: int) -> Step:
    def step() -> bool:
        if gh.issue(issue).state == "closed":
            return False
        gh.close_issue(issue)
        if gh.issue(issue).state != "closed":
            raise UnavailableError("issue closure readback failed")
        return True

    return f"close issue #{issue}", step


def stamp_value(issue: int, record: Callable[[], Record]) -> Callable[[], tuple[str, str]]:
    return lambda: (compact({"v": 1, "issue": issue, "record": record().id}), record().url)


def finish(ctx: Context, command: str, operation: str | None, changed: bool, **extra: Any) -> dict[str, Any]:
    observed = observe(ctx.gh, ctx.issue)
    derived = derive(observed, ctx.role)
    actions = reporting(observed, ctx.role)
    if ctx.role == "lead" and derived["state"] != DONE and command in ("start", "resume"):
        actions["final_action"] = {"rename_chat": f"Working #{ctx.issue} {observed.issue.title}"}
    if ctx.role == "lead" and (
        command == "queue"
        and derived["state"] == MERGING
        or derived["state"] == WORKING
        and observed.latest("release") is not None
        and observed.latest("release", "queue", "answer", "acknowledgement").kind == "release"
    ):
        prefix = "Merging" if derived["state"] == MERGING else "Working"
        actions["final_action"] = {"rename_chat": f"{prefix} #{ctx.issue} {observed.issue.title}"}
    return result(
        command,
        ctx.issue,
        operation=operation,
        state=derived["state"],
        phase=derived["phase"],
        changed=changed,
        allowed=derived["allowed_commands"],
        **actions,
        **extra,
    )


def execute(ctx: Context, command: str, body: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run a command; refusals and partial writes become the shared JSON result shape."""
    try:
        return body()
    except RefusalError as refusal:
        return result(
            command,
            ctx.issue,
            ok=False,
            refusal={"code": refusal.code, "reason": refusal.reason, "retryable": refusal.retryable},
        )
    except PartialWriteError as partial:
        return result(
            command,
            ctx.issue,
            ok=False,
            changed=partial.changed,
            refusal={"code": "state-unavailable", "reason": partial.reason, "retryable": True},
            remaining=partial.remaining,
        )
    except UnavailableError as error:
        return result(
            command,
            ctx.issue,
            ok=False,
            refusal={"code": "state-unavailable", "reason": str(error), "retryable": True},
            remaining=[],
        )


def transported(repo: Repo, tip: str, head: str, main: str) -> bool:
    """Whether head is tip plus only clean main-only merges: each step's second parent is on main and its tree is
    exactly the conflict-free merge tree of the previous head and that main commit, with no extra edits."""
    current = head
    for _ in range(1000):
        if current == tip:
            return True
        parents = repo.parents(current)
        if len(parents) != 2 or not repo.is_ancestor(parents[1], main):
            return False
        merged = repo.merge_tree(parents[0], parents[1])
        if merged is None or merged != repo.tree(current):
            return False
        current = parents[0]
    return False


def lead_worktree(ctx: Context) -> tuple[str, str, list[str]]:
    """Context proof: a registered linked worktree of this repository on a non-default branch, with its issue
    binding values."""
    repo, settings = ctx.repo, ctx.settings
    try:
        top, git_dir, common = repo.toplevel(), repo.git_dir(), repo.common_dir()
        linked = [tree.path for tree in repo.worktrees()[1:]]
        branch = repo.branch()
        values = repo.config_values(f"branch.{branch}.{settings.binding_key}") if branch else []
        remote = repo.remote_url()
    except UnavailableError as error:
        raise RefusalError("wrong-context", f"Git context is unreadable: {error}") from error
    if git_dir == common or top not in linked:
        raise RefusalError(
            "wrong-context", "splice.py lead runs only in a registered linked worktree, not the primary checkout"
        )
    if branch is None or branch == settings.default_branch:
        raise RefusalError(
            "wrong-context", f"splice.py lead needs a symbolic branch other than {settings.default_branch}"
        )
    if not remote_matches(remote, settings.repository):
        raise RefusalError("wrong-context", "origin is not this repository")
    return branch, top, values


def lead_binding(ctx: Context) -> tuple[str, str]:
    """Context proof of every Lead command after `start`: this worktree's branch is bound to exactly this issue."""
    branch, top, values = lead_worktree(ctx)
    if values != [str(ctx.issue)]:
        raise RefusalError(
            "wrong-context",
            f"branch.{branch}.{ctx.settings.binding_key} must be exactly {ctx.issue}; found {values or 'none'}",
        )
    return branch, top


def lead_identity(branch: str, top: str) -> str:
    """The started Lead's owner identity recorded on its checkpoints: its bound worktree and branch."""
    return f"{top}#{branch}"


def assistant_checkout(ctx: Context) -> None:
    """Context proof: the primary checkout of this repository, never a linked worktree."""
    repo = ctx.repo
    try:
        top, git_dir, common = repo.toplevel(), repo.git_dir(), repo.common_dir()
        trees = repo.worktrees()
        remote = repo.remote_url()
    except UnavailableError as error:
        raise RefusalError("wrong-context", f"Git context is unreadable: {error}") from error
    primary = str(PurePath(common).parent)
    if git_dir != common or top != primary or not trees or trees[0].path != top:
        raise RefusalError("wrong-context", "splice.py assistant runs only in the primary checkout")
    if not remote_matches(remote, ctx.settings.repository):
        raise RefusalError("wrong-context", "origin is not this repository")


def role_context(ctx: Context, command: str | None = None) -> None:
    """The role's local context proof, checked before a command runs its queue step; `start` binds its own
    worktree, so it needs only a linked worktree here and checks freshness itself. Every such command writes delivery
    records, so it first refuses `untrusted-author` when gh is not authenticated as a trusted author (K4)."""
    login = ctx.gh.viewer()
    trusted = ctx.gh.settings.trusted_authors
    if login not in trusted:
        raise RefusalError(
            "untrusted-author",
            f"gh is authenticated as {login}, not a trusted author ({', '.join(sorted(trusted))}): delivery records "
            "only count from delivery.trustedAuthors, so this command writes nothing",
        )
    if ctx.role == "lead":
        if command == "start":
            lead_worktree(ctx)
        else:
            lead_binding(ctx)
    else:
        assistant_checkout(ctx)


def lead_observe(ctx: Context) -> tuple[Observed, str, str]:
    """The issue facts, the active owner whose start checkpoint bound this worktree, and the bound branch."""
    branch, top = lead_binding(ctx)
    observed = observe(ctx.gh, ctx.issue)
    if observed.binding != {"branch": branch, "worktree": top} or observed.owner is None:
        raise RefusalError("wrong-context", "No start checkpoint binds this issue to this worktree and branch")
    if observed.owner_conflict:
        raise RefusalError("owner-conflict", "Another owner acknowledged this issue since its last shelving")
    return observed, observed.owner, branch


def _record(
    ctx: Context, observed: Observed, kind: str, owner: str | None, source: str, target: str, **fields: Any
) -> dict[str, Any]:
    return new_record(
        kind,
        issue=ctx.issue,
        actor=ctx.role,
        owner=owner,
        contract=observed.revision,
        source=source,
        target=target,
        operation=ctx.new_id(),
        **fields,
    )


def _transition(
    ctx: Context,
    command: str,
    observed: Observed,
    fresh: Callable[[list[Record]], tuple[dict[str, Any], list[Step]]],
    resume: Callable[[Record], list[Step]],
    settle: Settle = once,
    **extra: Any,
) -> dict[str, Any]:
    """Finish an incomplete recorded operation of this command, or validate and start a new one."""
    pending = incomplete(observed)
    holder: list[Record] = []
    latest = observed.latest(*COMMAND_KIND, "acceptance", "amendment")
    if (
        pending is None
        and latest is not None
        and latest.kind != "amendment"
        and _command(latest) == command
        and latest.target == observed.issue.lane
        and latest.data["actor"] == ctx.role
    ):
        # A retry after every write of this operation landed: verified, nothing remains.
        return finish(ctx, command, latest.operation, False, evidence=[latest.url], **extra)
    if pending is not None and pending[0] == command:
        steps = [existing_step(pending[1], holder), *resume(pending[1])]
        operation = pending[1].operation
    else:
        data, rest = fresh(holder)
        steps = [record_step(ctx.gh, ctx.issue, data, holder, settle), *rest]
        operation = data["operation"]
    changed = run_steps(steps)
    return finish(ctx, command, operation, changed, evidence=[holder[0].url] if holder else [], **extra)


def _require_lane(observed: Observed, *lanes: str, command: str) -> None:
    if observed.issue.lane not in lanes:
        raise RefusalError(
            "illegal-transition", f"{command} requires {' or '.join(lanes)}; observed {observed.issue.lane}"
        )


def _require_not_parent(observed: Observed) -> None:
    children = [number for number, _state, _reason in observed.issue.sub_issues]
    if children:
        raise RefusalError(
            "grouping-parent", f"Issue #{observed.issue.number} groups sub-issues {children}; dispatch them instead"
        )


def _busy_issues(ctx: Context, own: int) -> list[int]:
    """The other issues the factory is working on: Working, Input needed or Merging, or Approved with a dispatch
    reservation (the `taken` label: a Lead was or is being started)."""
    busy = {number for lane in (WORKING, INPUT_NEEDED, MERGING) for number in ctx.gh.lane_issues(lane)}
    busy |= {n for n in ctx.gh.lane_issues(APPROVED) if ctx.settings.taken_label in ctx.gh.issue(n).labels}
    return sorted(busy - {own})


def _require_upgrade_window(ctx: Context, observed: Observed) -> None:
    """K2: a SPLICE upgrade runs alone. Its contract dispatches (and its Lead starts) only when no other issue is
    reserved, Working, Input needed or Merging; while an upgrade is reserved or active, no other issue dispatches or
    starts."""
    label = ctx.settings.upgrade_label
    busy = _busy_issues(ctx, observed.issue.number)
    if label in observed.issue.labels:
        if busy:
            raise RefusalError(
                "upgrade-not-idle",
                f"A SPLICE upgrade runs only when no other issue is reserved, Working, Input needed or Merging: {busy}",
            )
        return
    upgrading = [number for number in busy if label in ctx.gh.issue(number).labels]
    if upgrading:
        raise RefusalError("upgrade-active", f"SPLICE upgrade #{upgrading[0]} is in progress: dispatch once it is Done")


def token_digest(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _profile(ctx: Context, contract: WorkContract | None) -> ExecutionProfile | None:
    """The contract's Tier, Budget and (with execution profiles) Model; None when it declares none."""
    return budget_profile(contract, ctx.settings.tiers)


def _require_model(ctx: Context, contract: WorkContract | None) -> None:
    """With execution profiles, the Lead's own session model equals the contract's Model; unreadable never passes.
    Without them there is no model check."""
    if ctx.settings.tiers is None:
        return
    profile = _profile(ctx, contract)
    model = ctx.usage().model if ctx.usage is not None else None
    if profile is None or model is None:
        raise RefusalError("model-mismatch", "The session model or the contract's Model is unreadable")
    if model != profile.model:
        raise RefusalError("model-mismatch", f"This session runs {model}; the contract's Model is {profile.model}")


def dispatch_profile(ctx: Context, contract: WorkContract | None) -> dict[str, Any]:
    """With execution profiles, the model the Lead must be created with, from the contract's Tier; a
    contract whose Tier has no readable model is refused before any reservation."""
    if ctx.settings.tiers is None:
        return {}
    profile = _profile(ctx, contract)
    if profile is None or not profile.model:
        raise RefusalError("model-mismatch", "The contract's Tier has no configured model to create the Lead on")
    return {"tier": profile.tier, "model": profile.model, "message": f"Tier {profile.tier} → {profile.model}"}


def current_main(ctx: Context) -> str:
    """Fetch the exact remote default-branch commit used for this comparison, even if the branch moves meanwhile."""
    main = ctx.gh.main_sha()
    ctx.repo.fetch(main)
    return main


def start(ctx: Context, token: str | None) -> dict[str, Any]:
    """With the reserved token, bind this fresh worktree's branch to the issue, check the session model and
    acknowledge the revision, Approved to Working, in one checkpoint; a retry of the same start finishes its remaining
    writes."""
    branch, top, values = lead_worktree(ctx)
    observed = observe(ctx.gh, ctx.issue)
    gh, issue, settings = ctx.gh, ctx.issue, ctx.settings
    key = f"branch.{branch}.{settings.binding_key}"
    binding = {"branch": branch, "worktree": top}
    reservation, started = observed.reservation, observed.start
    matches = (
        reservation is not None and token is not None and token_digest(token) == reservation.data["dispatch"]["token"]
    )
    holder: list[Record] = []
    if started is not None and matches and observed.binding == binding and values in ([], [str(issue)]):
        _require_lane(observed, APPROVED, WORKING, command="start")
        steps = [existing_step(started, holder), (f"bind {key}", _binder(ctx, key)), lane_step(gh, issue, WORKING)]
        changed = run_steps(steps)
        return finish(ctx, "start", started.operation, changed, evidence=[started.url])
    if values:
        raise RefusalError("wrong-context", f"{branch} is bound to issue {values}; start needs a fresh worktree")
    if ctx.repo.dirty():
        raise RefusalError("wrong-context", "start needs a fresh worktree without uncommitted changes")
    main = current_main(ctx)
    head = ctx.repo.rev_parse("HEAD")
    if not ctx.repo.is_ancestor(head, main):
        raise RefusalError(
            "wrong-context",
            f"{branch} has commits not on origin/{settings.default_branch}; start needs a fresh worktree",
        )
    if not matches or started is not None:
        raise RefusalError("wrong-context", "The token is not this issue's current unused reservation token")
    assert reservation is not None
    _require_lane(observed, APPROVED, command="start")
    _require_not_parent(observed)
    if reservation.data["dispatch"]["revision"] != observed.revision or observed.approved(observed.revision) is None:
        raise RefusalError("revision-mismatch", "The dispatched, approved revision is not the current native contract")
    if observed.issue.blocked_by:
        raise RefusalError("blocked-dependency", f"Open prerequisites: {list(observed.issue.blocked_by)}")
    if not derive(observed, "lead")["consistent"]:
        raise RefusalError("state-unavailable", "The issue is inconsistent; start writes nothing until it is resolved")
    _require_upgrade_window(ctx, observed)
    _require_model(ctx, observed.contract)
    if head != main:
        ctx.repo.fast_forward(main)
        if ctx.repo.rev_parse("HEAD") != main:
            raise UnavailableError(f"start fast-forwarded {branch} to an unexpected commit")
    data = _record(
        ctx,
        observed,
        "acknowledgement",
        lead_identity(branch, top),
        APPROVED,
        WORKING,
        acknowledgement={"revision": observed.revision, "assignment": reservation.url, "binding": binding},
    )

    def won() -> bool:
        """Bind only when this checkpoint is the issue's start: a concurrent start or re-dispatch may have won."""
        current = observe(gh, issue).start
        if current is None or current.operation != data["operation"]:
            raise RefusalError("wrong-context", "Another start or a new reservation won; this worktree stays unbound")
        return False

    steps = [
        record_step(gh, issue, data, holder),
        ("confirm start", won),
        (f"bind {key}", _binder(ctx, key)),
        lane_step(gh, issue, WORKING),
    ]
    changed = run_steps(steps)
    return finish(ctx, "start", data["operation"], changed, evidence=[holder[0].url])


def _require_acknowledged(observed: Observed) -> WorkContract:
    if observed.contract is None or observed.acknowledged != observed.revision:
        raise RefusalError(
            "revision-mismatch",
            f"Acknowledged {observed.acknowledged}, current {observed.revision}: pause for an approved amendment",
        )
    return observed.contract


def earlier_spend(observed: Observed, owner: str | None) -> float:
    """AI credits earlier Lead sessions on this issue recorded: per other owner, the most its budget pauses
    (`session_spent`, or `spent` before it was recorded) and usage records show. A re-dispatched Lead starts a new
    session log, so its spend adds to theirs."""
    spends: dict[str, float] = {}
    for record in observed.records:
        other = record.data["owner"]
        if other is None or other == owner:
            continue
        if record.kind == "pause" and "budget" in record.data:
            value = record.data["budget"].get("session_spent", record.data["budget"]["spent"])
        elif record.kind == "usage" and record.data["usage"]["credits_used"] is not None:
            value = record.data["usage"]["credits_used"]
        else:
            continue
        spends[other] = max(spends.get(other, 0.0), float(value))
    return round(sum(spends.values()), 4)


def budget_extension(observed: Observed) -> Record | None:
    """The latest recorded budget extension for the current contract revision: a `resume` answering a budget pause
    with an approved new limit."""
    for record in reversed(observed.records):
        answer = record.data.get("answer") if record.kind == "answer" else None
        if answer and answer.get("budget") and answer["revision"] == observed.revision:
            return record
    return None


def effective_budget(observed: Observed, declared: int) -> int:
    """The contract's Budget, or the limit an approved budget extension set for this contract revision."""
    extension = budget_extension(observed)
    return int(extension.data["answer"]["budget"]["limit"]) if extension is not None else declared


def budget_state(ctx: Context, observed: Observed, owner: str | None = None) -> dict[str, Any] | None:
    """Cumulative AI credits on this issue against the effective Budget, with or without execution profiles: earlier
    Lead sessions' recorded spend plus this session's log. None without a declared Budget or a usage reader.
    Unreadable spend stays null, never estimated."""
    profile = _profile(ctx, observed.contract)
    if profile is None or ctx.usage is None:
        return None
    session = ctx.usage()
    earlier = earlier_spend(observed, owner if owner is not None else observed.owner)
    spent = None if session.credits_used is None else round(session.credits_used + earlier, 4)
    return {
        "spent": spent,
        "session_spent": session.credits_used,
        "earlier_spent": earlier,
        "budget": effective_budget(observed, profile.budget),
        "coverage": session.coverage,
    }


def _require_budget(ctx: Context, observed: Observed, owner: str) -> None:
    """Once cumulative spend reaches the effective Budget, the next checkpoint is the budget pause."""
    state = budget_state(ctx, observed, owner)
    if state is not None and state["spent"] is not None and state["spent"] >= state["budget"]:
        command = (
            f"splice.py lead --issue {ctx.issue} pause --budget --completion PCT --remaining-credits N "
            "--case budget-beyond-delegation"
        )
        raise RefusalError(
            "budget-reached",
            f"Spent {state['spent']} of {state['budget']} AI credits: when an existing scoped budget delegation "
            "covers the extension, ask the Assistant and record it while Working with answer --answer FILE; "
            f"otherwise pause for the human with {command}",
        )


def _require_splice_core(ctx: Context) -> None:
    """SPLICE's files equal the release the pin names and every call of SPLICE's reusable workflows is local."""
    if ctx.splice_core is not None:
        problems = ctx.splice_core()
    else:
        import subprocess
        from pathlib import Path

        from delivery import kit
        from delivery.common import BlockedError

        try:
            problems = kit.local_problems(Path(ctx.repo.toplevel()))
        except (BlockedError, OSError, subprocess.SubprocessError) as error:
            raise UnavailableError(f"SPLICE's pinned release is unreadable: {error}") from error
    if problems:
        shown = "; ".join(problems[:8]) + (f"; and {len(problems) - 8} more" if len(problems) > 8 else "")
        raise RefusalError(
            "splice-core-edited",
            f"SPLICE's files must equal the release the pin names: {shown}. Restore them (an upgrade writes them only "
            "with `splice.py upgrade <version> --apply`); a change SPLICE needs is a learning with fix_owner `splice`",
        )


def proof(ctx: Context, results: object) -> dict[str, Any]:
    """Check the results against the contract's Gates table (exact criterion ids and Subject/inputs text) and any
    enforced local-proof commands, then record them as one proof checkpoint for this worktree's own diff."""
    observed, owner, _branch = lead_observe(ctx)
    _require_lane(observed, WORKING, command="proof")
    contract = _require_acknowledged(observed)
    _require_budget(ctx, observed, owner)
    if not isinstance(results, dict) or not set(results) <= {"criteria", "commands", "requirements", "spec_reviews"}:
        raise RefusalError(
            "invalid-plan",
            "The results file must be a JSON object with criteria, commands, requirements and spec_reviews only",
        )
    problems = [p for p in proof_problems(contract, results) if not _verdict_problem(p, contract)]
    problems += _human_gate_problems(ctx, contract, results, observed, ctx.repo.rev_parse("HEAD"))
    commands = results.get("commands", [])
    if problems or not isinstance(commands, list):
        raise RefusalError("invalid-plan", "; ".join(problems) or "commands must be a list of results")
    _require_splice_core(ctx)
    base, tip, diff = own_diff(ctx)
    problems = _command_problems(ctx, commands, base, tip)
    if problems:
        raise RefusalError("invalid-plan", "; ".join(problems))
    restored = _restored_requirements(ctx, contract, results, base, tip)
    _require_spec_reviews(ctx, results, base, tip)
    data = _record(
        ctx,
        observed,
        "proof",
        owner,
        WORKING,
        WORKING,
        subject={"head": tip, "diff": diff, "proof": None},
        criteria=results["criteria"],
        commands=commands,
        proof={"base": base, "tip": tip, "diff": diff},
        **({"requirements": restored} if restored is not None else {}),
    )
    holder: list[Record] = []
    changed = run_steps([record_step(ctx.gh, ctx.issue, data, holder)])
    review = human_review(ctx, observed, contract, results["criteria"], tip)
    return finish(
        ctx,
        "proof",
        data["operation"],
        changed,
        evidence=[holder[0].url],
        **({"human_review": review} if review else {}),
    )


def _main_catalog(ctx: Context) -> Catalog:
    """The spec catalog of the current default branch head."""
    main = current_main(ctx)
    try:
        return catalog(ctx.repo.files(main, (ctx.settings.specs.root,)), ctx.settings.specs)
    except (SpecError, UnicodeError) as error:
        raise UnavailableError(f"Cannot read the specs of {ctx.settings.default_branch} at {main}: {error}") from error


def _spec_catalogs(ctx: Context, base: str, tip: str) -> tuple[Catalog, Catalog]:
    """The spec catalogs of the proven tip and its proof base."""
    root = (ctx.settings.specs.root,)
    return catalog(ctx.repo.files(tip, root), ctx.settings.specs), catalog(
        ctx.repo.files(base, root), ctx.settings.specs
    )


def _require_spec_reviews(ctx: Context, results: dict[str, Any], base: str, tip: str) -> None:
    """Each feature `implemented` on the base whose text this diff changes needs the verdict of an independent
    read-only review of its new text against the code and its marked tests: `mirrors` (it may stay `implemented`)
    or `differs` (it must not be `implemented`)."""
    reviews = results.get("spec_reviews", [])
    entry_keys = {"feature", "verdict", "evidence"}
    if not isinstance(reviews, list) or not all(
        isinstance(entry, dict)
        and set(entry) == entry_keys
        and _strings(entry["feature"])
        and isinstance(entry["verdict"], str)
        and entry["verdict"] in SPEC_REVIEW_VERDICTS
        and isinstance(entry["evidence"], list)
        and entry["evidence"]
        and all(_strings(item) for item in entry["evidence"])
        for entry in reviews
    ):
        raise RefusalError(
            "spec-review-missing",
            'spec_reviews must be a list of {"feature": "<path>#<anchor>", "verdict": "mirrors" or "differs", '
            '"evidence": [the independent review]}',
        )
    try:
        listed = changed_implemented_features(*_spec_catalogs(ctx, base, tip))
    except (SpecError, UnicodeError) as error:
        raise UnavailableError(f"Cannot read the specs of {base}..{tip}: {error}") from error
    verdicts: dict[str, str] = {}
    problems = []
    for entry in reviews:
        if entry["feature"] in verdicts:
            problems.append(f"{entry['feature']} has duplicate review verdicts")
        verdicts[entry["feature"]] = entry["verdict"]
    statuses = {str(item["feature"]): item["status"] for item in listed}
    problems += [f"{feature} is not a changed implemented feature" for feature in verdicts if feature not in statuses]
    for feature, status in statuses.items():
        verdict = verdicts.get(feature)
        if verdict is None:
            problems.append(f"{feature} was implemented and its text changed: it needs a review verdict")
        elif verdict == "differs" and status == "implemented":
            problems.append(f"{feature} describes different behavior than the code, so it must not stay implemented")
    if problems:
        raise RefusalError("spec-review-missing", "; ".join(problems))


def _restored_requirements(
    ctx: Context, contract: WorkContract, results: dict[str, Any], base: str, tip: str
) -> list[str] | str | None:
    """An `afk-fix` proof names restored or newly added requirements, each marked on a changed regression test.
    Legacy `fixes` proofs name restored requirements only. A fix of tests, CI or tooling may
    instead record `no-behavior-change`, which its own diff must keep: no spec text beyond structure and no
    spec-marked test.
    Other contracts record none."""
    fix = declared_kind(contract) == "afk-fix"
    if declared_relation(contract) != "fixes" and not fix:
        return None
    ids = results.get("requirements")
    if fix and ids == NO_BEHAVIOR_CHANGE:
        changed = tuple(ctx.repo.changed_paths(base, tip))
        try:
            after, before = (ctx.repo.files(tip, changed), ctx.repo.files(base, changed)) if changed else ({}, {})
            candidate, previous = _spec_catalogs(ctx, base, tip)
            errors = classification_change_errors(
                "no-spec", (), None, candidate, previous, after, before, "structure-only", ctx.settings.specs
            )
        except (SpecError, UnicodeError) as error:
            raise RefusalError("fix-requirements-missing", str(error)) from error
        if errors:
            raise RefusalError("fix-requirements-missing", "; ".join(errors))
        return NO_BEHAVIOR_CHANGE
    if fix and not isinstance(ids, list):
        raise RefusalError(
            "fix-requirements-missing",
            f'An afk-fix proof needs "requirements": restored or added requirement IDs, or "{NO_BEHAVIOR_CHANGE}"',
        )
    if not isinstance(ids, list) or not ids or not all(_strings(rid) for rid in ids) or len(set(ids)) != len(ids):
        raise RefusalError("fix-requirements-missing", "A fixes proof needs distinct restored or added requirement IDs")
    owned = _main_catalog(ctx)
    changed = tuple(ctx.repo.changed_paths(base, tip))
    try:
        markers = test_markers(ctx.repo.files(tip, changed) if changed else {})
    except SpecError as error:
        raise RefusalError("fix-requirements-missing", str(error)) from error
    for rid in ids:
        definition = owned.requirements.get(rid)
        if definition is None and fix:
            try:
                candidate = catalog(ctx.repo.files(tip, (ctx.settings.specs.root,)), ctx.settings.specs)
                before = catalog(ctx.repo.files(base, (ctx.settings.specs.root,)), ctx.settings.specs)
            except SpecError as error:
                raise RefusalError("fix-requirements-missing", str(error)) from error
            if rid not in before.requirements:
                definition = candidate.requirements.get(rid)
        if definition is None or definition[0].legacy or definition[1].status not in {"approved", "implemented"}:
            raise RefusalError(
                "fix-requirements-missing",
                f"{rid} is not an approved or implemented requirement of the default branch"
                + (" or added by this fix" if fix else ""),
            )
        if not markers.get(rid):
            raise RefusalError("fix-requirements-missing", f"{rid} has no regression test marked in this fix")
    return list(ids)


def _names_commit(text: str, head: str) -> bool:
    """The text cites the commit: its full SHA or an abbreviation of at least seven hex digits."""
    return any(head.startswith(token.lower()) for token in re.findall(r"\b[0-9a-fA-F]{7,40}\b", text))


def _human_gate_problems(
    ctx: Context, contract: WorkContract, results: dict[str, Any], observed: Observed, head: str | None = None
) -> list[str]:
    """A required human gate passes only when its evidence links a comment on this issue by the account it names,
    newer than a pause recorded for that criterion (`pause --review`) on the current contract revision: the
    sign-off answers the review the Lead waited for in Input needed, on this revision. A `hitl-spec` acceptance
    also cites `head`, the commit being proven: specs changed after it need a new acceptance."""
    gates = [(gate, handle) for gate in contract.gates if gate.required and (handle := human_handle(gate))]
    passed = {
        str(entry["id"]): [str(item) for item in entry.get("evidence") or []]
        for entry in results.get("criteria") or []
        if isinstance(entry, dict) and entry.get("verdict") == "pass" and isinstance(entry.get("evidence"), list)
    }
    if not any(gate.criterion in passed for gate, _handle in gates):
        return []
    comments = ctx.gh.comments(ctx.issue)
    problems = []
    for gate, handle in gates:
        evidence = passed.get(gate.criterion)
        if evidence is None:
            continue
        signed = [
            comment
            for comment in comments
            if comment.author.casefold() == handle.casefold() and any(comment.url in item for item in evidence)
        ]
        waits = [
            record
            for record in observed.records
            if record.kind == "pause"
            and record.contract == observed.revision
            and (record.data.get("review") or {}).get("criterion") == gate.criterion
        ]
        if not signed:
            problems.append(
                f"{gate.criterion}: the human gate passes only with evidence linking a comment by @{handle} on this "
                "issue"
            )
        elif not waits:
            problems.append(
                f"{gate.criterion}: no review pause recorded for it on the current contract revision: pause with "
                f"--review {gate.criterion}, then cite @{handle}'s answer"
            )
        elif not any(comment.id > waits[-1].id for comment in signed):
            problems.append(f"{gate.criterion}: @{handle}'s comment must be newer than the latest review pause for it")
        elif (
            declared_kind(contract) == "hitl-spec"
            and head is not None
            and not any(comment.id > waits[-1].id and _names_commit(comment.body, head) for comment in signed)
        ):
            problems.append(
                f"{gate.criterion}: @{handle}'s acceptance must cite the proven head {head}; a spec diff changed "
                "after the acceptance needs a new one"
            )
    return problems


def human_review(
    ctx: Context, observed: Observed, contract: WorkContract, criteria: object, commit: str
) -> list[dict[str, Any]] | None:
    """Once every other required criterion passes, each pending `human: @login` criterion as a review request: who
    reviews what (the exact commit, the PR, the criterion's evidence: artifact or decision record) and the next
    command, a pause toward that person, so the delivery waits in Input needed until their comment arrives."""
    verdicts = {str(entry.get("id")): entry.get("verdict") for entry in criteria or [] if isinstance(entry, dict)}
    humans = [(gate, handle) for gate in contract.gates if gate.required and (handle := human_handle(gate))]
    named = {gate.criterion for gate, _handle in humans}
    if not humans or any(verdicts.get(c) != "pass" for c in required_criteria(contract) if c not in named):
        return None
    pending = [(gate, handle) for gate, handle in humans if verdicts.get(gate.criterion) != "pass"]
    pr = observed.pr.url if observed.pr is not None else None
    # The pause names the originating Assistant, which the report reaches; the Lead asks @login directly.
    assistant = shlex.quote(assistant_for(observed.records) or "ASSISTANT_LINK")
    # A hitl-spec acceptance cites the proven head, so the question names it.
    candidate = f"commit {commit}" if declared_kind(contract) == "hitl-spec" else "this candidate"
    return [
        {
            "criterion": gate.criterion,
            "login": f"@{handle}",
            "criterion_text": gate.inputs,
            "review": {"commit": commit, "pr": pr, "evidence": gate.evidence},
            "next": f"splice.py lead --issue {ctx.issue} pause --review {gate.criterion} --reason 'Human review of "
            f"{gate.criterion} by @{handle}' --next-actor {assistant} --case human-signoff --question 'Does @{handle} "
            f"sign off {gate.criterion} on {candidate}?'",
        }
        for gate, handle in pending
    ] or None


def _verdict_problem(problem: str, contract: WorkContract) -> bool:
    """Failing or missing verdicts are recordable facts, not malformed results."""
    return any(problem.startswith(f"{criterion}: ") for criterion in required_criteria(contract))


def own_diff(ctx: Context) -> tuple[str, str, str]:
    """The proof base (latest default branch in HEAD), own tip and own-diff digest of the current worktree."""
    main = current_main(ctx)
    tip = ctx.repo.rev_parse("HEAD")
    base = ctx.repo.merge_base(main, tip)
    if base is None:
        raise UnavailableError(f"HEAD shares no history with {ctx.settings.default_branch}")
    return base, tip, ctx.repo.diff_digest(base, tip)


def current_proof(observed: Observed, contract: WorkContract) -> Record:
    """The latest proof when every required criterion passes for the current contract."""
    proof = observed.proof
    if proof is None:
        raise RefusalError("proof-missing", "Record proof results first")
    problems = proof_problems(contract, proof.data)
    if problems:
        raise RefusalError("proof-missing", "; ".join(problems))
    if proof.contract != observed.revision:
        raise RefusalError("proof-stale", "The proof was recorded under another contract revision")
    return proof


def queue(ctx: Context, body: str | None = None) -> dict[str, Any]:
    observed, owner, _branch = lead_observe(ctx)
    gh, issue, settings = ctx.gh, ctx.issue, ctx.settings
    branch = str(issue)

    settle = reread(ctx)

    def remaining(record: Record) -> list[Step]:
        pr = int(record.data["pr"])
        head = str(record.data["subject"]["head"])
        return [
            status_step(gh, head, settings.queue_context, "success", stamp_value(issue, lambda: record), settle),
            lane_step(gh, issue, MERGING, settle),
            label_step(gh, pr, settings.queue_label, True, pull=True, settle=settle),
        ]

    def fresh(holder: list[Record]) -> tuple[dict[str, Any], list[Step]]:
        _require_lane(observed, WORKING, command="queue")
        contract = _require_acknowledged(observed)
        if declared_kind(contract) == "hitl-decide":
            raise RefusalError(
                "no-pr-kind", "A hitl-decide contract produces no PR; complete it with its decision record"
            )
        if declared_outcome(contract) == "evidence":
            raise RefusalError("evidence-outcome", "An evidence contract produces no PR; complete it with its proof")
        _require_budget(ctx, observed, owner)
        if observed.approved(observed.revision) is None:
            raise RefusalError("approval-missing", "No approval of the current contract revision is recorded")
        if ctx.repo.dirty():
            raise RefusalError("dirty-worktree", "Commit every change before queueing")
        _require_splice_core(ctx)
        head = ctx.repo.rev_parse("HEAD")
        pr = _queue_pull(ctx, observed, branch)
        if body is not None and not body.strip():
            raise RefusalError("invalid-pr", "The pull request body must not be empty")
        if body is not None and f"Closes #{issue}" not in body:
            raise RefusalError("invalid-pr", f"The pull request body must include `Closes #{issue}`")
        if pr is None and body is None:
            files = ctx.repo.files(head)
            templates = [
                path
                for path in files
                if (
                    PurePath(path).parent.as_posix() in {".", ".github", "docs"}
                    and PurePath(path).name.lower() == "pull_request_template.md"
                )
                or (
                    PurePath(path).parent.as_posix().lower()
                    in {"pull_request_template", ".github/pull_request_template", "docs/pull_request_template"}
                    and path.lower().endswith(".md")
                )
            ]
            if templates:
                raise RefusalError(
                    "invalid-pr", "Fill the repository's pull request template and supply queue --body-file FILE"
                )
        proof = current_proof(observed, contract)
        base, tip, diff = (proof.data["proof"][key] for key in ("base", "tip", "diff"))
        if not (base and tip and diff):
            raise RefusalError("proof-missing", "The proof records no own diff to queue")
        main = current_main(ctx)
        if ctx.repo.diff_digest(base, tip) != diff or not transported(ctx.repo, tip, head, main):
            raise RefusalError("proof-stale", "The PR's own diff changed since its proof; prove the affected criteria")
        problems = _command_problems(ctx, list(proof.data["commands"]), base, tip)
        if problems:
            raise RefusalError("proof-missing", "; ".join(problems))
        problems = _human_gate_problems(ctx, contract, proof.data, observed, tip)
        if problems:
            raise RefusalError("proof-stale", "; ".join(problems))
        if pr is not None and not pr.draft:
            run_steps([draft_step(gh, pr.number, True)])
        # The push waits for the repository's pre-push hook and tracks origin/<issue>, so `gh pr view` finds the PR.
        ctx.repo.push(branch)
        if not settle(lambda: gh.branch_head(branch) == head):
            raise UnavailableError(f"origin/{branch} does not have pushed HEAD {head}")
        if pr is None:
            created = gh.create_pull(branch, observed.issue.title, body if body is not None else f"Closes #{issue}\n")
            read = [created]

            def shown() -> bool:
                read[0] = gh.pull(created.number)
                return read[0].closing_issues == (issue,) and read[0].draft

            if not (created.closing_issues == (issue,) and created.draft) and not settle(shown):
                if read[0].closing_issues and read[0].closing_issues != (issue,):
                    raise RefusalError(
                        "invalid-pr",
                        f"PR #{created.number} must include `Closes #{issue}` as its sole closing reference",
                    )
                raise UnavailableError(f"PR #{created.number} readback is not a draft closing only #{issue}")
            pr = read[0]
        data = _record(
            ctx,
            observed,
            "queue",
            owner,
            WORKING,
            MERGING,
            subject={"head": head, "diff": diff, "proof": proof.url},
            evidence=[pr.url, proof.url],
            pr=pr.number,
            queued_at=ctx.now(),
            proof=proof.url,
        )
        return data, [
            status_step(gh, head, settings.queue_context, "success", stamp_value(issue, lambda: holder[0]), settle),
            lane_step(gh, issue, MERGING, settle),
            label_step(gh, pr.number, settings.queue_label, True, pull=True, settle=settle),
        ]

    return _transition(ctx, "queue", observed, fresh, remaining, settle=settle)


def _queue_pull(ctx: Context, observed: Observed, branch: str) -> Pull | None:
    own = [pull for pull in ctx.gh.branch_pulls(branch) if pull.state == "open"]
    others = [pull for pull in observed.pulls if pull.head_ref != branch]
    if others or len(own) > 1:
        raise RefusalError("invalid-pr", "Exactly one open PR from this branch may close this issue")
    base = ctx.settings.default_branch
    if own and own[0].base_ref != base:
        raise RefusalError("invalid-pr", f"PR #{own[0].number} must target {base}")
    if own and own[0].closing_issues != (ctx.issue,):
        raise RefusalError(
            "invalid-pr", f"PR #{own[0].number} must include `Closes #{ctx.issue}` as its sole closing reference"
        )
    return own[0] if own else None


def _command_problems(ctx: Context, commands: list[Any], base: str, tip: str) -> list[str]:
    """Each local command the test plan requires for the own diff needs a recorded passing result for exactly this
    tip and base (`splice.py plan`)."""
    required = local_proof_commands(ctx, ctx.repo.changed_paths(base, tip), base, tip)
    if ctx.check_commands is not None:
        return ctx.check_commands(required, commands)
    from delivery.plan import missing_results

    return missing_results(required, commands, base, tip)


def local_proof_commands(ctx: Context, paths: list[str], base: str, tip: str | None) -> list[str]:
    """The local commands an own diff requires: the context's policy, else the repository's test plan."""
    if ctx.local_proof is not None:
        return ctx.local_proof(paths, base, tip, ctx.issue)
    return [entry["command"] for entry in _planned(ctx, paths, base, tip)]


def _planned(ctx: Context, paths: list[str], base: str, tip: str | None) -> list[dict[str, str]]:
    from delivery import ci as splice_ci
    from delivery import plan
    from delivery.common import BlockedError

    try:
        ci = splice_ci.CiConfig(ctx.settings.config)
        return plan.local_commands(ci, ctx.repo.toplevel(), paths, base, tip, ctx.issue)
    except (BlockedError, KeyError, TypeError) as error:
        raise UnavailableError(f"The test plan is unavailable: {error}") from error


def _work_refs(observed: Observed) -> list[str]:
    refs = [observed.proof.url] if observed.proof is not None else []
    return refs + ([observed.pr.url] if observed.pr is not None else [])


def _budget_pause(ctx: Context, observed: Observed, owner: str, estimate: dict[str, Any]) -> dict[str, Any]:
    """Cumulative spent credits (and this session's), with the Lead's estimates of completion and remaining
    credits."""
    state = budget_state(ctx, observed, owner)
    if state is None or state["spent"] is None:
        raise RefusalError("budget-unavailable", "No declared Budget or readable session credits for a budget pause")
    completion, remaining = estimate.get("completion_pct"), estimate.get("remaining_credits")
    if not (isinstance(completion, int | float) and _number(completion) and completion <= 100 and _number(remaining)):
        raise RefusalError("invalid-budget", "A budget pause needs completion 0-100 and remaining credits >= 0")
    return {
        "spent": state["spent"],
        "session_spent": state["session_spent"],
        "budget": state["budget"],
        "completion_pct": completion,
        "remaining_credits": remaining,
    }


def pause(
    ctx: Context,
    reason: str | None,
    next_actor: str | None,
    budget: dict[str, Any] | None = None,
    review: str | None = None,
    case: str | None = None,
    question: str | None = None,
) -> dict[str, Any]:
    """A direct-human wait. Working: checkpoint then Input needed. Merging: a durable request the workflow applies
    after release. The pause names one of the five direct-human cases, the question summary and the recorded Lead
    chat; it requires the Assistant notification as the next host action and never attests it. `review` names the
    `human: @login` criterion a `human-signoff` pause waits for; only a later comment by @login can pass it."""
    observed, owner, _branch = lead_observe(ctx)
    if not (_strings(reason) and _strings(next_actor) and case in INTERVENTION_CASES and _strings(question)):
        raise RefusalError(
            "reason-missing",
            "pause needs a reason, the originating Assistant as next actor, the question summary and one of the "
            f"direct-human cases ({', '.join(INTERVENTION_CASES)}); ask a question another agent can answer from "
            "existing authority as a clarification while Working",
        )
    if (case == "human-signoff") != (review is not None) or (case == "budget-beyond-delegation") != (
        budget is not None
    ):
        raise RefusalError(
            "reason-missing",
            "A human-signoff pause names its criterion with --review and a budget-beyond-delegation pause carries "
            "--budget; neither goes with another case",
        )
    assistant = observed.assistant_for()
    if assistant is None or not _same_chat(next_actor, assistant):
        raise RefusalError("reason-missing", f"The next actor is the originating Assistant to notify: {assistant}")
    lead_chat = observed.lead_chat
    if lead_chat is None:
        raise RefusalError("reason-missing", "Dispatch recorded no Lead chat to hold the native form (dispatch --lead)")
    assert reason is not None and next_actor is not None and question is not None
    spend: dict[str, Any] = {
        "intervention": {
            "case": case,
            "lead_chat": lead_chat,
            "question": question.strip(),
            "notification_required": True,
        }
    }
    if budget is not None:
        spend["budget"] = _budget_pause(ctx, observed, owner, budget)
    if review is not None:
        gates = {
            gate.criterion: handle
            for gate in (observed.contract.gates if observed.contract is not None else ())
            if gate.required and (handle := human_handle(gate))
        }
        if review not in gates:
            raise RefusalError("invalid-plan", f"{review} is not a human: @login criterion of the current contract")
        spend["review"] = {"criterion": review, "login": gates[review]}
    if observed.issue.lane == MERGING:
        request = observed.pause_request
        if request is None:
            data = _record(
                ctx,
                observed,
                "pause",
                owner,
                MERGING,
                INPUT_NEEDED,
                reason=reason,
                next_actor=next_actor,
                evidence=_work_refs(observed),
                pending="release-then-pause",
                **spend,
            )
            holder: list[Record] = []
            changed = run_steps([record_step(ctx.gh, ctx.issue, data, holder)])
            request = holder[0]
        else:
            changed = False
        return finish(ctx, "pause", request.operation, changed, evidence=[request.url], pending="release-then-pause")

    def fresh(_holder: list[Record]) -> tuple[dict[str, Any], list[Step]]:
        _require_lane(observed, WORKING, MERGING, command="pause")
        data = _record(
            ctx,
            observed,
            "pause",
            owner,
            WORKING,
            INPUT_NEEDED,
            reason=reason,
            next_actor=next_actor,
            evidence=_work_refs(observed),
            **spend,
        )
        return data, [lane_step(ctx.gh, ctx.issue, INPUT_NEEDED)]

    return _transition(ctx, "pause", observed, fresh, lambda _r: [lane_step(ctx.gh, ctx.issue, INPUT_NEEDED)])


ANSWER_SHAPE = (
    'The answer file is {"quote": "<the human answer, quoted>", "source": "<the waiting Lead chat>", "amendment": '
    '"required" | "none"} (and "evidence": [<links>]); in Working, a delegated extension is {"quote", "source", '
    '"event": "<the Budget request>", "budget": {...}}'
)
EXTENSION_SHAPE = (
    'A delegated Budget extension is {"limit": <AI credits above spend>, "authority": "delegated-assistant", '
    '"delegation": "<the existing scoped human delegation link>"}'
)


def answer_body(value: object) -> dict[str, Any]:
    """An `answer --answer FILE` (or `resume --answer FILE`) body: the quoted human answer and its source, with
    `amendment` (`required` when the answer changes the contract, otherwise `none`) and optional `evidence` links;
    or, recorded while Working, a delegated Budget extension with the request as `event`."""
    if not (
        isinstance(value, dict)
        and {"quote", "source"} <= set(value) <= {"quote", "source", "amendment", "event", "evidence", "budget"}
        and _strings(value["quote"])
        and _strings(value["source"])
    ):
        raise RefusalError("answer-missing", ANSWER_SHAPE)
    body: dict[str, Any] = {"quote": str(value["quote"]).strip(), "source": str(value["source"]).strip()}
    if "amendment" in value:
        if value["amendment"] not in AMENDMENT_NEEDS:
            raise RefusalError("answer-missing", 'amendment is "required" (the answer changes the contract) or "none"')
        body["amendment"] = value["amendment"]
    if "event" in value:
        if not _strings(value["event"]):
            raise RefusalError("answer-missing", ANSWER_SHAPE)
        body["event"] = str(value["event"]).strip()
    if "evidence" in value:
        if not (isinstance(value["evidence"], list) and all(_strings(item) for item in value["evidence"])):
            raise RefusalError("answer-missing", "evidence is a list of links")
        body["evidence"] = [str(item).strip() for item in value["evidence"]]
    if "budget" in value:
        extension = value["budget"]
        if not (
            isinstance(extension, dict)
            and set(extension) == {"limit", "authority", "delegation"}
            and isinstance(extension["limit"], int)
            and not isinstance(extension["limit"], bool)
            and extension["limit"] > 0
            and extension["authority"] in BUDGET_AUTHORITIES
            and _strings(extension["delegation"])
        ):
            raise RefusalError("invalid-budget", EXTENSION_SHAPE)
        body["budget"] = dict(extension)
    return body


def _signoff_comment(ctx: Context, pause: Record, evidence: list[str]) -> bool:
    """The evidence cites the named account's own issue comment, newer than its review pause."""
    login = pause.data["review"]["login"]
    return any(
        comment.url in evidence and comment.author == login and comment.id > pause.id
        for comment in ctx.gh.comments(ctx.issue)
    )


def answer(ctx: Context, body: dict[str, Any]) -> dict[str, Any]:
    """Record an answer without a lane change. In Input needed: the human's quoted response from the waiting Lead's
    own native form, after the verified notification report, stating whether it requires an amendment; the pause
    stays unresolved for the Assistant's amendment and the same Lead's resume. In Working: a Budget extension an
    existing scoped delegation authorizes, which sets the effective Budget without any pause or human form."""
    observed, owner, _branch = lead_observe(ctx)
    lane = observed.issue.lane
    if lane == WORKING:
        return _delegated_extension(ctx, observed, owner, body)
    _require_lane(observed, INPUT_NEEDED, WORKING, command="answer")
    pause = observed.pause
    if pause is None or legacy(pause):
        raise RefusalError("illegal-transition", "No direct-human pause awaits a human answer")
    if observed.notification(pause) is None:
        raise RefusalError(
            "invalid-report",
            "Notify the Assistant and record it with report --notification before the form and its answer",
        )
    if "budget" in body:
        raise RefusalError(
            "invalid-budget", "A Budget beyond existing delegation changes through an amendment from this answer"
        )
    if "event" in body or body.get("amendment") is None:
        raise RefusalError("answer-missing", ANSWER_SHAPE)
    intervention = pause.data["intervention"]
    if not _same_chat(body["source"], intervention["lead_chat"]):
        raise RefusalError(
            "answer-missing",
            f"The source is the waiting Lead chat where the human answered: {intervention['lead_chat']}",
        )
    evidence = body.get("evidence", [])
    if intervention["case"] == "human-signoff" and not _signoff_comment(ctx, pause, evidence):
        login = pause.data["review"]["login"]
        raise RefusalError("answer-missing", f"Cite @{login}'s own issue comment, newer than the pause, in evidence")
    fields = {
        "revision": observed.revision,
        "source": body["source"],
        "quote": body["quote"],
        "event": pause.url,
        "amendment": body["amendment"],
    }
    previous = observed.response(pause)
    if (
        previous is not None
        and previous.data["answer"] == fields
        and previous.data["evidence"] == [pause.url, *evidence]
    ):
        return finish(ctx, "answer", previous.operation, False, evidence=[previous.url])
    data = _record(
        ctx,
        observed,
        "answer",
        owner,
        INPUT_NEEDED,
        INPUT_NEEDED,
        evidence=[pause.url, *evidence],
        answer=fields,
        affected=[],
    )
    holder: list[Record] = []
    changed = run_steps([record_step(ctx.gh, ctx.issue, data, holder)])
    return finish(ctx, "answer", data["operation"], changed, evidence=[holder[0].url])


def _delegated_extension(ctx: Context, observed: Observed, owner: str, body: dict[str, Any]) -> dict[str, Any]:
    extension = body.get("budget")
    if extension is None or "event" not in body or "amendment" in body:
        raise RefusalError(
            "invalid-budget", f"In Working, answer records only a delegated Budget extension. {EXTENSION_SHAPE}"
        )
    state = budget_state(ctx, observed, owner)
    if state is None or state["spent"] is None:
        raise RefusalError("budget-unavailable", "No declared Budget or readable session credits for an extension")
    if extension["limit"] <= state["spent"]:
        raise RefusalError("invalid-budget", f"The new limit must exceed the {state['spent']} AI credits spent")
    fields = {
        "revision": observed.revision,
        "source": body["source"],
        "quote": body["quote"],
        "event": body["event"],
        "budget": extension,
    }
    previous = budget_extension(observed)
    if previous is not None and previous.data["answer"] == fields:
        return finish(ctx, "answer", previous.operation, False, evidence=[previous.url])
    data = _record(
        ctx,
        observed,
        "answer",
        owner,
        WORKING,
        WORKING,
        evidence=[body["event"], extension["delegation"]],
        answer=fields,
        affected=[],
    )
    holder: list[Record] = []
    changed = run_steps([record_step(ctx.gh, ctx.issue, data, holder)])
    return finish(ctx, "answer", data["operation"], changed, evidence=[holder[0].url])


def resume(ctx: Context, contract: str | None, answer: dict[str, Any] | None = None) -> dict[str, Any]:
    """Input needed to Working for the same Lead, resolving the pause with the human response it recorded after its
    verified notification report. A response stating `amendment: required`, and any budget pause, resume only on an
    approved amendment citing that response; an amended Budget must exceed the recorded spend. `--answer`, when
    given, must be that recorded response. The result restores the Lead chat name `Lead #<issue> <title>`."""
    observed, owner, _branch = lead_observe(ctx)

    def fresh(_holder: list[Record]) -> tuple[dict[str, Any], list[Step]]:
        _require_lane(observed, INPUT_NEEDED, command="resume")
        pause = observed.pause
        if pause is None:
            raise RefusalError("illegal-transition", "No unresolved pause to resume")
        if contract != observed.revision or observed.contract is None:
            raise RefusalError("revision-mismatch", f"Acknowledge the exact current revision {observed.revision}")
        if legacy(pause):
            raise RefusalError(
                "illegal-transition", "This pause predates direct-human records; the Assistant shelves it"
            )
        if observed.notification(pause) is None:
            raise RefusalError("invalid-report", "No verified Assistant notification report precedes this resume")
        response = observed.response(pause)
        if response is None:
            raise RefusalError(
                "answer-missing",
                "Record the human's answer from your native form with answer --answer FILE first; an agent's "
                "clarification is no human response",
            )
        recorded = response.data["answer"]
        if answer is not None and (answer["quote"], answer["source"]) != (recorded["quote"], recorded["source"]):
            raise RefusalError("answer-missing", f"The answer differs from the recorded human response {response.url}")
        amended = observed.acknowledged != observed.revision
        if amended:
            approval = observed.approved(observed.revision)
            if approval is None or approval.kind != "amendment" or approval.data["approval"]["new"] != response.url:
                raise RefusalError(
                    "approval-missing",
                    f"The changed contract needs an approved amendment citing the recorded answer {response.url}",
                )
        if "budget" in pause.data:
            spent = pause.data["budget"]["spent"]
            profile = _profile(ctx, observed.contract)
            if not amended or profile is None or profile.budget <= spent:
                raise RefusalError(
                    "budget-reached",
                    f"A budget pause resumes only on an approved amended Budget above the {spent} AI credits spent",
                )
        elif recorded["amendment"] == "required" and not amended:
            raise RefusalError(
                "revision-mismatch",
                "The recorded answer requires an amendment: send it to the Assistant, then resume on the amended "
                "revision",
            )
        data = _record(
            ctx,
            observed,
            "answer",
            owner,
            INPUT_NEEDED,
            WORKING,
            evidence=[pause.url, response.url],
            answer={
                "revision": observed.revision,
                "source": recorded["source"],
                "quote": recorded["quote"],
                "event": pause.url,
                "response": response.url,
            },
            affected=list(required_criteria(observed.contract)) if amended else [],
        )
        return data, [lane_step(ctx.gh, ctx.issue, WORKING)]

    return _transition(ctx, "resume", observed, fresh, lambda _r: [lane_step(ctx.gh, ctx.issue, WORKING)])


def report(ctx: Context, body: str, notification: str | None = None) -> dict[str, Any]:
    """Record the owed pause report with its content from the file, never a message link; an identical retry is
    idempotent. A direct-human pause's report attests the notification already sent to the dispatch Assistant
    (`notification`: the sent-message reference), never a future send or form; once Input needed is observed the
    result offers the `Input needed #<issue> <title>` rename, then the native form in the Lead's own chat."""
    observed, owner, _branch = lead_observe(ctx)
    _require_lane(observed, INPUT_NEEDED, MERGING, WORKING, DONE, command="report")
    summary = body.strip()
    if not summary:
        raise RefusalError("invalid-report", "The report file is empty")
    pending = [
        (flag, event)
        for flag, event in observed.unreported
        if event.data["owner"] == owner and flag == "pause-unreported"
    ]
    # An identical retry is one for the same pause: the pending one, or this owner's latest pause once reported.
    pauses = [record for record in observed.records if record.kind == "pause" and record.data["owner"] == owner]
    current = pending[0][1] if pending else (pauses[-1] if pauses else None)
    sent = notification.strip() if _strings(notification) else None
    previous = next(
        (
            record
            for record in reversed(observed.records)
            if record.kind == "report"
            and current is not None
            and record.data["owner"] == owner
            and record.data["report"]["flag"] == "pause-unreported"
            and record.data["report"]["event"] == current.url
            and record.data["report"]["content"]["summary"] == summary
            and record.data["report"].get("notification", {}).get("source") == sent
        ),
        None,
    )
    if previous is not None:
        return finish(ctx, "report", previous.operation, False, evidence=[previous.url])
    if not pending:
        raise RefusalError("report-missing", f"No pause report is owed; completion uses {close_command(ctx.issue)}")
    flag, event = pending[0]
    assistant = observed.assistant_for(event)
    if assistant is None:
        raise RefusalError("invalid-report", "Dispatch has no Assistant destination for this report")
    attested: dict[str, Any] = {}
    if not legacy(event):
        if sent is None:
            raise RefusalError(
                "invalid-report",
                "Send the Assistant only the issue and your chat link, with no question content, then record the sent "
                "message's reference with --notification; a planned send or an opened form is no notification",
            )
        intervention = event.data["intervention"]
        attested["notification"] = {
            "source": sent,
            "lead_chat": intervention["lead_chat"],
            "question": intervention["question"],
        }
    lane = observed.issue.lane
    assert lane is not None
    data = _record(
        ctx,
        observed,
        "report",
        owner,
        lane,
        lane,
        evidence=[event.url],
        report={
            "event": event.url,
            "flag": flag,
            "assistant": assistant,
            "content": {**report_content(observed, event), "summary": summary},
            **attested,
        },
    )
    holder: list[Record] = []
    changed = run_steps([record_step(ctx.gh, ctx.issue, data, holder)])
    return finish(ctx, "report", data["operation"], changed, evidence=[holder[0].url])


def ack(ctx: Context, source: str | None) -> dict[str, Any]:
    """Settle the oldest unreported completion with the recorded explanation of why its Lead cannot close it, e.g.
    a crashed or deleted Lead chat. An identical retry (same source) returns the earlier ack."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    _require_lane(observed, DONE, command="ack")
    if not (source and source.strip()):
        raise RefusalError("approval-missing", "ack needs the source explaining why the Lead cannot report")
    event = next((event for flag, event in observed.unreported if flag == "completion-unreported"), None)
    if event is None:
        previous = observed.latest("ack")
        if previous is not None and previous.data["ack"]["source"] == source:
            return finish(ctx, "ack", previous.operation, False, evidence=[previous.url])
        raise RefusalError("report-missing", "No completion report is owed; nothing to acknowledge")
    data = _record(
        ctx,
        observed,
        "ack",
        observed.owner,
        DONE,
        DONE,
        evidence=[event.url, source],
        ack={"event": event.url, "source": source},
    )
    holder: list[Record] = []
    changed = run_steps([record_step(ctx.gh, ctx.issue, data, holder)])
    return finish(ctx, "ack", data["operation"], changed, evidence=[holder[0].url])


def splice_entries(observed: Observed) -> list[tuple[Record, int, dict[str, str]]]:
    """The issue's SPLICE-owned learnings entries: (their learnings record, 1-based entry index there, the entry)."""
    return [
        (record, index, entry)
        for record in observed.records
        if record.kind == "learnings"
        for index, entry in enumerate(record.data["learnings"]["entries"], 1)
        if closure.splice_owned(entry)
    ]


def splice_repository() -> str:
    """SPLICE's own repository (owner/name), from the running release's manifest."""
    from delivery.release import repository

    return repository()


def splice_issue_link(source: str) -> bool:
    """Whether `source` is the link of an issue on SPLICE's repository, where SPLICE-owned learnings are reported."""
    return re.fullmatch(rf"https://github\.com/{re.escape(splice_repository())}/issues/[1-9][0-9]*", source) is not None


def learning_outcome(ctx: Context, entry: int, result: str, source: str | None) -> dict[str, Any]:
    """Record the human's outcome for a SPLICE-owned learnings entry of this issue: `reported` (the link to the issue
    filed on SPLICE's repository) or `rejected` (their reason), so later digests stop listing it. `entry` counts the
    issue's SPLICE-owned entries from 1, as the digest lists them. An identical retry returns the earlier record."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    if result not in closure.OUTCOMES:
        raise RefusalError("invalid-learnings", f"The outcome is one of {', '.join(closure.OUTCOMES)}")
    if not (source and source.strip()):
        raise RefusalError("approval-missing", "Record the SPLICE issue link or the human's reason for rejecting it")
    if result == "reported" and not splice_issue_link(source.strip()):
        raise RefusalError(
            "invalid-learnings",
            f"A reported entry links the issue filed on SPLICE's repository: https://github.com/{splice_repository()}"
            "/issues/<number>",
        )
    owned = splice_entries(observed)
    if not 1 <= entry <= len(owned):
        raise RefusalError("invalid-learnings", f"Issue #{ctx.issue} has {len(owned)} SPLICE-owned learnings entries")
    record, index, _found = owned[entry - 1]
    for earlier in observed.records:
        if earlier.kind != "learning-outcome":
            continue
        outcome = earlier.data["outcome"]
        if outcome["learnings"] == record.url and outcome["entry"] == index:
            if (outcome["result"], outcome["source"]) == (result, source.strip()):
                return finish(ctx, "learning-outcome", earlier.operation, False, evidence=[earlier.url])
            raise RefusalError("invalid-learnings", f"That entry's outcome is already recorded: {earlier.url}")
    lane = observed.issue.lane if observed.issue.lane in LANES else DONE
    data = _record(
        ctx,
        observed,
        "learning-outcome",
        observed.owner,
        lane,
        lane,
        evidence=[record.url],
        outcome={"learnings": record.url, "entry": index, "result": result, "source": source.strip()},
    )
    holder: list[Record] = []
    changed = run_steps([record_step(ctx.gh, ctx.issue, data, holder)])
    return finish(ctx, "learning-outcome", data["operation"], changed, evidence=[holder[0].url])


def close_parent(ctx: Context, source: str | None) -> dict[str, Any]:
    """Move a grouping parent to Done and close it as completed once it has sub-issues and every one is closed
    as completed; a retry finishes the remaining writes. Refusals write nothing."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    issue = observed.issue
    if not (source and source.strip()):
        raise RefusalError("approval-missing", "close-parent needs the source the closure rests on")
    if not issue.sub_issues:
        raise RefusalError("children-unaccepted", f"Issue #{ctx.issue} has no sub-issue to accept")
    pending, cancelled = unaccepted_children(issue)
    if pending or cancelled:
        raise RefusalError(
            "children-unaccepted",
            f"Open sub-issues: {pending}; closed without completion (not planned or duplicate): {cancelled}",
        )
    _require_lane(observed, *PARENT_LANES, command="close-parent")
    if issue.state != "open" and issue.reason != "completed":
        raise RefusalError("illegal-transition", f"Issue #{ctx.issue} is closed as {issue.reason}")
    if not derive(observed, "assistant")["consistent"]:
        raise RefusalError("state-unavailable", "The issue is inconsistent; close-parent writes nothing until resolved")
    changed = run_steps([lane_step(ctx.gh, ctx.issue, DONE), close_step(ctx.gh, ctx.issue)])
    base = issue.url.rsplit("/", 1)[0]
    children = [f"{base}/{number}" for number, _state, _reason in issue.sub_issues]
    return finish(ctx, "close-parent", None, changed, evidence=[source, *children])


def _same(current: object, wanted: object) -> bool:
    if isinstance(wanted, int | float) and isinstance(current, int | float):
        return float(current) == float(wanted)
    return current == wanted


def mirror_values(record: dict[str, Any]) -> dict[str, str | float | None]:
    """The Project field values of one `usage` record; null clears an unavailable value."""
    values = {name: record[key] for name, key in USAGE_PROJECT_FIELDS}
    values["Resource coverage"] = str(record["coverage"]).capitalize()
    return values


def usage_field_problems(gh: GitHub, tiers: dict[str, Any] | None) -> list[str]:
    """The Project usage fields a usage record cannot be mirrored to: missing, of another type, or lacking options;
    close skips their values (`skipped_project_fields`), so status and doctor report them first."""
    from delivery.github_setup import plan_fields, profile_fields

    profiles = {"tiers": {name: {} for name in tiers}} if tiers else None
    plan = plan_fields(profile_fields({"executionProfiles": profiles}), gh.project_field_types())
    return [
        f"{item['name']} is missing" if item["action"] == "create" else f"{item['name']} {item['note']}"
        for item in plan
        if item["action"] != "unchanged"
    ]


def mirror_step(gh: GitHub, issue: int, record: Callable[[], dict[str, Any]], skipped: list[str]) -> Step:
    """Mirror the usage record to the configured Project's fields of those names; a field the Project lacks (or
    whose type or options cannot hold the value) is skipped and reported in `skipped`, never a failure."""

    def step() -> bool:
        wanted = mirror_values(record())
        if all(_same(gh.project_fields(issue).get(name), value) for name, value in wanted.items()):
            return False
        skipped[:] = gh.set_project_fields(issue, wanted)
        current = gh.project_fields(issue)
        if not all(_same(current.get(name), value) for name, value in wanted.items() if name not in skipped):
            raise UnavailableError("usage Project fields readback failed")
        return True

    return "mirror usage to Project fields", step


def usage_record(
    observed: Observed, acceptance: Record, owner: str, session: session_usage.SessionUsage
) -> dict[str, Any]:
    """One versioned record from the Lead's session log and the issue's lifecycle records; unreadable values stay
    null with partial coverage, never estimated."""
    profile = budget_profile(observed.contract, observed.settings.tiers)
    reservation = observed.reservation_for(acceptance)
    since = [r for r in observed.since(reservation) if r.id < acceptance.id and r.data["owner"] == owner]
    start = next((r for r in since if r.kind in {"acknowledgement", "answer"}), None)
    return {
        "event": acceptance.url,
        "schema": 1,
        "issue": observed.issue.number,
        "contract": acceptance.contract,
        "tier": profile.tier if profile else None,
        "budget_credits": effective_budget(observed, profile.budget) if profile else None,
        "model": session.model,
        "models_used": session.models_used,
        "credits_used": session.credits_used,
        "model_calls": session.model_calls,
        "tokens": session.tokens,
        "active_min": session.active_min,
        "elapsed_min": session_usage.elapsed_minutes(start.created_at, acceptance.created_at) if start else None,
        "rework_cycles": sum(1 for r in since if r.kind == "release" and r.target == WORKING),
        "budget_pauses": sum(1 for r in since if r.kind == "pause" and "budget" in r.data),
        "coverage": session.coverage if start else "partial",
    }


def close(ctx: Context, learnings_body: object, report_body: object) -> dict[str, Any]:
    """Record this Lead's learnings, usage (mirrored to the Project's fields of the same names) and completion
    report, in that order, for its own acceptance; the report carries its content. Retries reuse what is recorded."""
    observed, owner, _branch = lead_observe(ctx)
    _require_lane(observed, DONE, command="close")
    acceptance = observed.latest("acceptance")
    if acceptance is None or acceptance.data["owner"] != owner:
        raise RefusalError("illegal-transition", "close follows this Lead's own acceptance")
    try:
        entries = closure.parse_entries(learnings_body)
    except ValueError as error:
        raise RefusalError("invalid-learnings", str(error)) from error
    owners = closure.owner_problems(entries)
    if owners:
        raise RefusalError("invalid-learnings", "; ".join(owners))
    if not isinstance(report_body, dict) or set(report_body) != {"summary"} or not _strings(report_body["summary"]):
        raise RefusalError("invalid-report", 'The report body must be exactly {"summary": "<nonempty text>"}')
    assistant = observed.assistant_for(acceptance)
    if assistant is None or chat_target(assistant) is None:
        reason = "Dispatch has no Assistant destination; notify the Assistant for ack --source"
        raise RefusalError("invalid-report", reason)
    content = {**report_content(observed, acceptance), "summary": str(report_body["summary"]).strip()}
    learned, used, reported = (
        observed.learnings_for(acceptance),
        observed.usage_for(acceptance),
        observed.report_for(acceptance),
    )
    if learned is not None and learned.data["learnings"]["entries"] != entries:
        raise RefusalError("invalid-learnings", f"Learnings are already recorded: {learned.url}")
    if reported is not None and reported.data["report"]["content"] != content:
        raise RefusalError("invalid-report", f"The completion report is already recorded: {reported.url}")
    operation = next((r.operation for r in (learned, used, reported) if r is not None), None) or ctx.new_id()

    def checkpoint(previous: Record | None, kind: str, holder: list[Record], **fields: Any) -> Step:
        if previous is not None:
            return existing_step(previous, holder)
        data = new_record(
            kind,
            issue=ctx.issue,
            actor=ctx.role,
            owner=owner,
            contract=observed.revision,
            source=DONE,
            target=DONE,
            operation=operation,
            **fields,
        )
        return record_step(ctx.gh, ctx.issue, data, holder)

    learnings_holder: list[Record] = []
    usage_holder: list[Record] = []
    report_holder: list[Record] = []
    skipped: list[str] = []
    steps = [
        checkpoint(
            learned,
            "learnings",
            learnings_holder,
            evidence=[acceptance.url],
            learnings={"event": acceptance.url, "entries": entries},
        )
    ]
    usage_fields: dict[str, Any] = {}
    if used is None:
        session = ctx.usage() if ctx.usage is not None else session_usage.read_session(None)
        usage_fields = {"usage": usage_record(observed, acceptance, owner, session)}
    steps += [
        checkpoint(used, "usage", usage_holder, evidence=[acceptance.url], **usage_fields),
        mirror_step(ctx.gh, ctx.issue, lambda: usage_holder[0].data["usage"], skipped),
    ]
    steps.append(
        checkpoint(
            reported,
            "report",
            report_holder,
            evidence=[acceptance.url],
            # Marks a closure that records usage: closed() then requires the usage record.
            usage_recorded=True,
            report={
                "event": acceptance.url,
                "flag": "completion-unreported",
                "assistant": assistant,
                "content": content,
            },
        )
    )
    changed = run_steps(steps)
    evidence = [holder[0].url for holder in (learnings_holder, usage_holder, report_holder) if holder]
    return finish(ctx, "close", operation, changed, evidence=evidence, skipped_project_fields=skipped)


def _decision_record(ctx: Context, observed: Observed, proof: Record, url: str | None) -> dict[str, str] | None:
    """A hitl-decide completion freezes the full text of the decision record the human accepted: a comment on this
    issue, not a checkpoint, that a passing human-judged criterion cites as evidence."""
    if declared_kind(observed.contract) != "hitl-decide":
        if url is not None:
            raise RefusalError("invalid-plan", "Only a hitl-decide contract completes with a decision record")
        return None
    if not url:
        raise RefusalError("decision-record-missing", "Complete a hitl-decide contract with --decision-record URL")
    assert observed.contract is not None
    human = {gate.criterion for gate in observed.contract.gates if human_handle(gate)}
    cited = any(
        entry["id"] in human and entry["verdict"] == "pass" and any(url in str(item) for item in entry["evidence"])
        for entry in proof.data["criteria"]
    )
    if not cited:
        raise RefusalError("decision-record-missing", f"No passing human-judged criterion cites {url} as evidence")
    records = {record.url for record in observed.records}
    comment = next(
        (c for c in ctx.gh.comments(ctx.issue) if c.url == url and c.url not in records and c.body.strip()), None
    )
    if comment is None:
        raise RefusalError("decision-record-missing", f"{url} is not a decision record comment on this issue")
    return {"url": url, "text": comment.body}


def complete(ctx: Context, contract: str | None, decision_record: str | None = None) -> dict[str, Any]:
    """Evidence-only completion (`hitl-decide`, or a legacy evidence Outcome): Working to Done with no delivery
    PR, own diff, wait or integration."""
    observed, owner, branch = lead_observe(ctx)
    steps_after = [lane_step(ctx.gh, ctx.issue, DONE), close_step(ctx.gh, ctx.issue)]

    def fresh(_holder: list[Record]) -> tuple[dict[str, Any], list[Step]]:
        _require_lane(observed, WORKING, command="complete")
        work = _require_acknowledged(observed)
        if declared_outcome(work) != "evidence":
            raise RefusalError("not-evidence-only", "This contract merges a pull request; queue its PR instead")
        _require_budget(ctx, observed, owner)
        if contract != observed.revision:
            raise RefusalError("revision-mismatch", f"The exact current contract is {observed.revision}")
        if observed.pause is not None or observed.pause_request is not None:
            raise RefusalError("unresolved-wait", "An unresolved pause blocks completion")
        if observed.pulls or any(
            pull.state == "open" or ctx.issue in pull.closing_issues for pull in ctx.gh.branch_pulls(branch)
        ):
            raise RefusalError(
                "not-evidence-only", "An open branch PR or a PR closing this issue exists; repository changes merge"
            )
        base, tip, _diff = own_diff(ctx)
        if base != tip or ctx.repo.dirty():
            raise RefusalError("not-evidence-only", "This worktree has changes; evidence-only work changes nothing")
        proof = current_proof(observed, work)
        problems = _command_problems(ctx, list(proof.data["commands"]), base, tip)
        if problems:
            raise RefusalError("proof-missing", "; ".join(problems))
        problems = _human_gate_problems(ctx, work, proof.data, observed)
        if problems:
            raise RefusalError("proof-stale", "; ".join(problems))
        record = _decision_record(ctx, observed, proof, decision_record)
        data = _record(
            ctx,
            observed,
            "acceptance",
            owner,
            WORKING,
            DONE,
            evidence=[proof.url, *([record["url"]] if record else [])],
            criteria=proof.data["criteria"],
            ci=None,
            premerge=None,
            integration=None,
            **({"decision_record": record} if record else {}),
        )
        return data, steps_after

    return _transition(ctx, "complete", observed, fresh, lambda _r: steps_after)


def _profile_validation(ctx: Context, contract: WorkContract, relation: str) -> dict[str, Any] | None:
    """Every contract-form contract declares Tier and Budget (`hitl-` Kinds Tier critical). With execution profiles: a
    configured Tier, whose Model the Lead runs on, and a positive Budget, the tier's budget range as guidance only.
    Without them the tiers are routine, standard and critical with their starting ranges, and no model.
    A legacy contract declares a profile only with execution profiles."""
    known = ctx.settings.tiers
    if known is None and contract.form == "contract":
        try:
            tier, budget = tier_budget(contract, DEFAULT_TIERS)
        except ContractError as error:
            raise RefusalError("invalid-contract", str(error)) from error
        low, high = DEFAULT_TIERS[tier]
        return {"tier": tier, "model": None, "budget": budget, "budget_range": {"minimum": low, "maximum": high}}
    if known is None:
        return None
    try:
        profile = execution_profile(contract, known, relation)
    except ContractError as error:
        raise RefusalError("invalid-contract", str(error)) from error
    span = known[profile.tier].budget_range
    return {
        "tier": profile.tier,
        "model": profile.model,
        "budget": profile.budget,
        "budget_range": None if span is None else {"minimum": span[0], "maximum": span[1]},
    }


def budget_reason(profile: dict[str, Any] | None, reason: str | None) -> dict[str, str]:
    """The recorded reason for a Budget outside its Tier's range: required then, kept when given."""
    why = reason.strip() if reason else ""
    span = profile.get("budget_range") if profile else None
    if profile is not None and span is not None and not span["minimum"] <= profile["budget"] <= span["maximum"]:
        if not why:
            raise RefusalError(
                "invalid-budget",
                f"Budget {profile['budget']} is outside Tier {profile['tier']}'s range {span['minimum']}-"
                f"{span['maximum']}: record why with --budget-reason",
            )
    return {"budget_reason": why} if why else {}


def _mode(ctx: Context, contract: WorkContract, kind: Classification) -> str:
    """The contract's required Mode, `HITL` or `AFK`, or the `invalid-contract` refusal."""
    try:
        return contract_mode(contract, kind.relation, ctx.settings.tiers)
    except ContractError as error:
        raise RefusalError("invalid-contract", str(error)) from error


def _prior_classification(observed: Observed) -> dict[str, str] | None:
    """The Outcome and Spec relation the latest approval or approved amendment recorded."""
    for record in reversed(observed.records):
        if record.kind in {"approval", "amendment"} and "classification" in record.data:
            return dict(record.data["classification"])
    return None


def _classified(ctx: Context, contract: WorkContract) -> Classification:
    """The contract's typed classification; `delivers` reads the default branch's specs."""
    try:
        return classification(contract, lambda: _main_catalog(ctx), specs_root=ctx.settings.specs.root)
    except ContractError as error:
        raise RefusalError("invalid-contract", str(error)) from error


def _checked_contract(ctx: Context, text: str) -> tuple[WorkContract, dict[str, Any], Classification]:
    """The contract and its validation summary, or the refusal `validate`, `approve` and `amend` share."""
    try:
        contract = validate_contract(text, ctx.settings.default_branch, research_root=ctx.settings.specs.research)
    except ContractError as error:
        raise RefusalError("invalid-contract", str(error)) from error
    late = post_merge_criteria(contract)
    if late:
        raise RefusalError("post-merge-evidence", f"Required criteria proven only after merge: {', '.join(late)}")
    workflow = workflow_owned_criteria(contract, ctx.settings.default_branch)
    if workflow:
        raise RefusalError("invalid-contract", f"Required criteria assign workflow-owned gates: {', '.join(workflow)}")
    kind = _classified(ctx, contract)
    validation = {"revision": contract.revision, "classification": kind.summary, "mode": _mode(ctx, contract, kind)}
    profile = _profile_validation(ctx, contract, kind.relation)
    return contract, {**validation, **({"profile": profile} if profile is not None else {})}, kind


def validate(ctx: Context, body: str | None) -> dict[str, Any]:
    """Validate the current or a candidate body and print the result; never writes to GitHub or runs a queue
    step."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    contract, validation, _kind = _checked_contract(ctx, observed.issue.body if body is None else body)
    derived = derive(observed, ctx.role)
    return result(
        "validate",
        ctx.issue,
        state=derived["state"],
        phase=derived["phase"],
        allowed=derived["allowed_commands"],
        validated=contract.revision,
        validation=validation,
        **(
            {"review_card": _review_card(observed.issue, contract, validation["profile"])}
            if contract.form == "contract"
            and observed.issue.has_item
            and observed.issue.lane == DRAFT
            and observed.issue.state == "open"
            and contract.revision == observed.revision
            else {}
        ),
    )


def _review_card(issue: Issue, contract: WorkContract, profile: dict[str, Any]) -> str:
    """Render only validated, filed revisions; keep all criteria and their judges."""
    parts = re.split(
        r"(?im)^\s*(?:[-*]\s*)?(?:\*\*|#{4,6}\s*)?(Decided|In scope|Out of scope)\b"
        r"(?:\*\*)?:?(?:\*\*)?[ \t]*",
        contract.fields["boundaries"],
    )
    boundaries = {name.casefold(): text for name, text in zip(parts[1::2], parts[2::2], strict=True)}
    budget = contract.fields["tier_budget"]
    if profile["model"]:
        budget += f" · model: {profile['model']}"
    budget += " · basis: contract's declared credit allocation"
    if span := profile["budget_range"]:
        budget += f"; tier guidance {span['minimum']}-{span['maximum']} credits"
    identity = f"[#{issue.number}]({issue.url}) {issue.title}"
    if issue.milestone:
        identity += f" · milestone {issue.milestone}"
    rows = (
        ("Issue", identity),
        ("Goal", contract.fields["goal"]),
        ("Kind", contract.fields["kind"]),
        *((name, boundaries[name.casefold()]) for name in ("Decided", "In scope", "Out of scope")),
        (
            "Acceptance criteria",
            "\n".join(f"{gate.criterion}: {gate.inputs} ({gate.evaluator})" for gate in contract.gates),
        ),
        ("References", contract.fields["references"]),
        ("Tier and Budget", budget),
    )

    def cell(text: str) -> str:
        return "<br>".join(line.strip().replace("|", "&#124;") for line in text.strip().splitlines() if line.strip())

    return "\n".join(
        (
            f"**Contract review: [#{issue.number}]({issue.url})**",
            "",
            "| Row | Contract |",
            "|---|---|",
            *(f"| {name} | {cell(text)} |" for name, text in rows),
        )
    )


def approval_repairable(observed: Observed) -> bool:
    return (
        observed.issue.state == "open"
        and observed.latest("approval", "amendment") is None
        and observed.owner is None
        and observed.reservation is None
        and not observed.malformed
    )


def unboarded_contracts(gh: GitHub) -> list[dict[str, Any]]:
    """Open contracts missing a delivery Project item; notifications and pull requests are not contracts."""
    missing = []
    for number, body in gh.open_issue_bodies():
        try:
            validate_contract(body, gh.settings.default_branch, research_root=gh.settings.specs.research)
        except ContractError:
            continue
        issue = gh.issue(number)
        if issue.state == "open" and not issue.has_item:
            missing.append(
                {
                    "number": number,
                    "title": issue.title,
                    "url": issue.url,
                    "command": f"assistant intake --issue {number}",
                }
            )
    return sorted(missing, key=lambda item: item["number"])


def _intake_steps(ctx: Context) -> list[Step]:
    def add() -> bool:
        if ctx.gh.issue(ctx.issue).has_item:
            return False
        ctx.gh.add_to_project(ctx.issue)
        if not reread(ctx)(lambda: ctx.gh.issue(ctx.issue).has_item):
            raise UnavailableError("Project item readback failed")
        return True

    return [("add to delivery Project", add), lane_step(ctx.gh, ctx.issue, DRAFT, reread(ctx))]


def intake(ctx: Context) -> dict[str, Any]:
    """Bring a newly filed contract onto the board; retries never reset a delivery's lane or ownership."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    if observed.issue.state != "open" or observed.issue.lane not in (None, DRAFT):
        raise RefusalError("illegal-transition", "intake requires an open issue without a lane or in Draft")
    if observed.records or observed.malformed or observed.pulls:
        raise RefusalError("owner-conflict", "intake cannot reset an issue with delivery history or a pull request")
    _checked_contract(ctx, observed.issue.body)
    changed = run_steps(_intake_steps(ctx))
    return finish(ctx, "intake", None, changed, evidence=[observed.issue.url])


def file_contract(ctx: Context, title: str, body: str) -> dict[str, Any]:
    """Validate before creation; if boarding fails, name the created issue for recovery through intake."""
    assistant_checkout(ctx)
    if not title.strip():
        raise RefusalError("invalid-contract", "file requires a nonempty explicit --title")
    contract, validation, _kind = _checked_contract(ctx, body)
    ctx.settings.lane_field()
    ctx.issue = ctx.gh.create_issue(title, body)
    try:
        run_steps(_intake_steps(ctx))
        completed = finish(ctx, "file", None, True)
        issue = ctx.gh.issue(ctx.issue)
        if (
            issue.body != body
            or issue.title != title
            or issue.state != "open"
            or not issue.has_item
            or issue.lane != DRAFT
        ):
            raise UnavailableError("created issue's exact body, title or Draft lane could not be verified")
        completed["evidence"] = [issue.url]
        completed["review_card"] = _review_card(issue, contract, validation["profile"])
        return completed
    except (PartialWriteError, UnavailableError) as error:
        recovery = f"assistant intake --issue {ctx.issue}"
        raise PartialWriteError(
            f"Issue #{ctx.issue} was created; recover with {recovery}: {error}", [recovery], True
        ) from error


def approve(
    ctx: Context,
    contract: str | None,
    source: str | None,
    authority: str,
    delegation: str | None,
    reason: str | None = None,
) -> dict[str, Any]:
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    if not observed.issue.has_item:
        raise RefusalError(
            "illegal-transition", f"approve requires a delivery Project item; run assistant intake --issue {ctx.issue}"
        )
    _require_lane(observed, DRAFT, APPROVED, command="approve")
    if observed.contract is None:
        raise RefusalError("invalid-contract", "The native contract is invalid")
    if contract != observed.revision:
        raise RefusalError("revision-mismatch", f"Approve the exact current revision {observed.revision}")
    if not (source and source.strip()) or authority not in APPROVAL_AUTHORITIES:
        raise RefusalError("approval-missing", "Record the exact native approval source and authority")
    if authority == "assistant" and declared_kind(observed.contract) not in TRACED_KINDS:
        raise RefusalError(
            "approval-missing",
            "Only an afk-spec, afk-deliver or afk-fix contract, which traces to something the human accepted, is "
            "approved by the Assistant itself; show this one to the human and approve it on their go",
        )
    if authority == "full-failure-reporter" and (
        declared_kind(observed.contract) != "afk-fix" or ctx.settings.failure_label not in observed.issue.labels
    ):
        raise RefusalError(
            "approval-missing", "The failure reporter approves only the afk-fix failure contract it filed"
        )
    if authority == "delegated-assistant" and not (delegation and delegation.strip()):
        raise RefusalError("approval-missing", "Delegated approval needs the human's scoped delegation source")
    if (
        observed.issue.lane == APPROVED
        and observed.latest("approval") is not None
        and observed.approved(observed.revision) is None
    ):
        raise RefusalError("owner-conflict", "Approved approval repair cannot replace an existing approval")
    after = [lane_step(ctx.gh, ctx.issue, APPROVED), label_step(ctx.gh, ctx.issue, ctx.settings.ready_label, True)]

    def fresh(_holder: list[Record]) -> tuple[dict[str, Any], list[Step]]:
        if observed.issue.lane == APPROVED and not approval_repairable(observed):
            raise RefusalError(
                "owner-conflict", "Approved approval repair needs no prior approval, owner or reservation"
            )
        _checked, validation, kind = _checked_contract(ctx, observed.issue.body)
        why = budget_reason(validation.get("profile"), reason)
        prior = _prior_classification(observed)
        if prior is not None and prior != kind.summary:
            if "kind" in prior or kind.kind is not None:
                raise RefusalError(
                    "kind-change", f"Kind changed from {prior} to {kind.summary}: amend with the human's approval"
                )
            raise RefusalError(
                "classification-change",
                f"Outcome/Spec relation changed from {prior} to {kind.summary}: amend with the human's approval",
            )
        data = _record(
            ctx,
            observed,
            "approval",
            observed.owner,
            observed.issue.lane or DRAFT,
            APPROVED,
            approval={
                "revision": observed.revision,
                "decision": "approved",
                "authority": authority,
                "source": source,
                "delegation": delegation or None,
                **why,
            },
            classification=kind.summary,
        )
        return data, after

    return _transition(ctx, "approve", observed, fresh, lambda _r: after)


def dispatch(ctx: Context, assistant: str | None = None, lead: str | None = None) -> dict[str, Any]:
    """With `--assistant`: reserve the Approved issue with a new single-use start token and print it once (only its
    digest is recorded); a reserved issue no Lead started gets a new reservation and token, voiding the earlier one.
    With `--lead`: record the created Lead's chat link, which archiving targets, without changing the lane."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    gh, issue = ctx.gh, ctx.issue
    holder: list[Record] = []
    reservation = observed.reservation
    if lead is not None:
        if chat_target(lead) is None:
            raise RefusalError("wrong-context", "--lead must be the exact native Lead chat link")
        if reservation is None:
            raise RefusalError("illegal-transition", "Record the Lead chat of a reserved or started issue")
        recorded = observed.lead_chat
        if recorded is not None:
            if recorded != lead:
                raise RefusalError("owner-conflict", f"The Lead chat {recorded} is already recorded")
            chat = next(r for r in reversed(observed.records) if r.kind == "dispatch" and _phase(r) == "lead")
            return finish(ctx, "dispatch", chat.operation, False, evidence=[chat.url])
        lane = observed.issue.lane or APPROVED
        data = _record(
            ctx,
            observed,
            "dispatch",
            observed.owner,
            lane,
            lane,
            dispatch={
                "phase": "lead",
                "revision": observed.revision,
                "assistant": reservation.data["dispatch"]["assistant"],
                "lead": lead,
            },
        )
        changed = run_steps([record_step(gh, issue, data, holder)])
        return finish(ctx, "dispatch", data["operation"], changed, evidence=[holder[0].url])
    _require_lane(observed, APPROVED, command="dispatch")
    _require_not_parent(observed)
    if observed.approved(observed.revision) is None:
        raise RefusalError("approval-missing", "Dispatch needs an approval of the current contract")
    _require_upgrade_window(ctx, observed)
    if observed.issue.blocked_by:
        raise RefusalError("blocked-dependency", f"Open prerequisites: {list(observed.issue.blocked_by)}")
    if observed.owner is not None:
        raise RefusalError("owner-conflict", "A Lead already started this issue")
    if assistant is None or chat_target(assistant) is None:
        raise RefusalError("wrong-context", "Dispatch requires --assistant with the originating Assistant chat link")
    create = dispatch_profile(ctx, observed.contract)
    token = ctx.new_token()
    data = _record(
        ctx,
        observed,
        "dispatch",
        None,
        APPROVED,
        APPROVED,
        dispatch={
            "phase": "reservation",
            "revision": observed.revision,
            "assistant": assistant,
            "token": token_digest(token),
            "supersedes": reservation.url if reservation is not None else None,
        },
    )

    def unstarted() -> bool:
        """A Lead that started with the earlier token while this reservation was written keeps the issue; the new
        reservation and its token are void, and the Assistant must not create a second Lead."""
        started = observe(gh, issue).start
        if started is not None:
            raise RefusalError(
                "owner-conflict",
                f"A Lead started with the earlier token ({started.url}) while this dispatch reserved; the new token is "
                "void: create no Lead with it",
            )
        return False

    changed = run_steps(
        [
            record_step(gh, issue, data, holder),
            ("confirm no concurrent start", unstarted),
            label_step(gh, issue, ctx.settings.taken_label, True),
        ]
    )
    return finish(
        ctx,
        "dispatch",
        data["operation"],
        changed,
        evidence=[holder[0].url],
        token=token,
        lead_chat_name=f"Working #{ctx.issue} {observed.issue.title}",
        **create,
    )


def _binder(ctx: Context, key: str) -> Callable[[], bool]:
    def bind() -> bool:
        values = ctx.repo.config_values(key)
        if values == [str(ctx.issue)]:
            return False
        if values:
            raise RefusalError("owner-conflict", f"{key} is bound to another issue")
        ctx.repo.set_config(key, str(ctx.issue))
        if ctx.repo.config_values(key) != [str(ctx.issue)]:
            raise UnavailableError(f"{key} readback failed")
        return True

    return bind


def _affected(old: WorkContract, new: WorkContract) -> list[str]:
    rows: dict[str, set[tuple[object, ...]]] = {}
    for label, contract in (("old", old), ("new", new)):
        for gate in contract.gates:
            rows.setdefault(gate.criterion, set()).add(
                (label, gate.required, gate.evaluator, gate.inputs, gate.pass_rule, gate.evidence)
            )
    changed = []
    for criterion, values in rows.items():
        before = {value[1:] for value in values if value[0] == "old"}
        after = {value[1:] for value in values if value[0] == "new"}
        if before != after:
            changed.append(criterion)
    return changed


def amend(
    ctx: Context, body: str, previous: str | None, approval: str | None, reason: str | None = None
) -> dict[str, Any]:
    """Replace the native body with an approved digest in Draft or Input needed; the amendment records the new
    classification (Outcome and Spec relation), so an approved classification change goes through here."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    gh, issue = ctx.gh, ctx.issue
    digest = revision(body)

    def replace_body() -> bool:
        if revision(gh.issue(issue).body) == digest:
            return False
        gh.edit_body(issue, body)
        if revision(gh.issue(issue).body) != digest:
            raise UnavailableError("contract body readback digest differs")
        return True

    pending = incomplete(observed)
    done = observed.latest("amendment")
    if pending is None and done is not None and done.contract == digest == observed.revision:
        return finish(ctx, "amend", done.operation, False, evidence=[done.url], contract=digest)
    if pending is not None and pending[0] == "amend":
        if pending[1].contract != digest:
            raise RefusalError("revision-mismatch", "The pending amendment approved a different body")
        changed = run_steps([("replace contract body", replace_body)])
        return finish(ctx, "amend", pending[1].operation, changed, evidence=[pending[1].url], contract=digest)
    _require_lane(observed, DRAFT, INPUT_NEEDED, command="amend")
    if previous != observed.revision:
        raise RefusalError("revision-mismatch", f"The current revision is {observed.revision}")
    try:
        new = validate_contract(body, ctx.settings.default_branch, research_root=ctx.settings.specs.research)
    except ContractError as error:
        raise RefusalError("invalid-contract", str(error)) from error
    if post_merge_criteria(new):
        raise RefusalError("invalid-contract", "Required criteria must be provable before merge")
    if not (approval and approval.strip()):
        raise RefusalError("approval-missing", "Record the explicit approval source of the proposed digest")
    pause = observed.pause
    if observed.issue.lane == INPUT_NEEDED and pause is not None and not legacy(pause):
        response = observed.response(pause)
        if response is None or approval.strip() != response.url:
            raise RefusalError(
                "approval-missing",
                "A started delivery's contract changes only from the human answer its Lead recorded in Input needed: "
                f"cite that answer record{f' ({response.url})' if response else ''}; a clarification is no approval",
            )
    kind = _classified(ctx, new)
    _mode(ctx, new, kind)
    why = budget_reason(_profile_validation(ctx, new, kind.relation), reason)
    old_approval = observed.approved(observed.revision)
    data = new_record(
        "amendment",
        issue=issue,
        actor="assistant",
        owner=observed.owner,
        contract=digest,
        source=observed.issue.lane or DRAFT,
        target=observed.issue.lane or DRAFT,
        operation=ctx.new_id(),
        previous_contract=observed.revision,
        approval={"previous": old_approval.url if old_approval else None, "new": approval, **why},
        affected=_affected(observed.contract, new) if observed.contract else list(required_criteria(new)),
        classification=kind.summary,
    )
    holder: list[Record] = []
    changed = run_steps([record_step(gh, issue, data, holder), ("replace contract body", replace_body)])
    return finish(ctx, "amend", data["operation"], changed, evidence=[holder[0].url], contract=digest)


def shelve(ctx: Context, source: str | None) -> dict[str, Any]:
    """Input needed, or Approved with no started Lead, to Draft on a recorded human decision; it voids the
    reservation (and its start token) and every earlier approval, and keeps branch, PR and evidence."""
    assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    gh, issue = ctx.gh, ctx.issue
    settings = ctx.settings
    after = [
        label_step(gh, issue, settings.taken_label, False),
        label_step(gh, issue, settings.ready_label, False),
        lane_step(gh, issue, DRAFT),
    ]

    def fresh(_holder: list[Record]) -> tuple[dict[str, Any], list[Step]]:
        _require_lane(observed, INPUT_NEEDED, APPROVED, command="shelve")
        lane = observed.issue.lane
        assert lane is not None
        if not (source and source.strip()):
            raise RefusalError("approval-missing", "Record the human shelving decision source")
        if lane == APPROVED and observed.start is not None:
            raise RefusalError("owner-conflict", "A Lead started this issue; pause it before shelving")
        if lane == INPUT_NEEDED and (observed.pause is None or observed.pause_request is not None):
            raise RefusalError("unresolved-wait", "The pause is not settled in Input needed")
        pr = observed.pr
        if (
            (pr is not None and settings.queue_label in pr.labels)
            or stamp_record(observed) is not None
            or (observed.statuses.get(settings.slot_context) or Status("", "", "", "", "")).state == "pending"
            or active_runs(observed)
        ):
            raise RefusalError("queue-active", "A queue entry or PR run is still active")
        binding = observed.binding
        reservation = observed.reservation
        data = _record(
            ctx,
            observed,
            "shelve",
            observed.owner,
            lane,
            DRAFT,
            evidence=_work_refs(observed),
            shelve={
                "source": source,
                "previous_owner": observed.owner,
                "branch": binding["branch"] if binding else None,
                "pr": pr.number if pr else None,
                "reservation": reservation.url if reservation else None,
            },
        )
        return data, after

    return _transition(ctx, "shelve", observed, fresh, lambda _r: after)


def status(ctx: Context) -> dict[str, Any]:
    """Read-only: observed state, discrepancies and this role's allowed commands; never writes. Before `start`, a
    Lead's unbound worktree may read a Approved issue."""
    unbound, here = False, None
    if ctx.role == "lead":
        branch, top, values = lead_worktree(ctx)
        unbound, here = not values, {"branch": branch, "worktree": top}
        if values:
            lead_observe(ctx)
        elif observe(ctx.gh, ctx.issue).issue.lane != APPROVED:
            raise RefusalError("wrong-context", f"This worktree is not bound to issue {ctx.issue}")
    else:
        assistant_checkout(ctx)
    observed = observe(ctx.gh, ctx.issue)
    derived = derive(observed, ctx.role)
    if unbound and (observed.reservation is None or observed.binding not in (None, here)):
        derived["allowed_commands"] = ["status"]
    waiting = None
    if derived["phase"] == "ci":
        slot = observed.statuses.get(ctx.settings.slot_context)
        waiting = host_offline(ctx.gh, holder_run(observed.runs, slot, ctx.settings.pr_workflow))
    lead = ctx.role == "lead"
    budget: dict[str, Any] = {"budget": budget_state(ctx, observed)} if lead else {}
    guidance: dict[str, Any] = {"unboarded_contracts": unboarded_contracts(ctx.gh)}
    if lead:
        latest = observed.latest("release", "queue", "answer", "acknowledgement")
        if derived["state"] == WORKING and latest is not None and latest.kind == "release":
            guidance["final_action"] = {"rename_chat": f"Working #{ctx.issue} {observed.issue.title}"}
        if observed.pr is not None:
            # Once queued, the PR's head is the remote branch named after the issue, which the local branch tracks.
            derived["facts"]["pr"]["head_ref"] = observed.pr.head_ref
        if not unbound:
            tip = ctx.repo.rev_parse("HEAD")
            base = ctx.repo.merge_base(current_main(ctx), tip)
            if base is None:
                raise UnavailableError(f"HEAD shares no history with {ctx.settings.default_branch}")
            # Like `splice.py plan` and `proof`: the committed diff, since results bind to the exact head.
            paths = ctx.repo.changed_paths(base, tip)
            commands = local_proof_commands(ctx, paths, base, tip)
            guidance["local_proof"] = {
                "base": base,
                "tip": tip,
                "commands": commands,
                "enforced": True,
                "plan": "splice.py plan",
            }
            proof = observed.proof
            if (
                observed.issue.lane == WORKING
                and observed.contract is not None
                and proof is not None
                and proof.contract == observed.revision
            ):
                review = human_review(
                    ctx, observed, observed.contract, proof.data["criteria"], str(proof.data["proof"]["tip"] or tip)
                )
                if review:
                    guidance["human_review"] = review
            if observed.issue.lane == WORKING and observed.contract is not None:
                guidance["proof_template"] = {
                    "criteria": [
                        {"id": gate.criterion, "verdict": "inconclusive", "subject": gate.inputs, "evidence": []}
                        for gate in observed.contract.gates
                    ],
                    "commands": [
                        {"command": command, "head": tip, "base": base, "passed": 0, "failed": 0, "duration_seconds": 0}
                        for command in commands
                    ],
                    # A fix proof names restored or added requirement IDs, each marked on a regression test (an afk-fix
                    # of tests, CI or tooling: "no-behavior-change").
                    **(
                        {"requirements": []}
                        if declared_relation(observed.contract) == "fixes"
                        or declared_kind(observed.contract) == "afk-fix"
                        else {}
                    ),
                }
    return result(
        "status",
        ctx.issue,
        state=derived["state"],
        phase=derived["phase"],
        allowed=derived["allowed_commands"],
        consistent=derived["consistent"],
        discrepancies=derived["discrepancies"],
        facts=derived["facts"],
        waiting=waiting,
        **budget,
        **guidance,
        **_with_usage_fields(ctx, reporting(observed, ctx.role)),
    )


def _with_usage_fields(ctx: Context, reported: dict[str, Any]) -> dict[str, Any]:
    """Before close, the Project usage fields its usage record cannot be mirrored to (`close.usage_fields`)."""
    close = (reported.get("close_action") or {}).get("close")
    if close is not None:
        problems = usage_field_problems(ctx.gh, ctx.settings.tiers)
        if problems:
            close["usage_fields"] = problems + ["github-setup project --apply creates missing ones"]
    return reported


def cli_context(cwd: str, issue: int, role: str) -> Context:
    """A role CLI's context for the checkout at `cwd`, loading the repository configuration once. Outside a Git
    checkout it refuses `wrong-context`; an unreadable configuration is unavailable. No enforced local-proof policy
    is installed. A SPLICE other than the repository's pin refuses `version-skew`, naming what to
    do. A Lead reads its own usage from the running session's log (`splice.py lead --session-log` overrides)."""
    from delivery.common import VersionSkewError

    repo = GitRepo(cwd)
    try:
        top = repo.toplevel()
    except UnavailableError as error:
        raise RefusalError("wrong-context", f"Git context is unreadable: {error}") from error
    try:
        settings = load_settings(top)
    except VersionSkewError as error:
        raise RefusalError("version-skew", str(error)) from error
    log = session_usage.session_log()
    usage = (lambda: session_usage.read_session(log)) if role == "lead" else None
    return Context(GhClient(settings), repo, issue, role, usage=usage)


def cli_failure(command: str, issue: int, error: RefusalError | UnavailableError) -> dict[str, Any]:
    """The result of a CLI whose context could not be built: a refusal, or unavailable configuration."""
    if isinstance(error, RefusalError):
        refusal = {"code": error.code, "reason": error.reason, "retryable": error.retryable}
        return result(command, issue, ok=False, refusal=refusal)
    refusal = {"code": "state-unavailable", "reason": str(error), "retryable": True}
    return result(command, issue, ok=False, refusal=refusal, remaining=[])


def emit(value: dict[str, Any]) -> int:
    print(json.dumps(value, sort_keys=True))
    return exit_code(value)
