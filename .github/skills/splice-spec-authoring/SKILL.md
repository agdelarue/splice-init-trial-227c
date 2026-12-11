---
name: splice-spec-authoring
description: "Conventions for a repository's constitution, product specs and technical specs: placement, the exact frontmatter, features with proposed/approved/implemented status, requirements with one SHALL sentence and Given/When/Then scenarios, indexes, test markers, the spec check, research folders, and spec-first contracts and proof. Use when authoring or reviewing specs, writing a contract that touches specified behavior, proving delivered requirements, or when code and specs disagree."
---

# Spec Authoring

Read [authority](references/authority.md) for the desired-state and drift rules, and [templates](references/templates.md)
for spec, index and constitution skeletons.

The constitution owns product identity; specs own desired behavior and contracts; issues select delivery and keep
approval, execution and evidence. Research folders and decision records are dated inputs, never authority. Question
a requirement that conflicts with the constitution.

## Placement

- Product specs state observable behavior. **If implementation could change without anything the user observes
  changing, the content is technical:** contracts, data and invariants belong in technical specs.
- Use `docs/product-specs/<domain>/` and `docs/technical-specs/<domain>/`; each tree and each domain has a
  `README.md` index. Overview specs live in `docs/overview-specs/` with its own `README.md` index ([Overview
  Specs](#overview-specs)). The constitution (`docs/constitution.md`) and any roadmap live directly under `docs/`. The docs
  root and the root domain come from `specs` in `.splice/config.json` (`root`, default `docs`; `domain`,
  default the repository name).
- One H1 per document, without `PRD:` or `Spec:` prefixes. No document status line, lifecycle header, coverage
  table, link into code or tests, execution history, provenance or migration narrative.
- Keep specs compact and precise. Link referenced documents on first use; link labels equal the target's H1.

## Exact Frontmatter

Every product spec, technical spec and index has YAML frontmatter with exactly these five keys (overview pages
have their own schema, [Overview Specs](#overview-specs)):

| Key | Value |
|---|---|
| `type` | `product-spec`, `technical-spec` or `index` |
| `domain` | Lowercase kebab-case: the domain directory's name; the root domain for documents directly under `docs/` and the three tree indexes |
| `summary` | One single-line sentence; indexes copy it verbatim |
| `implements` | Distinct product requirement IDs; empty except on technical specs |
| `depends_on` | Distinct repository-relative `.md` paths under `docs/`, existing, not the document itself, no anchor |

Use plain or quoted strings, and inline JSON lists or block lists of strings. No other keys, aliases, tags or
multiline scalars. Indexes and a roadmap use `type: index`; the constitution uses `type: product-spec` with the
root domain. Preserve non-requirement framing prose without inventing requirements.

## Features And Requirements

A feature is a level-two section grouping requirements: the unit one issue delivers. Split a feature too large for
one issue before approving it. Directly below its heading write exactly one status line:

```markdown
## Feature title
Status: proposed
```

| Status | Meaning |
|---|---|
| `proposed` | Draft; not approved intent, not deliverable |
| `approved` | Desired state, not built yet |
| `implemented` | Built; its requirements may stay unproven only while it is unchanged (the spec check's **implemented, unproven** backlog) |

Other level-two sections carry no status and define no requirements. The format follows the OpenSpec style:
requirements with SHALL plus WHEN/THEN-style scenarios, sentences in EARS forms, keywords per RFC 2119.

```markdown
### DOMAIN-1: Outcome

WHEN the event occurs, the system SHALL produce the specified outcome.

#### Scenario: a descriptive name

Given the stated preconditions,
When the event occurs,
Then the specified outcome holds.
```

- Each requirement states **exactly one testable behavior** in exactly one uppercase `SHALL` sentence (`SHALL NOT`
  prohibits). EARS forms: ubiquitous (`The system SHALL ...`), event (`WHEN ..., the system SHALL ...`), state
  (`WHILE ..., the system SHALL ...`), unwanted behavior (`IF ..., THEN the system SHALL ...`), optional feature
  (`WHERE ..., the system SHALL ...`). Compound behaviors become separate requirements.
- At least one uniquely named scenario per requirement, with nonempty Given, When and Then lines in that order.
  Cover failure and preservation cases where they apply. Scenarios never add requirements.
- IDs are `PREFIX-N` (uppercase, hyphenated), unique across the repository, kept forever and never reused.

## Overview Specs

The overview explains the software to a person in prose, diagrams, examples, tables or presentation slides: a third
spec level governed by the same Kinds, lifecycle and spec check.

- An overview page has three required frontmatter keys: `type: overview-spec`, a one-line `summary` and `covers`, the
  repository-relative paths of the product and technical spec documents it describes (those documents never link
  back). Only the optional extra key `marp: true` is allowed, enabling Marp preview for slide decks; other values
  and extra keys are errors, and product specs, technical specs and indexes never allow `marp`.
  No requirement IDs, SHALL sentences, scenarios or feature status lines; its body is freeform.
- The repository's root `README.md` is the overview's brief entry page linking into overview pages, with no spec
  frontmatter: the overview index registers it on one line linking it, followed by `Covers:` and its covered paths
  in backticks.
- Describe how the software works today; label anything not yet built as planned, never as available.
- Detailed specs take precedence: keep each affected spec level consistent in the same pull request, correcting the
  overview where it disagrees with a product or technical spec.
- A spec contract's overview part (in its Boundaries) of `none` excludes new overview material but never waives
  updating or confirming pages already covering a changed product or technical spec; the spec check lists them under
  `overview alignment`.

## Adoption: Touch It, Convert It

Best on a new project; an existing one adopts as it goes. A document under the spec trees, or the root index or
constitution, that lacks the schema is **legacy**: the spec check lists it and never fails it while it is
unchanged, nor its features for missing test markers. A change to a legacy document converts it: frontmatter and
status lines, and every feature the change adds or semantically changes in the requirement format. Structural
conversion keeps existing wording verbatim, legacy `| ID | Requirement |` tables included; relocation,
frontmatter, status lines and link rewrites alone are not semantic edits. Normalizing wording inside a conversion
is fine; an intent change follows the spec-first route below. New specs follow the templates. While
`docs/README.md` is legacy, index coverage is not checked; convert it on adoption so every spec is reachable from it.
Other Markdown under `docs/` is outside the spec system unless its frontmatter declares a `type`.

## Spec-First Contracts And Proof

Specs are the single source of desired behavior. A redesign or new feature goes `afk-spec` → `afk-deliver`, the `afk-spec`
citing its accepted source in References (the human's request, an approved PRD, an accepted research
recommendation); only something undecided goes `hitl-decide` first, unless the human shapes the spec text
themselves in a `hitl-spec`. Each contract declares one Kind with its required criterion (`splice-github-issues`
skill, Kinds):

- `hitl-decide`: the Lead and the human agree a decision record, one comment on the issue (no PR), accepted by a
  `human: @login` criterion. It states desired behavior, what not how; it is an input, not a spec.
- `hitl-spec`: the Lead edits the specs as the human directs in its chat, the human's direction being the source
  (no prior `hitl-decide`); it changes only the specs root and the root README overview entry, within the area its
  contract states. New features, and changed features that were not `implemented`, are `approved` unless the human
  marks them `proposed`; a changed `implemented` feature follows its review verdict (below). A required `human: @login` criterion accepts the final spec diff on
  the proven head.
- `afk-spec`: changes only the specs root and the root README overview entry, from the accepted source (or code truth) named in References; authored
  or changed features are `proposed` or `approved`, except a changed `implemented` feature, which follows its review
  verdict (below). A required `agentic:` criterion judges that the spec matches
  that source; the content was decided there.
- `afk-deliver`: a required `hard: spec-conformance` criterion names requirement IDs approved or implemented on the
  default branch; the delivered features end `implemented`. Or its criterion states that no specified behavior
  changes: then no spec text or spec-marked test changes beyond structure-only conversion (headings, status lines,
  frontmatter) and rewording features that stay `implemented` on a `mirrors` verdict. Never a waiver for a behavior
  change.
  When drafting or reviewing an `afk-deliver` contract naming requirement IDs, include each delivered feature's
  approved-to-implemented status-line change in scope and keep requirement and scenario wording changes outside the
  default scope.
- `afk-fix`: a narrow fix or small behavior correction with no undecided product choice may add its missing
  requirements and prove them in the same PR. At proof the Lead names restored or added requirement IDs, each
  mapped through every named scenario to a passing spec-marked test added or changed by the fix, or
  `"no-behavior-change"` for a fix of tests, CI or tooling, which may reword features that stay `implemented` on a
  `mirrors` verdict and nothing more. A spec found wrong or missing goes to the Assistant
  as a clarification only when existing authority can settle it; a human-only choice, including conflicting Decided
  points or an expanded contract, goes straight to the Lead's direct-human sequence without asking the Assistant first; the
  Assistant amends the contract to cover the spec fix, made in the same PR (a `hitl-decide` first only when
  undecided).
- `afk-research`: one new folder under the research root; never a spec change, never a choice between options.
- Proof maps **every requirement → named scenario → passing test**. Static markers are a floor, not proof: record
  the passing scenario runs.
- A changed implemented feature's status is decided per feature by an independent read-only review, in every Kind:
  the spec check lists under `changed implemented features` each feature `implemented` on the base whose text the
  change alters, and proof needs a verdict for each comparing its new text with the code and its marked tests.
  `mirrors`: the text still mirrors the code, and the feature may stay `implemented`, its tests untouched.
  `differs`: it describes different behavior, and the feature must not be `implemented` (`approved`, its code
  following in a delivery). Nothing declares a rewording, and nobody asks the human; an `implemented` feature still
  needs a passing marked test for every requirement.
- Before changing an implemented feature whose requirements are unproven, verify it against code and tests; a
  disagreement goes to the Assistant as a clarification only when existing authority can settle it (a needed intent
  change goes straight to the human through the Lead's Input needed). A spec defect is never fixed on the Lead's own authority: it is fixed in the same PR once the
  Assistant's amended contract covers it.
  Resolve or explicitly record drift in the touched area: unaddressed drift blocks completion.

## Research Folders

One folder per piece of research: `research/<date>-<slug>/` (report, mock variants, prototype, measurements,
benchmark, deck). The root `research/README.md`, seeded by setup, states the rules: folders are dated and not
authority; never edited, discardable only as a whole folder (an unchanged move is allowed); read only when a contract names the folder;
nothing loose directly in `research/` except `README.md` (loose files already in an older repository are
tolerated; no new ones). The root comes from `"research": "research"` in `.splice/config.json`; `null` turns
the rules off. Research-only PRs select the `docs` CI area. The spec check enforces these rules.

## Test Markers And The Spec Check

- Python: `@pytest.mark.spec("DOMAIN-1", "DOMAIN-2")` with literal IDs on test functions or classes (a class mark
  covers its methods). Register the `spec` marker in the pytest configuration.
- JavaScript and TypeScript: a literal `[spec:DOMAIN-1]` in the `it`/`test`/`describe` title; repeat the token for
  several IDs. Comments, fixtures and strings are not markers.
- Mark real tests that exercise the named scenario. Proposed and approved features need no tests yet; conversion
  never fabricates tests or proof.
- `python3 .github/skills/splice-cli/scripts/splice.py specs` checks schema, statuses, requirement and scenario form, ID
  uniqueness, `implements` and `depends_on` targets, links, index coverage and diff-sensitive conformance against
  `origin/<default branch>`, and prints counts, the **implemented, unproven** backlog and legacy documents. CI runs
  it as the `specs` suite. Add `--contract FILE` (the issue body) to also check the change against the contract's
  Kind; a Lead's proof includes that run.
