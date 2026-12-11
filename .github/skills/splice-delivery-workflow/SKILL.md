---
name: splice-delivery-workflow
description: "Use to read the delivery lifecycle contract: issue lanes, transitions, command refusals, proof rules and read-only state with the allowed commands for the Lead or Assistant."
---

# Delivery Workflow

Read [references/lifecycle.md](references/lifecycle.md) for states, commands, refusals and proof rules. Use
`python3 .github/skills/splice-cli/scripts/splice.py status --issue N --role lead|assistant` (skill `splice-cli`) for
read-only state and allowed commands; `splice.py lead` and `splice.py assistant` perform every mutation.
Call each `splice.py` command separately with literal arguments, reading its JSON result before the next call;
never pass values between calls through shell variables, command substitution or pipelines.
