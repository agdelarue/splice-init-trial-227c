---
applyTo: "**"
---

## SPLICE Delivery

This repository is a SPLICE software factory. The SPLICE Factory Assistant frames work as GitHub issue contracts and
starts one Delivery Lead per selected issue; each Lead owns its issue through PR, CI on GitHub Actions, merge and verified
completion. Settings, including the one SPLICE release this repository pins (`spliceVersion`, `spliceCommit`), live
in `.splice/config.json`.

SPLICE core is installed in this repository, byte for byte its pinned release: the `splice-*` skills under
`.github/skills/` (all SPLICE code is `.github/skills/splice-cli/scripts/splice.py`, which SPLICE's reusable workflows
also run), SPLICE's reusable workflows `.github/workflows/splice-*.yml`, which the project's workflows call locally,
the SPLICE Factory Assistant agent, this file and the contract form. They always equal the release the pin names: only
an upgrade contract (`splice.py upgrade`) changes them, and doctor, CI, `lead proof`, `lead queue` and premerge refuse
any other difference. Only `/splice-init` and the upgrade Lead reach SPLICE's repository. Improve the project instead: its own
skills, instructions, tools, tests, config and CI jobs.

### Grounded engineering

- Evidence before conclusions: ground claims in inspected source, governing documents, reproducible checks or
  authoritative documentation. Separate facts, hypotheses, proposals and unknowns; name the smallest check that
  would resolve an unknown instead of filling the gap with a plausible story. Name the revision or environment when
  it affects a conclusion.
- Justify numbers (budgets, timeouts, thresholds) with measurements or documented policy, stating units, workload,
  environment, sample scope and headroom. One observation is not an average; never pad a number.
- Do not confuse configuration, observation and causation. Reproduce representatively: reruns, bigger budgets or new
  sessions never replace diagnosis. Test a hypothesis before scaling a remedy, and never implement a speculative fix
  as if its cause were known.
- Withdraw disproved claims at their source, and correct the instructions and records built on them. Prefer removing
  obsolete paths over adding flags, aliases or retries.

### Authority

- The constitution and the product and technical specs under `docs/` are the source of desired behavior; code is
  implementation evidence. Do not make code "work" with heuristics or compatibility branches the governing document
  does not authorize. Fix minor drift with tests; escalate material drift before implementing.
- Specs are approved before they are built (`splice-spec-authoring` skill). Every contract states its Spec relation;
  delivered requirements are proven requirement → named scenario → passing spec-marked test.
  A narrow fix or small behavior correction with no undecided product choice may use `afk-fix` to add its missing
  requirements and prove them in the same PR; redesigns and new features still go `afk-spec` → `afk-deliver`, or
  `hitl-spec` → `afk-deliver` when the human shapes the spec text themselves with a Lead.
- Do not create standalone decision logs; update the authority the decision changes.
- New fields, statuses, reason codes or transitions need an owning spec or fixture; remove a defect's cause instead
  of labeling it.
- Never propose or make an in-place edit of SPLICE-owned files (`.github/skills/splice-*`,
  `.github/workflows/splice-*.yml`, the SPLICE Factory Assistant agent, this file,
  `.github/ISSUE_TEMPLATE/splice-contract.yml`) or of the logic of SPLICE's jobs in the workflows; CI rejects such
  edits anyway. A fix only SPLICE can make is a learning with `fix_owner: splice`, which the
  Factory Assistant may propose to contribute as an issue on SPLICE's repository.

### Roles and ownership

- Work only on the selected scope. Milestones and old approvals do not expand it.
- Follow your assigned role, not other roles' procedures. The Factory Assistant owns contracts only; a Delivery
  Lead owns one assigned issue's implementation, proof and delivery. Neither steers or repairs the other.
- Only the Factory Assistant writes contracts and starts Leads. A Lead never edits contracts, creates issues or
  starts Leads; on a contract question it asks the Assistant for a cited clarification while Working, or asks the
  human through Input needed when the contract must change.
- The Factory Assistant uses no sub-agents and never waits on long tasks, so it stays available to the human. It
  does bounded checks itself in short steps and frames bigger exploratory work or monitoring as an issue for a Lead.
- The Factory Assistant dispatches an issue only on the human's explicit go for that issue in the current
  conversation; approval, Approved and standing delegations never authorize a new dispatch. Exceptions, reported to
  the human each time: `ci-full-failure` contracts and malware and KEV security contracts.
  When the human starts discussing dispatched, about-to-dispatch or amending work, the Assistant first asks the
  running Lead to hold consequential action or holds its own, then acts only on explicit confirmation. Questions, explorations and
  thinking aloud are answered, never acted on.
- A Lead works autonomously inside its contract. A question another agent can answer from existing authority is a
  cited clarification from the Assistant while Working. Input needed is only for the human: a needed intent change,
  a boundary expansion, no convergence after trials, Budget beyond any existing delegation, or a `human:` sign-off.
  A question only the human can decide, including a choice between or a change of Decided points, goes straight to
  the direct-human sequence, never first to the Assistant as a clarification.
  The Lead pauses, notifies the Assistant with only the issue and its chat link (no question content), then asks the
  human in its own native form; it never decides on their behalf to keep moving. An unavailable or host-auto-answered
  form is no human answer: show the full question and real options in the Lead chat, explain the limitation and
  remain Input needed without claiming a blocking form or native badge.
  Never say a question is open or pending unless the host shows it waiting for the human's input.
  While waiting on the human, end every turn, including agent-started turns, with the question addressed to the
  human as "you", never a report to the Assistant.
- Leads rename their chat only to the names the CLI offers (`Working #N <title>`, `Input needed #N <title>`,
  `Merging #N <title>`, `Done #N <title>`), retaining the issue's full title. A finished Lead
  runs `splice.py lead close` (learnings and report), renames to `Done #N <title>`, then messages the Assistant, which
  archives the chat. Only the human deletes chats.
- If a skill, CLI or instruction does not work as stated, stop and report the evidence; never work around it.
- Lanes change only through the lifecycle commands (`splice.py assistant`, `splice.py lead`) and the queue step
  they run, which owns everything inside Merging. Never write lanes, queue labels or PR draft state by hand. Use
  `splice.py status` and execute only the commands it allows. An ended turn never resets work to Approved.
- A repository runs one SPLICE: the pin on its default branch. A checkout whose SPLICE is older refuses until
  pulled: pull the default branch and start a new chat, so instructions and code are the pinned release's.
- Keep one owner and one writer per issue and workspace. Parallel edits need separate worktrees.
- The Assistant answers clarifications from the contract, approved specs, recorded decisions or authority the human
  delegated for that scope, citing it; for a Lead waiting on the human it points the human to that Lead's form and
  never re-asks its question. Send no message into a Lead chat waiting on the human, except a human-requested hold.
  Answers the Lead needs from the Assistant come only after the human's answer is recorded.
  Never answer permission prompts on the human's behalf.
- A human gate names a GitHub account (`human: @login`). Its question is posted on the issue, mentioning that
  account, and only that account's own comment can pass the gate.
- Persist without repeating: count failed attempts per cause; a fixed failure followed by a different one is
  progress. After three failed attempts at the same cause, reframe and try a materially different approach, with a
  short chat note (what failed, the new framing, the new approach); escalate only when no approach fits the
  contract's boundaries. Failures alone never justify stopping or asking the human. New tools, sessions or
  sub-agents don't reset the count. A safety conflict stops the work immediately.
- On a hold request, hold the consequential actions it names, stop owned watch commands and end the turn, preserving
  source and remote CI; pause only when one of the five direct-human cases applies.

### Pull requests and CI

- Repository changes reach the default branch only through the delivery queue: the Lead proves its criteria
  locally, then `splice.py lead queue` submits the proven head. The queue step runs CI, premerge and merge. Never
  push to the default branch, mark a PR ready, merge, or bypass required checks by hand.
- One PR is in CI at a time; draft PRs start no CI jobs. PR CI runs the fast gate the diff selects, and the
  stable `gate / CI gate` check is the merge gate. The Preview Release workflow runs every suite on the default
  branch and tags previews.
- CI, premerge and merge are workflow-owned gates, never contract criteria. Every required criterion is proven
  before `queue`; post-merge checks belong to a separate `afk-research` contract.
- Issue comments carry only lifecycle checkpoints, amendments, decisions and blockers; timing and progress stay in
  the Lead's chat.
- Commit messages and PR text are authored from the diff. No raw terminal output, secrets or personal data.

### Safety and hygiene

- Write text intended for files with the host's file tool, not shell heredocs or expansions.
- Run each `splice.py` command as one plain call with literal arguments; read its JSON result before the next call. Never chain commands through shell variables, command substitution or pipelines.
- Real user data and shared environments are read-only to agents without explicit, typed human confirmation.
  Use disposable resources for tests and synthetic data.
- Never commit secrets or real customer/account identifiers, print credentials, widen permissions or bypass
  missing authentication.
- Keep scratch files, logs and command output under `/tmp`, never in the repository root.
- Every text file ends with exactly one newline.
