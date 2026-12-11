# Authority

## Specs Are Desired State

The constitution says what the product is, who it serves and which principles guide its decisions. Before
implementing a feature or making a design choice, check it against the constitution; when a requirement conflicts
with it, question the requirement and flag the conflict before proceeding.

The codebase is implementation evidence, not the source of desired behavior, and it can drift from the specs.

- Specs describe the **current desired state only**. Delivery history, migration notes, release labels and issue
  references live in issues and pull requests; durable decisions live in the spec they change.
- Research folders (`research/<date>-<slug>/`) and decision records (`hitl-decide` issue comments) are dated
  inputs, never authority: an authorized contract writes an accepted source into the specs, and only the spec then
  states the desired behavior.
- Before preserving, copying or extending a behavior, check its authority: the constitution for product intent,
  technical specs for architecture and contracts, product specs for observable behavior, issues for selected
  delivery, `.github` instructions and skills for how agents work, and executable fixtures where a spec delegates
  details to tests.
- When code and spec disagree, do not make the code "work" with retries, compatibility branches, local heuristics,
  aliases or status exceptions the owning spec does not authorize.
  - Minor mismatch, behavior already specified: fix it in the current task with tests that prove the spec.
  - Major mismatch, a product change, an ownership boundary crossed, or a spec that looks wrong or incomplete:
    stop and ask the Factory Assistant (a clarification, or the human through Input needed when the contract must
    change) with the decision in the user's terms and the real options; material intent changes go to
    the human through a `hitl-decide` contract, or a `hitl-spec` when the human shapes the spec text themselves.
    The owning spec changes, through `afk-spec` or `hitl-spec`, before the
    implementation does for redesigns and new features; an authorized `afk-fix` may specify and prove a narrow
    correction in the same pull request when no product choice is undecided.
- Reviewers treat unaddressed code/spec drift as a finding, not a matter of taste.

## Source Of Truth And Discoverability

- No standalone decision logs: a decision record is a dated input on its issue, and the decision updates the spec,
  instruction, skill, setup guidance or executable check it affects.
- `docs/` holds current product intent and specs. When a document moves, update its references instead of leaving
  redirect stubs.
- Documentation describes the current state only; one-time migration or rollout steps belong to the delivering
  issue or pull request.
- Every spec is reachable from `docs/README.md` through its tree and domain indexes; an index line copies its
  target's H1 as the link label and its summary verbatim.

## Native Work And Planning

- Issues own contracts, acceptance criteria, decision records, hierarchy, blockers, release membership and accepted evidence
  (`splice-github-issues`). No spec is an execution ledger.
- A roadmap, if kept, presents spec authority and candidates by release; it never copies issue status or implies
  delivery. Milestones and past approvals never expand selected work.
