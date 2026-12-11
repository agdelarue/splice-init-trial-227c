# Specs In Delivery

Load the `splice-spec-authoring` skill whenever your Kind is `hitl-spec`, `afk-spec`, `afk-deliver` or `afk-fix`, or your work
touches `docs/` or a spec-marked test. Specs state the desired behavior; code is evidence. Read the contract's Goal,
Kind, Boundaries and References (the `splice-github-issues` skill, Kinds), and stay inside them.

| Kind | Your change | Your proof |
|---|---|---|
| `afk-research` | One new folder `research/<date>-<slug>/` and nothing else; it never chooses between options | The criterion naming the folder; the spec check with `--contract` |
| `hitl-decide` | No repository change: the decision record, one comment on the issue | The `human:` criterion accepting the record, then `complete --contract REV --decision-record URL` (no PR) |
| `hitl-spec` | Only the specs root (`docs/`) and the root README its overview index declares as the overview's entry page, shaped with the human in your chat, their direction being the source; new features, and changed features that were not `implemented`, `approved` unless the human marks them `proposed`; a changed `implemented` feature stays `implemented` on a `mirrors` review verdict, else `approved` | The other criteria and the spec check with `--contract` on a committed head, then the `human:` criterion accepting the final spec diff on that proven head |
| `afk-spec` | Only the specs root (`docs/`) and the root README its overview index declares as the overview's entry page, from the source named in References (one the human accepted: their request, an approved PRD, an accepted research recommendation or a decision record; or code truth); authored or changed features `proposed` or `approved`, except that a changed `implemented` feature stays `implemented` on a `mirrors` review verdict | The `agentic:` criterion that the spec matches its source; the spec check with `--contract` |
| `afk-deliver` | Code for the named requirement IDs; their features flip to `implemented`. When its criterion states no specified behavior changes: no spec text or spec-marked test changes beyond structure-only conversion (headings, status lines, frontmatter) and rewording features that stay `implemented` on a `mirrors` review verdict | The `hard: spec-conformance` criterion: every requirement → named scenario → passing marked test; otherwise the spec check with `--contract` |
| `afk-fix` | A narrow fix or small behavior correction with no undecided product choice, its missing requirements when authorized by the contract, and a regression test that fails before the fix and passes after | `requirements` in the proof results: restored IDs approved or implemented on the default branch, or IDs added by the fix's own PR, each mapped through every named scenario to a passing spec-marked test this fix adds or changes; or `"no-behavior-change"` for a fix of tests, CI or tooling, whose own diff changes no spec-marked test and no spec text beyond structure and rewording features that stay `implemented` on a `mirrors` review verdict. Otherwise `proof` refuses with `fix-requirements-missing` |

- Run `python3 .github/skills/splice-cli/scripts/splice.py specs --contract FILE` (FILE: the exact issue body) before proof
  and cite its output: it checks the spec schema, links, conformance, the research rules and your change against
  the Kind.
- Overview alignment: for any change touching product or technical specs, validate every covering overview page the
  spec check lists under `overview alignment` (the root README entry page included): update it in the same PR, or
  state in proof that it still holds, citing the page. A contract's overview part of `none` never waives this; a
  feature no overview page describes needs no new page.
- For an `afk-fix`, `requirements` stays a list of restored or added IDs. Put each requirement → named scenario →
  passing spec-marked test mapping in the criterion's `evidence`, citing the contract-aware spec check and test
  run. No structured scenario field is added. Added IDs must exist in approved or implemented candidate features,
  be absent from the fix's own base, and have a marker on a test file the fix adds or changes; restored-ID checks
  stay unchanged. A failing required local command is refused by the existing local-command check before
  requirement checks apply.
- Mark real tests that exercise each named scenario: `@pytest.mark.spec("ID")`, or `[spec:ID]` in a JavaScript or
  TypeScript test title. Record the passing runs; a marker alone proves nothing.
- Changed implemented features: the spec check lists under `changed implemented features` every feature that was
  `implemented` on the base and whose text your change alters, in any Kind. For each, get the verdict of an
  independent read-only review (a reviewer that did not write the change) comparing its new text with the
  candidate's code and its existing marked tests: `mirrors` (the text still mirrors the code: the feature may stay
  `implemented`) or `differs` (it describes different behavior: it must not be `implemented`). Record each in the
  proof results as `"spec_reviews": [{"feature": "<path>#<anchor>", "verdict": "mirrors", "evidence": ["<the
  review>"]}]`; `proof` refuses with `spec-review-missing` while a listed feature lacks a verdict or a `differs`
  feature stays `implemented`. Nothing declares a rewording: no contract field, criterion or marker, and no
  question to the human; the review decides at proof. An `implemented` feature still needs a passing marked test
  for every requirement, whatever the verdict.
- Research folders and decision records are dated inputs, never authority: only specs state desired behavior. Read
  a research folder only when your contract names it.
- Before changing an implemented feature with unproven requirements, verify it against code and tests. If they
  disagree, ask the Assistant for existing authority while Working; use the direct-human sequence when resolving it
  needs changed intent or expanded boundaries.
- A spec defect (wrong, missing or contradictory): ask the Assistant for a cited clarification while Working only
  when existing authority can settle it; when the correction needs changed intent, expanded boundaries or a choice
  between Decided points, go straight to the direct-human sequence without asking the Assistant first, and once the
  Assistant's amendment from your recorded answer covers the spec fix, fix the spec in the same PR. Never fix a spec
  on your own authority.
- Resolve or explicitly record drift in the area you touch; unaddressed drift blocks completion.
- `hitl-spec` work: edit the spec files in your worktree as the human directs in your chat, one topic at a time,
  showing each result; their direction is the source, with no decision record or prior `hitl-decide`. Follow the
  `splice-spec-authoring` conventions.
  - The contract's area bounds the edits: if the human's direction reaches specs outside the area it states, leave
    them unchanged and use the direct-human Input needed sequence so the Assistant amends the contract first.
  - Author each new feature, and each changed feature that was not `implemented`, `approved`, the human's
    acceptance being its approval, unless the human marks it `proposed`. A changed feature that was `implemented`
    stays `implemented` on a `mirrors` review verdict and returns to `approved` on a `differs` verdict: its code
    follows in an `afk-deliver` or `afk-fix` contract.
  - When the human ends the shaping, commit the spec changes, prove every other criterion on that head (the spec
    check with `--contract` included), then ask the account the `human:` criterion names to accept the final spec
    diff on that proven head, citing the commit. Queue only once proof cites that account's own acceptance of
    that head; a spec change after it needs a new acceptance.
- `hitl-decide` work: shape the decision with the human in your chat, one topic at a time, every decision theirs.
  Write it as a decision record ([Kinds](../../splice-delivery-workflow/references/lifecycle.md#kinds-and-working-modes)).
  Its `human:` criterion comes once every other criterion passes: ask the named person directly
  ([Pausing](../../splice-delivery-workflow/references/lifecycle.md#pausing-and-escalation)). A pass cites the link
  to their own comment on the issue; a rejection means rework and a new review.
