# Bounded Continue tasks

Conductor uses the existing serialized bot row and coding queue. A user starts
one selected task with a goal, workspace, completion description, 1–16 declared
chunks in dependency order, fixed machine submissions, and time/token/chunk
budgets. Continue starts on for that task only. A selected task must complete or
be explicitly stopped before another task can replace it.

Owner endpoints are `POST continue-tasks`, `POST continue-control`, and
`GET continue-tasks/{run_id}` under the existing bot route. The enrolled machine
uses `machine/continue-state`, `machine/continue-advance` and
`machine/continue-record`. Owner and current machine registration/assignment
checks are unchanged. State changes commit under the bot row lock. The advance
request includes the current revision and an explicitly declared ready chunk;
Conductor selects that chunk, and Plane independently checks its dependencies.

The initial execution contract is a bounded model turn through the existing
machine ingress and AIuditor path. The relevant response check is one nonempty,
bounded text answer; output is hashed, not interpreted as executable commands.
Goals and completion descriptions provide context; they do not add new tools or
replace that typed response check. Tool-expanding plans are outside this slice.

Budgets reserve UTF-8 prompt bytes plus the maximum output tokens before each
chunk, which conservatively bounds these turns without assuming provider cost.
Time limits cap the machine operation deadline. Each chunk has one execution
attempt: uncertain delivery never retries, and missing check results require
input. No baseline suites or review requests are scheduled by this loop.

States are running, completed, needs-input, external-blocker, limit and paused.
Continue-off allows the already-selected chunk to finish and prevents the next
selection. Pause/stop requests cancellation and retains uncertain in-flight
state. Neither reconnect nor worker restart clears pause. An interrupted task
between completed chunks can continue from the persisted result; a delivered
chunk becomes unknown on connection loss and stops the task. An owner can stop
such a task explicitly and create a new scoped task, never replay the old one.

Default bot status/list views omit the plan and Continue internals. The scoped
Continue status returns IDs, dependencies, counters, revision and hashed check
results, not prompt bodies. Up to 32 task records are retained on the bot row.
No second queue, model-selected backlog, automatic replacement or release action
is introduced. Unit and owner-contract checks cover transitions and consumers.
