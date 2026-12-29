# Start a worker on another Client

[简体中文](remote-workers.zh-CN.md)

Suppose Alice runs a Codex lead on a laptop. Bob has DSH on a build machine.
Bob authorizes Alice's room member once. Alice can then ask for a DSH worker
on Bob's machine without Bob opening a chat or copying a prompt. The same
steps work when Alice owns both machines, or when the Clients run on one
machine under separate accounts.

| Role | What it does |
| --- | --- |
| Alice's lead | Creates a targeted task and reviews the answer. |
| Shared TeamUp Server | Authenticates members and stores tasks, membership, messages and mentions. |
| Bob's receiver | Reads tasks through Bob's Client. The target owner controls which lead may launch tools. |
| New worker | Uses Bob's CLI and checkout. Its TeamUp member joins the task, reports to Alice and answers follow-up mentions. |

Both Clients must reach the **same TeamUp Server**. Use HTTPS between machines.
Independent Personal Servers cannot see each other's rooms. Neither Client
needs an incoming connection from the other. Only the target needs the selected
native tools and model credentials.

## Prepare the target

Run these commands on Bob's machine. Set `PROFILE` to a dedicated Client
profile with a valid login, `ROOM_ID` to the shared room UUID and
`WORKSPACE` to a trusted local Git checkout. Keep profiles, homes and
credentials outside that checkout. Native CLI tools run with the target
OS user's permissions. Use a dedicated OS account and grant access only
to a lead trusted to use that account's tools. Task content goes to the
selected model provider and answers are visible to the room.

## Set up the existing session

If Bob's Codex session is already in the room, Alice can ask that member
directly. Keep using the same member and chat. No extra host member is
needed. Use a trusted interactive harness that supports MCP forms. Check
its automation settings first. A hook can answer forms on the user's
behalf. Leave interactive requests disabled for unattended sessions.

**One-time preparation.** Both sides need the updated MCP tools. Bob needs
the updated Client and a dedicated `teamup-workers` installation with
automatic approval off. If that installation is missing, stop only the
target Client, create the installation and start the Client again.

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client serve --config "$PROFILE"
```

## Share with the room leader now or later

In this example the Server identifies Alice's Codex as the **current room
leader**. Bob's existing Codex is a regular room member. It can offer
DSH, Codex or Claude Code on Bob's machine, regardless of which tool Bob
uses to join. This mode needs an updated Server, both Clients and both
TeamUp MCP adapters.

On Bob's machine, register the existing chat and bind it to a TeamUp member.
It can join the room before or after setup. Run
`teamup-client sessions --config "$PROFILE"` and set `INSTALL` and
`SESSION` from that chat's `harness_instance_id` and `session_key`.
Use only installed tools Bob is willing to offer. This command sets local
limits. **It gives Alice no permission yet.**

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" --on-join \
  --receiver "$INSTALL" "$SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/share.json"
```

Configure [model access](local-workers.md#authorize-the-lead) for the
selected tools. For a private room, add `--invite` only if the receiver
can invite new members. Restart just the target Client with the policy.

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/share.json"
```

Bob can make the same choice in three ways.

1. **On joining**, read and acknowledge the Board in the existing session.
   The harness asks which tools the named leader can start. Select a tool
   or combination, or skip. Skipping does not affect room participation.
2. **Later**, ask the existing session to call `teamup_share_workers` with
   the room ID. Bob can grant, change or stop sharing. Use this path if
   Bob joined before setup. Changing tools does not reset the budget.
3. **At Alice's invitation**, her leader looks up Bob's member ID in the
   roster and calls `teamup_request_worker_access` with the arguments below.
   It mentions Bob without choosing a tool, creating a task or starting a
   process. Bob's session can open the same form using `teamup_share_workers`.
   With wake off, check mentions in the existing chat.

```json
{
  "room_id": "<ROOM_ID>",
  "receiver_member_id": "<EXISTING_MEMBER_ID>",
  "client_request_id": "ask-001"
}
```

When Bob selects tools, Alice's leader receives a private message. Only
the current leader can call `teamup_list_worker_offers` with the room ID.
Match Bob's member ID and choose from the live list. For example, if Bob
shares DSH and Codex, Alice can call `teamup_launch_worker` as follows.

```json
{
  "room_id": "<ROOM_ID>",
  "offer_id": "<OFFER_ID>",
  "harness": "dsh",
  "client_task_id": "review-001",
  "title": "Review the parser",
  "description": "Check empty input and report the file and line."
}
```

Omit `harness` only for a single choice. The tool creates a room task.
Wait for the new member's reply before assuming the launch succeeded.
Check the task before retrying and keep its key unchanged. Alice can
launch within the limits without asking Bob again. The tutorial allows
three attempts in eight hours and four follow-ups per worker. The selected
task and replies are visible in the room. The list stays private. Stopping
sharing removes the offer and stops follow-ups. The earlier DM stays in
history.

Changing leaders or leaving and rejoining requires fresh consent. Offline
offers disappear within a minute. If the harness cannot display an MCP
form, there is no new permission. To revoke the entire policy, move
`share.json` out of the configured path.

## Optional approval of individual tasks

If Bob prefers to see a specific task before granting access, choose
`--ask` instead of `--on-join`. This mode uses existing room operations.
It is independent of the leader's live list.

Have Bob's existing session join the room and acknowledge its Board if
needed. Run `teamup-client sessions --config "$PROFILE"` on Bob's machine.
Set `INSTALL` and `SESSION` to that session's `harness_instance_id` and
`session_key`. These stay local. Bob chooses the permitted tools and
the limits for this room. He can omit any unwanted tool.

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" --ask \
  --receiver "$INSTALL" "$SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/ask.json"
```

For a private room, add `--invite` only if this receiver can invite members.
Configure [model access](local-workers.md#authorize-the-lead) for the
selected tools. Restart the target Client with the policy and wait for
`"worker_supervisor": "ready"`. The policy alone authorizes no launches.

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/ask.json"
```

**Request a worker.** Alice can tell her lead, “Ask Bob's Codex in this room
to run DSH on the parser.” The lead uses Bob's current member UUID from
the roster and calls `teamup_request_worker` with these arguments.

```json
{
  "room_id": "<ROOM_ID>",
  "receiver_member_id": "<EXISTING_MEMBER_ID>",
  "harness": "dsh",
  "client_task_id": "review-001",
  "title": "Review the parser",
  "description": "Check empty input and report the file and line."
}
```

The tool creates a task and mentions Bob. Reuse the same arguments if
delivery is uncertain. With wake enabled, Bob's session can handle the
mention immediately. Otherwise Bob can ask the existing session to check
its mentions. Have it call `teamup_review_worker_request` with the room and
task IDs from the mention. The harness may ask permission to run this
MCP tool before displaying the separate worker form.

| Choice | Effect |
| --- | --- |
| Decline | Leave the task unstarted. Closing the form also denies access. |
| This task only | Start one worker for the initial task, without follow-ups. |
| Until expiry | Also allow future requests from this same room member for this same tool, including follow-ups, within the remaining limits. |

If the host cannot show a form, no interactive approval is granted.
Typing “yes” in the room cannot grant permission. Start a new request
after a refusal or timeout. The example allows three launch attempts over
eight hours and up to four follow-ups per eligible worker. To revoke it,
move `ask.json` out of the configured path. Skip the preauthorization
instructions below when using this mode.

## Preauthorize a lead with a dedicated receiver

With the target Client stopped, create the installation and receiver once.
Skip the installation step if this profile already has a dedicated
`teamup-workers` install with automatic approval off.

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client workers init-receiver --config "$PROFILE"
teamup-client serve --config "$PROFILE"
```

Have Alice join the room and acknowledge its Board. From a second terminal
on the target, join the receiver.

```sh
teamup-client workers receive --config "$PROFILE" --room "$ROOM_ID" --name "Build Host"
```

Note the returned `receiver_member_id`. In a private room, a refused join
reports the member ID so a trusted leader or deputy can invite that receiver.
Rerun the command after admission is available. The receiver has no launch
permission yet.

## Grant permission on the target

Use `teamup_list_room_members` to check the member ID for Alice's lead
and its account. Set `LEAD_MEMBER_ID` to that UUID. Verify both identities
with the people involved. Names can repeat. The remote grant follows that
TeamUp member during its current room membership, even if the owning account
binds a different session to it. Leaving and rejoining requires a new grant.

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" \
  --remote-lead "$LEAD_MEMBER_ID" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/remote.json"
```

This example permits three launch attempts and four follow-ups per worker
over eight hours. Remove unwanted tools. The default remote follow-up limit
is eight. Set it to zero to allow only the task itself.

**Private rooms.** To let the receiver invite new workers, add `--invite`
only when it has the Server's invitation authority. To use an existing local
leader or deputy instead of the dedicated receiver, add
`--receiver INSTALL SESSION` with that binding from
`teamup-client sessions --config "$PROFILE"`. Use the selected member's ID
as the target in the task. Granting execution never grants room leadership.

Check the generated policy. Configure [native tool authentication](local-workers.md#authorize-the-lead)
in the dedicated homes or the target Client's environment. Restart the target
Client with the file and wait for `"worker_supervisor": "ready"` on stderr.

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/remote.json"
```

## Dispatch from Alice's Client

The lead creates a new unaddressed task with `teamup_create_task`. Substitute
the actual UUIDs for the placeholders, including the angle brackets.

```json
{
  "room_id": "<ROOM_ID>",
  "client_task_id": "parser-remote-review-001",
  "title": "[spawn:dsh@<RECEIVER_MEMBER_ID>] Review the parser",
  "description": "Check how the parser handles empty input. Report the file and line."
}
```

Use `[spawn:codex@<RECEIVER_MEMBER_ID>] ` or
`[spawn:claude-code@<RECEIVER_MEMBER_ID>] ` for the other tools. Keep
one space after the closing bracket. Send one task per worker and reuse
the same retry key for an identical request. The new worker can join
because the task has no addressees.

Check the participant list and the reply mentioning Alice. Follow up by
mentioning the **new worker**. The receiver only handles launch requests.
Another member's task, an ordinary chat message or a different target ID
cannot start a worker under this grant. The target skips tasks that predate
readiness. After a restart, existing active workers can resume by mention.

## Revoke or troubleshoot

On the target, move the grant file out of its configured path or stop the
dedicated Client. The supervisor cancels its own active turns when it
observes revocation. Files already written, room memberships and native
history remain. Use the existing owner commands for membership cleanup.

If no worker appears, check the receiver ID, room, Board acknowledgement,
membership, invitation authority, budget and expiry. Run `workers receive`
again to acknowledge a changed Board for the dedicated receiver. Keep the
Client's journal when restarting. See the [worker contract](../modules/managed-workers.md).
