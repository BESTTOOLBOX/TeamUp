// Why the Client could not start, as the window shows it (#858).
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join, resolve} = require("node:path");
const test = require("node:test");
const {runInNewContext} = require("node:vm");

const root = resolve(__dirname, "../../../..");
const {createStartupNotice, startupReason} = require(join(root, "client/shared/desktop/startup.cjs"));

test("only the published exit statuses name a reason", () => {
  assert.equal(startupReason({code: 81}), "socket_path_too_long");
  assert.equal(startupReason({code: 82}), "home_unknown");
  assert.equal(startupReason({code: 83}), "runtime_missing");
  assert.deepEqual([84, 85, 86, 87, 88, 89, 90, 91].map(code => startupReason({code})), [
    "personal_server_unavailable", "personal_server_refused", "personal_server_unproven", "personal_data_newer",
    "personal_data_damaged", "personal_data_foreign", "personal_data_not_private", "personal_data_no_space"]);
  for (const error of [undefined, null, {}, {code: 0}, {code: 1}, {code: 80}, {code: 92}, {code: "81"}, {code: null}]) {
    assert.equal(startupReason(error, {localRuntime: true}), undefined);
  }
  assert.equal(startupReason({code: "ENOENT"}, {localRuntime: true}), "runtime_missing");
  assert.equal(startupReason({code: "ENOENT"}), undefined);
});

test("every launcher reports the statuses that the hosts read", () => {
  const names = {SOCKET_PATH_TOO_LONG: "socket_path_too_long", HOME_UNKNOWN: "home_unknown", RUNTIME_MISSING: "runtime_missing"};
  for (const [file, count] of [["macos/desktop/launch.py", 3], ["windows-wsl/desktop/launch.py", 3], ["windows-wsl/desktop/launch-wsl.py", 2]]) {
    const statuses = [...readFileSync(join(root, "client", file), "utf8").matchAll(/^([A-Z_]+) = ([0-9]+)\r?$/gm)]
      .filter(([, name]) => names[name]);
    assert.equal(statuses.length, count, file);
    for (const [, name, status] of statuses) assert.equal(startupReason({code: Number(status)}), names[name]);
  }
});

// A page with the startup message, run as the host's isolated world runs it.
function page(general) {
  const notice = {dataset: {}, writes: 0, value: general,
    get textContent() { return this.value; }, set textContent(text) { this.writes++; this.value = text; }};
  const listeners = [];
  const document = {querySelector: selector => selector === '#client-startup [role="status"]' ? notice : null};
  return {notice, load: () => listeners.forEach(listen => listen()), contents: {
    on: (event, listen) => { if (event === "did-finish-load") listeners.push(listen); },
    async executeJavaScriptInIsolatedWorld(world, [{code}]) { assert.ok(world > 0); runInNewContext(code, {document}); },
  }};
}
const settled = () => new Promise(done => setImmediate(done));

test("the notice replaces the general message and brings it back", async () => {
  const startup = createStartupNotice();
  const first = page("general");
  startup.attach(first.contents);
  startup.show();
  startup.show("home_unknown");
  await settled();
  assert.match(first.notice.value, /home directory/);
  startup.show("runtime_missing");
  await settled();
  assert.match(first.notice.value, /runtime is missing/);
  assert.equal(first.notice.writes, 2);
  for (const unknown of ["constructor", "<b>", {}, 81, undefined]) {
    startup.show("home_unknown");
    startup.show(unknown);
    await settled();
    assert.equal(first.notice.value, "general");
  }
  // A new window starts with the general message and gets the current reason.
  startup.show("socket_path_too_long");
  await settled();
  const second = page("general");
  startup.attach(second.contents);
  second.load();
  await settled();
  assert.match(second.notice.value, /too long/);
});

test("the messages name what a person has to change", async () => {
  const startup = createStartupNotice();
  const {notice, contents} = page("general");
  startup.attach(contents);
  startup.show("socket_path_too_long");
  await settled();
  for (const name of ["socket_path", "managed_ssh", "server_socket"]) assert.ok(notice.value.includes(name), name);
  assert.doesNotMatch(notice.value, /move/i);
  startup.show("home_unknown");
  await settled();
  for (const name of ["RUNTIME", "CONFIG", "STATE_DIR"]) assert.ok(notice.value.includes("TEAMUP_DESKTOP_" + name), name);
});

test("a window that has gone does not fail the launch", async () => {
  const startup = createStartupNotice();
  startup.show("home_unknown");
  startup.attach({on() {}, executeJavaScriptInIsolatedWorld() { throw new Error("Object has been destroyed"); }});
  startup.show("runtime_missing");
  await settled();
});

test("the bundled page publishes one place for the message", () => {
  const html = readFileSync(join(root, "client/shared/src/teamup_client/console/index.html"), "utf8");
  const block = /<div id="client-startup"[^>]*>([\s\S]*?)<\/div>/.exec(html)[1];
  assert.equal(block.match(/role="status"/g).length, 1);
});

for (const [platform, agent, home] of [
  ["darwin", "Mozilla/5.0 (Macintosh)", /in your home folder[.,]/],
  ["win32", "Mozilla/5.0 (Windows NT 10.0)", /in your home folder inside WSL[.,]/],
]) test(`${platform}: the window has the same sentence for a personal Server as its page (#574)`, async t => {
  const module = require.resolve("../../../../client/shared/desktop/startup.cjs");
  const set = (target, name, value) => {
    const before = Object.getOwnPropertyDescriptor(target, name);
    Object.defineProperty(target, name, {configurable: true, value});
    t.after(() => before ? Object.defineProperty(target, name, before) : delete target[name]);
  };
  const cached = require.cache[module];
  t.after(() => { require.cache[module] = cached; });
  delete require.cache[module];
  set(process, "platform", platform);
  set(globalThis, "navigator", {userAgent: agent});
  const desktop = require(module);
  const {personalProblems} = await import("../../../../client/shared/src/teamup_client/console/console-destination.mjs?" + platform);
  for (let status = 84; status < 92; status++) {
    const reason = desktop.startupReason({code: status});
    const view = page("General");
    const notice = desktop.createStartupNotice();
    notice.attach(view.contents);
    notice.show(reason);
    await new Promise(done => setImmediate(done));
    assert.equal(view.notice.value, personalProblems[reason], reason);
    assert.match(view.notice.value, home);
  }
});
