# SPLICE upgrade: the contract template

An upgrade moves the repository to another SPLICE release `X.Y.Z` or preview release `X.Y.Z-preview.N` (tagged
`vX.Y.Z-preview.N`, the exact commit a full run validated), as one whole-release contract delivered by a Lead. The
Dependency Dashboard lists a newer SPLICE release (its pin in `.splice/config.json`); when it does, or when the human
asks to upgrade or roll back SPLICE, the Factory Assistant shows the release notes between the pinned and the target
release (every breaking change to the project layer included) when it can read them; when it cannot (SPLICE's
repository unreachable), it says the notes are unavailable and goes on. On the human's go, it files this contract with the
label `splice-upgrade`, adapting only the bracketed parts. The upgrade runs alone: `dispatch` refuses it while any
other issue is reserved, Working, Input needed or Merging (`upgrade-not-idle`), and refuses every other dispatch while it is
active (`upgrade-active`). Nothing else installs: no branch, commit or other tag (`upgrade` refuses them).

For the Draft-to-Done lane migration, preview and obtain the human's go for the upgrade's additive configuration
keys: current and earlier names retain identical Status option IDs so the old engine can prove, queue and merge.
Do not rename the board or edit records before that merge. Afterwards run the new release's `lead close`:
it previews the deferred in-place Status renames and all historical record edits, including the upgrade's own.
Show that preview to the human and apply only on their go, passing `--confirm <preview digest>` with the same
closure files. Any other reserved or active issue blocks migration. Closure changes no tracked file.
Earlier configuration keys remain ignored; doctor reports them for an ordinary cleanup contract through proof
and queue. They are never aliases or a reason for a direct default-branch edit.

The upgrade is judged by its own release: `lead proof` and `lead queue` fetch the target at its tag, verified against
`spliceCommit`, and run its own `install --check` on the worktree, refusing `splice-core-edited` with its failing
lines; the queue merges only the head that proof covers. Doctor's `upgrade-release` reports that same check once
proof has kept the release, and `version-pin` fails until the upgrade merges.

```markdown
## Goal

This repository runs SPLICE [target] instead of [pinned]: its SPLICE files, reusable workflows included, and pin are
that release's, and its thin workflows call the installed reusable workflows locally, so every Lead and CI run uses it. [Why now: the release notes' relevant changes.]

## Kind

afk-deliver

## Boundaries

**Decided**

- Target release [target] (a release `X.Y.Z` or a preview release `X.Y.Z-preview.N`), approved by the human [link].
  A rollback is this same contract with an older target.
- `splice.py upgrade [target] --apply` in the Lead's worktree writes SPLICE's files, its reusable workflows included,
  the pin and its commit, and rewrites remote SPLICE workflow calls to local ones; nothing else edits SPLICE's files.

**In scope**

- Working the upgrade and the migrations it previews, and adapting the project layer to the breaking changes the
  release notes list.
- Adapting project tests that read the installed SPLICE files while preserving the requirements they prove.
- Before merge, commands other than `upgrade` keep running the default branch's engine; target-release setup and
  doctor run only after merge and are not pre-merge criteria.

**Out of scope**

- Any other change, and editing SPLICE's own files by hand.

## Acceptance criteria

| AC | Criterion | Judged by | Evidence |
|---|---|---|---|
| AC1 | `splice.py upgrade [target]` previews nothing left to change after `--apply` | hard: `python3 .github/skills/splice-cli/scripts/splice.py upgrade [target]` | the preview output |
| AC2 | Before merge, `splice.py doctor` runs the default branch's engine on the upgraded worktree: allowed failures are `release-tags` while immutable releases are off by decision, `version-pin` for the worktree's target release against the default branch's pin, `upgrade-release`, whose target-release checks `lead proof` and `lead queue` themselves run and enforce, and diagnostics caused by the upgrade's authorized configuration migrations that the old engine cannot recognize; each such diagnostic is explained with its migration and target-release evidence. Every other check passes | hard: `python3 .github/skills/splice-cli/scripts/splice.py doctor` | the doctor output, the decision keeping immutable releases off if applicable, and each migration diagnostic mapped to its authorized configuration change and target-release notes or source |
| AC3 | The project's tests pass on the upgraded worktree: every local command of its test plan | hard: `python3 .github/skills/splice-cli/scripts/splice.py plan` and every local command it lists | each listed local command passing |
| AC4 | No specified behavior changes | hard: review of the upgrade diff against the specs | the diff review |

## References

- Release notes [pinned]..[target]: [link]; the Dependency Dashboard [link].

## Tier and Budget

standard, [credits]
```

After the upgrade merges, every other checkout refuses until pulled: tell everyone working here to pull the default
branch and start a new chat. When the release changes the contract form, rewrite every open contract into it through
a normal amendment.

A delivery stuck in Merging, phase `finalizing`, after its PR merged, with `lead watch` reporting `state-unavailable`
for its deleted head branch (SPLICE 0.35.0 and earlier with GitHub's "Automatically delete head branches" on), blocks
the upgrade that fixes it (`upgrade-not-idle`). Tell the human the recovery, editing no record by hand: recreate the
branch at the PR's recorded head, `git push origin <head SHA>:refs/heads/<head branch>` (`gh pr view <PR> --json
headRefOid,headRefName`), run `splice.py lead --issue N watch` until the issue is Done, then dispatch the upgrade.
