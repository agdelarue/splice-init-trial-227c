### Goal

Restore a green full CI run on `{default_branch}`. Full CI run [{run_id}]({run_url}) (attempt {attempt}) failed on `{default_branch}` commit `{head}`. {baseline} Identify the cause, then revert or fix it so the failing tests pass again.

**Failed jobs and tests:**
{failures}

**Candidate commits** (first-parent commits in the range and the suites their diffs select):
{candidates}

### Kind

afk-fix

### Boundaries

**Decided:**
- {revert_rule}
- Never weaken, skip or quarantine a failing test without a recorded root cause.
- The fix restores existing specified behavior or repairs tests, CI or tooling; a behavior change, or a spec found wrong or missing, goes to the Factory Assistant as a clarification while Working, and to the human through Input needed when the fix needs changed intent or an expanded boundary.
- A proven infrastructure or flaky cause that needs no repository change leaves no goal reachable within this contract: send the Factory Assistant the evidence and ask the human through Input needed (`cannot-converge`); on their recorded answer the Factory Assistant closes the issue.
- Follow-up, not a criterion of this issue: the Factory Assistant checks the next automatic full run on `{default_branch}` after this issue closes. A green run tags a preview; another failure is reported on the open `{label}` issue as usual.

**In scope:**
- Diagnose the failed jobs from the linked run's logs and artifacts; rerun its failed jobs or dispatch a targeted full run to separate infrastructure faults, flaky tests and regressions.
- Reproduce the failure locally with the failing tests only and bisect over the candidate commits.
- Deliver a revert of the culprit commit or a fix-forward through a normal pull request and the required CI gate.

**Out of scope:** unrelated changes; editing, reopening or closing the culprit's issue (report it to the Factory Assistant); changing the full CI workflows, preview tags or releases; removing released or approved behavior; product or architecture decisions.

### Acceptance criteria

| AC | Criterion | Judged by | Evidence |
|---|---|---|---|
| AC-1 | The cause is classified as regression, flaky test or infrastructure from run {run_id} logs and artifacts, candidate commits and local bisection; a regression names its culprit commit and pull request | agentic: independent review of the diagnosis | Diagnosis with the reproducing command and its output |
| AC-2 | A regression test that fails before the fix and passes after: the tests that failed in run {run_id} fail on `{head}` and pass on the fix head (a revert of the culprit or a fix-forward); the proof names the restored requirement IDs, or `no-behavior-change` for a fix of tests, CI or tooling | hard: the previously failing tests, run locally | Test commands and output |
| AC-3 | The classification, culprit, fix head and local test results are recorded on the pull request | agentic: review of the pull request body | Pull request body |

### References

- Failed full run: {run_url} (attempt {attempt}).
- Tested commit: `{head}`; range: {range}.
- One open `{label}` issue at a time: later full-run failures are comments on this issue.
- While the two most recent automatic full runs have both failed since this issue was filed, ordinary merges are frozen.
- No blocker.
{execution_profile}
