# Personal Server (#574)

A personal Server is a TeamUp Server for one OS user on one computer. TeamUp starts it, finds it again after a restart, and signs that user in without a password. This page is the contract for its lifecycle, storage, local proof and limits.

| Part | Status |
| --- | --- |
| Server mode, local owner account, proof routes | Specified here, not yet implemented |
| Client profile kind `personal`, Server lease, sign-in without a password | Specified here, not yet implemented |
| First-run choice, Server inside the desktop packages, updates | Specified here, not yet implemented |

macOS, Linux and WSL are supported. Native Windows is not: every entry point refuses there and names the reason. Its Server storage rules are still open ([#492](server-backup.md#windows-host-492)).

## What is proven, and what is not

The proof is that **the calling process runs as the OS user who owns the Server's data directory**. It is checked in both directions. It does not prove which person sits at the computer. Any process of that OS user has the personal identity. This is the same trust unit as the [local Client's owner-only socket](mcp-client-v1.md).

An address proves nothing. No rule on this page looks at a loopback address, and a personal Server has none. A profile with a loopback `server_url` is a shared profile: it uses the [account sign-in](account-login-v1.md) and never touches a personal data directory.

## Owners

| State | Owner | Others use |
| --- | --- | --- |
| Data directory: lock, key, socket | `teamup_server.personal` | The command line and the files listed under [Storage](#storage) |
| Local owner account, its grants and sessions | Collaboration | `ensure_local_owner`, `has_local_owner`, `open_local_owner_session` |
| Proof on the Server side | `teamup_server.personal` | The two routes under [Local proof](#local-proof) |
| Proof on the Client side, and the running Server's lease | `teamup_client._personal` | One public object for the Client's composition root |
| Which data directory a profile names | `teamup_client._config` | `ClientConfig.personal_server` |

## Server mode

```text
teamup-server personal --data-dir PATH [--stop-with-stdin]
```

`PATH` is absolute. The mode has no other option. In particular it accepts no `--host`, `--port`, `--tls-cert`, `--tls-key` or `--db`. It opens no TCP listener. It refuses to start while `TEAMUP_ENROLLMENT_KEYS` holds a key, and it ignores `TEAMUP_SERVER_UPDATE_SOCKET`.

With `--stop-with-stdin` the Server stops in the ordinary way when its standard input reaches the end. The process that started it holds the other end of that pipe, so the Server also stops when that process is killed.

The Server starts in this order. The first step that fails ends the start.

1. Refuse native Windows, a set enrollment key, and a path that is not absolute.
2. Create the data directory with mode `0700` if it is missing. Resolve it. Refuse it unless it is a directory of this OS user that gives no access to others, and unless every directory above it belongs to this user or root and cannot be written by others (a sticky directory such as `/tmp` is accepted). Refuse a path whose socket would be too long for the system.
3. Take the lock. If another process holds it, exit with status 3 and change nothing. So two starts at once give one Server.
4. Read the key, or create it. See [The key](#the-key).
5. Open the database and make sure that it is a personal one. See [Local owner](#local-owner).
6. Remove a socket that an ended Server left, bind a new one with mode `0600`, and serve.

| Exit status | Meaning |
| --- | --- |
| 0, or the stop signal | Stopped in the ordinary way |
| 2 | Refused. Standard error names the reason, and no secret |
| 3 | Another personal Server holds this data directory |
| 5 | The storage was not released, as for [every Server](server-backup.md#windows-host-492) |

A stop closes the listener, ends the event streams, closes the storage and removes the socket. After a crash the lock is free, because the operating system releases it, and step 6 removes the old socket. Committed data is kept as for any Server.

## Storage

The data directory holds everything that belongs to the personal Server:

| File | Content | Mode |
| --- | --- | --- |
| `teamup.db` and its SQLite sidecars | The ordinary Server database | `0600` |
| `owner.key` | The key of the local proof | `0600` |
| `server.sock` | The only listener | `0600` |
| `server.lock` | The lock that a running Server holds. Its presence says nothing | `0600` |

The desktop uses `~/.local/share/teamup/personal`. Deleting the directory deletes the personal Server with its rooms and history.

### The key

`owner.key` holds 32 random bytes as 43 characters of unpadded base64url. The Server writes it to a temporary file first and publishes it by exclusive creation, so a reader never sees a part of it. The Server refuses a key file that is a link, belongs to someone else, is open to others or has another form. It never replaces such a file.

A missing key is created, also beside an existing database. That gives nobody new access: whoever can create the file there can already read the database. To replace a key, stop the Server, delete the file and start again. Members, rooms and history stay.

**What a stolen key grants.** Sessions for the local owner on this one Server, and only to a process that can also open its socket. It grants nothing on any other Server, because the key is never sent. Leave `owner.key` out of [backups](server-backup.md#take-a-snapshot): a restored database gets a new one.

## Local owner

The local owner is an ordinary account named `owner`. It owns members, rooms and history like any account. Agents register and act with the normal account and member tokens, and every authorization check stays the same.

`Collaboration.ensure_local_owner()` returns `{"owner_id", "username"}`. In one write transaction it returns the recorded local owner, or creates it when the database holds no account, no room, no member and no trace of a removed account. Otherwise it raises `personal_database_required` and changes nothing. The record is a table that only this operation creates, so the database of a shared Server does not change.

The account has three differences:

- **No password.** Its password digest is empty. `POST /v1/auth/login` answers 401 `unauthorized` for it, exactly as for an unknown name. Changing or resetting its password answers 409 `conflict`, on every route and on the command line.
- **It cannot be disabled.** The attempt answers `conflict`. Nobody could sign in afterwards.
- **Operator rights on this Server only.** It holds `console_read`, account administration, `maintenance_read` and `logs_read`. It has no Server deployment grant, because the desktop package updates this Server.

**A personal Server stays personal.** `teamup-server --db` refuses a database that has a local owner and exits with status 2. The personal mode refuses every database that it did not create. To work on a shared Server, add a profile for that Server.

## Local proof

The transport comes first. The Server accepts a connection only on the socket in the owner-only directory, and closes it unread unless the kernel reports the same effective user ID for the peer. The Client makes the same checks on its side.

The routes below exist only in the personal mode. Every other Server answers 404. Nonces and proofs are 32 bytes as 43 characters of unpadded base64url.

| Route | Request | Answer |
| --- | --- | --- |
| `POST /v1/personal/challenge` | `{"client_nonce"}` | 200 `{"server_nonce","server_proof"}` |
| `POST /v1/personal/session` | `{"client_nonce","server_nonce","client_proof","access_token"?}` | 200 `{"access_token","expires_at"}` |

```text
server_proof = HMAC-SHA256(key, "teamup-personal-server-v1" 0x00 client_nonce 0x00 server_nonce)
client_proof = HMAC-SHA256(key, "teamup-personal-client-v1" 0x00 client_nonce 0x00 server_nonce)
```

The nonces enter the message in their encoded form. The labels differ, so an answer in one direction is no answer in the other.

1. The Client sends a fresh nonce. This is the only thing that an unproven listener receives.
2. The Server answers with its own nonce and its proof. The Client compares in constant time. If the answer is not exactly right, the Client sends nothing more.
3. The Client sends its proof. Only now may it send a saved account token.

A server nonce works once, for 30 seconds, and only with the client nonce it was issued for. The Server keeps at most 64 and drops the oldest. A wrong, used, expired or unknown value answers 401 `unauthorized`, without saying which. A malformed body answers 422 `invalid_request`. Every answer has `Cache-Control: no-store`. Nonces, proofs and tokens are never logged.

### Sessions

`Collaboration.open_local_owner_session(token)` issues an enrollment session of the ordinary eight hours. If `token` is a session of the local owner that was not revoked, the operation keeps that token and moves its deadline, even when the deadline has passed. So a computer that slept for a night keeps its account token, and the key of the [owner's IPC credential](mcp-client-v1.md) derived from it. Any other `token` gets a new session and learns nothing about the old one.

This does not widen what a token can do. A token alone still expires; only the holder of the key can move its deadline.

### Requests from a browser

A web page cannot open a Unix socket. As a second line, the personal Server answers 403 `forbidden` to every request that carries an `Origin` header, and to every request whose `Host` is not exactly `localhost`. The refusal comes before routing and before any credential is read.

## Client profile

```json
{
  "personal_server": "/Users/alex/.local/share/teamup/personal",
  "socket_path": "/Users/alex/.config/teamup/.teamup-0123456789abcdef/client.sock",
  "bindings": []
}
```

`personal_server` is the absolute path of a data directory, and it is what makes a profile personal. It excludes `server_url`, `server_socket`, `managed_ssh`, `ca_file` and `enrollment_key`; a profile with both is refused. `account_token` holds the current session as for other profiles. A Client that predates the field refuses the profile.

The Client looks for the Server only in that directory. It reads `owner.key` only for a profile of this kind. `teamup-client login` refuses a personal profile, because there is no password to enter.

### Lease

A Client that serves a personal profile keeps its Server running:

1. It starts the `teamup-server` command installed beside its own Python, with `--stop-with-stdin`. If the command is missing, it can still use a Server that already runs.
2. If that process exits with status 3, another process runs the Server, and the Client uses that one.
3. It waits for the socket, checks its owner and mode, and runs the proof. Then the transport is ready.
4. It remembers which socket file was proven. Before each request it checks that the path still names that file. If the file changed or the Server went away, the transport is closed until a new proof succeeds, and the Client starts at step 1 again. The wait between attempts grows from half a second to 30 seconds.

So no account token and no member token reaches a listener that has not proven itself.

When the Client stops, it closes the pipe and waits for its Server to end. The Client keeps running after the desktop window closes, and so does the Server. If two Clients use one data directory and the one that started the Server stops, the other starts it again.

One-shot commands such as `teamup-client members` never start a Server. They run the proof and then their request.

### Sign-in

The Client opens the local session before it serves the Console or agents, and saves the token in the profile. The Console opens ready: it never shows a sign-in form for a personal profile, and `POST /api/login` has nothing to sign in. While the Client runs, it moves the session's deadline when less than an hour is left, and at once when it has passed.

A Server that is not there and one that fails the proof look the same to a person: the personal Server is unavailable. TeamUp keeps trying. It never falls back to a password form and never sends a secret.

- With a saved token the Client starts anyway and shows the Server as unavailable until the proof succeeds.
- Without one, on the very first start, the Client ends with status 84. The desktop shows a message of its own and tries again.

If the Server answers a proven Client with a new token while it runs, its database was replaced. The transport stays closed until the Client restarts.

### Switching to a shared Server

Switching selects another profile, as in [Settings](client-console.md#settings-and-connection-profiles-359). The shared profile has its own socket, bindings and sign-in form. Nothing is copied from the personal one, and `owner.key` is not opened.

## Desktop

The first-run screen offers **On this computer** beside HTTPS, SSH and Local. The provider form is `personal` and has no fields. Settings offers it for a new connection too. The form is listed only where the `teamup-server` command is installed beside the Client's Python and the system is supported, so a person never sees a choice that cannot work. **Local** keeps its meaning: an existing Server on a loopback address, with an account.

**Test connection** and **Connect** both start the Server in the default data directory, run the proof and stop that Server again. The test is a real start, so it creates the data directory. Only **Connect** publishes the profile.

`GET /api/destination` answers `{"transport":"personal"}`. It carries no path.

The desktop packages contain the Server of the same build. An update replaces both. **Prepare for Update** stops the Client, which stops its Server and waits for it, before the package is replaced. The next start opens the same data directory with the new Server, which updates the database schema as any Server does. As with any Server, an older version can refuse a newer schema.

## Threats

| Attempt | Outcome |
| --- | --- |
| Another program listens where the Server should be | It cannot create a socket in the owner-only directory. If it runs as the same user, it fails the proof and receives one nonce |
| A personal Server with another key | Refused by the Client before it sends its proof |
| Another OS user connects | Stopped by the directory mode, then by the socket mode, then by the kernel's peer user ID |
| A web page | Cannot reach the socket. `Origin` and a foreign `Host` are refused |
| A recorded exchange is replayed | The server nonce is used up, and a new one needs a new proof |
| A profile names a loopback URL | It is a shared profile and shows the password form |
| Someone knows the account name | No password signs in to it |
| Another process of the same OS user | Accepted. It has the personal identity by design |
| root | Not defended against, as everywhere in TeamUp |

## Verification

Tests cover the rules above with the real Server process, Client process and socket. Two cases cannot run in the ordinary test environment, which has one OS user: a real connection from a second user, and a data directory owned by a second user. Tests replace the reported user ID there and check the refusal. This is a check of the rule, not of the kernel.
