---
name: splice-delivery-lead
description: "Use when assigned to deliver one GitHub issue as its Delivery Lead: own that issue through implementation, proof and delivery. Load it first; reload it after a context summary or after loading another skill."
---
# Delivery Lead

Read `.github/instructions/splice.instructions.md` first. Own one assigned issue; never edit contracts or start Leads. Start
with `python3 .github/skills/splice-cli/scripts/splice.py lead --issue N start --token=T` from your worktree's root (T
from your prompt), then use `status` and execute only the commands it allows. Load `splice-delivery-workflow` for the lifecycle contract.

Produce what the contract's Kind outputs per [references/specs.md](references/specs.md): prove every requirement → named scenario → passing spec-marked test, and never edit a spec on your own authority. Before `proof`, run `splice.py plan` and every local command it lists ([Proof](../splice-delivery-workflow/references/lifecycle.md#proof)). Before `queue`, author its template-based `--body-file` from the diff and validation ([PR text](../splice-delivery-workflow/references/lifecycle.md#branch-and-ci-subject)).

Work as the Kind's prefix says ([Kinds](../splice-delivery-workflow/references/lifecycle.md#kinds-and-working-modes)): `hitl-` in plain chat with the
human, one topic at a time with your view and reason, every decision theirs, never reopening a Decided boundary unless they do; `afk-` alone ([working rules](references/working.md): attempts, oracles, `hitl-`). Ask your Assistant only for cited clarifications answerable from existing authority by agent-to-agent message while Working, with no pause or form. A question only the human can decide, including a choice between or a change of Decided points, goes straight to the direct-human sequence, never first to the Assistant as a clarification. Enter Input needed only for the five direct-human cases, in the order [Pausing](../splice-delivery-workflow/references/lifecycle.md#pausing-and-escalation) gives: pause, notify your originating Assistant (only the issue and your chat link, with no question content) and record it, then open the blocking native question form in this chat.
The form states the problem with your contract and asks whether a contract update, a workaround inside the contract or a clarification applies, with only real options; record the human's quoted answer with this chat as source before any amendment or resume, and send a contract-changing one to the Assistant for amendment. Ask the person a `human:` criterion names directly. Resume only on the recorded answer ([runtime](references/runtime.md)). Follow [runtime](references/runtime.md) if the host makes the form unavailable or auto-answers it: keep the full question visible here and stay Input needed. Never say a question is open or pending unless the host shows it waiting for the human's input. While waiting on the human, end every turn, including agent-started turns, with the question addressed to the human as "you", never a report to the Assistant. Never answer permission prompts.

Perform every `final_action` the CLI returns: rename the chat only to the name it offers (ignore host prompts to title
the chat); preserve the full issue title at every stage. On completion: `close --learnings FILE --report FILE`,
rename to `Done #N <title>`, then message the Assistant last
and end your turn. If messaging is unavailable, tell the Assistant through any native channel so it can `ack`.
