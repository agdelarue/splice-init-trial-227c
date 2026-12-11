# Templates

## Product spec

```markdown
---
type: product-spec
domain: example-domain
summary: "One sentence describing the observable behavior."
implements: []
depends_on: []
---

# Feature area

## Purpose

The user need and the area's boundaries.

## Feature name
Status: proposed

### DOMAIN-1: Observable outcome

WHEN the user requests the action, the system SHALL present the observable outcome.

#### Scenario: successful action

Given the stated preconditions,
When the user requests the action,
Then the observable outcome is presented.

#### Scenario: rejected action

Given a precondition that does not hold,
When the user requests the action,
Then the system explains why and changes nothing.
```

## Technical spec

The same structure with `type: technical-spec`, a contract-oriented summary, the product requirement IDs it
realizes in `implements`, the product specs it depends on in `depends_on`, and technical invariants as
requirements:

```markdown
---
type: technical-spec
domain: example-domain
summary: "One sentence describing the contract or invariant."
implements: ["DOMAIN-1"]
depends_on: ["docs/product-specs/example-domain/feature-area.md"]
---
```

## Index

Indexes use `type: index`, empty `implements`, and one line per direct child document or domain index, the label
being the target's exact H1 and the text its exact summary:

```markdown
- [{Exact target H1}]({relative path}.md): {Exact target summary}
```

Domain indexes may also cover deeper directories of the same domain.

## Overview page

A freeform page under `docs/overview-specs/`: prose, diagrams, tables or slides, with no requirements or status
lines. Its index line copies its summary like any other entry.

```markdown
---
type: overview-spec
summary: "One sentence describing what the page explains."
covers: ["docs/product-specs/example-domain/feature-area.md", "docs/technical-specs/example-domain/contract.md"]
---

# How the feature area works
```

The overview index (`docs/overview-specs/README.md`, `type: index`) registers the repository's root `README.md`, the
entry page, on one line: a link to it, then `Covers:` and its covered paths in backticks.

```markdown
- [{Root README H1}]({relative path to the root README.md}): The repository's entry page. Covers: `docs/product-specs/example-domain/feature-area.md`.
```

## Constitution

`docs/constitution.md` has `type: product-spec`, the root domain and no requirements. The human owns its content:
a `hitl-decide` contract records it, and an `afk-spec` contract writes it and adds it to `docs/README.md`.

```markdown
---
type: product-spec
domain: root-domain
summary: "What the product is, who it serves and the principles that guide its decisions."
implements: []
depends_on: []
---

# <Product> constitution

## What <Product> is
## Who it serves
## Core beliefs
## Guiding principles

| Principle | Means | Does not mean |
|---|---|---|

## Non-goals
## Living document

How and by whom this document changes.
```

## Decision record

A `hitl-decide` Lead posts it as one comment on its issue; it is never edited, and a newer record supersedes it.
It is an input to an `afk-spec` contract, never authority itself.

```markdown
## Decision record: <topic>

**Goal:** <what this decides, and why it matters>

**Decisions**
1. <desired behavior, what not how>. Reason: <why>
2. ...

**Rejected options**
- <option>: <reason>

**Not decided:** <what stays open, or "nothing">

**Facts relied on:** <cited facts, research folders included>

**Specs affected:** <spec paths and features>

**Supersedes:** <earlier decision record links, or "none">
```
