"""AI-credit usage of one Lead session, read from its native session log; unreadable sources stay null."""

from __future__ import annotations

import csv
import io
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

NANO = 1_000_000_000
# The `usage` record fields, in order; the CSV export writes one column per field.
USAGE_FIELDS = (
    "schema",
    "issue",
    "contract",
    "tier",
    "budget_credits",
    "model",
    "models_used",
    "credits_used",
    "model_calls",
    "tokens",
    "active_min",
    "elapsed_min",
    "rework_cycles",
    "budget_pauses",
    "coverage",
)
TOKEN_FIELDS = ("input", "cached_input", "output")


@dataclass(frozen=True)
class SessionUsage:
    """Totals from one session log, including inheriting sub-agents; None marks an unreadable value."""

    model: str | None = None
    models_used: dict[str, float] | None = None
    credits_used: float | None = None
    model_calls: int | None = None
    tokens: dict[str, int] | None = None
    active_min: float | None = None
    gaps: tuple[str, ...] = field(default_factory=tuple)

    @property
    def coverage(self) -> str:
        return "partial" if self.gaps else "complete"


def session_log(environ: dict[str, str] | None = None) -> Path | None:
    """The running Lead's own native session log, located from the host's session environment."""
    env = os.environ if environ is None else environ
    session = env.get("COPILOT_AGENT_SESSION_ID")
    if not session:
        return None
    home = Path(env.get("COPILOT_HOME") or Path.home() / ".copilot")
    return home / "session-state" / session / "events.jsonl"


def _time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _credits(usage: dict[str, Any]) -> float | None:
    nano = (usage.get("copilotUsage") or {}).get("totalNanoAiu")
    if usage.get("aiCreditsStatus") != "complete" or not isinstance(nano, int | float) or isinstance(nano, bool):
        return None
    return nano / NANO


def _tokens(usage: dict[str, Any]) -> dict[str, int] | None:
    values = (usage.get("inputTokens"), usage.get("cacheReadTokens"), usage.get("outputTokens"))
    if not all(isinstance(value, int) and not isinstance(value, bool) for value in values):
        return None
    return dict(zip(TOKEN_FIELDS, values, strict=True))  # type: ignore[arg-type]


def read_session(path: Path | None) -> SessionUsage:
    """Usage of the Lead and its inheriting sub-agents; a missing, unreadable or incomplete source leaves the fields
    it affects null and makes coverage partial, never an estimate."""
    if path is None:
        return SessionUsage(gaps=("session log not located",))
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in lines if line.strip()]
    except (OSError, UnicodeError, ValueError) as error:
        return SessionUsage(gaps=(f"session log unreadable: {error}",))
    gaps: list[str] = []
    model: str | None = None
    per_model: dict[str, float | None] = {}
    tokens: dict[str, int] | None = dict.fromkeys(TOKEN_FIELDS, 0)
    calls = 0
    starts: dict[str, datetime] = {}
    active = 0.0
    turns_complete = True
    agents: set[str] = set()
    reported: set[str] = set()
    for event in events:
        kind, data, agent = event.get("type"), event.get("data") or {}, event.get("agentId")
        if kind == "session.start":
            model = data.get("selectedModel") or model
        elif kind == "session.model_change" and agent is None:
            model = data.get("newModel") or model
        elif kind == "subagent.started" and agent:
            agents.add(agent)
        elif kind == "session.usage_record":
            usage = data.get("usage") or {}
            calls += 1
            if agent:
                reported.add(agent)
            name = str(usage.get("model") or "unknown")
            value = _credits(usage)
            total = per_model.get(name, 0.0)
            per_model[name] = None if value is None or total is None else total + value
            if value is None:
                gaps.append(f"call {usage.get('apiCallId') or calls} has no complete AI-credit record")
            counted = _tokens(usage)
            if counted is None:
                gaps.append(f"call {usage.get('apiCallId') or calls} has no token counts")
                tokens = None
            elif tokens is not None:
                tokens = {key: tokens[key] + counted[key] for key in TOKEN_FIELDS}
        elif kind in {"assistant.turn_start", "assistant.turn_end"} and agent is None:
            turn, moment = str(data.get("turnId")), _time(event.get("timestamp"))
            if moment is None:
                turns_complete = False
            elif kind == "assistant.turn_start":
                starts[turn] = moment
            elif turn in starts:
                active += (moment - starts.pop(turn)).total_seconds()
            else:
                turns_complete = False
    missing = sorted(agents - reported)
    if missing:
        gaps.append(f"sub-agents without usage records: {', '.join(missing)}")
    # The current turn is still open while the Lead computes its own usage; a closed log has no open turn.
    if not turns_complete or len(starts) > 1:
        gaps.append("model turn timestamps are incomplete")
    complete_credits = not missing and all(value is not None for value in per_model.values())
    models_used = {k: round(v, 4) for k, v in per_model.items() if v is not None} if complete_credits else None
    return SessionUsage(
        model=model,
        models_used=models_used,
        credits_used=round(sum(models_used.values()), 4) if models_used is not None else None,
        model_calls=None if missing else calls,
        tokens=None if missing else tokens,
        active_min=round(active / 60, 2) if turns_complete and len(starts) <= 1 else None,
        gaps=tuple(gaps),
    )


def elapsed_minutes(start: str, end: str) -> float | None:
    first, last = _time(start), _time(end)
    if first is None or last is None or last < first:
        return None
    return round((last - first).total_seconds() / 60, 2)


def csv_rows(records: list[dict[str, Any]]) -> str:
    """One CSV row per `usage` record with one column per usage field; nested values are compact JSON."""
    from delivery.contract import canonical_tier

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(USAGE_FIELDS)
    for record in records:
        row = []
        for key in USAGE_FIELDS:
            value = record.get(key)
            if key == "tier" and isinstance(value, str):
                value = canonical_tier(value)
            row.append("" if value is None else json.dumps(value, sort_keys=True) if isinstance(value, dict) else value)
        writer.writerow(row)
    return out.getvalue()
