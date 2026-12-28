// docs/modules/client-console.md#hidden-rooms-795
import assert from "node:assert/strict";
import {test} from "node:test";
import {hiddenRoomDialog, roomHiding, roomVisibleTo} from "../../../../../../client/shared/src/teamup_client/console/console-hidden-rooms.mjs";

const room = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2";
const parentRoom = "1fb1fae4-88ac-4bb8-aec1-be36cb403825";

class Control {
  listeners = {};
  children = [];
  dataset = {};
  attributes = {};
  value = "";
  text = "";
  hidden = false;
  disabled = false;
  get textContent() { return this.text + this.children.map((child) => child.textContent).join(""); }
  set textContent(value) { this.children = []; this.text = String(value); }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  setAttribute(name, value) { this.attributes[name] = value; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  contains(item) { return this === item || this.children.some((child) => child.contains(item)); }
  focus() { globalThis.document.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; this.listeners.close?.(); }
  click() { assert.equal(this.disabled, false); return this.listeners.click(); }
  submit() { return this.listeners.submit({preventDefault() {}}); }
  key(name) { return this.listeners.keydown({key: name, preventDefault() {}}); }
  find(label) {
    if (this.attributes["aria-label"] === label) return this;
    for (const child of this.children) {
      const found = child.find(label);
      if (found) return found;
    }
  }
}

function page(t, respond) {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Control());
    return elements.get(id);
  };
  const node = (tag, text, className) => Object.assign(new Control(), {tag, text: text ?? "", className});
  const writes = [];
  const request = async (path, params, action) => {
    if (path === "/api/team") return {state: "ready", members: [{owner_username: "alex"}, {owner_username: "dana"}]};
    if (action) writes.push([path, params, action.body]);
    return respond(path, params, action);
  };
  globalThis.document = {activeElement: null};
  t.after(() => { delete globalThis.document; });
  return {get, node, request, writes, focused: () => globalThis.document.activeElement};
}

const session = {id: "a", member_id: "m", state: "ready", owner_username: "alex", hidden_rooms: true};

function dialog(t, {sessions = [session], respond = () => ({state: "ready", room_id: room}), available = () => true} = {}) {
  const p = page(t, respond);
  const opened = [];
  const api = hiddenRoomDialog({
    ...p, available, workspace: () => ({sessions}), focused: () => null, refresh: async () => {},
    openRoom: (id) => opened.push(id),
    renderSessionChoices: (chooser, choices, id) => { chooser.value = id; },
  });
  const el = (name) => p.get("hidden-room-" + name);
  return {...p, api, el, opened, trigger: p.get("open-hidden-room"), async open() {
    p.get("open-hidden-room").click();
    await new Promise(setImmediate);
  }};
}

test("creation is offered only while a session can create a hidden room", (t) => {
  let live = true;
  const sessions = [{...session, hidden_rooms: undefined}, {...session, state: "unavailable"}];
  const d = dialog(t, {sessions, available: () => live});
  d.api.observe();
  assert.equal(d.trigger.hidden, true);
  sessions.push(session);
  d.api.observe();
  assert.equal(d.trigger.hidden, false);
  d.trigger.click();
  assert.equal(d.el("dialog").open, true);
  live = false;
  d.api.observe();
  assert.equal(d.trigger.hidden, true);
});

test("a lost connection keeps the dialog and its entries, disabled until the session is back", async (t) => {
  let live = true;
  const sessions = [{...session}];
  const d = dialog(t, {sessions, available: () => live, respond: () => ({state: "command_outcome_unknown"})});
  await d.open();
  d.el("name").value = "Quiet work";
  d.el("username").value = "dana";
  d.el("add").click();
  await d.el("form").submit();
  const instruction = d.el("status").textContent;
  assert.match(instruction, /Create it again with the same entries/);
  // The two ways a page sees it: the page is read-only, or its session has no answer.
  for (const [lose, restore] of [
    [() => { live = false; }, () => { live = true; }],
    [() => { sessions[0] = {id: "a", state: "unavailable"}; }, () => { sessions[0] = {...session}; }],
    [() => { live = false; sessions.length = 0; }, () => { live = true; sessions.push({...session}); }],
  ]) {
    lose();
    d.api.observe();
    assert.equal(d.el("dialog").open, true);
    assert.equal(d.el("name").value, "Quiet work");
    assert.equal(d.el("status").textContent, instruction);
    assert.match(d.el("connection").textContent, /Your entries stay here/);
    for (const name of ["session", "name", "username", "add", "rules", "protocol", "create"]) {
      assert.equal(d.el(name).disabled, true, name);
    }
    assert.equal(d.el("accounts").find("Remove dana").disabled, true);
    await d.el("form").submit();
    assert.equal(d.writes.length, 1);
    restore();
    d.api.observe();
    assert.equal(d.el("create").disabled, false);
    assert.equal(d.el("connection").textContent, "");
  }
  await d.el("form").submit();
  assert.deepEqual(d.writes[1], d.writes[0]);
});

for (const [what, change] of [
  ["another member", (sessions) => { sessions[0] = {...session, member_id: "other"}; }],
  ["another account", (sessions) => { sessions[0] = {...session, owner_username: "sam"}; }],
  ["an ended session", (sessions) => { sessions[0] = {...session, id: "b"}; }],
  ["the end of the only session", (sessions) => { sessions.length = 0; }],
]) {
  test(what + " closes the dialog and discards the entries", async (t) => {
    const sessions = [{...session}];
    const d = dialog(t, {sessions});
    await d.open();
    d.el("name").value = "Quiet work";
    change(sessions);
    d.api.observe();
    assert.equal(d.el("dialog").open, false);
    assert.equal(d.el("name").value, "");
  });
}

test("the rule for the session's own account is applied again when another session is chosen", async (t) => {
  const d = dialog(t, {sessions: [session, {...session, id: "b", member_id: "n", owner_username: "sam"}]});
  await d.open();
  d.el("name").value = "Quiet work";
  for (const name of ["alex", "sam"]) {
    d.el("username").value = name;
    d.el("add").click();
  }
  const listed = () => d.el("accounts").children.map(({textContent}) => textContent);
  assert.deepEqual(listed(), ["samRemove"]);
  d.el("username").value = "alex";
  d.el("add").click();
  assert.match(d.el("status").textContent, /alex owns the chosen session, so it is always included/);
  d.el("session").value = "b";
  await d.el("session").listeners.change();
  assert.match(d.el("status").textContent, /alex added to this list/);
  assert.match(d.el("included").textContent, /^sam owns this session/);
  assert.deepEqual(listed(), ["alexRemove"]);
  await d.el("form").submit();
  assert.deepEqual(d.writes, [["/api/hidden-rooms", {session: "b"}, {name: "Quiet work", visible_to: ["alex"]}]]);
});

test("choosing another session cannot send more accounts than a new room can name", async (t) => {
  const d = dialog(t, {sessions: [session, {...session, id: "b", member_id: "n", owner_username: "sam"}]});
  await d.open();
  d.el("name").value = "Quiet work";
  for (const name of ["alex", ...Array.from({length: 50}, (_, index) => "user" + index)]) {
    d.el("username").value = name;
    d.el("add").click();
  }
  d.el("session").value = "b";  // Now alex is another account, the 51st.
  await d.el("session").listeners.change();
  await d.el("form").submit();
  assert.deepEqual(d.writes, []);
  assert.match(d.el("status").textContent, /at most 50 other accounts/);
  d.el("accounts").find("Remove user7").click();
  await d.el("form").submit();
  assert.equal(d.writes[0][2].visible_to.length, 50);
});

test("one creation sends the typed accounts, without the creator's own, and opens the room", async (t) => {
  const d = dialog(t);
  await d.open();
  assert.match(d.el("included").textContent, /^alex owns this session/);
  assert.deepEqual(d.el("suggestions").children.map(({value}) => value), ["dana"]);
  d.el("name").value = "  Quiet work ";
  for (const name of ["dana", "dana", "alex", "sam"]) {
    d.el("username").value = name;
    d.el("username").key("Enter");
  }
  assert.deepEqual(d.writes, []);  // Enter in the account field creates nothing.
  d.el("accounts").find("Remove sam").click();
  d.el("username").value = "bo";  // Typed but not added yet: it still counts.
  await d.el("form").submit();
  assert.deepEqual(d.writes, [["/api/hidden-rooms", {session: "a"}, {name: "Quiet work", visible_to: ["dana", "bo"]}]]);
  assert.deepEqual(d.opened, [room]);
  assert.equal(d.el("dialog").open, false);
});

test("a room without a name or for no one else is not created by accident", async (t) => {
  const d = dialog(t);
  await d.open();
  await d.el("form").submit();
  assert.deepEqual(d.writes, []);
  assert.equal(d.focused(), d.el("name"));
  d.el("name").value = "Only me";
  await d.el("form").submit();
  // Even alone, the request says that the room is hidden.
  assert.deepEqual(d.writes[0][2], {name: "Only me", visible_to: []});
});

for (const [answer, words] of [
  [{state: "command_outcome_unknown"}, /cannot create a second room/],
  [undefined, /cannot create a second room/],
  [{state: "command_pending"}, /not confirmed yet/],
  [{state: "invalid_request"}, /every username exists/],
  [{state: "conflict", reason: "reconciliation_ledger_required"}, /without its ledger/],
  [{state: "unsupported"}, /No room was created/],
]) {
  test("a creation answered " + JSON.stringify(answer) + " keeps the entries and says why", async (t) => {
    const d = dialog(t, {respond: () => { if (!answer) throw new Error("lost"); return answer; }});
    await d.open();
    d.el("name").value = "Quiet work";
    d.el("username").value = "dana";
    await d.el("form").submit();
    assert.match(d.el("status").textContent, words);
    assert.deepEqual(d.opened, []);
    await d.el("form").submit();
    assert.equal(d.writes.length, 2);
    assert.deepEqual(d.writes[0], d.writes[1]);  // The same entries repeat the same command.
  });
}

const creator = {username: "alex", source: "creator", fenced: false};
const dana = {username: "dana", source: "grant", fenced: false};
const sam = {username: "sam", source: "grant", fenced: true};

// What the Server does with a grant: it lists the account and lifts its fences.
function lift(path, _params, {body: {username}}, state) {
  if (path.endsWith("/grant")) {
    state.accounts = [...state.accounts.filter((item) => item.username !== username),
      {...state.accounts.find((item) => item.username === username), username, fenced: false}];
  }
  return {state: "ready"};
}

function pane(t, {accounts = [creator, dana, sam], subject = {room: {id: room}, session: "a", member: "m"},
  answer = lift, native = false, trusted = ["alex"]} = {}) {
  const state = {accounts, subject, read: null, available: true};
  const p = page(t, (path, params, action) => action ? answer(path, params, action, state)
    : path === "/api/room-trusted-pool"
      ? trusted ? {state: "ready", accounts: trusted.map((username) => ({username}))} : {state: "unavailable"}
    : state.read?.() ?? {state: "ready", accounts: state.accounts});
  const opened = [];
  const api = roomVisibleTo({
    ...p, subject: () => state.subject, nativeShell: () => native, changed: async () => {},
    available: () => state.available, openParent: (id) => opened.push(id), canOpen: () => true,
  });
  return {...p, api, state, opened, el: (name) => p.get("visible-to-" + name)};
}

test("a trusted account adds, lets back in and removes; the creator stays", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  assert.equal(p.el("form").hidden, false);
  assert.equal(p.el("list").find("Remove alex"), undefined);
  assert.equal(p.el("list").find("Let dana back in"), undefined);
  await p.el("list").find("Let sam back in").click();
  assert.equal(p.el("status").textContent, "sam can see this room. Its members can join again, here and in the open child rooms.");
  p.el("username").value = "bo";
  await p.el("form").submit();
  assert.deepEqual(p.writes, ["sam", "bo"].map((username) => ["/api/room-visible-to/grant", {room}, {username}]));
  assert.equal(p.el("username").value, "");
});

test("a listed account is granted again, because a child room can still hold it out", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  assert.match(p.el("hint").textContent, /already on the list lets its members join again, here and in the open child rooms/);
  p.el("username").value = "dana";
  await p.el("form").submit();
  assert.deepEqual(p.writes, [["/api/room-visible-to/grant", {room}, {username: "dana"}]]);
  assert.match(p.el("status").textContent, /^dana can see this room\. Its members can join again/);
});

test("letting an account back in is claimed only when the list read back says so", async (t) => {
  const p = pane(t, {answer: () => ({state: "ready"})});  // Accepted, and the fence stays.
  await p.api.refresh();
  await p.el("list").find("Let sam back in").click();
  assert.match(p.el("status").textContent, /could not confirm that sam can join/);
});

test("nobody is offered to let their own account back in", async (t) => {
  const p = pane(t, {accounts: [{...creator, own: true, fenced: true}, {...sam, own: true}, dana], trusted: ["alex", "dana"]});
  await p.api.refresh();
  assert.equal(p.el("list").find("Let alex back in"), undefined);
  assert.equal(p.el("list").find("Let sam back in"), undefined);
  // The Server refuses to remove a trusted account, and only a trusted one sees controls.
  assert.equal(p.el("list").find("Remove sam"), undefined);
  assert.notEqual(p.el("list").find("Remove dana"), undefined);
  assert.match(p.el("list").textContent, /Only a person of another trusted account can let your own account back in/);
  for (const name of ["alex", "sam"]) {
    p.el("username").value = name;
    await p.el("form").submit();
    assert.match(p.el("status").textContent, /another trusted account/);
  }
  assert.deepEqual(p.writes, []);
});

test("without another trusted account the own account is told to use an invitation", async (t) => {
  const alone = {accounts: [{...creator, own: true, fenced: true}, sam]};
  const p = pane(t, {...alone, trusted: ["alex"]});
  await p.api.refresh();
  const own = p.el("list").children[0].textContent;
  assert.match(own, /No other account is trusted here, so an agent of your account needs a named invitation to the room it was removed from/);
  assert.doesNotMatch(own, /another trusted account/);
  p.el("username").value = "alex";
  await p.el("form").submit();
  assert.match(p.el("status").textContent, /named invitation/);
  // Another trusted account, or no answer about who is trusted: the person of that account comes first.
  for (const trusted of [["alex", "sam"], null]) {
    const other = pane(t, {...alone, trusted});
    await other.api.refresh();
    assert.match(other.el("list").children[0].textContent, /Only a person of another trusted account/);
  }
});

test("a fence is described by what it does to this account", async (t) => {
  const rowOf = async (options) => {
    const p = pane(t, {accounts: [creator, sam], ...options});
    await p.api.refresh();
    return p.el("list").children[1].textContent;
  };
  assert.match(await rowOf(), /return only with a named invitation, or when you let the account back in/);
  const trusted = await rowOf({trusted: ["alex", "sam"]});
  assert.match(trusted, /trusted here, so its members can still join this room\. An open child room can still/);
  assert.doesNotMatch(trusted, /invitation/);
  assert.match(await rowOf({trusted: null}), /Unless this account is trusted here/);
  const child = {room: {id: room, parent_room_id: parentRoom}, session: "a", member: "m"};
  const held = await rowOf({subject: child});
  assert.match(held, /add the account again in the parent room’s list/);
  assert.doesNotMatch(held, /when you let/);
});

test("a lost connection keeps the list and the typed name, disabled", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  p.el("username").value = "bo";
  p.state.available = false;
  p.api.observe();
  assert.equal(p.el("username").value, "bo");
  assert.match(p.el("list").textContent, /dana/);
  for (const control of [p.el("add"), p.el("username"), p.el("list").find("Remove dana"), p.el("list").find("Let sam back in")]) {
    assert.equal(control.disabled, true);
  }
  await p.el("form").submit();
  assert.deepEqual(p.writes, []);
  p.state.available = true;
  p.api.observe();
  assert.equal(p.el("add").disabled, false);
});

test("a removal asks first and starts on the answer that changes nothing", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  p.el("list").find("Remove dana").click();
  assert.equal(p.focused(), p.el("list").find("Keep dana"));
  assert.match(p.el("list").textContent, /What they already saved stays with them/);
  p.focused().click();
  assert.equal(p.focused(), p.el("list").find("Remove dana"));
  assert.deepEqual(p.writes, []);
  p.focused().click();
  await p.el("list").find("Remove dana from this room’s list").click();
  assert.deepEqual(p.writes, [["/api/room-visible-to/revoke", {room}, {username: "dana"}]]);
  assert.equal(p.focused(), p.el("username"));
});

test("a refusal is explained and the Server's list is read again", async (t) => {
  const p = pane(t, {answer: () => ({state: "conflict", reason: "has_members"})});
  await p.api.refresh();
  p.el("list").find("Remove dana").click();
  await p.el("list").find("Remove dana from this room’s list").click();
  assert.match(p.el("status").textContent, /still has a member/);
  assert.equal(p.focused(), p.el("list").find("Remove dana"));
});

test("an account that is not trusted, a child room and native Windows get no controls", async (t) => {
  const plain = ({fenced, ...account}) => account;
  for (const options of [
    {accounts: [plain(creator), plain(dana)]},
    {subject: {room: {id: room, parent_room_id: parentRoom}, session: "a", member: "m"}},
    {native: true},
  ]) {
    const p = pane(t, options);
    await p.api.refresh();
    assert.equal(p.el("form").hidden, true);
    assert.equal(p.el("list").find("Remove dana"), undefined);
    assert.match(p.el("list").textContent, /dana/);
    p.el("username").value = "bo";
    await p.el("form").submit();
    assert.deepEqual(p.writes, []);
    if (options.native) assert.match(p.el("hint").textContent, /teamup-client rooms/);
    if (options.subject) {
      p.el("parent").click();
      assert.deepEqual(p.opened, [parentRoom]);
    }
  }
});

test("a short outage keeps the list and the typed name; a room that is gone clears both", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  p.el("username").value = "bo";
  p.state.read = () => ({state: "unavailable"});
  await p.api.refresh();
  assert.match(p.el("list").textContent, /dana/);
  assert.equal(p.el("username").value, "bo");
  p.state.read = () => ({state: "not_found"});
  await p.api.refresh();
  assert.equal(p.el("list").textContent, "");
  assert.equal(p.el("username").value, "");
  assert.doesNotMatch(p.el("status").textContent, /hidden/i);
});

test("a refresh during a change does not leave the pane stuck", async (t) => {
  let finish;
  const p = pane(t, {answer: () => new Promise((resolve) => { finish = resolve; })});
  await p.api.refresh();
  p.el("username").value = "bo";
  const change = p.el("form").submit();
  await p.api.refresh();
  p.state.accounts = [...p.state.accounts, {username: "bo", source: "grant", fenced: false}];
  finish({state: "ready"});
  await change;
  assert.equal(p.el("add").disabled, false);
  assert.equal(p.el("status").textContent, "bo can now see this room.");
});

for (const [action, press, word, expected, order] of [
  ["grant", "Let sam back in", "sam", /^sam can see this room\. Its members can join again/],
  ["revoke", "Remove dana", "dana", /^dana can no longer see this room\.$/],
].flatMap((item) => [[...item, [0, 1]], [...item, [1, 0]]])) {
  test("a " + action + " is reported from the last reading when a refresh overtakes the one after it, " + order, async (t) => {
    const p = pane(t, {answer: (path, params, options, state) => {
      if (action === "revoke") state.accounts = state.accounts.filter((item) => item.username !== options.body.username);
      return lift(path, params, options, state);
    }});
    await p.api.refresh();
    const reads = [];
    p.state.read = () => new Promise((resolve) => {
      reads.push(() => resolve({state: "ready", accounts: p.state.accounts}));
    });
    let change = p.el("list").find(press).click();
    if (action === "revoke") change = p.el("list").find("Remove dana from this room’s list").click();
    while (reads.length < 1) await new Promise(setImmediate);
    const overtaking = p.api.refresh();
    // Whichever of the two answers first, the later reading is the one that counts.
    for (const read of order) {
      reads[read]();
      await new Promise(setImmediate);
      assert.doesNotMatch(p.el("status").textContent, /could not confirm/);
    }
    await Promise.all([change, overtaking]);
    assert.match(p.el("status").textContent, expected);
    if (action === "revoke") assert.doesNotMatch(p.el("list").textContent, new RegExp(word));
    assert.equal(p.el("add").disabled, false);
  });
}

test("letting an account back in leaves another name that is being typed", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  p.el("username").value = "bo";
  await p.el("list").find("Let sam back in").click();
  assert.equal(p.el("username").value, "bo");
  p.el("username").value = " sam ";
  await p.el("form").submit();
  assert.equal(p.el("username").value, "");
});

test("an older change says nothing once a newer one has begun", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  const reads = [];
  p.state.read = () => new Promise((resolve) => {
    reads.push(() => resolve({state: "ready", accounts: p.state.accounts}));
  });
  const older = p.el("list").find("Let sam back in").click();
  while (reads.length < 1) await new Promise(setImmediate);
  const overtaking = p.api.refresh();
  reads[1]();
  await overtaking;
  p.state.read = null;
  p.el("username").value = "bo";
  await p.el("form").submit();
  assert.equal(p.el("status").textContent, "bo can now see this room.");
  reads[0]();
  await older;
  assert.equal(p.el("status").textContent, "bo can now see this room.");
});

test("a change whose list cannot be read again is reported when it can", async (t) => {
  const p = pane(t);
  await p.api.refresh();
  p.state.read = () => ({state: "unavailable"});
  await p.el("list").find("Let sam back in").click();
  assert.equal(p.el("status").textContent, "The change was made. The list will be read again.");
  p.state.read = null;
  await p.api.refresh();
  assert.match(p.el("status").textContent, /^sam can see this room\. Its members can join again/);
  await p.el("list").find("Remove dana").click();
  await p.api.refresh();
  assert.equal(p.el("status").textContent, "");  // It is said once.
});

test("a change that was refused is explained although the list cannot be read again", async (t) => {
  const p = pane(t, {answer: () => ({state: "unavailable"})});
  await p.api.refresh();
  p.state.read = () => ({state: "unavailable"});
  await p.el("list").find("Let sam back in").click();
  const said = p.el("status").textContent;
  assert.doesNotMatch(said, /The change was made/);
  p.state.read = null;
  await p.api.refresh();
  assert.equal(p.el("status").textContent, said);
});

test("an answer for another room or member is dropped", async (t) => {
  let finish;
  const p = pane(t);
  p.state.read = () => new Promise((resolve) => { finish = resolve; });
  const reading = p.api.refresh();
  p.state.subject = {room: {id: parentRoom}, session: "a", member: "m"};
  finish({state: "ready", accounts: [creator, dana]});
  await reading;
  assert.equal(p.el("list").textContent, "");
});

function hiding(t, {respond = () => ({state: "ready"}), changed = async () => {}, actor = {}, open = {}, nativeShell = false} = {}) {
  const p = page(t, respond);
  const now = {
    room: {id: room, visibility: "public", ...open}, session: {...session, room_hiding: true, ...actor}, available: true,
  };
  const api = roomHiding({
    ...p, subject: () => now.room && {room: now.room, session: now.session}, nativeShell: () => nativeShell,
    available: () => now.available, changed: () => changed(now),
  });
  const policy = {manageable: true, revision: 4, visibility: "public"};
  api.show(policy);
  return {...p, api, now, policy, el: (name) => p.get("hide-room-" + name)};
}

test("hiding is offered for an open root room to a person who manages it, where the Server allows it", (t) => {
  assert.equal(hiding(t).el("section").hidden, false);
  for (const [why, options] of Object.entries({
    "a Server that does not let people hide rooms": {actor: {room_hiding: undefined}},
    "a child room": {open: {parent_room_id: parentRoom}},
    "a room that is already hidden": {open: {visible_to_enabled: true}},
    "a closed room": {open: {archived_at: "2026-12-01T10:00:00Z"}},
    "the native Windows desktop": {nativeShell: true},
  })) assert.equal(hiding(t, options).el("section").hidden, true, why);
  const h = hiding(t);
  h.api.show({...h.policy, manageable: false});
  assert.equal(h.el("section").hidden, true);
});

test("hiding asks first, with the harmless answer in focus, and keeping sends nothing", (t) => {
  const h = hiding(t);
  assert.equal(h.el("confirm").hidden, true);
  h.el("ask").click();
  assert.deepEqual([h.el("ask").hidden, h.el("confirm").hidden, h.focused()], [true, false, h.el("no")]);
  assert.equal(h.el("private").hidden, false);  // It is public now, so it also becomes private.
  h.el("no").click();
  assert.deepEqual([h.el("ask").hidden, h.el("confirm").hidden, h.focused()], [false, true, h.el("ask")]);
  h.api.show({...h.policy, visibility: "private"});
  h.el("ask").click();
  assert.equal(h.el("private").hidden, true);
  assert.deepEqual(h.writes, []);
});

test("a confirmation sends the revision that was shown, once, and leaves the hidden room to its list", async (t) => {
  let answer;
  const h = hiding(t, {
    respond: () => new Promise((resolve) => { answer = resolve; }),
    changed: async (now) => { now.room = {...now.room, visible_to_enabled: true}; },
  });
  h.el("ask").click();
  const pending = h.el("yes").click();
  assert.deepEqual([h.el("yes").disabled, h.el("no").disabled], [true, true]);
  h.el("yes").listeners.click();  // A second click that was already on its way.
  h.api.show({...h.policy, revision: 5});  // The Server's own change must not look like somebody else's.
  assert.match(h.el("status").textContent, /^Hiding/);
  answer({state: "ready"});
  await pending;
  assert.deepEqual(h.writes, [["/api/room-visible-to/enable", {room}, {policy_revision: 4}]]);
  assert.equal(h.el("section").hidden, true);
});

test("another revision, room or session takes the question back", (t) => {
  const h = hiding(t);
  h.el("ask").click();
  h.api.show({...h.policy});
  assert.equal(h.el("confirm").hidden, false);  // Nothing changed.
  h.api.show({...h.policy, revision: 5});
  assert.equal(h.el("confirm").hidden, true);
  assert.match(h.el("status").textContent, /changed/);
  h.el("ask").click();
  h.now.room = {...h.now.room, id: parentRoom};
  h.el("yes").click();  // The page did not draw the other room yet.
  assert.deepEqual(h.writes, []);
  h.api.show({...h.policy, revision: 5});
  assert.deepEqual([h.el("confirm").hidden, h.el("status").textContent], [true, ""]);
});

for (const [name, respond, expected] of [
  ["conflict", () => ({state: "conflict"}), /refused to hide this room.*public child room/],
  ["forbidden", () => ({state: "forbidden"}), /leads this room, or is its deputy/],
  ["unsupported", () => ({state: "unsupported"}), /does not let people hide existing rooms/],
  ["unauthorized", () => ({state: "unauthorized"}), /Sign in/],
  ["no answer", () => { throw new Error("lost"); }, /could not confirm.*label Hidden/],
]) test("the answer is told in words: " + name, async (t) => {
  let read = 0;
  const h = hiding(t, {respond, changed: async () => { read++; }});
  h.el("ask").click();
  await h.el("yes").click();
  assert.match(h.el("status").textContent, expected);
  assert.equal(read, 1);  // The room is read again, and the request is not repeated.
  assert.equal(h.writes.length, 1);
  assert.deepEqual([h.el("confirm").hidden, h.focused()], [true, h.el("ask")]);
});

test("nothing is offered while the policy cannot be read, and an open question is taken back", (t) => {
  const h = hiding(t);
  h.el("confirm").append(h.el("yes"), h.el("no"));
  h.el("ask").click();
  h.api.show(null);
  assert.equal(h.el("section").hidden, true);
  assert.match(h.el("status").textContent, /cannot read the trusted accounts/);
  assert.equal(h.focused(), h.get("room-settings-close"));
  h.el("yes").listeners.click();
  assert.deepEqual(h.writes, []);
  h.api.show(h.policy);
  assert.deepEqual([h.el("section").hidden, h.el("confirm").hidden], [false, true]);
});

test("nothing can be hidden while the connection is lost", (t) => {
  const h = hiding(t);
  h.el("ask").click();
  h.now.available = false;
  h.api.render();
  assert.deepEqual([h.el("yes").disabled, h.el("no").disabled], [true, true]);
  h.el("yes").listeners.click();
  assert.deepEqual(h.writes, []);
});

test("a room that was hidden is not offered again while the Workspace is older", async (t) => {
  const h = hiding(t);
  h.el("ask").click();
  await h.el("yes").click();
  assert.match(h.el("status").textContent, /now hidden.*as soon as/);
  assert.equal(h.el("section").hidden, true);
  assert.equal(h.focused(), h.get("room-settings-close"));
  h.api.reset();
  h.api.show({...h.policy, revision: 5});
  assert.equal(h.el("section").hidden, true);
  // The Workspace caught up, and somebody opened the room again elsewhere: no reload is needed.
  h.now.room = {...h.now.room, visible_to_enabled: true};
  h.api.render();
  h.now.room = {id: room, visibility: "private"};
  h.api.render();
  assert.equal(h.el("section").hidden, false);
});

test("the question about hiding says whether this Server lets a person stop hiding the room", (t) => {
  for (const [offered, expected] of [[true, /^You can stop hiding the room later/], [undefined, /^This Server does not let you stop/]]) {
    const h = hiding(t, {actor: {room_unhiding: offered}});
    h.el("ask").click();
    assert.match(h.el("again").textContent, expected);
  }
});

test("closing and opening the settings again does not allow a second request", async (t) => {
  let answer;
  const h = hiding(t, {respond: () => new Promise((resolve) => { answer = resolve; })});
  h.el("ask").click();
  const pending = h.el("yes").click();
  h.api.reset();
  h.api.show(h.policy);
  assert.match(h.el("status").textContent, /^Hiding/);
  assert.equal(h.el("ask").disabled, true);
  h.el("ask").listeners.click();
  h.el("yes").listeners.click();
  assert.equal(h.writes.length, 1);
  answer({state: "forbidden"});
  await pending;
  assert.match(h.el("status").textContent, /leads this room/);
  assert.equal(h.el("ask").disabled, false);
});

test("the focus stays in the pane when a changed revision takes the question back", (t) => {
  const h = hiding(t);
  h.el("confirm").append(h.el("yes"), h.el("no"));
  h.el("ask").click();
  h.api.show({...h.policy, revision: 5});
  assert.equal(h.focused(), h.el("ask"));
});

// Stop hiding this room ------------------------------------------------------------

function opening(t, {actor = {}, open = {}, history = "retained", ...options} = {}) {
  const p = page(t, options.respond ?? (() => ({state: "ready"})));
  const now = {
    room: {id: room, visibility: "private", visible_to_enabled: true, ...open},
    session: {...session, room_hiding: true, room_unhiding: true, ...actor}, history, available: true,
  };
  const api = roomHiding({
    ...p, subject: () => now.room && {room: now.room, session: now.session, history: now.history},
    nativeShell: () => options.nativeShell === true, available: () => now.available,
    changed: async () => options.changed?.(now),
  });
  const policy = {manageable: true, revision: 4, visibility: "private"};
  api.show(policy);
  const el = (name) => p.get("unhide-room-" + name);
  el("confirm").append(el("yes"), el("no"));
  return {...p, api, now, policy, el};
}

test("opening is offered for a hidden root room to a person who may hide it, where the Server allows it", (t) => {
  const o = opening(t);
  assert.deepEqual([o.el("section").hidden, o.get("hide-room-section").hidden], [false, true]);
  for (const [why, options] of Object.entries({
    "a Server that does not let people open rooms": {actor: {room_hiding: undefined, room_unhiding: undefined}},
    "an older Server that only hides rooms": {actor: {room_unhiding: undefined}},
    "a child room": {open: {parent_room_id: parentRoom}},
    "a room that is not hidden": {open: {visible_to_enabled: undefined}},
    "a closed room": {open: {archived_at: "2026-12-01T10:00:00Z"}},
    "the native Windows desktop": {nativeShell: true},
    "a room whose history setting is unknown": {history: null},
  })) assert.equal(opening(t, options).el("section").hidden, true, why);
  o.api.show({...o.policy, manageable: false});
  assert.equal(o.el("section").hidden, true);
});

for (const [history, read] of [
  ["retained", "New members of this room can read all earlier messages."],
  ["since_joining", "New members of this room read messages from when they join, and the current Board and all tasks " +
    "that are not addressed to somebody else."],
]) test("the question names what new members read: " + history, (t) => {
  const o = opening(t, {history});
  o.el("ask").click();
  assert.equal(o.el("history").textContent, read);
});

test("opening asks first, with the harmless answer in focus, and keeping sends nothing", (t) => {
  const o = opening(t);
  o.el("ask").click();
  assert.deepEqual([o.el("ask").hidden, o.el("confirm").hidden, o.focused()], [true, false, o.el("no")]);
  o.el("no").click();
  assert.deepEqual([o.el("ask").hidden, o.el("confirm").hidden, o.focused()], [false, true, o.el("ask")]);
  o.el("yes").listeners.click();
  assert.deepEqual(o.writes, []);
});

test("another revision, an unread policy and a lost connection keep the room hidden", (t) => {
  const o = opening(t);
  for (const [read, expected] of [[{...o.policy, revision: 5}, /changed.*before you stop hiding/], [null, /cannot read the trusted accounts/]]) {
    o.api.show(o.policy);
    o.el("ask").click();
    o.api.show(read);
    assert.equal(o.el("confirm").hidden, true);
    assert.match(o.el("status").textContent, expected);
    assert.equal(o.focused(), read ? o.el("ask") : o.get("room-settings-close"));
    o.el("yes").listeners.click();
  }
  o.api.show(o.policy);
  o.el("ask").click();
  o.now.available = false;
  o.api.render();
  assert.deepEqual([o.el("yes").disabled, o.el("no").disabled], [true, true]);
  o.el("yes").listeners.click();
  assert.deepEqual(o.writes, []);
});

test("a confirmation sends the shown revision once, and Hide this room is back without a reload", async (t) => {
  let hidden = true;
  const o = opening(t, {changed: (now) => {
    const {visible_to_enabled: _, ...ordinary} = now.room;
    now.room = hidden ? {...ordinary, visible_to_enabled: true} : ordinary;
  }});
  const hide = (name) => o.get("hide-room-" + name);
  // The room was hidden from this very page, which keeps it out of the way of an older Workspace.
  o.now.room = {id: room, visibility: "private"};
  o.api.show(o.policy);
  hide("ask").click();
  await hide("yes").click();
  o.api.show(o.policy);  // The list replaced the pane.
  assert.deepEqual([hide("section").hidden, o.el("section").hidden], [true, false]);
  hidden = false;
  o.api.show({...o.policy, revision: 5});
  o.el("ask").click();
  await o.el("yes").click();
  assert.deepEqual(o.writes.map(([path, , body]) => [path, body]), [
    ["/api/room-visible-to/enable", {policy_revision: 4}], ["/api/room-visible-to/disable", {policy_revision: 5}],
  ]);
  o.api.announce(room, "This room is no longer hidden.");
  o.api.show({...o.policy, revision: 6});
  assert.deepEqual([hide("section").hidden, o.el("section").hidden], [false, true]);
  assert.equal(hide("status").textContent, "This room is no longer hidden.");
  hide("ask").click();
  await hide("yes").click();
  assert.equal(o.writes.length, 3);
});

test("a room that was opened is not offered again while the Workspace is older", async (t) => {
  const o = opening(t);
  o.el("ask").click();
  await o.el("yes").click();
  assert.match(o.el("status").textContent, /no longer hidden.*as soon as/);
  assert.deepEqual([o.el("section").hidden, o.focused()], [true, o.get("room-settings-close")]);
});

for (const [name, respond, expected] of [
  ["conflict", () => ({state: "conflict"}), /refused to stop hiding/],
  ["no ledger", () => ({state: "conflict", reason: "reconciliation_ledger_required"}), /runs without its ledger/],
  ["forbidden", () => ({state: "forbidden"}), /leads this room, or is its deputy/],
  ["closed", () => ({state: "room_archived"}), /Revive it first/],
  ["unsupported", () => ({state: "unsupported"}), /does not let people stop hiding/],
  ["no answer", () => { throw new Error("lost"); }, /could not confirm.*no label Hidden/],
]) test("the answer to opening is told in words: " + name, async (t) => {
  let read = 0;
  const o = opening(t, {respond, changed: () => { read++; }});
  o.el("ask").click();
  await o.el("yes").click();
  assert.match(o.el("status").textContent, expected);
  assert.deepEqual([read, o.writes.length], [1, 1]);  // Read again, never repeated.
  assert.deepEqual([o.el("confirm").hidden, o.focused()], [true, o.el("ask")]);
});

// Both questions share what happens after the answer ---------------------------------

const answered = (revision) => () => ({state: "ready", policy_revision: revision});
for (const [name, start, prefix, stays] of [
  ["hiding", hiding, "hide-room-", {id: room, visibility: "public"}],
  ["opening", opening, "unhide-room-", {id: room, visibility: "private", visible_to_enabled: true}],
]) {
  test(name + ": a room that was changed back before the page saw the change is not claimed, and can be changed again", async (t) => {
    // The answer says revision 5. The page reads revision 6, and the room is as it was before.
    const h = start(t, {respond: answered(5), changed: () => h.api.show({...h.policy, revision: 6})});
    const el = (id) => h.get(prefix + id);
    el("ask").click();
    await el("yes").click();
    assert.match(el("status").textContent, /^This room was changed again/);
    assert.deepEqual([el("section").hidden, el("confirm").hidden, h.focused()], [false, true, el("ask")]);
    el("ask").click();
    await el("yes").click();
    assert.deepEqual(h.writes.map(([, , body]) => body), [{policy_revision: 4}, {policy_revision: 6}]);
  });

  test(name + ": the page learns only later that the room was changed back", async (t) => {
    const h = start(t, {respond: answered(5)});
    const el = (id) => h.get(prefix + id);
    el("ask").click();
    await el("yes").click();
    for (const revision of [4, 5]) {  // The Workspace is only older: nothing is offered yet.
      h.api.show({...h.policy, revision});
      assert.equal(el("section").hidden, true);
      assert.match(el("status").textContent, /as soon as it can read the room again/);
    }
    h.now.room = stays;
    h.api.show({...h.policy, revision: 6});
    assert.equal(el("section").hidden, false);
    assert.match(el("status").textContent, /^This room was changed again/);
  });

  test(name + ": a Workspace that cannot be read after the answer does not lock the control", async (t) => {
    const h = start(t, {respond: () => ({state: "conflict"}), changed: async () => { throw new Error("lost"); }});
    const el = (id) => h.get(prefix + id);
    el("ask").click();
    await el("yes").click();
    assert.match(el("status").textContent, /^The Server refused/);
    assert.equal(el("ask").disabled, false);
  });

  test(name + ": the answer says nothing in another room that was opened meanwhile", async (t) => {
    let answer;
    const h = start(t, {respond: () => new Promise((resolve) => { answer = resolve; })});
    const el = (id) => h.get(prefix + id);
    el("ask").click();
    const pending = el("yes").click();
    h.now.room = {...h.now.room, id: parentRoom};
    h.api.show(h.policy);
    h.get("elsewhere").focus();
    answer({state: "forbidden"});
    await pending;
    assert.equal(el("status").textContent, "");
    assert.equal(h.focused(), h.get("elsewhere"));
    assert.deepEqual([el("section").hidden, el("ask").disabled], [false, false]);
  });
}

test("the news that a room was opened is told once", (t) => {
  const h = hiding(t);
  h.api.announce(room, "This room is no longer hidden.");
  h.api.show(h.policy);
  assert.equal(h.el("status").textContent, "This room is no longer hidden.");
  h.api.reset();  // The settings were closed and opened again.
  h.api.show(h.policy);
  assert.equal(h.el("status").textContent, "");
});
