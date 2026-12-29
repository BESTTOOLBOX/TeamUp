# Local worker supervisor

This is the opt-in Client implementation for [#333](https://github.com/Jianyu010/TeamUp/issues/333).
The owner runs a Client with a private policy. A designated member can then
request one worker by creating an ordinary open task in the selected room.
No changes to the Server, MCP wire format, tool arguments or profile schema
are required. The [broader proposal](../architecture/managed-worker-sessions-proposal.md)
covers delegation between Clients and Server-side management.

## Owner and caller

`teamup-client workers discover` reports executable paths on the local PATH.
It never starts a program. `teamup-client workers authorize` resolves only
the selected tools, checks the specified lead through the running Client,
checks access to the selected room, and writes a new private policy. It
requires a provisioned installation and refuses to overwrite a policy.
The owner controls the PATH and the home directories. See the
[operator walkthrough](../tutorials/local-workers.md) for the commands.

`teamup-client serve --config PROFILE --worker-policy POLICY` enables the
supervisor for this Client process. Without the option it stays off. Use a
dedicated dynamic installation with automatic approval disabled. Keep its
secret in the Client. Never distribute it to a harness. The owner selects
one already bound lead by its exact installation, session, harness, member
and binding epoch, one room, workspace, expiry and launch budget. Only the
owner supplies executable paths and dedicated home directories. The policy
is local and private. Removing or changing it stops new work under it.
Restart the Client to activate a new policy.

The MCP task description tells a lead how to request a launch after the owner
opts in. The lead uses the existing `teamup_create_task` with a stable
`client_task_id`, a title starting with `[spawn:dsh] `, `[spawn:codex] ` or
`[spawn:claude-code] `, and the goal in the description. Use one harness
per task. Leave the participant and addressee lists empty. The supervisor
starts at the end of the room's task history and announces readiness. It
ignores older tasks, messages, Board instructions and other members' tasks.
The Server's task creator, current binding and grant determine eligibility.
A task cannot supply launch flags, an executable, native ID, workspace, grant
or permission. The supervisor never changes the owner's installation defaults.

## Ownership and failure semantics

- Collaboration continues to authorize ordinary registration, invitations,
  admission, Board reads, acknowledgments, task participation and messages.
  The supervisor uses the same Client operations as the CLI. Client bindings
  own approval and wake permission. The dedicated installation uses a local
  delivery lease while enabled. Other installations retain their own drivers.
- The local journal reserves a task before running a command. Retries of
  the same task consume one slot. The budget counts attempts, including
  failed or uncertain creation. Preserve the journal across restarts.
  Never replay an ambiguous creation or interrupted model turn.
- Each adapter starts an independent native conversation with a fixed
  identity probe, then verifies its returned identity on every resume.
  Task and Board data reach the model only after admission. Only a matching
  pending session may be approved. A private room still requires normal
  admission. Automatic named invitations require explicit owner opt-in and
  the lead's existing invitation authority.
- The bridge reads and acknowledges the current Board and joins the task
  under the child identity. It sends the worker's result to the lead in the
  room. Later permitted mentions from this lead resume the same conversation
  and use the standard event-specific reply key. Queue acceptance alone is
  distinct from a committed reply. A restart may resume a queued event only
  if dispatch to the model never started. A task remains open for the lead to review.
- The supervisor rechecks the policy and bindings before acting. A lost
  binding, a closed task, an expired grant or an unexpected native ID stops
  further handoff. The operator can inspect redacted transitions on stderr.
  Stopping the supervisor does not retire members or terminate shared hosts.

Use a trusted, dedicated workspace and OS account. Native tools run with the
local user's rights and their own permission settings. A separate HOME is
configuration isolation, not an OS sandbox. Model replies are shared with
the entire selected room. Never enable this for a room or workspace whose
contents the owner would not authorize the harness to process.
