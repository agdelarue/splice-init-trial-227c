# Dependencies Reference

Part of every SPLICE install. Every dependency change, SPLICE itself included,
is an ordinary `afk-deliver` contract in the contract form, delivered by a Lead through the queue; no bot creates
a branch, PR or CI run. Its required criterion states that no specified behavior changes. Label every dependency
issue `dependencies`, security issues also `security`. Never edit dependencies yourself.

## Two tracks

| | Security | Upgrade |
|---|---|---|
| Trigger | An open Dependabot or malware alert | Dashboard detection automatically files Draft upgrade contracts for review |
| Unit | Malware and KEV alerts: one issue per triage. Other fixable critical, high and medium alerts: one issue per triage. Low alerts join their ecosystem's next upgrade issue. A fix needing a major or a replacement gets its own issue | One issue and PR per ecosystem (one lockfile or manifest family) with pending updates, plus that ecosystem's held items |
| Proof | Before merge: the advisory no longer applies to the PR head's locks (an audit or scanner the repository runs), or a recorded waiver | The ecosystem's tests pass on the updated lock; each major's upgrade-guide items are addressed in the PR; holds are recorded in the PR |
| Contract approval | You alone for malware and KEV contracts (`--authority assistant`, citing the alert); the human for every other contract, replacement and waiver (`--authority human`) | The human (`--authority human`) |

## Each turn: alerts

| Step | Action |
|---|---|
| Read | One read-only call: `gh api --paginate 'repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100'` |
| Classify | Malware: `security_advisory.classification` is `malware`. KEV: the alert's CVE is in the [CISA Known Exploited Vulnerabilities catalog](https://www.cisa.gov/known-exploited-vulnerabilities-catalog) |
| File | For alerts no open security issue names, file or amend security issues per the unit above |
| Approve and dispatch | Malware and KEV contracts: approve and dispatch on pickup, reporting each dispatch to the human. Every other contract: review with the human within its handling time and dispatch only on the human's explicit go |
| Malware | Notify the human at once. They identify every machine and image that installed the package and rotate credentials it could read; record their containment on the issue |

Handling times, from the alert's creation (or its CVE's KEV listing) to its fix or approved waiver on the default
branch:

| Class | Deadline |
|---|---|
| Malware | Human notified at triage; package removed within 1 day |
| Listed in CISA KEV | 7 days |
| Critical (CVSS ≥ 9.0) | 14 days |
| High (CVSS 7.0–8.9) or unscored | 30 days |
| Medium | 90 days |
| Low | 180 days, normally the ecosystem's next upgrade issue |

## Reviewing automatically filed upgrades

| Order | Action |
|---|---|
| 1 | Read the Dependency Dashboard issue. If it was last updated more than 2 days ago, report that to the human before reviewing upgrade contracts |
| 2 | Review the automatically filed Draft contract per ecosystem: every pending patch, minor, digest and major update in it, plus its held items |
| 3 | Check the held items recorded in earlier upgrade PRs, nearest support end first; keep them under `### Held items` as bullets with the reason and published support end date (`YYYY-MM-DD`), or `None.` |

Detection files or refreshes Drafts, never approves or dispatches them. Review, approval and the human's explicit
go are still required. Changed updates beyond Draft are proposed on the existing issue, not duplicated: follow the
ordinary lifecycle's amendment rules, including the Lead's recorded human answer for a started delivery.
Keep the ecosystem's issue title on its upgrade PR so its held items carry into the next contract.

A major whose breaking changes need separate product or data work is held with the human's agreement: the PR
records the item, its reason and, where published, the current version's support end date. Releases younger than
7 days are not adopted, so registries can withdraw compromised releases first; security fixes are exempt.

## SPLICE itself

SPLICE is a dependency of this repository: `.splice/config.json` pins the release (`spliceVersion`, with its commit
`spliceCommit`), and SPLICE's files, its reusable workflows included, are that release's, installed in the
repository: nothing but `/splice-init` and an upgrade Lead reaches SPLICE's repository. The Dependency Dashboard lists
newer SPLICE releases like any other update. When it does, or when the human asks to upgrade or roll back SPLICE,
show the release notes between the pinned and the target release, including every breaking change to the project
layer, when you can read them; when you cannot (SPLICE's repository unreachable), say the notes are unavailable and
go on without them. On the human's go, file one whole-release contract (no partial adoption) from the
[upgrade template](../../splice-setup/references/upgrade.md), labelled `splice-upgrade`. It dispatches only when no
other issue is reserved, Working, Input needed or Merging (`upgrade-not-idle`), and no other issue dispatches while it is active
(`upgrade-active`): tell the human which issues it waits for. After it merges, tell everyone working here to pull the
default branch and start a new chat (an older checkout is refused), and rewrite every open contract into the
release's contract form through a normal amendment, when the release changes it.

SPLICE also publishes preview releases, tagged `v<version>-preview.<n>`, each the exact commit a full run validated,
which the human may promote into release `<version>`. When the human asks to upgrade SPLICE to a preview release
`v<version>-preview.<n>`, file the same whole-release contract from the upgrade template naming that preview release
(its Lead runs `splice.py upgrade <version>-preview.<n> --apply`), dispatched like any SPLICE upgrade. Only releases
and preview releases can be installed: when the human asks to install SPLICE from anything else, such as a branch, a
commit or another tag, say that only releases and preview releases can be installed and file no upgrade contract for
it. While a preview release is pinned, the Dependency Dashboard lists the releases newer than it, the release promoted
from it included.

Keep the template's scope for adapting project tests that read the installed SPLICE files while preserving the
requirements they prove. Its pre-merge doctor criterion uses the default branch's engine, allowing `upgrade-release`,
whose target-release checks `lead proof` and `lead queue` themselves run and enforce, with each allowed old-engine
migration diagnostic justified by the authorized configuration change and target-release evidence; whether the
upgrade's SPLICE files, pin and workflow calls are correct is decided by the target release's own checks, never by
criteria on the default branch engine's checks of them. Target-release setup and doctor are not pre-merge gates.
