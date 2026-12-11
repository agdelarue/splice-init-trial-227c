# Delivery Lifecycle Reference

The lifecycle engine behind `splice.py` (skill `splice-cli`, run as `python3 .github/skills/splice-cli/scripts/splice.py`) enforces these rules; this page indexes them for runtime use.

## Lanes And Transitions

The six lanes of the GitHub Project Status field are the lifecycle. PR existence is not a lane.

| Transition | Command | Actor |
|---|---|---|
| New contract → Draft | `assistant file --title=TITLE --body FILE` (creates the issue and Project item) | Assistant |
| Externally filed contract → Draft | `assistant intake --issue N` (adds the Project item; retries reuse it) | Assistant |
| Draft → Approved | `approve` | Assistant |
| Approved → Approved (no prior approval, owner or reservation) | `approve` | Assistant |
| Approved → Working | `start --token=T` (binds the Lead's worktree, acknowledges the revision) | Lead |
| Working → Merging | `queue` | Lead |
| Merging → Working | `release` | Queue step |
| Merging → Done | `merge` | Queue step |
| Working → Done | `complete --decision-record URL` (`hitl-decide` only, no PR) | Lead |
| Working → Input needed | `pause` | Lead |
| Input needed → Working | `resume` | Same Lead |
| Input needed or Approved (unstarted) → Draft | `shelve` (voids reservation, token and approval) | Assistant |
| Draft or Approved → Done (grouping parent, every sub-issue closed as completed) | `close-parent --source=TEXT` (closes it as completed; no acceptance checkpoint) | Assistant |

No-transition commands: Assistant `validate` (writes nothing), `dispatch --assistant LINK` / `--lead LINK`, `amend`,
`ack --source=EXPLANATION`, `learning-outcome --entry K --result reported|rejected --source=SPLICE-ISSUE-LINK-OR-REASON`; Lead `proof --results FILE`, `report --body FILE --notification REF`,
`answer --answer FILE`, `close --learnings FILE --report FILE` and `watch`; both `status`; queue step `promote`.
`pause` in Merging records a request: the next queue step releases the PR to Working, then applies Input needed.
Contracts change only in Draft or Input needed; a started delivery's contract changes only from the human answer
its Lead recorded in Input needed (`amend --approval` that answer record's link).

An issue closed as duplicate or not planned with no item in the delivery Project is `Closed, not delivered`: a
terminal state that allows only `status` and is never completion. Closed that way but still carrying a card outside
Done, it is inconsistent with `undelivered-card`; the repair is removing the item from the Project.

## Reporting, Chat Names And Closure

Dispatch records the originating Assistant's chat (`dispatch --assistant LINK`); Leads notify and report to it.
Records hold content (`report --body FILE --notification REF`, `answer --answer FILE`); sending the native message
and opening the native form are the agent's job, recorded only once done.

| Flag | Raised by | Cleared by |
|---|---|---|
| `pause-unreported` | Every direct-human pause, including a pause request in Merging (a legacy pause only when it named the recorded Assistant chat) | Lead `report --notification REF` attesting the notification already sent to the Assistant; never an answer |
| `completion-unreported` | Acceptance by merge or by a `hitl-decide` `complete` | Lead `close`, or Assistant `ack --source` when the Lead cannot close |

Flags are reporting obligations, not lanes or errors; they never expire, change the queue or clear silently. The
cleanup sweep keeps a completed issue's worktree until its `close` or `ack` is recorded (`closure-pending`).

`final_action` in a result is a host action the agent performs, never claims without doing:

| Result | `final_action` |
|---|---|
| `start`, `resume`; observing your own queue release to Working | `{"rename_chat": "Working #N <title>"}` |
| `queue` into Merging | `{"rename_chat": "Merging #N <title>"}` |
| `report` of a pause, or `status`, in Input needed before the human's answer is recorded | `{"rename_chat": "Input needed #N <title>", "open_form": {chat, case, question, record}}`: rename, then open the native question form in your own chat; it is not open yet |
| Done, not closed | `close`: the command, a learnings template with its `categories`, and the report shape |
| `close` | `{"rename_chat": "Done #N <title>"}`, then `send_message` to the Assistant, last |
| Assistant `status`/`ack` after `close` or `ack` | `{"archive_chat": "<Lead chat recorded by dispatch --lead>"}` |

**Closure learnings** (`close --learnings FILE`): `{"entries": [{category, what, evidence, cost, fix, fix_owner}]}`,
each a single line: what cost time or went wrong, its evidence (a command, file or link; no raw logs or secrets),
measured cost or `unknown`, and a proposed fix with its owning source: a project skill, instruction, tool, test, config, workflow or code, or
exactly `splice` when only a change to SPLICE itself would fix it (`close` refuses SPLICE named any other way). Never
propose or make an in-place edit of SPLICE-owned files (`.github/skills/splice-*`, the SPLICE agent,
`.github/instructions/splice.instructions.md`, the contract form, the logic of SPLICE's jobs): describe the change
SPLICE needs in the entry's `fix`, generic and free of project names or data; CI rejects edits of SPLICE's files.
An empty list means no learnings. A daily workflow gathers them into one `learnings-digest` issue for the Assistant.

## The Queue Step

Everything inside Merging is code, never an agent procedure: promotion, merging the default branch, CI, premerge,
merge and release. The queue step runs locally inside the role CLIs with your authenticated `gh`, under a host-wide
lock in the Git common directory. Every mutating command runs exactly one step before its own action and reports
it as `queue_step`; `splice.py lead watch` runs steps until its PR merges or is released; `status` never steps. No GitHub
workflow, timer or daemon runs the queue.

- Only one PR is in CI at a time. Waiting PRs are drafts, which start no CI jobs.
- Only a current-head stamp written by `queue` authorizes entry; a hand-added `queued-for-ci` label is removed.
- Order: fixes for an open full-CI failure first, then oldest first-opened PR.
- A red or cancelled run, a premerge refusal or a pause releases the PR to Working and promotes the next PR.
- Two consecutive failed full runs after an open failure issue freeze ordinary promotions; failure fixes proceed.
- Runner outage (self-hosted runners only): when the holder's run was cancelled before any registered runner with
  its labels picked it up and none is online, the step keeps the slot, reruns the same run so it starts when a
  runner returns, and comments on (or opens) one `ci-runner-failure` notification issue. `status` and `watch`
  report `ci-host-offline`; no Lead command applies, and a pause request still releases.
- PR CI runs are recognized through the configured workflow identity (`ci.workflow` plus `ci.workflowAliases`), so
  a renamed workflow file keeps queueing before and after its rename merges.

## Entry Points

| Role | CLI | Context proof |
|---|---|---|
| Lead | `splice.py lead --issue N <command>` | Its own linked worktree, bound by `start --token` (`branch.<branch>.splice-issue=N`) |
| Assistant | `splice.py assistant --issue N <command>` | Primary checkout of this repository |
| Either, read-only | `splice.py status --issue N --role lead\|assistant` | The role's proof |
| Queue step | `delivery/queue_step.py`, run by the role CLIs | Registered checkout; `gh` authenticated as a trusted author; host lock |

## Results

Every CLI prints one JSON object: `schema`, `ok`, `command`, `issue`, `operation`, `state`, `phase`
(`none`, `queued`, `ci`, `premerge`, `finalizing`), `changed`, `allowed_commands`, `evidence`, `refusal`,
`queue_step`, and `flags`, `report_action` and `final_action` where they apply. `validate` adds `validation`: the
revision, the `classification` (the Kind) and the profile. `status` adds `consistent`, `discrepancies` and `facts`; the Lead's `status`
also gives `proof_template` (each criterion's exact id and subject),
`local_proof` (the local commands the test plan requires for its diff; `splice.py plan` shows them with the PR checks, and `proof`, `queue` and `complete` refuse without a passing result of each for the exact head and base), the PR number and remote
branch once queued, and `budget` (spend against the contract's Budget). Exit 0 = verified success, 2 = refusal,
3 = partial or unavailable (`remaining` lists unfinished writes; retry the same command). Inconsistent state
allows only `status` and the identified retry.

## Refusals

| Code | Meaning |
|---|---|
| `illegal-transition` | The command is not legal from the observed lane |
| `wrong-context` | Wrong checkout, worktree, branch binding or start token; `start` outside a fresh linked worktree |
| `model-mismatch` | `start` runs on a session model other than the contract Tier's model, or cannot read it (execution profiles only) |
| `owner-conflict` | Another owner, reservation or binding exists |
| `state-unavailable` | A read or write failed or is ambiguous; nothing is assumed |
| `revision-mismatch` | The exact contract digest differs from the acknowledged or named revision, or `resume` while the recorded answer's required amendment is missing |
| `approval-missing` | No recorded approval source for this digest or decision, `--authority assistant` on an `afk-research`, `hitl-decide` or `hitl-spec` contract, `--authority full-failure-reporter` on anything but the `afk-fix` failure contract the reporter filed, `amend` of a started delivery not citing its Lead's recorded human answer, or `resume` on an amendment not citing it |
| `invalid-contract` | The body fails contract validation (its sections, its Kind's required criterion, `afk-deliver` requirement IDs not approved or implemented on the default branch, or the old work form), or a criterion is workflow-owned |
| `kind-change` | `approve` refuses a Kind that differs from the previously approved revision without an approved amendment |
| `no-pr-kind` | `queue` refuses a `hitl-decide` contract; it completes with its decision record instead |
| `evidence-outcome`, `classification-change` | The equivalents of `no-pr-kind` and `kind-change` for a contract still in the old work form |
| `post-merge-evidence` | A criterion is provable only after merge |
| `blocked-dependency` | An open blocker blocks the issue; a blocker closed as not planned or duplicate no longer blocks |
| `grouping-parent` | `dispatch` or `start` on an issue with sub-issues; dispatch its sub-issues instead |
| `children-unaccepted` | `close-parent` on an issue with no sub-issue, or with a sub-issue open or closed as not planned or duplicate (each named) |
| `invalid-plan` | Proof results name a criterion outside the Acceptance criteria table, use a subject that differs from its Criterion text, or are malformed; or `complete --decision-record` on a contract that is not `hitl-decide` |
| `fix-requirements-missing` | An `afk-fix` proof names neither eligible restored IDs nor approved or implemented candidate IDs added by its own PR, each marked on a test the fix adds or changes, nor `"no-behavior-change"`; or names `no-behavior-change` while its own diff changes a spec-marked test or spec text beyond structure and rewording features that stay `implemented` on a `mirrors` review verdict. Scenario-to-passing-test mappings are criterion evidence; failing required commands use the existing local-command refusal |
| `spec-review-missing` | A proof's `spec_reviews` lack a `mirrors` or `differs` verdict for a feature the spec check lists under `changed implemented features`, name a feature it does not list, are malformed, or keep a `differs` feature `implemented` |
| `decision-record-missing` | `complete` on a `hitl-decide` contract without a decision record: a comment on the issue cited as evidence by the passing `human:` criterion |
| `dirty-worktree` | Uncommitted or unpushed changes |
| `upgrade-not-idle` | `dispatch` or `start` of a SPLICE upgrade (`splice-upgrade` label) while another issue is reserved, Working, Input needed or Merging: wait for them |
| `upgrade-active` | `dispatch` or `start` of another issue while a SPLICE upgrade is reserved, Working, Input needed or Merging: wait until it is Done |
| `splice-core-edited` | `proof` or `queue`: SPLICE's files differ from the default branch's, or a thin workflow calls SPLICE's reusable workflows remotely (for an upgrade, the target release's own `install --check` fails, its lines relayed); premerge: a head keeping the pin changes SPLICE's files. Restore them; only `splice.py upgrade` changes them, and a change SPLICE needs is a learning with `fix_owner: splice` |
| `invalid-pr` | Not exactly one open PR from this branch to the default branch closing only this issue (a missing `Closes #N` is named) |
| `proof-missing` | No current passing proof for every criterion, or no passing result of a required local proof command |
| `proof-stale` | Proof predates the contract revision, the PR's own diff changed, or a human sign-off is older than the latest review pause (`pause --review`) for its criterion on the current revision |
| `reason-missing` | `pause` needs a reason, the originating Assistant as next actor, the question summary and one of the five direct-human cases (`--case`), with `--review` exactly for `human-signoff` and `--budget` exactly for `budget-beyond-delegation` |
| `answer-missing` | `answer` or `resume` without the human's quoted answer, its source (this Lead chat), its `amendment` need or, for a sign-off, @login's own issue comment; `resume` before the answer is recorded with `answer` |
| `not-evidence-only` | `complete` on a contract that is not `hitl-decide`, or a PR or own diff exists; `hitl-spec` and every `afk-` kind merge a PR through the queue |
| `unresolved-wait` | An unsettled pause blocks the command |
| `queue-active` | A queue entry, slot or PR run is still active |
| `invalid-report` | The report body is empty, unreadable or malformed; a pause report without `--notification` (the notification already sent); no Assistant destination recorded; or `answer` or `resume` before the pause's notification report |
| `report-missing` | No report is owed in the current state |
| `invalid-learnings` | The learnings body is malformed, names SPLICE core other than as `fix_owner: splice`, or differs from learnings already recorded; or a `learning-outcome` names no SPLICE entry, an unknown result, a `reported` source other than an issue link on SPLICE's repository or an entry already settled otherwise |
| `budget-reached` | Spend reached the Budget: record an extension an existing delegation covers while Working, otherwise `pause --budget`; `resume` of a budget pause without an approved amended Budget above the spend |
| `budget-unavailable`, `invalid-budget` | The budget pause or extension lacks readable spend or valid estimates; a delegated extension is malformed, not above the spend, lacks its delegation or is recorded outside Working; or a Budget outside its Tier's range has no `--budget-reason` |

Queue step release codes: `ci-not-passed`, `proof-stale`, `revision-mismatch`, `premerge-refused`,
`pause-requested`, `stamp-invalid`, `merge-conflict`, `wrong-head-branch`, `splice-core-edited`.

## Branch And CI Subject

Before the first `queue`, inspect and fill the repository's pull request template from the diff and validation:
check `.github/pull_request_template.md` and `.github/PULL_REQUEST_TEMPLATE/`, and root and `docs/` templates.
Preserve its headings, comments, checklist items and ordering; pass the UTF-8 authored body with
`queue --body-file FILE` with the file saved under `/tmp`, including `Closes #N` as its sole closing reference.
A template without an authored body,
an unreadable or empty body, or a PR closing any other issue is `invalid-pr`. Without a template an omitted body
defaults to `Closes #N`; still prefer an authored change and validation description. Reused PRs keep their bodies.

`queue` pushes `HEAD` to the remote branch named exactly after the issue number `N` and creates or reuses the draft
PR from it; the local branch name and binding do not change, and the local branch tracks `origin/N` so `gh pr view`
finds the PR. A push is never cut short by a time limit shorter than the repository's pre-push hook; queue
verifies the remote branch before reporting. PR CI run names are
`#<issue> · PR <pr> · <full head sha>/<full base sha>`; premerge refuses any other head branch or a mismatched
subject.

## Proof

Before `proof`, commit, then run `splice.py plan`: the test plan for your diff (the local commands to run, narrowed
by the project's selectors, and the PR checks CI will run). Run every local command it lists. `proof --results FILE`
records each criterion's verdict (`pass`, `fail`, `inconclusive`) with evidence. Copy the `proof_template` from
`status`: each `subject` must equal its criterion's Criterion text verbatim, and `evidence` is a list of readable
strings. Its `commands` entries (also `proof_commands` in the plan) name each local command with the exact head and
base; fill in the passed and failed counts. `proof`, `queue` and `complete` refuse without a passing result (at
least one passed, none failed) of every local command the plan requires for that head and base, and only current,
readable passes for every criterion allow `queue` or `complete`.

Specs: run `splice.py specs --contract FILE` on the exact issue body and cite it. A
`hard: spec-conformance` criterion passes when that check passes and every delivered requirement maps to a named
scenario and a passing test marked with its ID. An `afk-fix` adds `requirements` to the results (the template lists
it): restored or added IDs, each mapped through every named scenario to a passing spec-marked regression test in
the fix, or `"no-behavior-change"` for a fix of tests, CI
or tooling, whose own diff then changes no spec text or spec-marked test.
The requirement → named scenario → passing spec-marked test mapping is criterion `evidence`, citing the
contract-aware spec check and test run, not a structured scenario field. For added IDs, proof checks candidate
existence and approved or implemented status, addition by the fix's own PR and a marker on a changed test file;
restored-ID checks stay unchanged. Failing required local commands are refused by the existing local-command
check, under its existing code, before requirement checks apply.

Proof binds to the acknowledged contract and the PR's own diff (proof base to own tip), not the default
branch. Clean merges of the default branch keep it valid: the queue step merges and pushes, with no local re-test.
Own edits, conflict resolutions or contract amendments need new proof of the affected criteria and a new `queue`.

Every criterion is required and provable before merge. CI, premerge and merge are workflow-owned, never criteria:
`validate` refuses a criterion that names them. A check that can only run after merge belongs to a separate
`afk-research` contract.

## Kinds And Working Modes

Every contract declares one Kind; its prefix is the working mode. `hitl-` (human in the loop) works with the human
in your own chat; `afk-` (away from keyboard) works alone. A Kind change is an amendment the human approves
(`approve` refuses it otherwise with `kind-change`).

| Kind | Output | Required criterion |
|---|---|---|
| `afk-research` | One new folder `research/<date>-<slug>/` (report, mock variants, prototype, measurements, benchmark, deck) through a PR; it never chooses between options | One naming the folder |
| `hitl-decide` | A decision record agreed with the human: one comment on the issue; no PR; Tier `critical` | One judged by `human: @login` accepting the decision record |
| `hitl-spec` | Spec changes under the specs root (`docs/`) shaped with the human in your chat, their direction being the source, through a PR; nothing outside the specs root except the root README its overview index declares as the overview's entry page; Tier `critical` | One judged by `human: @login` accepting the final spec diff on the proven head: proof refuses it unless it cites that account's own comment naming the head commit being proven |
| `afk-spec` | Spec changes under the specs root (`docs/`) from an accepted source its References cite (the human's request, an approved PRD, an accepted research recommendation, a decision record, or code truth), through a PR; nothing outside the specs root except the root README its overview index declares as the overview's entry page | One judged by `agentic:` that the spec matches its source (named in References) |
| `afk-deliver` | Code for approved requirements, or changes touching no specified behavior, through a PR | One judged by `hard: spec-conformance` naming the requirement IDs (approved or implemented on the default branch), or one stating that no specified behavior changes (then the PR changes no spec text or spec-marked test beyond structure-only conversion: headings, status lines, frontmatter; and rewording features that stay `implemented` on a `mirrors` review verdict) |
| `afk-fix` | A narrow fix or small behavior correction with no undecided product choice, its missing requirements when authorized, and its regression test, through a PR | One requiring a regression test that fails before the fix and passes after; at proof you name restored or added requirement IDs (results key `requirements`) with every named scenario mapped to a passing spec-marked test added or changed by the fix, or `"no-behavior-change"` for a fix of tests, CI or tooling |

A change altering the text of a feature `implemented` on the base, in any Kind, keeps it `implemented` only on an
independent read-only review's `mirrors` verdict (the new text still mirrors the code); on a `differs` verdict (it
describes different behavior) the feature must not be `implemented`. The spec check lists those features under
`changed implemented features` and `proof` requires their verdicts (results key `spec_reviews`); nothing in the
contract declares a rewording, and the Assistant never asks the human about it.

| Mode | How you work |
|---|---|
| `hitl-` | In plain chat: a conversation, one topic at a time, each with your view and reason. Every decision comes from the human, never from your own answer or a sub-agent review; never reopen a Decided boundary unless the human does. Use native question forms only for the five direct-human cases in Input needed, whatever the choice's complexity. Decisions land in the decision record (`hitl-decide`) or the shaped specs (`hitl-spec`), not in issue comments. Clarifications, notifications and your completion report reach the Assistant as for `afk-` |
| `afk-` | Alone. Ask the Assistant clarifications while Working; enter Input needed only for the five direct-human cases ([Pausing](#pausing-and-escalation)) |

Both modes ask the person a `human:` criterion names directly (below) and report completion to the Assistant.
`complete` is for `hitl-decide` only; `hitl-spec` and every `afk-` kind merge a PR through the queue.

**Decision record** (`hitl-decide`): one comment on the issue, never edited; a newer record supersedes it. It holds
the topic and goal; numbered decisions (desired behavior, what not how, each with its reason); rejected options
with reasons; what is not decided; the facts relied on, cited (research folders included); the specs it affects;
and the earlier records it supersedes. Complete with `complete --contract REV --decision-record URL`: the URL must
be a comment on the issue cited as evidence by the passing `human:` criterion, and the completion checkpoint freezes
its full text. Research folders and decision records are dated inputs, never authority: only specs state desired
behavior.

Contracts approved in the old work form keep moving (`status`, `proof`, `queue`, `shelve`, `complete`); `validate`,
`approve` and `amend` refuse that form, naming the contract form. Done contracts are never changed.

## Pausing And Escalation

- **Clarification, while Working.** A question another agent can answer from existing authority (the contract and
  its References, approved specs, the human's recorded decisions) is a clarification: ask your originating
  Assistant by agent-to-agent message and keep working Working, with no pause and no question form. Its cited
  answer never amends the contract; work inside the contract with it.
  A question only the human can decide, including a choice between or a change of Decided points, goes straight to
  the direct-human sequence, never first to the Assistant as a clarification.
- **Input needed, only for the human.** In either mode, enter Input needed only for one of five direct-human cases:
  a clear need to change intent (`intent-change`), a boundary needing expansion (`boundary-expansion`), inability to
  converge on a solution after trials (`cannot-converge`), Budget beyond any existing delegation
  (`budget-beyond-delegation`) or a `human:` sign-off (`human-signoff`). Repeated failures with another defensible
  approach inside the contract are no case: keep diagnosing under the persistence rules.
- The pause's decision record and every question for the human states the decision in the user's terms (what they would
  notice, not the mechanism), the real options, each with your view and a reason, and your recommendation, with no
  internal jargon. If one option is indefensible there is no decision: it is a defect to fix within the contract.
- **The direct-human sequence**, in this order, never claiming a step not yet done:
  1. `pause --case CASE --question=SUMMARY --reason=TEXT --next-actor ASSISTANT_LINK` (adding `--review AC-n` for
     `human-signoff`, `--budget ...` for `budget-beyond-delegation`). Its `report_action` is the notification due.
  2. Notify your originating Assistant with the native message tool: only that you need the human's attention,
     identifying the issue and your chat link. Do not send the question, summary, reason, options or recommendation.
     Then record it: `report --body FILE --notification REF`, FILE containing that attention-only notification,
     REF being the sent message's reference. If the
     message could not be sent, say so and stop there: never open the form or claim the Assistant was notified.
  3. When `report` or `status` offers `final_action.open_form` (Input needed observed; a pause requested in Merging
     waits for the queue to release and apply it), rename to `Input needed #N <title>`, then open the blocking native
     question form in your own chat; its input-needed badge marks this waiting delivery.
     If the form is unavailable or auto-answered by the host (including "The user is not available" in Autopilot or
     auto-reply mode), that result is not a human answer: post the full question and its real options visibly in this
     Lead chat, explain the host limitation and ask the human to use interactive mode with auto-reply disabled to
     answer. Then stay in Input needed and end the turn without choosing, recording an answer or resuming.
     Never claim a blocking form or input-needed badge that the host did not leave open.
     Never say a question is open or pending unless the host shows it waiting for the human's input.
  4. The form states the problem with your contract and asks whether a contract update, a workaround inside the
     contract or a clarification applies, offering only real options consistent with named-human sign-off and
     safety.
  5. Record the human's answer: `answer --answer FILE` with `{"quote": "<their answer>", "source": "<this Lead
     chat>", "amendment": "required" | "none"}`, before any amendment or resume. `required` when the answer changes
     the contract or Budget: send the recorded answer's link to the Assistant for amendment and stay in Input needed.
     `none` for a clarification or a workaround inside the contract.
  6. `resume --contract REV` on the recorded answer and, when it is `required`, on the approved amendment citing
     it. `resume` refuses `invalid-report` without step 2, `answer-missing` without step 5 and
     `revision-mismatch` while a required amendment is missing.
- A human criterion (`human: @login`), in either mode: asked last, once every other criterion passes. Then `proof`
  and `status` return `human_review`: the criterion, @login, the exact commit, PR and evidence to review, and the
  review pause to run, `pause --review AC-n --case human-signoff`, so you wait in Input needed. Run the direct-human
  sequence (the recorded Assistant link is not a request to relay it). If @login is the account your `gh` runs as,
  they are the human in your chat: ask them in your native form with the criterion, the exact commit, PR, artifact or
  decision record and the judgment needed, then post their answer as a reply on the issue, quoting it and noting it
  came from this chat. Otherwise post the question on the issue, mentioning @login, and end your turn with the
  question addressed to the human. Record the answer with the link to @login's own comment in
  `evidence` (`answer` refuses any other account's comment, and no proxy answer counts as their sign-off), resume,
  and cite that link as the criterion's evidence: `proof` refuses anything else, including a sign-off with no review
  pause for that criterion on the current contract revision or older than the latest one, and `queue` and
  `complete` refuse such a sign-off until it is proven again. Never post an answer for anyone else. The Assistant
  never relays or answers a human criterion, even with delegated authority. A rejection means rework and a new
  review.
- While waiting on the human, end every turn, including agent-started turns, with the question addressed to the
  human as "you", never a report to the Assistant.
- A spec defect (wrong, missing or contradictory), in any Kind: never fix it on your own authority. Ask the
  Assistant for a cited clarification while Working only when existing authority can settle it; when the correction
  needs changed intent, expanded boundaries or a choice between Decided points, go straight to the direct-human
  sequence without asking the Assistant first. The Assistant amends the contract from your recorded answer to cover
  the spec fix, then fix the spec in the same PR. A `hitl-decide` comes first only when the fix needs an undecided
  product decision.
- Budget reached: when an existing scoped budget delegation covers the extension, ask the Assistant, which
  authorizes it citing that delegation; record it while Working with `answer --answer FILE`: `{"quote", "source",
  "event": "<your Budget request>", "budget": {"limit": N, "authority": "delegated-assistant", "delegation":
  LINK}}`, N the new total limit in AI credits above the spend. No pause, no form; that limit is the effective
  Budget for this contract revision. Otherwise `pause --budget --completion PCT --remaining-credits N --case
  budget-beyond-delegation --question=SUMMARY --reason=TEXT --next-actor ASSISTANT_LINK` with your best estimates,
  then the direct-human sequence; resume only on an approved amended Budget above the spend. Unreadable usage stays
  null; never estimate spend.
- A hold request (the human re-discussing your issue, relayed by the Assistant): hold the consequential actions it
  names (such as `queue` or pushes), stop your owned watch commands, keep Working and end the turn; resume them only
  on the human's relayed decision. Enter Input needed only when one of the five cases applies (stopping or changing
  the work is an intent change). Source and remote CI are kept.
- An ended turn never resets owned work to Approved.

## Execution Profile

The contract's Tier and Budget section reads `<tier>, <AI credits>`. When `config.json` sets `executionProfiles`,
the Tier also fixes your model from the config; delegate only to sub-agents that inherit your model, unless the
contract's Boundaries allow a separate model. With or without execution profiles, `status` reports
`budget`: the AI credits spent on this issue against the effective Budget (the contract's, or an approved
extension's limit). `spent` is cumulative: `session_spent`, from your session log with sub-agents, plus
`earlier_spent`, what earlier Lead sessions on the issue recorded in their budget pauses and usage records, so a
re-dispatch never restarts at zero. Once spend reaches the Budget, `proof`, `queue` and `complete` refuse
`budget-reached` until a delegated extension or the budget pause, and again at an extension's limit.
`start` checks only the configured model, never reasoning effort. `close` records a `usage` checkpoint
(credits, model calls, active and elapsed minutes, rework cycles, budget pauses) and mirrors it to the Project's
usage fields; before it, `status` lists the fields it cannot be mirrored to in `close.usage_fields`.
