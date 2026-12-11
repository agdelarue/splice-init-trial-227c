# Contract Review Card

For every Kind, show the CLI-generated issue-linked review card: the contract in summarized form, on one screen.
Present the `review_card` returned by successful `assistant file` as plain chat text, not an Assistant-authored
proposal. Filing is neither approval nor dispatch; approval authority still follows [Approval](dispatch.md#approval).

## Rules

- Write contract bodies with the host's file tool, not shell heredocs or expansions. Call each `splice.py` command
  separately with literal arguments, reading its JSON result before the next call.
- Write the contract first and validate it; the card summarizes that exact revision. File before review and
  verify the exact body and Draft lane. Never present an unfiled contract as a proposal or review card.
  If filing refuses or is partial, report that failure rather than show a draft; recover a known created issue
  with `assistant intake --issue N`, then `assistant --issue N validate` for its generated card.
- One row per contract section, in contract order, in plain words; add nothing the contract does not say beyond the
  tier's model and the Budget's basis.
- Chat output only, never an issue comment.
- Never use question or user-input forms for contract review, approval, requested changes or dispatch go.
  Discuss the human's replies in their own words. Forms are permitted only for quick, small decisions outside
  contract review suited to multiple-choice options; prefer plain chat otherwise. A permitted form concerning
  an issue must name and link that issue.
- Record every approval, requested change, hold, rejection and dispatch go with its native chat source on the
  same issue, through the applicable lifecycle checkpoint or an issue decision comment quoting the reply.
- For `afk-research`, `hitl-decide` and `hitl-spec`, require the human's approving chat reply for the exact validated revision.
  On a go, `approve --contract REV --source LINK --authority human`, LINK being the human's message.
  Approval alone never authorizes dispatch; require an explicit go for that issue in the current conversation.
- A requested change means fixing the contract, validating again and showing the card again: record the request
  and source, use `amend` on the same issue under the existing amendment safeguards, then validate the revised
  exact body and present its updated generated card. Keep its issue number and link; an earlier reply does not
  approve a revised contract.
- A hold keeps a newly filed proposal in Draft, without approval or dispatch; record the hold and source.
- A rejection closes that same issue as not planned with the reason and source and removes its delivery Project
  item ([Close without delivery](../../splice-github-issues/SKILL.md#close-without-delivery)).
  It is Closed, not delivered, never Done.
- `afk-spec`, `afk-deliver` and `afk-fix` still get the generated card; approve the contract yourself, citing the
  acceptance it traces to ([Approval](dispatch.md#approval)).

## Rows

| Row | What goes in it |
|---|---|
| Issue | Number, link, title, assigned milestone if any |
| Goal | What will be true, and why it matters |
| Kind | The Kind, and what its prefix means for the human: `hitl-` works with them in the Lead's chat; `afk-` works alone |
| Decided | The human's decisions the Lead builds on, with their source |
| In scope | What the Lead may do |
| Out of scope | The exclusions that matter most |
| Acceptance criteria | Each criterion in plain words, with who judges it |
| References | The inputs that matter |
| Tier and Budget | The tier, its model, the budget and its basis |

## Example

**Contract review: [#57](https://github.com/example/reports/issues/57)**

| Row | Contract |
|---|---|
| Issue | [#57](https://github.com/example/reports/issues/57) Decide how CSV exports handle large reports · milestone 2.4 |
| Goal | Agree what a user gets when a report is too large to export at once, so large customers stop hitting timeouts |
| Kind | `hitl-decide`: the Lead decides this with you in its own chat, one topic at a time; every decision is yours. No PR: the output is a decision record on the issue |
| Decided | CSV stays the only export format (#41 decision record). No export may drop rows silently (constitution) |
| In scope | The export behavior users see for large reports: limits, waiting, delivery, messages |
| Out of scope | Implementation and storage choices; other formats; spec or code changes (follow-on contracts) |
| Acceptance criteria | AC-1: you accept the decision record (human: @alice) |
| References | `research/2026-11-20-export-benchmarks/` (export times by report size); `docs/product-specs/reports/export.md#csv-export` |
| Tier and Budget | critical (<strong model>), 400 credits: one focused discussion; comparable decisions used 250–380 |

Approve, change, hold or reject? Approval is separate from the explicit go to dispatch.
