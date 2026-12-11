"""The local PR queue step.

The role CLIs run it in-process on the workstation with the human's authenticated `gh`: every mutating command runs
exactly one step before its own action, and `splice.py lead watch` repeats steps until its PR is merged or released. A
lease on GitHub (the ref refs/splice/queue-lease, taken and released by compare-and-swap, with an expiry so a dead
holder never blocks) serializes steps across worktrees and machines (K3); GitHub state stays authoritative. Each
step reconciles that state, settles partial writes, pauses and stale or unauthorized queue artifacts, merges or
releases the CI slot holder, then promotes the next eligible PR into an empty slot. It never waits on a Lead or polls
CI to completion: a still-running authorized run occupies the slot until a later step.
"""

from __future__ import annotations

import os
import re
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from delivery.common import CONFIG_PATH, owned
from delivery.contract import proof_problems
from delivery.github import (
    DONE,
    INPUT_NEEDED,
    MERGING,
    WORKING,
    GitHub,
    MergeConflictError,
    Pull,
    Repo,
    Run,
    Settings,
    Status,
    UnavailableError,
    remote_matches,
    utc_now,
)
from delivery.kit import OWNED_FOLDERS, compare, pin_of
from delivery.lifecycle import (
    Context,
    Observed,
    PartialWriteError,
    Record,
    RefusalError,
    Step,
    close_step,
    compact,
    draft_step,
    execute,
    find_operation,
    finish,
    format_record,
    holder_run,
    host_offline,
    incomplete,
    label_step,
    lane_step,
    lead_observe,
    new_record,
    observe,
    offline_report,
    outage_since,
    result,
    role_context,
    run_steps,
    stamp_record,
    status_json,
    status_step,
    transported,
    with_final_action,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# The queue lease (K3). A step makes a bounded number of GitHub calls (each limited to 30 seconds by the client) and
# never waits on CI, so a lease outliving 15 minutes belongs to a dead holder; a waiting step gives up after 2 minutes
# and the next command retries. Both are design bounds, not measured step durations.
LEASE_SECONDS = 900
LEASE_WAIT_SECONDS = 120
LEASE_POLL_SECONDS = 5
# A held lease is renewed at a third of its life, so two renewals can fail before it expires.
LEASE_RENEW_SECONDS = LEASE_SECONDS / 3
OUTAGE_MARKER = "<!-- splice-delivery:runner-outage -->"
# `watch` polls the holder's run every 30 s (at most 120 reads an hour, 2.4% of the 5,000/hour REST budget) and runs
# the next step after at most 300 s even if the run is unchanged, bounding how long a pause request or main movement
# waits for reconciliation. Both provisional.
POLL_SECONDS = 30
WAIT_SECONDS = 300
# `watch` stops after this many consecutive failed steps, the shared persistence rule's attempt count per cause.
FAILED_STEPS = 3
RELEASE_CODES = frozenset(
    {
        "ci-not-passed",
        "proof-stale",
        "revision-mismatch",
        "premerge-refused",
        "splice-core-edited",
        "pause-requested",
        "stamp-invalid",
        "merge-conflict",
        "wrong-head-branch",
    }
)


def _pin(text: str | None) -> tuple[object, object]:
    """(spliceVersion, spliceCommit) of a configuration's text; (None, None) when unreadable."""
    import json

    try:
        data = json.loads(text or "")
    except ValueError:
        return None, None
    return pin_of(data if isinstance(data, dict) else None)


def operation_id(*parts: object) -> str:
    """Workflow records use deterministic operation ids so a retried step finds its own checkpoint."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"splice-delivery:{':'.join(str(part) for part in parts)}"))


@dataclass
class View:
    pull: Pull
    statuses: dict[str, Status]
    observed: Observed | None
    settings: Settings

    @property
    def number(self) -> int:
        return self.pull.number

    @property
    def queue(self) -> Record | None:
        return None if self.observed is None else self.observed.queue

    @property
    def slot_pending(self) -> bool:
        slot = self.statuses.get(self.settings.slot_context)
        return slot is not None and slot.state == "pending" and (status_json(slot) or {}).get("pr") == self.number


@dataclass
class QueueStep:
    gh: GitHub
    repo: Repo
    new_id: Callable[[], str] = field(default=lambda: str(uuid.uuid4()))
    now: Callable[[], str] = utc_now
    actions: list[str] = field(default_factory=list)
    core_edits: list[str] = field(default_factory=list)
    holder: dict[str, int | None] | None = None
    waiting: dict[str, Any] | None = None

    @property
    def settings(self) -> Settings:
        return self.gh.settings

    # Reads ---------------------------------------------------------------------------------------------------

    def views(self) -> list[View]:
        """One read of every open default-branch PR and its issue, statuses and runs."""
        pulls = [pull for pull in self.gh.open_pulls() if pull.base_ref == self.settings.default_branch]
        return [self.view(pull, pulls) for pull in pulls]

    def view(self, pull: Pull, pulls: list[Pull] | None = None) -> View:
        issues = [number for number in pull.closing_issues if number > 0]
        if len(issues) == 1 and len(pull.closing_issues) == 1:
            observed = observe(self.gh, issues[0], [pull] if pulls is None else pulls)
            if observed.pr is not None and observed.pr.number == pull.number:
                return View(pull, observed.statuses, observed, self.settings)
            observed.pr, observed.pulls = pull, [pull]
            observed.statuses, observed.runs = self.gh.statuses(pull.head_sha), self.gh.runs(pull.head_sha)
            return View(pull, observed.statuses, observed, self.settings)
        return View(pull, self.gh.statuses(pull.head_sha), None, self.settings)

    def fetch_head(self, pull: Pull, head: str | None = None) -> None:
        """Before merge: the PR's head branch still holds the expected head."""
        self.fetch_verified(pull, f"refs/heads/{pull.head_ref}", pull.head_sha if head is None else head)

    def fetch_merged_head(self, pull: Pull) -> None:
        """After merge: the head GitHub reports, from `refs/pull/<number>/head`, which GitHub keeps when it deletes
        the head branch at merge."""
        self.fetch_verified(pull, f"refs/pull/{pull.number}/head", pull.head_sha)

    def fetch_verified(self, pull: Pull, ref: str, expected: str) -> None:
        self.repo.fetch(ref)
        fetched = self.repo.rev_parse("FETCH_HEAD")
        if fetched != expected:
            raise UnavailableError(f"PR #{pull.number} {ref} fetched {fetched}, expected head {expected}")

    def authorized(self, view: View, main: str) -> bool:
        """A validated current-head stamp, refreshed onto main-only merges of the stamped head."""
        observed = view.observed
        if observed is None or observed.issue.lane != MERGING or view.queue is None:
            return False
        if stamp_record(observed) is not None:
            return True
        status = view.statuses.get(self.settings.queue_context)
        if status is not None and status.state == "failure":
            return False
        head = str(view.queue.data["subject"]["head"])
        self.fetch_head(view.pull)
        if head == view.pull.head_sha or not transported(self.repo, head, view.pull.head_sha, main):
            return False
        self.stamp(view, view.pull.head_sha)
        return True

    def failure_fix(self, view: View, failures: set[int]) -> bool:
        return bool(set(view.pull.closing_issues) & failures)

    def current(self, view: View) -> bool:
        """The contract under which the entry was queued is still the acknowledged native contract."""
        observed, queue = view.observed, view.queue
        return (
            observed is not None and queue is not None and observed.acknowledged == observed.revision == queue.contract
        )

    def ci_run(self, view: View) -> Run | None:
        """The holder's authorized run: the newest exact-head PR CI run created at or after its slot reservation."""
        slot = view.statuses.get(self.settings.slot_context)
        return holder_run(self.gh.runs(view.pull.head_sha), slot, self.settings.pr_workflow)

    def outage(self, view: View, run: Run) -> bool:
        """Runner host outage: a cancelled run whose cancelled jobs no runner claimed, and that only registered
        self-hosted runners, all offline, can take, keeps its slot; report the attempt once, then rerun the same run.
        Every decision is read from GitHub."""
        chain = outage_since(self.gh, run.id, run.attempt)
        if chain is None:
            return False
        offline = offline_report(run, *chain)
        self.report_outage(view, run, offline)
        self.gh.rerun(run.id)
        if self.gh.run(run.id).attempt <= run.attempt:
            raise UnavailableError(f"CI run {run.url} rerun is not yet observed")
        self.actions.append(f"rerun CI run {run.id} for PR #{view.number}: no online runner for {offline['labels']}")
        self.waiting = offline
        return True

    def report_outage(self, view: View, run: Run, report: dict[str, Any]) -> None:
        """Comment once for this cancelled attempt on the open runner-failure issue (an outage one first), or open
        one carrying the outage marker; a repeated step finds the attempt marker and writes nothing."""
        marker = f"<!-- ci-host-offline run={run.id} attempt={run.attempt} -->"
        trusted = self.settings.trusted_authors

        def unreported() -> list[tuple[int, str]] | None:
            issues = self.gh.runner_failures()
            for number, body in issues:
                comments = self.gh.comments(number)
                if marker in body or any(marker in c.body for c in comments if c.author in trusted):
                    return None
            return issues

        issues = unreported()
        if issues is None:
            return
        labels = ", ".join(report["labels"])
        text = (
            f"{marker}\nCI run {run.url} (attempt {run.attempt}) for PR #{view.number} was cancelled before any runner "
            f"claimed its jobs, and no online runner has the labels {labels}; jobs have waited since "
            f"{report['since']}. The queue step keeps the PR's CI slot and reruns the same run, whose jobs start "
            "when the runner host is back.\n"
        )
        outage = [number for number, body in issues if OUTAGE_MARKER in body]
        if issues:
            self.gh.comment((outage or [issues[0][0]])[0], text)
        else:
            title = f"CI runner host offline: no online runner for {labels}"
            self.gh.create_issue(title, f"{OUTAGE_MARKER}\n{text}", self.settings.runner_failure_label)
        if unreported() is not None:
            raise UnavailableError(f"the outage report for CI run {run.id} attempt {run.attempt} is not yet readable")
        self.actions.append(f"report runner host outage for CI run {run.id} attempt {run.attempt}")

    # Writes --------------------------------------------------------------------------------------------------

    def stamp(self, view: View, head: str) -> None:
        queue = view.queue
        assert queue is not None
        value = compact({"v": 1, "issue": queue.data["issue"], "record": queue.id})
        run_steps([status_step(self.gh, head, self.settings.queue_context, "success", lambda: (value, queue.url))])
        self.actions.append(f"stamp PR #{view.number} {head}")

    def cancel_runs(self, keep: Callable[[Run], bool] = lambda _run: False) -> bool:
        """Cancel every unfinished PR CI run not kept; True only once all are confirmed terminal."""
        for run in self.gh.active_runs():
            if not keep(run):
                self.gh.cancel_run(run.id)
                self.actions.append(f"cancel run {run.id}")
        return all(keep(run) for run in self.gh.active_runs())

    def checkpoint(self, issue: int, kind: str, operation: str, **fields: Any) -> Step:
        holder: list[Record] = []

        def step() -> bool:
            if find_operation(self.gh, issue, operation, kind) is not None:
                return False
            data = new_record(kind, issue=issue, actor="workflow", operation=operation, **fields)
            self.gh.comment(issue, format_record(data))
            written = find_operation(self.gh, issue, operation, kind)
            if written is None:
                raise UnavailableError("checkpoint readback failed")
            holder.append(written)
            return True

        return f"checkpoint {kind}", step

    def release(self, view: View, code: str, reason: str) -> None:
        """Merging to Working: revoke, cancel and confirm terminal, draft, unlabel, checkpoint, lane, free slot;
        then apply a recorded Lead pause. Rerunning it finishes an interrupted release."""
        observed = view.observed
        assert observed is not None and code in RELEASE_CODES
        queue = view.queue or observed.latest("queue")
        assert queue is not None
        issue, number, head = observed.issue.number, view.number, view.pull.head_sha
        settings = self.settings
        revoked = compact({"v": 1, "issue": issue, "record": queue.id})

        def cancel() -> bool:
            if not self.cancel_runs(lambda run: run.pr not in {None, number} and run.head_sha != head):  # other PRs
                raise UnavailableError("cancelled runs are not yet terminal; the slot stays reserved")
            return False

        steps: list[Step] = [
            status_step(self.gh, head, settings.queue_context, "failure", lambda: (revoked, queue.url)),
            ("cancel PR runs", cancel),
            draft_step(self.gh, number, True),
            label_step(self.gh, number, settings.queue_label, False, pull=True),
            self.checkpoint(
                issue,
                "release",
                operation_id("release", issue, queue.id, head),
                owner=observed.owner,
                contract=observed.revision,
                source=MERGING,
                target=WORKING,
                subject={"head": head, "diff": queue.data["subject"]["diff"], "proof": queue.data["proof"]},
                evidence=[queue.url, view.pull.url],
                reason=reason,
                pr=number,
                refusal={"code": code, "reason": reason},
            ),
            lane_step(self.gh, issue, WORKING),
        ]
        if view.slot_pending:
            slot = compact({"v": 1, "pr": number, "record": queue.id})
            steps.append(status_step(self.gh, head, settings.slot_context, "success", lambda: (slot, queue.url)))
        if observed.pause is not None and observed.pause.source == MERGING:
            steps.append(lane_step(self.gh, issue, INPUT_NEEDED))
        run_steps(steps)
        self.actions.append(f"release PR #{number}: {code}")

    def revoke(self, view: View) -> None:
        """Queue artifacts without a Merging authorization: remove the label, cancel runs, draft. No lane change."""
        number, settings = view.number, self.settings
        steps: list[Step] = []
        status = view.statuses.get(settings.queue_context)
        if status is not None and status.state == "success":
            value = status.description
            steps.append(
                status_step(self.gh, view.pull.head_sha, settings.queue_context, "failure", lambda: (value, ""))
            )
        if settings.queue_label in view.pull.labels:
            steps.append(label_step(self.gh, number, settings.queue_label, False, pull=True))
        if not view.pull.draft:
            steps.append(draft_step(self.gh, number, True))
        run_steps(steps)
        self.actions.append(f"revoke unauthorized queue artifacts on PR #{number}")

    def unreserve(self, view: View) -> None:
        """Drop a conflicting reservation back to a waiting stamped draft (label and stamp kept)."""
        queue = view.queue
        slot = compact({"v": 1, "pr": view.number, "record": queue.id if queue else 0})
        run_steps(
            [
                draft_step(self.gh, view.number, True),
                status_step(self.gh, view.pull.head_sha, self.settings.slot_context, "success", lambda: (slot, "")),
            ]
        )
        self.actions.append(f"revoke conflicting reservation of PR #{view.number}")

    # Merging operations ------------------------------------------------------------------------------------

    def update_main(self, view: View, main: str) -> str | None:
        """Merge the current default branch into the PR without changing its own diff; None (after release) on
        refusal."""
        head = view.pull.head_sha
        self.fetch_head(view.pull)
        if self.repo.is_ancestor(main, head):
            return head
        try:
            new = self.gh.update_branch(view.number, head)
        except MergeConflictError as error:
            self.release(view, "merge-conflict", f"{self.settings.default_branch} does not merge cleanly: {error}")
            return None
        self.fetch_head(view.pull, new)
        self.repo.fetch(self.settings.default_branch)
        if not transported(self.repo, head, new, self.gh.main_sha()):
            self.release(view, "stamp-invalid", "the updated head is not a clean default-branch-only merge")
            return None
        self.stamp(view, new)
        self.actions.append(f"merge {self.settings.default_branch} into PR #{view.number}: {new}")
        return new

    def promote(self, view: View, main: str) -> bool:
        queue = view.queue
        assert queue is not None
        head = self.update_main(view, main)
        if head is None:
            return False
        slot = compact({"v": 1, "pr": view.number, "record": queue.id})
        run_steps(
            [
                status_step(self.gh, head, self.settings.slot_context, "pending", lambda: (slot, queue.url)),
                draft_step(self.gh, view.number, False),
            ]
        )
        self.actions.append(f"promote PR #{view.number} at {head}")
        return True

    def run_subject(self, view: View, run: Run) -> tuple[str, str] | None:
        """Validate identity before exposing a tested base to settlement or the final merge recheck: the title is
        exactly `#<issue> · PR <pr> · <head sha>/<base sha>` for this issue, PR and current head."""
        assert view.observed is not None
        issue = view.observed.issue.number
        match = re.fullmatch(r"#([1-9][0-9]*) · PR ([1-9][0-9]*) · ([0-9a-f]{40})/([0-9a-f]{40})", run.title)
        if match is None:
            return None
        number, pr, head, base = match.groups()
        if number == str(issue) and pr == str(view.number) and head == run.head_sha == view.pull.head_sha:
            return head, base
        return None

    def premerge(self, view: View, run: Run, main: str) -> str | None:
        """Refusal reason, or None when the exact head, main, revision, run and proof are accepted."""
        observed, queue = view.observed, view.queue
        assert observed is not None and queue is not None
        head = view.pull.head_sha
        if view.pull.head_ref != str(observed.issue.number):
            return "wrong-head-branch"
        subject = self.run_subject(view, run)
        if subject is None or subject[1] != main:
            return "ci-not-passed"
        if observed.revision != queue.contract or observed.acknowledged != observed.revision:
            return "revision-mismatch"
        self.core_edits = self.splice_core_edited(head, main)
        if self.core_edits:
            return "splice-core-edited"
        proof = observed.proof
        if (
            proof is None
            or observed.contract is None
            or proof_problems(observed.contract, proof.data)
            or proof.contract != observed.revision
            or proof.url != queue.data["proof"]
        ):
            return "proof-stale"
        if not transported(self.repo, str(proof.data["proof"]["tip"]), head, main):
            return "proof-stale"
        return None

    def splice_core_edited(self, head: str, main: str) -> list[str]:
        """How a head keeping the default branch's pin changes SPLICE's files: its SPLICE-owned files against the
        default branch's, both commits' trees compared by this (the default branch's) SPLICE. A head moving the pin is
        an upgrade, which only its Lead's proof covering this exact head lets merge: no rule of this release applies to
        it and nothing is fetched."""
        paths = (*OWNED_FOLDERS, CONFIG_PATH.as_posix())
        ours, theirs = self.repo.files(head, paths), self.repo.files(main, paths)
        if _pin(ours.get(CONFIG_PATH.as_posix())) != _pin(theirs.get(CONFIG_PATH.as_posix())):
            return []
        wanted = {path: text for path, text in theirs.items() if owned(path)}
        present = {path: text for path, text in ours.items() if owned(path)}
        return compare(wanted, present)  # type: ignore[arg-type]

    def merge(self, view: View, run: Run) -> None:
        """Premerge evidence, ordinary merge, verified integration, acceptance, label, lane, closure, slot."""
        observed, queue = view.observed, view.queue
        assert observed is not None and queue is not None
        number, head, issue = view.number, view.pull.head_sha, observed.issue.number
        evidence = compact({"v": 1, "pr": number, "record": queue.id})
        premerge = self.settings.premerge_context
        run_steps([status_step(self.gh, head, premerge, "success", lambda: (evidence, run.url))])
        if observe(self.gh, issue).pause_request is not None:
            self.release(view, "pause-requested", "the Lead requested a pause before merge")
            return
        current = self.gh.pull(number)
        main = self.gh.main_sha()
        subject = self.run_subject(view, run)
        if current.head_sha != head or current.head_ref != view.pull.head_ref or subject is None or subject[1] != main:
            branch = self.settings.default_branch
            self.actions.append(f"PR #{number} head or {branch} moved before merge; rechecking on the next event")
            return
        self.gh.merge(number, head)
        self.actions.append(f"merge PR #{number}")
        self.finalize(observe(self.gh, issue), self.gh.pull(number), run)

    def finalize(self, observed: Observed, pull: Pull, run: Run | None) -> None:
        """Verify integration of a merged PR, then finish acceptance; also completes an interrupted merge."""
        queue = observed.queue or observed.latest("queue")
        assert queue is not None
        issue = observed.issue.number
        main = self.gh.main_sha()
        if pull.state != "merged" or pull.merge_commit is None:
            raise UnavailableError(f"PR #{pull.number} merge is not confirmed")
        self.fetch_merged_head(pull)
        self.repo.fetch(self.settings.default_branch)
        parents = self.repo.parents(pull.merge_commit)
        if (
            not self.repo.is_ancestor(pull.merge_commit, main)
            or len(parents) != 1
            or self.repo.merge_tree(pull.head_sha, parents[0]) != self.repo.tree(pull.merge_commit)
        ):
            raise UnavailableError(f"PR #{pull.number} merge commit is not the verified integration of its head")
        proof = observed.proof
        slot = compact({"v": 1, "pr": pull.number, "record": queue.id})
        integration = f"https://github.com/{self.settings.repository}/commit/{pull.merge_commit}"
        run_steps(
            [
                self.checkpoint(
                    issue,
                    "acceptance",
                    operation_id("acceptance", issue, queue.id),
                    owner=observed.owner,
                    contract=observed.revision,
                    source=MERGING,
                    target=DONE,
                    subject={
                        "head": pull.head_sha,
                        "diff": queue.data["subject"]["diff"],
                        "proof": queue.data["proof"],
                    },
                    evidence=[queue.url, pull.url, integration],
                    pr=pull.number,
                    criteria=proof.data["criteria"] if proof else [],
                    ci=run.url if run else None,
                    premerge=run.url if run else queue.url,
                    integration=integration,
                ),
                label_step(self.gh, pull.number, self.settings.queue_label, False, pull=True),
                lane_step(self.gh, issue, DONE),
                close_step(self.gh, issue),
                status_step(self.gh, pull.head_sha, self.settings.slot_context, "success", lambda: (slot, integration)),
            ]
        )
        self.actions.append(f"complete issue #{issue} through PR #{pull.number}")

    def holder_step(self, view: View, main: str) -> bool:
        """Settle the slot holder; True when it still occupies the slot."""
        observed = view.observed
        if observed is None or view.queue is None:
            self.revoke(view)
            return False
        if observed.pause_request is not None:
            self.release(view, "pause-requested", "the Lead requested a pause")
            return False
        if not self.authorized(view, main):
            self.release(view, "stamp-invalid", "the holder's current head has no valid queue stamp")
            return False
        run = self.ci_run(view)
        self.holder = {"pr": view.number, "run": None if run is None else run.id}
        if run is None or run.status != "completed":
            self.waiting = host_offline(self.gh, run)
            return True
        if run.conclusion == "cancelled" and self.outage(view, run):
            return True
        if run.conclusion != "success" or run.gate != "success":
            self.release(view, "ci-not-passed", f"CI run {run.url} concluded {run.conclusion}")
            return False
        subject = self.run_subject(view, run)
        if subject is not None and subject[1] != main:
            run_steps([draft_step(self.gh, view.number, True)])
            refreshed = self.update_main(view, main)
            if refreshed is None:
                return False
            queue = view.queue
            slot = compact({"v": 1, "pr": view.number, "record": queue.id})
            run_steps(
                [
                    status_step(self.gh, refreshed, self.settings.slot_context, "pending", lambda: (slot, queue.url)),
                    draft_step(self.gh, view.number, False),
                ]
            )
            self.actions.append(f"{self.settings.default_branch} moved: rerun CI for PR #{view.number} at {refreshed}")
            return True
        refusal = self.premerge(view, run, main)
        if refusal is not None:
            value = compact({"v": 1, "pr": view.number, "record": view.queue.id})
            premerge = self.settings.premerge_context
            run_steps([status_step(self.gh, view.pull.head_sha, premerge, "failure", lambda: (value, run.url))])
            detail = f" ({'; '.join(self.core_edits)})" if refusal == "splice-core-edited" else ""
            self.release(view, refusal, f"premerge refused: {refusal}{detail}")
            return False
        self.merge(view, run)
        return False

    # The step ---------------------------------------------------------------------------------------------

    def step(self) -> dict[str, Any]:
        self.repo.fetch(self.settings.default_branch)
        main = self.gh.main_sha()
        failures = self.gh.failure_issues()
        views = self.views()
        open_issues = {view.observed.issue.number for view in views if view.observed is not None}
        for issue in self.gh.lane_issues(MERGING):
            if issue not in open_issues:
                self.recover(issue)
        for view in views:
            pending = None if view.observed is None else incomplete(view.observed)
            if pending is not None and pending[0] == "release":
                code = str(pending[1].data["refusal"]["code"])
                self.release(view, code, str(pending[1].data["reason"] or code))
        if self.actions:
            views = self.views()
        holders = [view for view in views if view.slot_pending and not view.pull.draft]
        for view in views:
            if view in holders:
                continue
            authorized = self.authorized(view, main)
            observed = view.observed
            if view.slot_pending:
                self.unreserve(view)
            if observed is not None and observed.issue.lane == MERGING and view.queue is not None:
                if observed.pause_request is not None:
                    self.release(view, "pause-requested", "the Lead requested a pause")
                elif not self.current(view):
                    self.release(view, "revision-mismatch", "the contract changed after queueing")
                elif not authorized:
                    self.release(view, "stamp-invalid", "no valid current-head queue stamp")
                elif not view.pull.draft:
                    self.release(view, "stamp-invalid", "a non-draft PR without a slot reservation")
            elif self.lead_queueing(view):
                continue  # the Lead's own queue operation is mid-write; it finishes or retries it
            elif (
                self.settings.queue_label in view.pull.labels
                or not view.pull.draft
                or ((stamp := view.statuses.get(self.settings.queue_context)) is not None and stamp.state == "success")
            ):
                self.revoke(view)
        if len(holders) > 1:
            for view in holders:
                self.unreserve(view)
            holders = []
        occupied = bool(holders) and self.holder_step(holders[0], main)
        holder = self.gh.pull(holders[0].number) if occupied else None
        if not self.cancel_runs(
            lambda run: holder is not None and run.pr in {None, holder.number} and run.head_sha == holder.head_sha
        ):
            return self.report("cancelling", main)
        return self.promote_next(main, failures, occupied=occupied)

    def lead_queueing(self, view: View) -> bool:
        observed = view.observed
        if observed is None or observed.issue.lane != WORKING:
            return False
        pending = incomplete(observed)
        return pending is not None and pending[0] == "queue" and stamp_record(observed) is not None

    def recover(self, issue: int) -> None:
        """A Merging issue with no open PR in this step's read: finish an interrupted merge, or release (or finish
        releasing) a closed unmerged PR. A PR opened since that read by a concurrent `queue` waits for the next
        step."""
        observed = observe(self.gh, issue)
        queue = observed.queue or observed.latest("queue")
        if queue is None:
            return
        pull = self.gh.pull(int(queue.data["pr"]))
        pending = incomplete(observed)
        if pull.state == "merged":
            self.finalize(observed, pull, None)
        elif pull.state == "closed" and (
            observed.queue is not None or (pending is not None and pending[0] == "release")
        ):
            observed.pr = pull
            view = View(pull, self.gh.statuses(pull.head_sha), observed, self.settings)
            self.release(view, "stamp-invalid", "PR closed")

    def promote_next(self, main: str, failures: set[int], *, occupied: bool) -> dict[str, Any]:
        """Fill an empty slot with the oldest eligible PR: failure fixes first, then by first-opened time."""
        views = self.views()
        freeze = self.gh.freeze()
        candidates = [
            view
            for view in views
            if view.pull.draft
            and self.settings.queue_label in view.pull.labels
            and view.observed is not None
            and view.observed.pause_request is None
            and self.current(view)
            and self.authorized(view, main)
        ]
        candidates.sort(key=lambda view: (not self.failure_fix(view, failures), view.pull.created_at, view.number))
        if occupied:
            extra = {} if self.waiting is None else {"waiting": self.waiting}
            return self.report("ci", main, holder=self.holder, **extra)
        for view in candidates:
            if freeze is not None and not self.failure_fix(view, failures):
                continue
            if self.promote(view, main):
                return self.report("ci", main, holder={"pr": view.number, "run": None})
        state = "frozen" if freeze is not None and candidates else "idle"
        return self.report(state, main, freeze=None if freeze is None else freeze.__dict__)

    def report(self, state: str, main: str, **extra: Any) -> dict[str, Any]:
        return {
            "schema": 1,
            "ok": True,
            "command": "queue-step",
            "state": state,
            "main": main,
            "actions": self.actions,
            **extra,
        }


@contextmanager
def github_lease(
    gh: GitHub,
    holder: str,
    *,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    renew_every: float = LEASE_RENEW_SECONDS,
) -> Iterator[None]:
    """The repository's queue lease (K3): taken when absent or expired, by compare-and-swap on GitHub, renewed the
    same way every `renew_every` seconds while the step runs (so a slow step is never overlapped), and released when
    it ends. A holder that dies stops renewing, so its lease expires after LEASE_SECONDS; a step that cannot take it
    within LEASE_WAIT_SECONDS is unavailable and retried by the next command. An uncertain swap gets one confirming
    read: this invocation's unique holder proves acquisition even when the immediate swap readback was stale."""
    deadline = now() + LEASE_WAIT_SECONDS
    while True:
        current = gh.lease()
        if current is None or current.expires <= now():
            taken = gh.swap_lease(current.sha if current else None, holder, now() + LEASE_SECONDS)
            if taken is not None:
                break
            current = gh.lease()
        if current is not None and current.holder == holder and current.expires > now():
            taken = current.sha
            break
        if now() >= deadline:
            who = current.holder if current is not None else "another queue step"
            raise UnavailableError(f"the queue lease is held by {who}; the next command retries the queue step")
        sleep(LEASE_POLL_SECONDS)
    held, stop = [taken], threading.Event()

    def heartbeat() -> None:
        while not stop.wait(renew_every):
            renewed = gh.swap_lease(held[0], holder, now() + LEASE_SECONDS)
            if renewed is None:
                return  # lost to a takeover: stop renewing; the step's own writes stay reconcilable
            held[0] = renewed

    thread: threading.Thread | None = None
    try:
        thread = threading.Thread(target=heartbeat, name="splice-queue-lease", daemon=True)
        thread.start()
        yield
    finally:
        stop.set()
        try:
            if thread is not None and thread.ident is not None:
                thread.join()
        finally:
            gh.swap_lease(held[0], None)


def queue_context(repo: Repo, gh: GitHub) -> None:
    """Context proof: a registered checkout of this repository and `gh` authenticated as the trusted owner."""
    try:
        top, trees, remote = repo.toplevel(), repo.worktrees(), repo.remote_url()
    except UnavailableError as error:
        raise RefusalError("wrong-context", f"Git context is unreadable: {error}") from error
    if top not in {tree.path for tree in trees}:
        raise RefusalError("wrong-context", "the queue step runs only in a registered checkout of this repository")
    if not remote_matches(remote, gh.settings.repository):
        raise RefusalError("wrong-context", "origin is not this repository")
    login = gh.viewer()
    trusted = gh.settings.trusted_authors
    if login not in trusted:
        raise RefusalError(
            "untrusted-author",
            f"the queue step needs gh authenticated as a trusted author {sorted(trusted)}, not {login}",
        )


def failed_step(code: str, reason: str, **extra: Any) -> dict[str, Any]:
    refusal = {"code": code, "reason": reason, "retryable": code == "state-unavailable"}
    return {"schema": 1, "ok": False, "command": "queue-step", "refusal": refusal, **extra}


def local_step(ctx: Context) -> dict[str, Any]:
    """Exactly one queue step in this checkout with the human's `gh`, under the repository's queue lease. It never
    raises: a refused or unavailable step is reported, and the next step reconciles whatever it left."""
    try:
        queue_context(ctx.repo, ctx.gh)
        holder = f"{ctx.gh.viewer()}@{socket.gethostname()}:{os.getpid()}:{ctx.new_id()}"
        lock = ctx.queue_lock() if ctx.queue_lock is not None else github_lease(ctx.gh, holder)
        with lock:
            return QueueStep(ctx.gh, ctx.repo, new_id=ctx.new_id, now=ctx.now).step()
    except RefusalError as refusal:
        return failed_step(refusal.code, refusal.reason)
    except PartialWriteError as partial:
        return failed_step("state-unavailable", partial.reason, remaining=partial.remaining)
    except (UnavailableError, OSError) as error:
        return failed_step("state-unavailable", str(error))


def run_command(
    ctx: Context,
    command: str,
    body: Callable[[], dict[str, Any]],
    step: Callable[[Context], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Role CLI entry: `status` and `validate` are read-only and `watch` runs its own steps; every
    other command proves its role context, runs exactly one queue step, then performs its action and reports the
    step. A Lead result observing Done carries `final_action`; an Assistant result carries `archive_chat` once
    reported."""
    if command in {"status", "validate", "watch"}:
        return with_final_action(execute(ctx, command, body), ctx.role)
    try:
        role_context(ctx, command)
    except RefusalError as refusal:
        return result(
            command,
            ctx.issue,
            ok=False,
            refusal={"code": refusal.code, "reason": refusal.reason, "retryable": refusal.retryable},
        )
    outcome = (step or local_step)(ctx)
    return with_final_action({**execute(ctx, command, body), "queue_step": outcome}, ctx.role)


def wait_for_holder(
    ctx: Context, outcome: dict[str, Any], sleep: Callable[[float], None], clock: Callable[[], float]
) -> None:
    """Poll the slot holder's exact CI run until it completes, for at most WAIT_SECONDS; one poll without a run."""
    holder = outcome.get("holder") or {}
    run = holder.get("run")
    deadline = clock() + WAIT_SECONDS
    while True:
        sleep(POLL_SECONDS)
        if run is None or clock() >= deadline:
            return
        try:
            if ctx.gh.run(int(run)).status == "completed":
                return
        except UnavailableError:
            return


def watch(
    ctx: Context, *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic
) -> dict[str, Any]:
    """`splice.py lead watch`: queue steps until this issue's PR is merged (Done) or released (Working or Needs
    input), or a merge freeze holds it, or it holds the slot while the runner host is offline (`ci-host-offline`),
    waiting between steps on the holder's exact CI run with bounded polls."""
    observed, _owner, _branch = lead_observe(ctx)
    if observed.issue.lane != MERGING:
        raise RefusalError("illegal-transition", f"watch requires Merging; observed {observed.issue.lane}")
    pr = None if observed.pr is None else observed.pr.number
    steps = 0
    failures = 0
    changed = False
    while True:
        outcome = local_step(ctx)
        steps += 1
        changed |= bool(outcome.get("actions"))
        failures = 0 if outcome["ok"] else failures + 1
        if not outcome["ok"] and (outcome["refusal"]["code"] != "state-unavailable" or failures >= FAILED_STEPS):
            value = result("watch", ctx.issue, ok=False, changed=changed, refusal=outcome["refusal"])
            return {**value, "queue_step": outcome, "queue_steps": steps}
        lane = observe(ctx.gh, ctx.issue).issue.lane
        if lane != MERGING or (outcome["ok"] and outcome["state"] == "frozen"):
            return {**finish(ctx, "watch", None, changed), "queue_step": outcome, "queue_steps": steps}
        if outcome["ok"] and outcome.get("waiting") and (outcome.get("holder") or {}).get("pr") == pr:
            # Runner host outage: the slot is kept and the rerun starts when the host returns; no Lead command applies.
            value = finish(ctx, "watch", None, changed, waiting=outcome["waiting"])
            return {**value, "queue_step": outcome, "queue_steps": steps}
        wait_for_holder(ctx, outcome, sleep, clock)
