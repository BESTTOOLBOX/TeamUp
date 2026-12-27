# Switching connection profiles in the desktop window (#575)

**Status:** contract for [#575](https://github.com/Jianyu010/TeamUp/issues/575), macOS app and Windows (WSL2) app.
It replaces the relaunch that followed every selection since [#359](client-console.md#settings-and-connection-profiles-359).
The native Windows shell shows several Clients at once, publishes no connection types and keeps its relaunch.

## Use case

A person with two saved connections chooses the other one in Settings. Today the app quits and starts again. With this
contract the same window moves to the other Workspace, and stays where it is when the other one cannot be opened.
Agents notice nothing.

## Design

Every profile already has its own Client process, socket, sign-in and bindings, and that Client already keeps running
when the app quits. So nothing about a Client changes. **Only the window moves, and only between whole pages:**

- The desktop host keeps one **view** for each profile it opened in this run. A view owns everything the host knows about
  that profile: the Client endpoint and its launch attempts, the desktop login (Keychain item, grant, retry), the
  connection state and pending connection action, and the Admin window with its own browser partition.
- A view has its own **page origin**, derived from the path of the profile file. The original profile keeps
  `teamup://console`. Another profile has `teamup://console-<16 hex digits of the SHA-256 of its path>`. Renaming a
  connection keeps its path, so it keeps its view.
- Exactly one view is **shown**. Switching loads the page again from the new view's origin, so no renderer state,
  timer, draft, cached room or open dialog survives.

### Owners

| State | Owner | Written by |
| --- | --- | --- |
| Saved connections and which one is selected | The settings bridge (`client/shared/desktop/settings.cjs`), in its catalog | Its serial queue |
| Which view is shown, the origins, routing by origin | `client/shared/desktop/views.cjs` | `show`, called by the settings bridge when it commits |
| Endpoint, login, connection action, Admin window | The view of that profile, made by the platform's `main.cjs` | That view |
| Sign-in, bindings, agent IPC, offline cache | The profile's own Client | Unchanged |

## Selecting a connection

`select`, and `save` once its profile is saved, run in three steps:

1. **Check.** The record must exist and be a native connection. Nothing is written.
2. **Open.** The host runs the profile's launcher, which attaches to its running Client or starts one. The window still
   shows the previous Workspace, which works as before. This step is outside the settings queue.
3. **Commit.** In the queue again: if this is still the latest selection, the catalog is written, the view is shown, and
   the answer is `{"state":"switching"}`. The page that asked is replaced.

The selected profile's own sign-in and connection states (sign-in form, **Connecting**, SSH errors, the
[failure classes](client-console.md#fixed-codes)) appear after the commit, on that profile's page, as after a start of
the app. An unreachable Server or a required sign-in is therefore not a failed selection. A profile without a usable
local Client is.

| Outcome | Answer | Window and catalog |
| --- | --- | --- |
| Opened | `{"state":"switching"}` | New view, new selection |
| Already shown | `{"state":"current"}` | Unchanged. A pending selection is withdrawn |
| The Client could not be started or reached | `{"error":"client_startup_failed"}`, or `socket_path_too_long`, `home_unknown`, `runtime_missing` ([#858](client-console.md#why-the-client-could-not-start-858)) | Unchanged |
| The file of a named connection is gone | `{"error":"profile_missing"}` | Unchanged |
| A later choice took its place, or it was withdrawn | `{"error":"superseded"}` | Set by the later choice |
| An update is being prepared, or a password change is under way | `{"error":"switching"}` | Unchanged |

- **The latest choice wins.** A second `select` does not wait for the first and is not refused. The Client that an
  earlier choice started keeps running, like any Client the app started. A profile that is still being opened is not
  launched twice.
- **Withdrawing.** `{"op":"cancel"}` answers `{"state":"cancelled"}`. Every settings operation other than `list` and
  `alternatives` also withdraws a pending selection, and so does reloading or closing the page that asked. So a window
  never moves because of a choice that is no longer on screen.
- **`save`** writes the record first. If the new connection then cannot be opened, it stays in the list, unselected, and
  the answer has `"saved": true` beside the error. Saving the shown connection without a changed field keeps its view and
  shows it again.
- **No previous Workspace.** Removing the shown connection, or saving it again after its file was gone, leaves nothing
  to stay on. The host then shows the new view at once and its page reports a failed launch
  ([startup recovery](client-console.md#client-startup-recovery)).
- The original connection may be absent. Selecting it shows the first-run screen.
- The sign-in of a view starts when it is shown, not while it is being opened, so a choice that never took effect reads
  no Keychain item and sends no password.
- A restart opens the catalog's selection: the last one that was committed.

## Fences

1. **By origin.** The host routes each request to the view of the page that sent it. The page's origin decides, never
   "the view shown now". The browser refuses a page access to another origin, and every route that is not a page asset
   also requires that the initiator's origin equals the origin it asks.
2. **Only the shown view is served.** A request from any other origin, assets included, is refused with HTTP 409
   `profile_not_shown` before a Client is asked, so nothing is sent. The history of the window is cleared after a switch.
3. **Pending requests finish where they started.** A read or write that a Client already has goes on in that Client. Its
   answer belongs to a page that no longer exists. As at any other reload, a write whose answer was lost may have taken
   effect; its Workspace shows that on return.
4. **Settings.** An operation that waited in the queue while the view changed is refused with `switching`. So
   **Forget Saved Credentials** chosen for one profile cannot act on another.
5. **Login.** A view's login only knows its own Keychain item and endpoint. Leaving a view ends its pending automatic
   sign-in. A revoked or forgotten sign-in blocks automatic sign-in for its own profile only.
6. **Admin.** Leaving a view closes its Admin window and hides the menu item. Each view's Admin window has its own
   in-memory partition. An Admin session that arrives late, or an **Open Admin** that was under way, opens nothing.
7. **Change Password.** An open sheet of the previous view is closed at the commit. While a change is being sent the
   commit is refused. A result that arrives later reloads only its own view.
8. **Connection menu.** It shows and changes the shown view. A pending **Disconnect** finishes in its own Client and does
   not change the menu of another view.

**Coming back.** Showing a profile again runs its launcher again, which attaches to the same running Client: the same
process, sign-in, bindings and agent sessions. If that Client ended meanwhile, the launcher starts it, as at a start of
the app.

**Agents.** No step sends anything to the previous profile's Client, stops it or changes its files. After the switch it
keeps receiving events and waking its sessions. **Prepare for Update** still stops only the Client of the shown profile.

## What the person sees

- Settings says **Opening “Work”… This window stays on “Home” until it is ready.** The other connections stay
  selectable, and choosing one replaces the first choice. Closing Settings withdraws it.
- On success the window shows the other Workspace, its sign-in form or its connection problem.
- On failure Settings names the connection and the reason, and the previous Workspace is still there behind it. A
  connection that was saved but not opened is in the list.
- The [saved SSH connection offer](client-console.md#the-saved-ssh-connection-offer) works the same way and reports a
  failure in its own line.

## Compatibility

No profile file, catalog field, Client route or Server route changes. App, page and launcher ship together. The Client
runtime can be older: it sees the same launcher and requests as after a relaunch. An older app reads the catalog as
before. A bridge without a view host (native Windows) keeps `switching` followed by a relaunch.

## Verification

- `views.test.cjs`, `settings.test.cjs`, `profile-switch-hosts.test.cjs` (both `main.cjs` files against a stand-in
  Electron): rapid selection, failed selection, late answers, waiting settings operations, login, Admin, password and
  connection menu fences, coming back.
- `console-settings.test.mjs`: the texts, replacing and withdrawing a choice.
- Nightly NS-49 and weekly NP-30: the real host modules, launcher, two or more real Clients and Servers, and the real page
  in Chromium, with an agent on each profile. See the [scenario catalog](../../tests/scenarios/README.md).
- The macOS app by hand on temporary profiles. The Windows (WSL2) host runs in the stand-in tests; the switch in a real
  Windows window is not covered by CI.
