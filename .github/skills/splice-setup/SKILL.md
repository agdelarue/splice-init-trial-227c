---
name: splice-setup
description: "Fix, upgrade or remove SPLICE in this repository: the thin workflows calling SPLICE's reusable workflows, the test plan and configuration, research and spec indexes, agent labels, the delivery-lane Project, the default-branch ruleset, this clone's cleanup hook, SPLICE upgrades and uninstalling. Use when doctor reports a failing check, for SPLICE upgrade contracts, or when asked to remove SPLICE."
---

# SPLICE Setup

SPLICE is installed in the repository by `/splice-init` (the SPLICE installer plugin), through a setup PR holding only
SPLICE's files, project-owned setup files and `.splice/config.json`. The installer completes setup in its own chat,
through merge, ruleset and passing doctor checks; no follow-on Finalize contract is filed. An upgrade contract
([template](references/upgrade.md)) moves SPLICE to another release, and any later fix doctor asks for is an ordinary
contract, except the Assistant's previewed, human-approved missing-Board repair below. All commands are the one
SPLICE command line from the `splice-cli` skill, run from the checkout's root:

```bash
python3 .github/skills/splice-cli/scripts/splice.py <command> ...
```

`splice.py` is run only by the SPLICE framework (the installer, Factory Assistant, Leads, the per-clone Git hook and the
reusable workflows), never by the human: never ask them to run it, and never add a Makefile target, script or other
wrapper for it. SPLICE assumes no build tool. The project commands in `config.json` (suite `local` commands,
`narrow`, `cleanup.command`, `ci.scopeCommand`) are any shell command the project chooses; a Makefile `test` target
is only one hint when inferring the default test command.

A Lead runs these steps in its own worktree (Linux, macOS or WSL2; Python 3.11+, `git`, `gh` authenticated with the
`repo` and `project` scopes). Every step previews by default: show the human the preview in plain words and get
explicit approval before each `--apply`, one step at a time. Steps that change GitHub settings (Project, ruleset)
affect everyone on the repository.

## What lives where

| Kind | Files | Behavior |
|---|---|---|
| SPLICE | `.github/skills/splice-*/` (all SPLICE code is `splice-cli/scripts/`, the seed templates `splice-cli/templates/`), the reusable workflows `.github/workflows/splice-*.yml`, `.github/agents/splice-factory-assistant.agent.md`, `.github/instructions/splice.instructions.md`, `.github/ISSUE_TEMPLATE/splice-contract.yml` | Byte for byte the pinned release's. Only `splice.py upgrade` changes them; `doctor` (`splice-files`), every PR's CI scope job, `lead proof`, `lead queue` and premerge refuse any other difference. Project rules go in the project's own instructions. |
| config | `.splice/config.json`: the project's settings and the pin (`spliceVersion`, `spliceCommit`) | Yours, except the pin, which only `upgrade` moves. `.splice/` holds SPLICE configuration only. |
| thin workflows | `workflows/pr-merge.yml`, `preview-release.yml`, `preview-release-check.yml`, `preview-release-manual-promote.yml`, `preview-release-promote.yml`, `learnings-digest.yml`, `dependency-dashboard.yml` | Seeded by `setup`, then yours. Their SPLICE jobs call the installed reusable workflows locally (`./.github/workflows/splice-*.yml`, no repository and no tag); your jobs sit beside them. `upgrade` rewrites any remote SPLICE call to the local one and previews required release-name migrations, preserving your jobs and settings. |
| seeded | `renovate.json`, `pull_request_template.md`, the spec indexes `docs/README.md`, `docs/overview-specs/README.md`, `docs/product-specs/README.md`, `docs/technical-specs/README.md`, and `research/README.md` | Created by `setup` only when absent; existing files are kept. |

SPLICE never touches `.github/copilot-instructions.md`: it is the project's.

## 1. Setup and repair

```bash
python3 .github/skills/splice-cli/scripts/splice.py setup            # preview
python3 .github/skills/splice-cli/scripts/splice.py setup --apply
```

`setup` renders the installed templates (`.github/skills/splice-cli/templates/`, reading nothing from SPLICE's
repository) with the repository's default
branch, runner and test command. The test command is inferred from `package.json`, `uv.lock`, `go.mod`,
`Cargo.toml` or a Makefile `test` target (override `--test-command`). When existing tests have no inferable command,
step 2.1 asks for it before writing the test plan. A brand-new repository without tests uses SPLICE's spec check
of structure, links and coverage (`specs --base ""`) as its default check, without requiring checkout history,
a test-command question or a knowingly failing job. The separate specs suite still checks the complete diff.
`delivery.trustedAuthors` holds the GitHub logins whose
delivery records count (the setup PR's author by default): add teammates' logins if several people run the commands.

**Existing delivery identity.** Installation and setup preserve explicitly selected keys. When keys are absent,
they propose `delivery.statusPrefix` from commit statuses on the 100 most recent PRs (the API's maximum page size),
and `issueBindingKey` from numeric Git branch bindings. One candidate is preserved; no candidates resolves to
`splice/delivery` or `splice-issue` without a question. Only conflicting candidates produce a question.
Ask the human for each unresolved value in step 2.1, recommending an observed candidate with its history evidence;
preview with `--status-prefix=VALUE` and
`--issue-binding-key VALUE`, then apply only on approval. Both approved keys are explicitly written to the
configuration; previews never write them.

**Automatic dependency contracts.** The daily or on-demand dashboard uses lookup-only Renovate and files or
refreshes one Draft upgrade contract per ecosystem for Assistant review, excluding SPLICE's own releases.
Pass `SPLICE_PROJECT_TOKEN` belonging to an account in `delivery.trustedAuthors`, with issues write and delivery
Project write access. Renovate App credentials remain detection-only; publishing checks the trusted author before
filing or amending contracts. The job token alone cannot write a user or organization Project;
a missing grant fails explicitly, and the created issue is recovered by intake rather than filed again.
Detection never approves, dispatches, creates a branch or pull request, or starts CI.

**Execution profiles (recommended).** Ask the human which model each tier should run on (`routine` for low-complexity,
low-risk wording, guidance and small changes, `standard` for usual features and fixes, `critical` for key decisions,
hard problems, high stakes and every `hitl-` contract), then write
them into `executionProfiles` in `config.json` (each tier's `model`, `budget` and `use`), so Leads run on the
Tier's model. With or without it,
every contract fills Tier and Budget (`<tier>, <AI credits>`), Leads pause when the Budget is reached, and they
record usage at closure. The starting budget ranges (routine 25–200, standard 150–800, critical 250–3500 credits) can be tuned
in `config.json`. Without profiles there is no model per tier; `doctor` keeps recommending them.

SPLICE never sets or checks reasoning effort. Setup and upgrade preview legacy tier-key renames, stored effort
removal and Project Tier option and selection migrations; apply only the approved preview. They preserve models,
budget ranges, uses and unrelated data. Existing Project Effort fields are left untouched and unused.

**Your CI jobs.** Keep the repository's jobs, moved into `pr-merge.yml` beside SPLICE's `scope`, `specs` and `gate`
jobs. Each project job belongs to a suite in `config.json` `ci.suites`: it `needs: scope`, runs
`if: contains(fromJSON(needs.scope.outputs.suites), '<suite>')`, checks out `${{ inputs.ref || github.sha }}`, and is
listed in the `gate` job's `needs`. The gate passes `toJSON(needs)` to SPLICE, which refuses a configured job the
gate does not depend on and requires every applicable one to succeed. `scope` also outputs `areas`, `base` and
`candidate`. A `pr-merge.yml` that already exists is kept; the preview says what it lacks.

**The test plan.** `ci.suites` is the project's test plan (SPLICE's `docs/ci.md`, Test plan): each suite's CI jobs,
its local command and the stages where it must pass (`local` before the Lead's proof, `pr` in the fast gate, `full`
in full runs), with `areas` and `areaRules` selecting suites by changed files (a rule's `add` adds suites, for
example a dependency audit on lock-file changes). Setup seeds `checks` (the detected test command, also local) and
`specs`. On an existing repository, run `splice.py plan --propose` and walk the draft with the human, suite by
suite: confirm each suite's stages, add the local command a Lead should run (and a `narrow` command where the
project has a test selector), and the path rules; then write it into `config.json`. A job that runs several suites
reports a `verdicts` output per suite.

Review the rendered `pr-merge.yml` and `config.json` with the human; they merge through the contract's PR.

**Adopting a repository with existing CI.** Walk these with the human, one previewed step at a time:

1. Inventory the existing workflows and jobs: what each runs, on which events and paths, and on which runners.
2. `splice.py plan --propose`: draft suites, stages and area rules from them; agree each suite's local command.
3. Move each job into `pr-merge.yml` beside SPLICE's `scope`, `specs` and `gate`, under scope control:
   `needs: scope`, `if: contains(fromJSON(needs.scope.outputs.suites), '<suite>')` (`scope-control`), checking out
   `${{ inputs.ref || github.sha }}` (`candidate-checkout`), and listed in the gate's `needs` (`gate-needs`). A job
   that legitimately skips is declared `skippable` or `exemptWhenTargeted` in its suite.
4. Set `ci.runsOn` to the repository's runner labels before `setup --apply`, which renders it into SPLICE's calls.
5. `github-setup ruleset`: the preview updates the existing ruleset to require exactly `gate / CI gate`, replacing
   an old required check (which would block every PR), never adding a second ruleset (`required-check`).
   On GitHub's explicit plan-limit 403, keep the warning: setup remains supported without a ruleset.
6. `splice.py plan --explain` (or `--explain PATH ...`): review with the human which areas, suites, PR jobs, full jobs
   and local commands each sample path selects, before any PR.
7. `doctor` until every check passes; then the wiring PR's own CI run, through `gate / CI gate`, is the end-to-end
   proof before merging it.

**Adopting an existing delivery process.** Doctor's `competing-delivery-assets` inventory and setup's `adoption`
notes identify overlapping lifecycle CLIs, process skills and agents, contract forms, delivery configuration,
cleanup hooks and instructions. They inspect files, never run foreign code or remove competing assets. Show
each location and overlapping responsibility with its preserving default: keep it alongside SPLICE without an
integration question. A second contract form or delivery instructions are not an earlier SPLICE layout.
The inventory uses static content inspection; inspect any indirect or dynamically constructed cleanup commands
with the human too.

For a foreign post-checkout hook that sweeps worktrees, show the preserving chain without a replace-or-chain
question. Doctor preserves it at `post-checkout.pre-splice`, running before SPLICE's hook with its exit status
preserved. Existing `post-checkout.legacy` files stay intact. If `post-checkout.pre-splice` already exists,
doctor fails `git-hook` with a preserving fix rather than overwriting either file. Setup reports the default,
even with `--apply`, and does not change hooks.

## 2. GitHub

```bash
python3 .github/skills/splice-cli/scripts/splice.py github-setup labels  [--apply]
python3 .github/skills/splice-cli/scripts/splice.py github-setup project [--number N | --new] [--title=T] [--apply]
python3 .github/skills/splice-cli/scripts/splice.py github-setup ruleset [--apply]
python3 .github/skills/splice-cli/scripts/splice.py github-setup alerts  [--apply]
```

- `labels`: compares actual colors and descriptions, reports unchanged metadata, and creates or updates
  `agent-intake`, `agent-ready`, `agent-taken`, `queued-for-ci`, `ci-full-failure`,
  `ci-runner-failure`, `dependencies`, `security`, `learnings-digest`, `learnings-collected` and `splice-upgrade`.
- `project` (required: the lifecycle reads and writes its Status lanes): maintains the SPLICE Project recorded in
  `config.json`, or proposes a new Project titled `SPLICE - <repository name>` regardless of linked Projects
  (`--new` forces a new one). `--title=T` overrides that title for a new Project.
  New Projects are linked to the repository and have exactly
  `Draft | Approved | Working | Input needed | Merging | Done`; their IDs are recorded in `config.json`.
  `--number N` without that recorded SPLICE Project is for reinstall only: it accepts exactly those lanes and the
  required fields and an existing Status-grouped Board, records their existing IDs and changes no Project field,
  view, card or delivery-record comment. A table-only numbered Project is refused without Board creation.
  An incompatible numbered Project is refused; omit the number to create a new Project titled
  `SPLICE - <repository name>`. No earlier boards
  or records are converted. SPLICE's own earlier lane names are handled only by the explicit lane naming upgrade.
  For a new Project or maintenance of the configured SPLICE Project, it creates the missing usage fields
  `Tier` (single select of the configured tiers, else `routine`,
  `standard` and `critical`), `Model` (text), `Budget`, `AI credits used`, `Agent-min`, `Elapsed min`
  (number) and `Resource coverage` (single select); an existing field of another type or lacking options is only
  reported. It also previews a missing `Board` view with Status columns and creates it only with approved
  `--apply`, keeping any existing suitable board. Creation uses the REST views API with the numeric Status field
  ID; GraphQL saved-view readback verifies the layout and grouping, not browser rendering. No REST view-listing
  endpoint or organization-owned experimental coverage is assumed.
  Once the Board exists, `--apply` recommends turning off **Auto-add sub-issues to project** when enabled or
  unreadable: it creates cards that aren't contracts, outside the delivery lanes. Relay the guidance and its link
  to the human: the Project's **Workflows** settings, at `<Project URL>/workflows/<number>` when known, otherwise
  `<Project URL>/workflows`. Only the human turns it off; SPLICE never edits, disables or deletes the workflow.
- `ruleset`: refuses until the default branch holds the PR workflow calling SPLICE's gate (requiring the gate before
  it runs would block every merge, the wiring's own included), then requires a PR, the `gate / CI gate` check (`ci.gateJob`, branch up to date) and squash merges on the
  default branch, and blocks deletion and force pushes. When a repository ruleset already requires status checks,
  it updates that ruleset instead of adding one: its required checks become exactly the gate, SPLICE's rules it lacks
  are added and its other rules and bypass list are kept; the preview shows the checks it required. Organization
  rulesets and classic branch protection requiring other checks are reported for their owners to change. In a
  repository holding SPLICE's source (SPLICE's own, or a fork publishing it), it also creates the `splice release
  tags` ruleset, refusing to update or delete `v*` tags (creating them stays allowed, for previews and promote), and
  enables GitHub immutable releases. GitHub's explicit plan-limit 403 on a private repository is a non-blocking
  warning in both preview and apply, with no settings changed: upgrade the plan or make the repository public.
  GitHub does not enforce the gate there, so only SPLICE's queue does. No configuration opt-out is needed.
  Other authentication or access failures remain failures; never treat every 403 as a plan limitation.
- `alerts`: reads both current settings and reports only actual changes for Dependabot alerts on and its automatic
  fix PRs off; fixes arrive as contracts. With the seeded dependency
  dashboard (which also tracks SPLICE's own releases), this is dependency upkeep, part of every install.

`/splice-init` already ran `labels` and `project` (every issue read needs the Project's lanes) and recorded the
Project in the setup PR; rerun them only to repair or extend. Commit the updated `config.json` after `project
--apply`, in the contract's PR.

## 3. Verify

```bash
python3 .github/skills/splice-cli/scripts/splice.py doctor
```

All checks should report `ok: true`; doctor prints checks and applicable advisory recommendations, with no
`finalize-setup` line. `doctor` writes only this clone's `.git/hooks/post-checkout`, never
committed: it chains an existing hook as `post-checkout.pre-splice`, including a worktree-sweeping hook, and on linked-worktree creation starts the primary
checkout's `splice.py clean --apply` in the background (resolved when it runs), so done deliveries' worktrees and
branches are removed without agent action. The chained hook runs with an environment re-entry guard, so calling
SPLICE's hook again cannot restart the chain. For a clone with SPLICE's hook and `post-checkout.legacy` but no
`post-checkout.pre-splice`, doctor renames the earlier chained hook to `post-checkout.pre-splice` and reports
`git-hook` as refreshed.

Doctor's non-failing `auto-add-sub-issues` recommendation asks the human to turn off **Auto-add sub-issues to
project** in the Project's **Workflows** settings, linking its own settings page when the number is known:
it creates cards that aren't contracts, outside the delivery lanes. Relay it when printed. Disabled or unreadable
workflows produce no recommendation and never fail doctor; SPLICE never changes the workflow.

Checks to read:

| Check | Fails when |
|---|---|
| `platform` | Not Linux, macOS or WSL2. |
| `version-pin` | The pin lacks a release or preview release `spliceVersion` or its release commit `spliceCommit`, or this checkout's SPLICE is not the default branch's pin (pull it and start a new chat; an upgrade worktree fails until the upgrade merges). |
| `splice-files` | SPLICE's files differ from the default branch's, read with Git (a missing, edited or stale file): `upgrade <pin> --apply` restores them. Not run in an upgrade worktree. |
| `workflow-calls` | A call of SPLICE's reusable workflows names a repository or a tag instead of the installed `./.github/workflows/splice-<name>.yml` (`upgrade <pin> --apply` makes it local), or no workflow calls them. Not run in an upgrade worktree. |
| `upgrade-release` | Only in a worktree whose pin differs from the default branch's (an upgrade): the target release kept by the upgrade Lead's `lead proof` or `lead queue` fails its own `install --check` (its failing lines relayed), or no such release is kept yet (run `lead proof`). Fetches nothing. |
| `legacy-layout` | An earlier SPLICE layout remains (`.github/splice/`, the SPLICE block in `.github/copilot-instructions.md`, `contract.yml`, the SPLICE plugin in `.github/copilot/settings.json`, a workflow running `.github/splice/scripts/`): `upgrade <pin> --apply` migrates it. |
| `pr-workflow`, `preview-release-workflow` | `pr-merge.yml` or `preview-release.yml` lacks a SPLICE job, the run-name, the `suites` input, `actions: write` on select, or `ci.gateJob` naming its gate. |
| `workflow-runners` | A call of SPLICE's reusable workflows does not pass the configured runner (`ci.runsOn`) as `runs-on`, or `ci.runsOn` is not a label or a list of labels. |
| `cleanup` | A project cleanup command is named (`cleanup.command`) but its program is missing; the command is optional. |
| `test-plan` | The test plan is missing (`ci.suites`), invalid or incomplete: no suite runs locally, a gate job belongs to no suite, a suite lacks a stage or a local suite a command, or a `narrow` command is missing. |
| `gate-needs` | A job of a suite is missing from the gate's `needs` (the gate refuses every run) or from `pr-merge.yml`. |
| `scope-control` | A suite job does not need `scope`, its `if:` does not test its suite in `needs.scope.outputs.suites` (it runs on every PR; declared `skippable`/`exemptWhenTargeted` jobs may use their own condition), or it tests an unknown suite (it never runs). |
| `candidate-checkout` | A suite job checks out the event's commit instead of `${{ inputs.ref \|\| github.sha }}` or scope's `candidate`, so full runs would not test the commit they tag. |
| `plan-references` | `skippable` or `exemptWhenTargeted` names a job missing from the workflow, or `ci.scopeCommand`'s program is missing. |
| `required-check` | The default branch (its rulesets and classic protection, read through `gh`) does not require exactly `ci.gateJob`: a missing requirement leaves merges unprotected, and another required check, such as an old gate name, blocks every PR. `github-setup ruleset` previews the fix. GitHub's explicit plan-limit 403 is instead `ok: true`, `warning: true`: setup may complete, but only SPLICE's queue enforces the gate. |
| `release-tags` | Only in a repository holding SPLICE's source: no active tag ruleset refusing update and deletion of `v*` tags, or immutable releases off. |
| `usage-fields` | The Project lacks a usage field, or one has another type or lacks options: usage records skip them. `github-setup project --apply` creates missing ones. |
| `tiers` | `executionProfiles.tiers` is set without `critical` after resolving legacy aliases, the Tier of every `hitl-` contract. |
| `specs`, `dependency-upkeep` | A seeded piece is missing or incompatible. |
| `project`, `labels`, `trusted-authors`, `gh-auth`, `git-hook` | GitHub or this clone is not ready. |

The SPLICE Factory Assistant runs `doctor` silently at the start of every chat: it says nothing when every check
passes, and otherwise says what is missing and files its fix as an ordinary repair contract for a Lead.
When `version-pin` says this checkout's SPLICE is older than the default branch's pin, it asks the human to pull
the default branch and start a new chat, filing nothing. When `project` names "no Board view grouped by Status", the Assistant previews
`github-setup project`, obtains explicit human approval for all proposed changes, then runs that same step with
`--apply` itself; it never requires manual view creation and never applies an unapproved repair.
Other fixes are contracts. Then confirm with a real but small issue: the Assistant
writes and validates a contract, approves it and, on your go, dispatches a Lead. The Lead proves its criteria and
queues; the queue step runs the PR through `scope / CI scope` and `gate / CI gate`, merges, and the issue ends
Done.

## Upgrade

SPLICE is a dependency of the repository: the Dependency Dashboard lists newer releases of its pin. An upgrade (or a
rollback) to a release `X.Y.Z` or a preview release `X.Y.Z-preview.N` is one whole-release contract
([template](references/upgrade.md)), dispatched only when no other issue is Working, Input needed or Merging, and
alone while it runs. Its Lead, in a worktree from the default branch, runs:

```bash
python3 .github/skills/splice-cli/scripts/splice.py upgrade <version>            # preview
python3 .github/skills/splice-cli/scripts/splice.py upgrade <version> --apply
```

`upgrade` is the one command that runs another release: it refuses any other form than a release or a preview
release before fetching, fetches the target's tag, verifies its commit and that it holds the release version, and
runs its `install`, which writes exactly its SPLICE files (deleting stale ones), its reusable workflows included, the
pin and its commit, and the migrations it previews, among them each remote call of SPLICE's reusable workflows
rewritten to the installed one (by workflow and job); a preview release is pinned as `X.Y.Z-preview.N` at its tag's
commit, and the release promoted from it later moves only `spliceVersion`. Every other command keeps running the
default branch's SPLICE until the upgrade merges. The upgrade is judged by its own release: `lead proof` and
`lead queue` fetch and verify the target and run its own `install --check`, doctor's `upgrade-release` reruns it from
the release they kept, and premerge merges only the head that proof covers; the PR's CI runs the target's installed
reusable workflows and checks only that the installed `version.json` names the pin's release version. Only
`/splice-init` and these upgrade steps reach SPLICE's repository. After the merge, other checkouts refuse until
pulled. The preview also flags:

- An earlier layout (SPLICE 0.27 and before, a user-level plugin): `.github/splice/config.json` moves to
  `.splice/config.json`, `.github/splice/` is removed, the SPLICE block leaves `.github/copilot-instructions.md`
  (the rest stays), `contract.yml` gives way to `splice-contract.yml`, the plugin recommendation leaves
  `.github/copilot/settings.json`, and Renovate reads the pin from `.splice/config.json`. Workflows running
  `.github/splice/scripts/` are named: replace those steps with the template's local calls of SPLICE's reusable
  workflows in the same PR. People then uninstall the old SPLICE plugin; the installer plugin replaces it.
- When the release changes the contract form, the Factory Assistant rewrites every open contract into it through a
  normal amendment; `validate`, `approve` and `amend` refuse the old work form (`work.yml`).

## Uninstall

Removing SPLICE is a contract too, in this order, so no PR is ever blocked by a check nothing runs:

1. `github-setup ruleset`'s preview shows the required `gate / CI gate` check: remove it from the ruleset first (the
   repository's ruleset settings), keeping any other rule the project wants.
2. Remove the SPLICE jobs from the workflows (or the seeded workflows), and the Renovate rule for SPLICE.
3. Remove SPLICE's files (`.github/skills/splice-*`, the SPLICE agent, `.github/instructions/splice.instructions.md`,
   the contract form) and `.splice/`. Labels and the delivery Project may stay as history.
4. Each clone's post-checkout hook goes quiet once the primary checkout has no `splice.py`; delete it from
   `.git/hooks/` (restoring `post-checkout.pre-splice`) at leisure.
