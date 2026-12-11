# Lead Runtime

- `start` fast-forwards a clean, unbound fresh worktree when its HEAD is an ancestor of the current remote default
  branch, then proceeds. It refuses dirty worktrees, branches with their own commits, or branches bound to an issue.
- `status` fetches the remote comparison commit locally without moving HEAD or changing delivery state.
- `general-purpose` sub-agents inherit your model; `explore` and `task` sub-agents don't, so pass them your model or
  do the work yourself.
- Credentials, real data and host capacity are not isolated between parallel Leads.
- A watcher or observer finishing is not permission to resume a paused delivery; only the recorded answer is.

## Unavailable question forms

If the form is unavailable or auto-answered by the host (including "The user is not available" in Autopilot or
auto-reply mode), that result is not a human answer: post the full question and its real options visibly in this
Lead chat, explain the host limitation and ask the human to use interactive mode with auto-reply disabled to answer.
Then stay in Input needed and end the turn without choosing, recording an answer or resuming.
Never claim a blocking form or input-needed badge that the host did not leave open.
Never say a question is open or pending unless the host shows it waiting for the human's input.

While waiting on the human, end every turn, including agent-started turns, with the question addressed to the human
as "you", never a report to the Assistant.
