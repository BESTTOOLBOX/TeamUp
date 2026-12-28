import assert from "node:assert/strict";
import {test} from "node:test";

const CHAT_RECORD = {
  id: "chat-record", name: "Old chat", provider: "slack", mode: "chat",
  fields: {room: "C1"}, remembered: true,
};
const ORIGINAL = {id: "default", name: "Original TeamUp profile", mode: "native"};

function element(tag, text, className) {
  const el = {
    tag, className: className ?? "", textContent: text ?? "", children: [],
    dataset: {}, hidden: false, title: "", type: "", disabled: false,
    attributes: {}, listeners: {}, value: "",
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] ?? null; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    addEventListener(type, handler) { (this.listeners[type] ??= []).push(handler); },
    fire(type, event) { for (const handler of this.listeners[type] ?? []) handler(event); },
    add(option) { (this.options ??= []).push(option); },
    querySelector(selector) { return this.children.find(child => child.tag === selector) ?? null; },
    removeAttribute() {},
    // A disabled fieldset takes no focus, and neither does what is inside it.
    focus() {
      const fields = globalThis.document.getElementById("profile-fields");
      const inside = globalThis.document.getElementById("profile-actions").children.includes(this);
      if (!inside || !fields.disabled) globalThis.document.activeElement = this;
    },
  };
  for (const prop of ["onclick", "onsubmit", "oncancel", "onclose"]) {
    const event = prop.slice(2);
    Object.defineProperty(el, prop, {
      set(fn) { (el.listeners[event] ??= []).push(fn); },
      get() { return (el.listeners[event] || []).at(-1); },
    });
  }
  return el;
}

function documentFixture(listResponse) {
  const nodes = new Map();
  const ids = ["open-settings", "app-settings", "profile-status", "profile-inputs",
    "profile-actions", "profile-form", "host-actions", "profile-list", "add-profile",
    "profile-title", "profile-fields", "profile-help", "settings-close",
    "versions"];
  for (const id of ids) nodes.set(id, element("div"));
  const form = nodes.get("profile-form");
  form.elements = {namedItem: () => element("input")};
  form.reportValidity = () => true;
  const panel = nodes.get("app-settings");
  panel.showModal = () => { panel.open = true; };
  panel.close = () => { panel.open = false; };
  const requests = [];
  globalThis.document = {getElementById: id => nodes.get(id), createElement: tag => element(tag)};
  globalThis.window = {confirm: () => true};
  globalThis.Option = class { constructor(label, value) { this.label = label; this.value = value; } };
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (path, options) => {
    requests.push({path, body: options?.body ? JSON.parse(options.body) : null});
    return Response.json(typeof listResponse === "function" ? listResponse(requests.length) : listResponse);
  };
  return {nodes, requests, form, async restore() {
    delete globalThis.document;
    delete globalThis.window;
    delete globalThis.Option;
    globalThis.fetch = realFetch;
  }};
}

const flush = () => new Promise(resolve => setTimeout(resolve, 0));

test("an unsupported record is listed with removal only, even with no connection types offered", async () => {
  const state = {removed: false};
  const fx = documentFixture(() => {
    if (state.removed) {
      return {providers: [], profiles: [ORIGINAL], active: "default", actions: [],
        noConnectionTypes: true};
    }
    return {providers: [], profiles: [ORIGINAL, CHAT_RECORD], active: "default", actions: [],
      noConnectionTypes: true};
  });
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  try {
    startSettings();
    fx.nodes.get("open-settings").fire("click");
    await flush();
    // An app with no connection types hides the add entry.
    assert.equal(fx.nodes.get("add-profile").hidden, true);
    // Selecting the record from the list renders the unsupported view even
    // though no connection types are offered.
    const rows = fx.nodes.get("profile-list").children;
    assert.equal(rows.length, 2);
    rows[1].fire("click");
    const actions = fx.nodes.get("profile-actions");
    assert.equal(fx.nodes.get("profile-help").textContent,
      "This connection type is no longer supported. Remove it to delete its saved record.");
    // Removal is the only action offered for an unsupported record.
    assert.equal(actions.children.length, 1);
    assert.equal(actions.children[0].textContent, "Remove");
    assert.equal(fx.nodes.get("profile-title").textContent, "Old chat");
    actions.children[0].fire("click");
    await flush();
    state.removed = true;
    await flush();
    const remove = fx.requests.find(r => r.body?.op === "remove");
    assert.equal(remove.body.id, "chat-record");
    const list = fx.requests.filter(r => r.body?.op === "list");
    assert.ok(list.length >= 2);
    // After removal the active original profile is edited again; no
    // unsupported actions remain, and the dialog explains that this app
    // offers no connection types.
    assert.equal(fx.nodes.get("profile-actions").children.length, 0);
    assert.equal(fx.nodes.get("profile-help").textContent,
      "TeamUp finds the Clients on this computer automatically. There are no connection types to add here.");
  } finally {
    await fx.restore();
  }
});

test("cancelling removal sends no request and keeps the record", async () => {
  const fx = documentFixture({providers: [], profiles: [ORIGINAL, CHAT_RECORD],
    active: "default", actions: []});
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  try {
    startSettings();
    fx.nodes.get("open-settings").fire("click");
    await flush();
    globalThis.window.confirm = () => false;
    fx.nodes.get("profile-list").children[1].fire("click");
    fx.nodes.get("profile-actions").children[0].fire("click");
    await flush();
    assert.equal(fx.requests.filter(r => r.body?.op === "remove").length, 0);
    assert.equal(fx.requests.filter(r => r.body?.op === "list").length, 1);
    // Cancelling asks first, so no working status is left behind.
    assert.equal(fx.nodes.get("profile-status").textContent, "");
    assert.equal(fx.nodes.get("profile-help").textContent,
      "This connection type is no longer supported. Remove it to delete its saved record.");
    assert.equal(fx.nodes.get("profile-actions").children[0].textContent, "Remove");
  } finally {
    await fx.restore();
  }
});

test("a refused select reloads the dialog into the unsupported view", async () => {
  const native = {id: "native-record", name: "Native", provider: "ssh", mode: "native",
    fields: {}, remembered: false};
  const fx = documentFixture({providers: [{id: "ssh", mode: "native", label: "SSH",
      fields: [], help: ""}],
    profiles: [ORIGINAL, native], active: "default", actions: []});
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  const status = fx.nodes.get("profile-status");
  try {
    startSettings();
    fx.nodes.get("open-settings").fire("click");
    await flush();
    fx.nodes.get("profile-list").children[1].fire("click");
    const actions = fx.nodes.get("profile-actions");
    assert.equal(actions.children[0].textContent, "Connect");
    // The record became unsupported between the list and the request: the
    // refusal reloads the dialog instead of opening the connection.
    const refused = Response.json({error: "unsupported_connection"});
    const realFetch = globalThis.fetch;
    globalThis.fetch = async (path, options) => {
      const body = options?.body ? JSON.parse(options.body) : null;
      if (body?.op === "select") return refused;
      if (body?.op === "list") return Response.json({providers: [],
        profiles: [ORIGINAL, {...native, mode: "chat"}], active: "default", actions: []});
      return realFetch(path, options);
    };
    actions.children[0].fire("click");
    await flush();
    await flush();
    assert.equal(status.textContent, "This connection type is no longer supported. Remove it to delete its saved record.");
    assert.equal(status.dataset.error, "true");
    // The reloaded dialog shows the record as unsupported with removal only.
    fx.nodes.get("profile-list").children[1].fire("click");
    assert.equal(fx.nodes.get("profile-actions").children.length, 1);
    assert.equal(fx.nodes.get("profile-actions").children[0].textContent, "Remove");
  } finally {
    await fx.restore();
  }
});

const FORM = {id: "ssh", mode: "native", label: "SSH", fields: [], help: "Help."};
const NATIVE = {id: "native-record", name: "Work", provider: "ssh", mode: "native", fields: {}, remembered: false};

// Opens Settings on one saved connection. `answers` gives the host's answer to `remove`.
async function savedConnection(active, answer) {
  const fx = documentFixture();
  fx.controls = fx.nodes.get("profile-inputs");
  let present = true;
  globalThis.fetch = async (_path, options) => {
    const body = JSON.parse(options.body);
    fx.requests.push(body);
    if (body.op === "remove") {
      const result = typeof answer === "function" ? answer(body) : answer;
      if (!result.error) present = false;
      return Response.json(result);
    }
    return Response.json({providers: [FORM], profiles: present ? [ORIGINAL, NATIVE] : [ORIGINAL],
      active: present ? active : "default", actions: []});
  };
  globalThis.window.confirm = question => { fx.question = question;
    return fx.answers?.length ? fx.answers.shift() : fx.confirmed ?? true; };
  // fieldInput wraps its box in a label; the select gets its value from the form.
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  globalThis.document.createElement = tag => {
    const el = element(tag);
    if (tag === "select") el.value = "ssh";
    return el;
  };
  startSettings();
  fx.nodes.get("open-settings").fire("click");
  await flush();
  fx.nodes.get("profile-list").children[1].fire("click");
  fx.labels = () => fx.nodes.get("profile-actions").children.map(child => child.textContent);
  fx.remove = async () => {
    fx.nodes.get("profile-actions").children.find(child => child.textContent === "Remove").fire("click");
    await flush();
    await flush();
    return fx.nodes.get("profile-status");
  };
  return fx;
}

test("a saved connection offers removal and says what stays on the computer", async () => {
  const fx = await savedConnection("default", {state: "removed"});
  try {
    assert.deepEqual(fx.labels(), ["Connect", "Remove", "Test connection", "Save & connect"]);
    fx.confirmed = false;
    await fx.remove();
    assert.equal(fx.requests.some(body => body.op === "remove"), false);
    assert.match(fx.question, /only if its profile file is gone.*old messages, are not deleted/);
    fx.confirmed = true;
    const status = await fx.remove();
    assert.deepEqual(fx.requests.filter(body => body.op === "remove"), [{id: "native-record", op: "remove"}]);
    assert.equal(fx.nodes.get("profile-list").children.length, 1);
    assert.equal(status.textContent, "Connection removed. Other files it left on this computer were not deleted.");
    assert.equal(status.dataset.error, "false");
    // Keyboard focus goes to the connection that is shown now.
    assert.equal(globalThis.document.activeElement, fx.nodes.get("profile-list").children[0]);
    // The original profile and a new connection have nothing to remove.
    assert.equal(fx.labels().includes("Remove"), false);
    fx.nodes.get("add-profile").fire("click");
    assert.deepEqual(fx.labels(), ["Test connection", "Save & connect"]);
  } finally {
    await fx.restore();
  }
});

test("each refused removal says what to do and keeps the connection", async () => {
  for (const [error, words] of [
    ["profile_present", /still on this computer/], ["profile_unconfirmed", /could not look.*Restore access/],
    ["profile_blocked", /other than a profile file.*Move it away/], ["profile_not_private", /Other users.*private to your account/],
    ["profile_in_use", /Restart this computer, then remove/], ["update_required", /Update the TeamUp Client runtime/],
  ]) {
    const fx = await savedConnection("native-record", {error});
    try {
      const status = await fx.remove();
      assert.match(status.textContent, words);
      assert.equal(globalThis.document.activeElement.textContent, "Remove");
      // Only the undecided case has a second question.
      assert.match(fx.question, /^Remove this connection from the list/);
      assert.equal(fx.requests.filter(body => body.op === "remove").length, 1);
      assert.equal(status.dataset.error, "true");
      assert.equal(fx.nodes.get("profile-list").children.length, 2);
    } finally {
      await fx.restore();
    }
  }
});

test("a connection that may be on a disk that is away is removed only after a second yes", async () => {
  const undecided = body => body.confirm_undecided === true ? {state: "removed"} : {error: "profile_undecided"};
  const fx = await savedConnection("default", undecided);
  const removals = () => fx.requests.filter(body => body.op === "remove");
  try {
    fx.answers = [true, false];
    let status = await fx.remove();
    assert.match(fx.question, /cannot tell whether.*disk that is not connected.*no file is deleted/);
    assert.match(fx.question, /If the disk comes back.*add it as a new connection, sign in and set up your agents again/);
    assert.deepEqual(removals(), [{id: "native-record", op: "remove"}]);
    assert.equal(status.textContent, "");
    assert.equal(fx.nodes.get("profile-list").children.length, 2);
    assert.equal(globalThis.document.activeElement.textContent, "Remove");

    fx.answers = [true, true];
    status = await fx.remove();
    assert.deepEqual(removals().slice(1), [{id: "native-record", op: "remove"},
      {id: "native-record", confirm_undecided: true, op: "remove"}]);
    assert.equal(status.textContent, "Connection removed. Other files it left on this computer were not deleted.");
    assert.equal(fx.nodes.get("profile-list").children.length, 1);
  } finally {
    await fx.restore();
  }
});

test("removing the current connection waits for the original profile to open", async () => {
  const fx = await savedConnection("native-record", {state: "switching"});
  try {
    const lists = () => fx.requests.filter(body => body.op === "list").length;
    const before = lists();
    assert.equal((await fx.remove()).textContent, 
      "Connection removed. Other files it left on this computer were not deleted. Opening the original profile…");
    assert.equal(lists(), before);
    assert.equal(globalThis.document.activeElement.dataset.id, "default");
  } finally {
    await fx.restore();
  }
});

test("a personal Server has no password to change or forget, and any other connection has (#574)", async () => {
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  const listed = {providers: [], profiles: [ORIGINAL], active: "default", actions: ["password", "forget", "update"]};
  const offered = async destination => {
    const fx = documentFixture(listed);
    const settings = globalThis.fetch;
    globalThis.fetch = async (path, options) => path === "/api/destination" ? destination() : settings(path, options);
    try {
      startSettings();
      fx.nodes.get("open-settings").fire("click");
      for (let i = 0; i < 5; i++) await flush();
      return fx.nodes.get("host-actions").children.map(child => child.textContent);
    } finally { await fx.restore(); }
  };
  const all = ["Change Password…", "Forget Saved Credentials", "Prepare for Update"];
  assert.deepEqual(await offered(() => Response.json({destination: {transport: "personal"}})), ["Prepare for Update"]);
  assert.deepEqual(await offered(() => Response.json({destination: {transport: "ssh"}})), all);
  assert.deepEqual(await offered(() => { throw new TypeError("no answer"); }), all);
});

// Choosing a connection while the window stays usable (#575).
async function choosing(active = "default") {
  const LAB = {...NATIVE, id: "lab", name: "Lab"};
  const fx = documentFixture();
  const waiting = {};
  const state = {active, profiles: [ORIGINAL, NATIVE, LAB]};
  globalThis.fetch = async (_path, options) => {
    const body = JSON.parse(options.body);
    fx.requests.push(body);
    if (["select", "save"].includes(body.op)) {
      return Response.json(await new Promise(done => { waiting[body.id ?? body.op] = done; }));
    }
    return Response.json(body.op === "list" ? {providers: [FORM], actions: ["forget"], ...state} : {state: "cancelled"});
  };
  globalThis.FormData = class { *[Symbol.iterator]() { yield ["name", "New"]; yield ["provider", "ssh"]; } };
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  globalThis.document.createElement = tag => {
    const el = element(tag);
    if (tag === "select") el.value = "ssh";
    return el;
  };
  startSettings();
  fx.nodes.get("open-settings").fire("click");
  await flush();
  const settle = async () => { for (let i = 0; i < 6; i++) await flush(); };
  const actions = () => fx.nodes.get("profile-actions").children;
  return Object.assign(fx, {
    state, settle, status: fx.nodes.get("profile-status"), title: fx.nodes.get("profile-title"),
    view: index => fx.nodes.get("profile-list").children[index].fire("click"),
    press: label => actions().find(child => child.textContent === label).fire("click"),
    answer: async (id, result) => { waiting[id](result); await settle(); },
    ops: () => fx.requests.map(body => body.op + (body.id ? " " + body.id : "")),
  });
}
const WAIT = name => "Opening \u201c" + name + "\u201d\u2026 This window stays on \u201cOriginal TeamUp profile\u201d until it is ready.";

test("another connection can be chosen while one is being opened, and only the last choice is reported", async () => {
  const fx = await choosing();
  try {
    fx.view(1);
    fx.press("Connect");
    assert.equal(fx.status.textContent, WAIT("Work"));
    assert.equal(fx.nodes.get("profile-fields").disabled, false);
    fx.view(2);
    assert.equal(fx.title.textContent, "Lab");
    assert.equal(fx.status.textContent, WAIT("Work"), "looking at another one keeps the line");
    fx.press("Connect");
    assert.equal(fx.status.textContent, WAIT("Lab"));
    await fx.answer("native-record", {error: "superseded"});
    assert.equal(fx.status.textContent, WAIT("Lab"));
    assert.equal(fx.status.dataset.error, "false");
    await fx.answer("lab", {error: "runtime_missing"});
    assert.equal(fx.status.textContent,
      "\u201cLab\u201d could not be opened. The TeamUp Client runtime is missing or cannot be run. Install the TeamUp Client again.");
    assert.equal(fx.status.dataset.error, "true");
    fx.view(1);
    assert.equal(fx.status.textContent, "");
  } finally { await fx.restore(); }
});

test("closing Settings withdraws the connection that is being opened, and only then", async () => {
  const fx = await choosing();
  const panel = fx.nodes.get("app-settings");
  try {
    panel.fire("close");
    assert.ok(!fx.ops().includes("cancel"));
    fx.view(1);
    fx.press("Connect");
    fx.nodes.get("settings-close").fire("click");
    assert.equal(panel.open, false);
    panel.fire("close");
    assert.equal(fx.ops().at(-1), "cancel");
    const words = fx.status.textContent;
    await fx.answer("native-record", {error: "client_startup_failed"});
    assert.equal(fx.status.textContent, words, "the late answer says nothing");
  } finally { await fx.restore(); }
});

test("a connection that was saved but not opened is selected, so that another try does not save it twice", async () => {
  const fx = await choosing();
  try {
    fx.nodes.get("add-profile").fire("click");
    fx.form.fire("submit", {preventDefault() {}});
    await fx.settle();
    fx.state.profiles = [...fx.state.profiles, {...NATIVE, id: "new", name: "New"}];
    await fx.answer("save", {error: "client_startup_failed", saved: true, id: "new"});
    assert.equal(fx.title.textContent, "New");
    assert.equal(fx.status.textContent,
      "\u201cNew\u201d is saved, but TeamUp could not open it. TeamUp could not start its local Client.");
    fx.press("Connect");
    assert.equal(fx.ops().at(-1), "select new");
  } finally { await fx.restore(); }
});

test("saving the shown connection without a change keeps the page and says so", async () => {
  const fx = await choosing("native-record");
  try {
    fx.form.fire("submit", {preventDefault() {}});
    await fx.settle();
    await fx.answer("native-record", {state: "current"});
    assert.equal(fx.status.textContent, "Connection saved.");
    assert.equal(fx.ops().at(-1), "list");
  } finally { await fx.restore(); }
});

test("the offer withdraws its own choice, never a later one from Settings", async () => {
  const fx = await choosing();
  const {selectConnection, cancelSelection} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  try {
    void selectConnection("lab").catch(() => {});
    await cancelSelection();
    assert.equal(fx.ops().at(-1), "cancel");
    void selectConnection("lab").catch(() => {});
    fx.view(1);
    fx.press("Connect");
    await cancelSelection();
    assert.equal(fx.ops().at(-1), "select native-record");
  } finally { await fx.restore(); }
});

test("opening Settings or reading the offers again leaves the offer's choice to be withdrawn", async () => {
  const fx = await choosing();
  fx.state.moves = true;
  const {connectionAlternatives, selectConnection, cancelSelection} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  try {
    for (const [read, op] of [
      [() => fx.nodes.get("open-settings").fire("click"), "connection"],
      [() => connectionAlternatives().catch(() => {}), "alternatives"],
    ]) {
      void selectConnection("lab").catch(() => {});
      await read();
      await fx.settle();
      assert.equal(fx.ops().at(-1), op);
      await cancelSelection();
      assert.equal(fx.ops().at(-1), "cancel", op);
    }
  } finally { await fx.restore(); }
});

test("an unsettled connection that is not shown is checked by choosing it again, not by a restart", async () => {
  const fx = await choosing();
  try {
    fx.view(1);
    fx.press("Connect");
    await fx.answer("native-record", {error: "change_unconfirmed"});
    assert.match(fx.status.textContent, /^\u201cWork\u201d could not be opened\. .*Choose Connect again/);
    assert.doesNotMatch(fx.status.textContent, /Quit|open it again/);
  } finally { await fx.restore(); }
});

test("closing Settings withdraws a connection that is being saved and opened", async () => {
  for (const close of ["button", "Escape"]) {
    const fx = await choosing();
    const panel = fx.nodes.get("app-settings"), fields = fx.nodes.get("profile-fields");
    const save = () => {
      fx.nodes.get("add-profile").fire("click");
      fx.form.fire("submit", {preventDefault() {}});
    };
    const escape = () => {
      let refused = false;
      panel.fire("cancel", {preventDefault() { refused = true; }});
      if (!refused) panel.close();
    };
    try {
      save();
      // The line names what happens, not only the check before it.
      assert.equal(fx.status.textContent, WAIT("New").replace("Opening", "Checking and opening"));
      if (close === "button") fx.nodes.get("settings-close").fire("click"); else escape();
      assert.equal(panel.open, false, close);
      panel.fire("close");
      assert.equal(fx.ops().at(-1), "cancel");
      // Settings works again at once, and the late answer leaves it alone.
      fx.nodes.get("open-settings").fire("click");
      await fx.settle();
      assert.equal(fields.disabled, false);
      fx.view(2);
      const count = fx.ops().length;
      await fx.answer("save", {error: "superseded", saved: true, id: "new"});
      assert.equal(fx.title.textContent, "Lab");
      assert.equal(fx.status.textContent, "");
      assert.equal(fx.ops().length, count);
      // A check that opens nothing still keeps the dialog.
      fx.nodes.get("add-profile").fire("click");
      fx.press("Test connection");
      assert.equal(fx.status.textContent, "Testing connection\u2026");
      fx.nodes.get("settings-close").fire("click");
      assert.equal(panel.open, true);
    } finally { await fx.restore(); }
  }
});

test("a finished save leaves nothing to withdraw", async () => {
  const fx = await choosing();
  try {
    fx.form.fire("submit", {preventDefault() {}});
    await fx.answer("default", {state: "current"});
    fx.nodes.get("app-settings").fire("close");
    assert.ok(!fx.ops().includes("cancel"));
  } finally { await fx.restore(); }
});

// Change the running connection in place (#577).
const FORMS = [
  {id: "ssh", mode: "native", label: "SSH", help: "h", fields: [{id: "host", label: "Host"}]},
  {id: "https", mode: "native", label: "HTTPS", help: "h", fields: [
    {id: "url", label: "Server URL"}, {id: "ca_file", label: "CA", optional: true}]},
];

async function openChange(t, {change, previous = null, answers = {}, moves = true, notice}) {
  const fx = documentFixture({});
  t.after(() => fx.restore());
  const row = {id: "work", name: "Work", mode: "native"};
  globalThis.document.createElement = tag => Object.assign(element(tag), tag === "select" ? {value: "ssh"} : {});
  globalThis.fetch = async (path, options) => {
    const body = JSON.parse(options.body);
    fx.requests.push({path, body});
    return Response.json(answers[body.op] ?? {
      list: {providers: FORMS, profiles: [ORIGINAL, row], active: "work", actions: [], ...(moves ? {moves} : {}), notice},
      connection: {current: null, previous, change},
    }[body.op]);
  };
  globalThis.FormData = class { *[Symbol.iterator]() { yield ["url", " https://team.example.com "]; yield ["ca_file", ""]; } };
  const {startSettings} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  startSettings();
  fx.nodes.get("open-settings").fire("click");
  await flush();
  await flush();
  const labels = () => fx.nodes.get("profile-actions").children.map(child => child.textContent);
  return {
    ...fx, labels, status: () => fx.nodes.get("profile-status").textContent,
    click: label => fx.nodes.get("profile-actions").children.find(child => child.textContent === label).fire("click"),
    asked: op => fx.requests.filter(entry => entry.body.op === op).map(entry => entry.body),
  };
}

test("the running SSH connection offers a change that asks only for the HTTPS address", async t => {
  const fx = await openChange(t, {change: "move", answers: {move: {error: "server_identity_mismatch"}}});
  assert.deepEqual(fx.labels(), ["Change connection…", "Add connection"]);
  fx.click("Change connection…");
  assert.equal(fx.nodes.get("profile-title").textContent, "Change connection");
  assert.equal(fx.nodes.get("profile-inputs").children.length, 2);
  assert.deepEqual(fx.labels(), ["Cancel", "Change connection"]);
  fx.form.onsubmit({preventDefault() {}});
  await flush();
  assert.deepEqual(fx.asked("move"), [{op: "move", fields: {url: "https://team.example.com", ca_file: ""}}]);
  assert.deepEqual(fx.asked("save"), []);
  assert.match(fx.status(), /did not prove that it leads to the Server this Workspace uses/);
  fx.click("Cancel");
  assert.deepEqual(fx.labels(), ["Change connection…", "Add connection"]);
});

test("choosing another entry leaves the change form", async t => {
  const fx = await openChange(t, {change: "move", answers: {save: {error: "invalid_name"}}});
  fx.click("Change connection…");
  fx.nodes.get("add-profile").fire("click");
  fx.form.onsubmit({preventDefault() {}});
  await flush();
  assert.deepEqual([fx.asked("move").length, fx.asked("save").length], [0, 1]);
});

test("Escape does not close Settings during a change", async t => {
  const fx = await openChange(t, {change: "move"});
  const escape = () => {
    let refused = false;
    fx.nodes.get("app-settings").fire("cancel", {preventDefault() { refused = true; }});
    return refused;
  };
  assert.equal(escape(), false);
  fx.click("Change connection…");
  fx.form.onsubmit({preventDefault() {}});
  assert.equal(escape(), true);
  await flush();
});

test("Settings opens although the connection cannot be read, and says how to settle the shown one", async t => {
  const fx = await openChange(t, {answers: {connection: {error: "unavailable"}}, notice: "change_unconfirmed"});
  assert.deepEqual(fx.labels(), ["Add connection"]);
  assert.match(fx.status(), /Quit TeamUp and open it again/);
});

test("a changed connection offers the way back and asks first", async t => {
  const fx = await openChange(t, {
    change: "return", previous: {transport: "ssh", host: "team", port: 8765},
    answers: {return: {state: "switching"}},
  });
  globalThis.window.confirm = () => false;
  fx.click("Return to SSH");
  await flush();
  assert.deepEqual(fx.asked("return"), []);
  globalThis.window.confirm = () => true;
  fx.click("Return to SSH");
  await flush();
  assert.deepEqual(fx.asked("return"), [{op: "return"}]);
  assert.match(fx.status(), /Opening the earlier connection/);
});

test("a return that fails is explained for the earlier connection, SSH or local", async t => {
  for (const [previous, label, words] of [
    [{transport: "ssh", host: "team", port: 8765}, "Return to SSH", /^SSH connected, but that port/],
    [{transport: "http", origin: "http://127.0.0.1:8765"}, "Return to the earlier connection", /that the Server is running\.$/],
  ]) {
    const fx = await openChange(t, {change: "return", previous, answers: {return: {error: "server_unavailable"}}});
    globalThis.window.confirm = () => true;
    fx.click(label);
    await flush();
    assert.match(fx.status(), words);
    await fx.restore();
  }
});

test("a host or profile without a change shows no action, and an undone change is said", async t => {
  const old = await openChange(t, {change: "move", moves: false});
  assert.deepEqual(old.labels(), ["Add connection"]);
  assert.deepEqual(old.asked("connection"), []);
  await old.restore();
  const none = await openChange(t, {change: null, notice: "migration_rolled_back"});
  assert.deepEqual(none.labels(), ["Add connection"]);
  assert.match(none.status(), /uses its earlier connection again/);
});

test("the SSH offer names the way back first and selecting it asks for the return", async t => {
  const fx = await openChange(t, {change: "return", answers: {
    alternatives: {alternatives: [{id: "lab", name: "Lab", transport: "ssh"}], previous: {id: "work", name: "Work"}},
    return: {error: "sign_in_required"},
  }});
  const {connectionAlternatives, selectConnection} = await import(
    "../../../../../../client/shared/src/teamup_client/console/console-settings.mjs");
  const offers = await connectionAlternatives();
  assert.deepEqual(offers, [
    {id: "work", name: "Work", transport: "ssh", previous: true}, {id: "lab", name: "Lab", transport: "ssh"},
  ]);
  await assert.rejects(selectConnection("work", offers[0]), {explanation: "Sign in to this Workspace first, then try again."});
  assert.deepEqual(fx.asked("select"), []);
});
