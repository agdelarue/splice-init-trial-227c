---
name: splice-cli
description: "SPLICE's one command line, splice.py, and all SPLICE code: the lifecycle engine, CI scope and gate, the spec check, the worktree sweep, the learnings digest, setup, doctor and GitHub setup. Use to run any SPLICE command; the role skills say which commands their role runs."
---

# SPLICE command line

All SPLICE code lives in this skill, installed in the repository with the rest of SPLICE. Run it from the checkout's
root (the primary checkout, or a Lead's worktree) as:

```sh
python3 .github/skills/splice-cli/scripts/splice.py <command> [arguments]
```

Call each `splice.py` command as one plain call with literal arguments; read its JSON result before the next call.
Never pass values between commands through shell variables, command substitution, heredocs or pipelines.

SPLICE's reusable workflows, installed as `.github/workflows/splice-*.yml` and called locally by the repository's thin
workflows, run the same file at the run's commit, and `splice.py doctor` writes this clone's
`.git/hooks/post-checkout`, which runs the primary checkout's copy. Nothing but `/splice-init`, `upgrade` and an upgrade
Lead's `lead proof` and `lead queue` reaches SPLICE's repository. Requires Linux, macOS or WSL2, Python 3.11+, `git` and an authenticated `gh`.

| Command | Use |
|---|---|
| `assistant file --title=TITLE --body FILE` | Create a validated contract with the exact explicit title and body, then place it in the configured delivery Project's Draft lane. No `--issue`. If boarding fails after creation, recover the returned issue with intake rather than filing again. |
| `assistant intake --issue N` | Add a contract filed another way to the delivery Project in Draft; idempotent and never resets an existing delivery. |
| `lead --issue N <command>` | Delivery Lead, in its own worktree: `status`, `start`, `proof`, `queue`, `pause`, `report`, `answer`, `resume`, `complete`, `watch`, `close`. |
| `assistant --issue N <command>` | SPLICE Factory Assistant, in the primary checkout: `status`, `validate`, `approve`, `dispatch`, `amend`, `shelve`, `ack`. |
| `status --issue N --role lead\|assistant` | Read-only state, consistency and the commands that role may run now. |
| `ci <action>` | Run by SPLICE's reusable workflows: `scope`, `aggregate`, `full-candidate`, `preview-tag`, `promote-candidate`, `promote`, `release-ready`, `full-failure`, `failure-ready`, `kit-check --base SHA` (a PR keeps its base's SPLICE files unless it moves the pin). `promote --tag` publishes manually; without `--tag`, it handles the exact `/promote` comment event. Earlier names are migrated by `upgrade`, not accepted as aliases. |
| `clean [--apply] [--issue N]` | Preview (default) or remove done deliveries' worktrees and branches, first running the project's optional cleanup command (`cleanup.command`) for each done issue; a failing command keeps that target. |
| `usage [--since DATE] [--output FILE]` | Every recorded delivery usage record (tier, budget, model, credits, minutes, rework) of closed issues as CSV. Read-only. |
| `learnings [--dry-run]` | Adds the closure learnings of issues closed as completed and not yet labelled `learnings-collected` to the one open `learnings-digest` issue, then labels them collected. |
| `dependencies --renovate-log FILE` | Dashboard workflow only: publish the pinned Renovate lookup notification and file or refresh Draft ecosystem upgrade contracts; changed work beyond Draft is proposed for ordinary amendment, never approved, dispatched or queued. |
| `plan [--base REV] [--issue N]` / `plan --propose` | The test plan for your diff: the local commands to run before `proof` (each recorded for the exact head and base), the PR suites and jobs CI will run, the full suites. `--propose` drafts a test plan from an existing repository's workflows for the human to review. Read-only. |
| `specs [--base REV] [--contract FILE]` | The spec check: schema, requirements and scenarios, links, index coverage and requirement/test conformance against the base (default `origin/<defaultBranch>`); with `--contract`, the change against that issue body's Kind. One JSON report; exit 1 on errors. |
| `doctor [--target DIR]` | One JSON line per readiness check, exit 1 when any fails. Lists open contracts missing from the board with their intake commands. Writes only this clone's post-checkout hook. |
| `setup [--target DIR] [--apply] [--test-command CMD]` | Seeds the project-owned files (thin workflows, spec and research indexes, PR template, dependency upkeep) from the installed templates (`templates/` beside this file), reading nothing from SPLICE's repository; existing files are kept, with notes. The installer or an ordinary repair contract's Lead runs it. Previews unless `--apply`. |
| `upgrade <version> [--target DIR] [--apply]` | Moves this checkout to another SPLICE release `X.Y.Z` or preview release `X.Y.Z-preview.N` (an upgrade Lead's worktree), refusing any other form (a branch, a commit or another tag) before fetching: fetches its tag, verifies its commit and that it holds version `X.Y.Z`, and runs its `install`, which writes its SPLICE files (deleting stale ones), its reusable workflows included, the pin and its commit, rewrites remote calls of SPLICE's reusable workflows to the installed ones, and migrates an earlier layout. The one command that runs another release. Previews unless `--apply`. |
| `install --commit SHA [--target DIR] [--apply\|--check] [--version V] ...` | Run only by `/splice-init` and `upgrade`, as the fetched release itself; `--version` pins a preview release of it. `--check` writes nothing and prints one JSON line per check of whether the checkout's SPLICE files, pin and workflow calls are what `--apply` writes: run by `lead proof`, `lead queue` and doctor's `upgrade-release` from the target release. |
| `github-setup labels\|project\|ruleset\|alerts [--apply]` | Agent labels, the delivery Project and its lanes, the default-branch ruleset requiring `gate / CI gate`, Dependabot alerts. |

Lifecycle commands print one JSON result: exit 0 success, 2 refusal, 3 partial or unavailable.

Installation and `setup` accept `--status-prefix=VALUE` and `--issue-binding-key VALUE` for human-resolved record
keys; otherwise missing keys preserve a single history candidate, use their defaults when none exists, and ask only when
history candidates conflict.
`github-setup labels|project --proposed-config JSON` is a read-only installer preview before configuration exists;
it cannot be combined with `--apply` or replace an installed configuration. Project setup proposes a new SPLICE Project when none is recorded, never selecting a linked Project. A numbered
reinstall requires the exact six lanes, required fields and an existing Status-grouped Board, accepting their IDs
without changing the Project; an incompatible selection refuses with guidance to omit the number.
Maintenance of the configured Project previews a missing Status-grouped Board. `doctor` identifies the configured
Project by name, number and URL and checks for that Board.

`plan --propose` only prints a draft. It excludes control and SPLICE jobs, preserves suite membership expressed in
job `if:` conditions, and retains PR/full stages and workflow PR path filters. Notes name candidate test commands,
not later telemetry or report steps; review their environment and dependencies before adding a `local` stage.
The draft's `runsOn` preserves literal hosted or self-hosted labels; differing or dynamic runners need human review.
When scope/select code selects suites without workflow path filters, the notes say path selection lives in code:
review that selector rather than adopting guessed area rules. Unrecognized commands and conditions need review too.

## One SPLICE per repository

The repository pins one SPLICE release `X.Y.Z` or preview release `X.Y.Z-preview.N` in `.splice/config.json`
(`spliceVersion`, and `spliceCommit`, its exact commit) and holds that release's files byte for byte, its reusable
workflows and these templates included; only `upgrade` changes them. A preview release's `version.json` names
`X.Y.Z`. Versions order by `X.Y.Z`, a preview release after every earlier release and every lower `N` of its version,
and before release `X.Y.Z`. The pin on the default branch is the one version the repository runs:

- A checkout whose SPLICE equals that pin runs.
- A checkout whose SPLICE is older refuses (`version-skew` for the lifecycle commands): pull the default branch and
  start a new chat, so the instructions and the code are the pinned release's. Never work around a skew.
- A checkout whose SPLICE is newer, or that moves `spliceCommit` (only an upgrade Lead's worktree, after `upgrade`),
  runs the default branch's copy, extracted locally with git, so shared state is always acted on by one engine.
- In CI, the installed SPLICE runs, its version the pin's release version; on a pull request the scope job runs the
  base's SPLICE to check the PR leaves the base's SPLICE files unchanged, or, for a pull request moving the pin, only
  that the installed `version.json` names the pin's release version.
- `doctor` compares SPLICE's files with the default branch's; `lead proof` and `lead queue` refuse
  `splice-core-edited` unless they equal the default branch's and every SPLICE workflow call is local; premerge
  refuses a head keeping the pin whose SPLICE files differ from the default branch's.
- An upgrade is judged by its own release: `lead proof` and `lead queue` fetch the release the worktree pins at its
  tag, verified against `spliceCommit`, keep it under `<git-common-dir>/splice/releases/<commit>/`, and run its own
  `install --check` on the worktree (`splice-core-edited` relays its failing lines). Doctor's `upgrade-release` runs
  that kept release, fetching nothing.

The engine sits in `scripts/delivery/`, the release manifest in `version.json`, the seed templates in `templates/` and
the full CI failure contract in `assets/full-ci-failure.md`.
