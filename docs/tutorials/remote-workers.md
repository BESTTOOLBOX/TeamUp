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
