// Switching profiles in one window (#575, docs/modules/profile-switching.md):
// each desktop host's own main module against a stand-in Electron, with the
// real settings bridge, views, protocol handler, sign-in and Admin window, and
// a stand-in Client for each profile. Only the launcher process, the settings
// helper process and the Keychain are replaced.
const assert = require("node:assert/strict");
const {createHash} = require("node:crypto");
const {EventEmitter, once} = require("node:events");
const {mkdir, mkdtemp, readFile, rm, writeFile} = require("node:fs/promises");
const http = require("node:http");
const {createRequire} = require("node:module");
const {tmpdir} = require("node:os");
const {dirname, join, resolve} = require("node:path");
const test = require("node:test");
const {promisify} = require("node:util");
const {runInNewContext} = require("node:vm");

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(done => setImmediate(done)); };
async function until(condition, what) {
  for (let i = 0; i < 1000; i++) {
    if (condition()) return;
    await new Promise(done => setTimeout(done, 2));
  }
  assert.fail("never happened: " + what);
}

// One profile's Client: it answers with its own name and can hold an answer back.
async function startClient(t, name, sockets) {
  const client = {name, seen: [], held: new Map(), replies: {}, token: name[0].repeat(43)};
  const server = http.createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = Buffer.concat(chunks).toString();
    client.seen.push(request.method + " " + request.url + (body && " " + body));
    const hold = client.held.get(request.method + " " + request.url);
    if (hold) await new Promise(done => hold.push(done));
    const reply = client.replies[request.method + " " + request.url] ?? {state: "unmanaged", owner: name};
    response.statusCode = reply.status ?? 200;
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify(reply.body ?? reply));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const stop = [server];
  if (sockets) {
    const folder = "/tmp/teamup-console-test_" + process.pid + "_" + Math.random().toString(36).slice(2, 8);
    await mkdir(folder, {mode: 0o700});
    t.after(() => rm(folder, {recursive: true, force: true}));
    const login = http.createServer(server.listeners("request")[0]);
    login.listen(join(folder, "login.sock"));
    await once(login, "listening");
    stop.push(login);
    client.socket = join(folder, "login.sock");
  }
  t.after(() => { for (const one of stop) { one.closeAllConnections(); one.close(); } });
  client.hold = key => { const waiting = []; client.held.set(key, waiting); return () => { client.held.delete(key); for (const done of waiting) done(); }; };
  client.address = "http://127.0.0.1:" + server.address().port + "/#" + client.token + "\n" + (client.socket ? client.socket + "\n" : "");
  client.saw = text => client.seen.filter(line => line.includes(text)).length;
  return client;
}

async function start(t, host, {changing, restart, answers = {}} = {}) {
  const main = resolve(__dirname, "../../../../client", host.folder, "desktop/main.cjs");
  const directory = await mkdtemp(join(tmpdir(), "teamup-switch-host-"));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const base = join(directory, "client.json");
  const run = {windows: [], dialogs: [], left: [], keychain: [], saved: new Map(), launches: [], menu: {}, partitions: [], ipc: {}, now: 1e6, launchHold: null, launchFails: null};
  const paths = {home: base, work: join(directory, "work.json"), lab: join(directory, "lab.json")};
  const originOf = name => "teamup://console" + (name === "home" ? "" : "-" + createHash("sha256").update(paths[name]).digest("hex").slice(0, 16));
  run.paths = paths;
  run.clients = {};
  for (const name of Object.keys(paths)) run.clients[name] = await startClient(t, name, host.sockets);
  // The hosts name the catalog after the base profile, and WSL after its distribution too.
  const key = createHash("sha256").update(JSON.stringify([base, host.namespace])).digest("hex").slice(0, 16);
  const catalog = join(directory, "connections-" + key + ".json");
  const record = name => ({id: name, name, provider: "http", mode: "native", fields: {url: name}, config: paths[name]});
  await writeFile(catalog, JSON.stringify({profiles: [record("work"), record("lab")], active: "default",
    ...(changing ? {changing: changing.map(name => paths[name])} : {}),
    ...(restart ? {restart: restart.map(name => paths[name])} : {})}));
  run.catalog = async () => JSON.parse(await readFile(catalog, "utf8"));
  run.selected = async () => (await run.catalog()).active;

  const launch = async config => {
    const name = Object.keys(paths).find(key => paths[key] === config);
    run.launches.push(name);
    const hold = run.launchHold?.[name];
    if (hold) await new Promise(done => hold.push(done));
    if (run.launchFails?.[name]) throw Object.assign(new Error("private detail"), {code: 83, stderr: "private detail"});
    return {stdout: run.clients[name].address};
  };
  const app = Object.assign(new EventEmitter(), {
    isPackaged: false, getPath: () => directory, requestSingleInstanceLock: () => true,
    // Paths are chosen before this; only the packaged app offers Prepare for Update.
    whenReady: async () => { app.isPackaged = Boolean(host.packaged); },
    quit: () => run.left.push("quit"), relaunch: () => run.left.push("relaunch"), setAppUserModelId() {}, setAboutPanelOptions() {},
  });
  class Window extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      run.windows.push(this);
      const contents = this.webContents = Object.assign(new EventEmitter(), {
        setWindowOpenHandler() {}, async executeJavaScriptInIsolatedWorld() {},
        reload: () => run.reload(), mainFrame: {}, navigationHistory: {clear: () => { this.cleared = (this.cleared ?? 0) + 1; }},
      });
      contents.mainFrame.top = contents;
    }
    show() { this.visible = true; }
    focus() {}
    isMinimized() { return false; }
    isDestroyed() { return Boolean(this.gone); }
    destroy() { if (!this.gone) { this.gone = true; this.emit("closed"); } }
    async loadFile() {}
    async loadURL(url) {
      this.webContents.emit("did-start-navigation", {isMainFrame: true, isSameDocument: false});
      if (this.options.title === "TeamUp") {
        run.window = this;
        const page = await run.handle(Object.assign(new Request(url), {initiatorOrigin: undefined}));
        assert.equal(page.status, 200);
        run.page = url.slice(0, -1);
      } else {
        this.url = url;
        this.webContents.emit("did-navigate", {}, url, 200);
      }
      this.emit("ready-to-show");
    }
  }
  const menuItem = id => run.menu[id] ??= {enabled: false, visible: false};
  let template;
  const electron = {
    app, BrowserWindow: Window,
    Menu: {
      buildFromTemplate: items => items, setApplicationMenu: items => { template = items.flatMap(item => item.submenu ?? []); },
      getApplicationMenu: () => ({getMenuItemById: menuItem}),
    },
    dialog: {
      showErrorBox: title => run.dialogs.push(title),
      showMessageBox: async ({message}) => { run.dialogs.push(message); },
      showOpenDialog: async () => ({filePaths: []}),
    },
    ipcMain: {handle(name, listener) { run.ipc[name] = listener; }},
    protocol: {registerSchemesAsPrivileged() {}}, safeStorage: {}, shell: {},
    session: {fromPartition: name => {
      run.partitions.push(name);
      return Object.assign(new EventEmitter(), {
        protocol: {handle(scheme, handler) { if (scheme === "teamup") run.handle = handler; }, unhandle() {}},
        webRequest: {onBeforeRequest() {}}, setPermissionCheckHandler() {}, setPermissionRequestHandler() {}, fetch() {},
      });
    }},
  };
  const load = createRequire(main);
  run.asked = [];
  run.answers = answers;
  const helper = async input => {
    run.asked.push(input);
    if (input.op === "describe") return {providers: [{id: "http", mode: "native", fields: [{id: "url"}]}], moves: true};
    if (input.op === "personal" && !run.answers.personal) return {running: input.configs.map(() => false)};
    return run.answers[input.op]?.(input) ?? {state: "present"};
  };
  const settings = load("../../shared/desktop/settings.cjs");
  const fakes = {
    electron, "node:perf_hooks": {performance: {now: () => run.now}},
    "../../shared/desktop/settings.cjs": {...settings, runHelper: (_command, input) => helper(input)},
    ...host.fakes({launch, run, directory}),
  };
  runInNewContext(await readFile(main, "utf8"), {
    __dirname: dirname(main), require: id => fakes[id] ?? load(id), setImmediate, Promise, URL, Request, Response,
    process: {platform: host.platform, arch: "arm64", resourcesPath: directory, env: {
      TEAMUP_DESKTOP_CONFIG: base, TEAMUP_DESKTOP_STATE_DIR: directory, TEAMUP_DESKTOP_RUNTIME: join(directory, "runtime"),
    }},
  }, {filename: main});
  await until(() => run.page, "the window opened");

  // A request of a page, by default of the one on screen.
  run.send = (path, body, page = run.page) => run.handle(Object.assign(new Request(page + path, body && {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  }), {initiatorOrigin: page}));
  run.ask = async (...args) => (await run.send(...args)).json();
  run.settings = (body, page) => run.ask("/api/settings", body, page);
  run.reload = () => { run.window.webContents.emit("did-start-navigation", {isMainFrame: true, isSameDocument: false}); };
  run.click = id => template.find(item => item.id === id).click();
  run.choose = async (name, state = {state: "switching"}) => {
    assert.deepEqual(await run.settings({op: "select", id: name === "home" ? "default" : name}), state);
    if (state.state) await until(() => run.page === originOf(name), "the page of " + name);
  };
  run.origin = originOf;
  return run;
}

const windows = {
  label: "WSL", folder: "windows-wsl", platform: "win32", namespace: "default",
  fakes: ({launch}) => ({"./launcher-command.cjs": {
    launchConsole: ({settingsCommand, environment}) => settingsCommand ? ["helper"] : launch(environment.TEAMUP_DESKTOP_CONFIG),
    runtimePath: async file => file,
  }}),
};
const macos = {
  label: "macOS", folder: "macos", platform: "darwin", namespace: "", sockets: true,
  fakes: ({launch, run, directory}) => {
    const execFile = () => assert.fail("the promise form is used");
    execFile[promisify.custom] = (_command, args) => launch(args[args.indexOf("--config") + 1]);
    return {
      "node:os": {userInfo: () => ({homedir: directory})}, "node:child_process": {execFile},
      "./keychain.cjs": {createKeychain: () => ({
        get: async profile => { run.keychain.push(["get", profile]); return run.saved.get(profile) ?? null; },
        put: async (profile, value) => { run.keychain.push(["put", profile]); run.saved.set(profile, value); },
        forget: async profile => { run.keychain.push(["forget", profile]); run.saved.delete(profile); },
      })},
    };
  },
};
// The private login socket of the macOS host is a Unix path.
const unix = {skip: process.platform === "win32" ? "the macOS host uses Unix sockets" : false};

for (const host of [windows, macos]) {
  const options = host === macos ? unix : {};
  const check = (name, body, setup) => test(`${host.label}: ${name}`, options, async t => body(await start(t, host, setup), t));

  // A change of the shown profile's connection (docs/modules/client-console.md, #577).
  check("a completed change opens the same profile again in the same window", async run => {
    let finish;
    run.answers.move = () => new Promise(done => { finish = done; });
    await run.choose("work");
    const {page} = run, launches = run.launches.length, cleared = run.window.cleared;
    const changed = run.settings({op: "move", fields: {url: "https://team.example.com"}});
    await until(() => finish, "the change began");
    // The Client was stopped, so the page asks for it, and waits.
    run.clients.work.replies["GET /api/workspace"] = {status: 401, body: {state: "unauthorized"}};
    await run.send("/api/workspace");
    void run.send("/api/workspace");
    await settle();
    assert.equal(run.launches.length, launches);
    run.clients.work.replies = {};
    finish({state: "changed", provider: "https", fields: {url: "https://team.example.com"}});
    assert.deepEqual(await changed, {state: "switching"});
    await until(() => run.window.cleared > cleared, "the page was loaded again");
    assert.equal(run.page, page);
    assert.equal((await run.ask("/api/workspace")).owner, "work");
    assert.ok(run.launches.length > launches);
    assert.ok(run.launches.slice(launches).every(name => name === "work"));
    assert.deepEqual([run.left, run.dialogs, run.windows.length], [[], [], 1]);
    assert.equal((await run.catalog()).changing, undefined);
    assert.equal(await run.selected(), "work");
  });

  check("a refused change leaves the page, and its Client starts again", async run => {
    run.answers.move = () => ({error: "client_not_stopped"});
    const launches = run.launches.length, {cleared} = run.window;
    assert.deepEqual(await run.settings({op: "move", fields: {url: "https://team.example.com"}}), {error: "client_not_stopped"});
    await until(() => run.launches.length > launches, "the Client was started");
    assert.equal(run.window.cleared, cleared);
    assert.equal((await run.ask("/api/workspace")).owner, "home");
    assert.deepEqual(run.left, []);
  });

  check("an unsettled change is settled before the switch to its profile starts a Client", async run => {
    let finish;
    run.answers.resume = () => new Promise(done => { finish = done; });
    const {page} = run;
    const chosen = run.settings({op: "select", id: "work"});
    await until(() => finish, "the change is being settled");
    await settle();
    assert.ok(!run.launches.includes("work"));
    assert.equal((await run.ask("/api/workspace")).owner, "home");
    assert.equal(run.page, page);
    finish({state: "unchanged", provider: "http", fields: {url: "work"}});
    assert.deepEqual(await chosen, {state: "switching"});
    await until(() => run.page === run.origin("work"), "the page of work");
    assert.deepEqual(run.launches.filter(name => name === "work"), ["work"]);
    assert.deepEqual((await run.catalog()).changing, [run.paths.lab], "another profile's mark stays");
    assert.deepEqual(run.asked.filter(({op}) => op === "resume").map(({config}) => config), [run.paths.work]);
  }, {changing: ["work", "lab"]});

  check("the same window moves to the other profile and back, and asks only its Client", async run => {
    const {home, work} = run.clients;
    assert.equal((await run.ask("/api/workspace")).owner, "home");
    await run.choose("work");
    assert.equal(await run.selected(), "work");
    const before = home.seen.length;
    assert.equal((await run.ask("/api/workspace")).owner, "work");
    assert.equal((await run.ask("/api/destination")).profile_name, "work");
    assert.equal(home.seen.length, before, "nothing is sent to the previous Client");
    await run.choose("home");
    assert.equal((await run.ask("/api/workspace")).owner, "home");
    assert.equal(run.windows.length, 1);
    assert.deepEqual(run.left, []);
    assert.deepEqual(run.dialogs, []);
    assert.equal(run.window.cleared, 2);
    assert.ok(work.seen.length > 0);
  });

  check("a page that was left gets nothing and sends nothing", async run => {
    const {home, work} = run.clients;
    const old = run.page;
    await run.choose("work");
    const seen = [home.seen.length, work.seen.length];
    for (const [path, body] of [["/api/workspace"], ["/api/room?room=1"], ["/api/login", {username: "a", password: "b"}],
      ["/api/settings", {op: "select", id: "lab"}], ["/api/destination"], ["/console.js"]]) {
      const answer = await run.send(path, body, old);
      assert.equal(answer.status, 409, path);
      assert.deepEqual(await answer.json(), {error: "profile_not_shown"});
    }
    // A page cannot use the origin of another one either.
    const foreign = await run.handle(Object.assign(new Request(run.page + "/api/workspace"), {initiatorOrigin: old}));
    assert.equal(foreign.status, 403);
    assert.deepEqual([home.seen.length, work.seen.length], seen);
    assert.equal(await run.selected(), "work");
  });

  check("a late answer belongs to the page that asked", async run => {
    const {home, work} = run.clients;
    const release = home.hold("GET /api/room?room=1");
    const late = run.ask("/api/room?room=1");
    await until(() => home.saw("/api/room"), "the read");
    await run.choose("work");
    assert.equal((await run.ask("/api/room?room=1")).owner, "work");
    release();
    assert.equal((await late).owner, "home");
    assert.equal((await run.ask("/api/workspace")).owner, "work");
    assert.equal(work.saw("/api/room"), 1);
  });

  check("a failed selection leaves the previous Workspace usable", async run => {
    run.launchFails = {work: true};
    await run.choose("work", {error: "runtime_missing"});
    assert.equal(run.page, run.origin("home"));
    assert.equal(await run.selected(), "default");
    assert.equal((await run.ask("/api/workspace")).owner, "home");
    assert.deepEqual(run.dialogs, []);
    run.launchFails = null;
    await run.choose("work");
    assert.equal((await run.ask("/api/workspace")).owner, "work");
  });

  check("of rapid selections the last one is shown", async run => {
    const slow = [];
    run.launchHold = {work: slow};
    const first = run.settings({op: "select", id: "work"});
    await until(() => slow.length, "the launch");
    assert.equal((await run.ask("/api/workspace")).owner, "home", "usable while the other opens");
    await run.choose("lab");
    slow.shift()();
    assert.deepEqual(await first, {error: "superseded"});
    await settle();
    assert.equal(run.page, run.origin("lab"));
    assert.equal(await run.selected(), "lab");
    assert.equal((await run.ask("/api/workspace")).owner, "lab");
  });

  check("closing or reloading the window withdraws a selection", async run => {
    for (const leave of [() => run.reload(), () => run.window.destroy()]) {
      const slow = [];
      run.launchHold = {work: slow};
      const pending = run.settings({op: "select", id: "work"});
      await until(() => slow.length, "the launch");
      leave();
      slow.shift()();
      assert.deepEqual(await pending, {error: "superseded"});
      assert.equal(await run.selected(), "default");
      assert.equal(run.page, run.origin("home"));
    }
  });

  check("coming back finds the profile's own running Client", async (run, t) => {
    await run.choose("work");
    await run.choose("home");
    assert.deepEqual(run.launches, ["home", "work", "home"], "the launcher attaches again");
    // A Client that was replaced meanwhile is found, not the remembered address.
    const {work} = run.clients;
    const seen = work.seen.length;
    run.clients.work = await startClient(t, "work again", host.sockets);
    await run.choose("work");
    assert.equal((await run.ask("/api/workspace")).owner, "work again");
    assert.equal(work.seen.length, seen);
  });
}

const signedOut = scope => ({"GET /api/login": {state: "sign_in_required", remember_scope: scope}});
const mac = (name, body) => test(`macOS: ${name}`, unix, async t => body(await start(t, macos), t));

mac("a saved sign-in is used only for the profile that is shown", async run => {
  const {home, work} = run.clients;
  Object.assign(home.replies, signedOut("h".repeat(64)));
  Object.assign(work.replies, signedOut("w".repeat(64)), {"POST /api/login": {state: "ready"}});
  const workFile = run.paths.work;
  run.saved.set(workFile, {username: "worker", password: "work-password", scope: "w".repeat(64)});
  // Opened, but withdrawn: no Keychain item is read and no password is sent.
  const slow = [];
  run.launchHold = {work: slow};
  const pending = run.settings({op: "select", id: "work"});
  await until(() => slow.length, "the launch");
  await run.settings({op: "cancel"});
  slow.shift()();
  assert.deepEqual(await pending, {error: "superseded"});
  await settle();
  assert.ok(!run.keychain.some(([, profile]) => profile === workFile));
  assert.equal(work.saw("POST /api/login"), 0);
  run.launchHold = null;
  await run.choose("work");
  await until(() => work.saw("work-password") === 1, "the automatic sign-in");
  assert.equal(home.saw("work-password"), 0);
});

mac("leaving a profile ends its automatic sign-in, and nothing starts it again", async run => {
  const {home} = run.clients;
  const homeFile = run.paths.home;
  await run.choose("work");
  Object.assign(home.replies, signedOut("h".repeat(64)), {"POST /api/login": {status: 503, body: {state: "unavailable"}}});
  run.saved.set(homeFile, {username: "homer", password: "home-password", scope: "h".repeat(64)});
  await run.choose("home");
  await until(() => home.saw("home-password") === 1, "the first try");
  // It is tried again every two seconds, but not once the window has left.
  const release = home.hold("GET /api/workspace");
  home.replies["GET /api/workspace"] = {status: 409, body: {state: "sign_in_required", reauthenticate: true}};
  const late = run.send("/api/workspace");
  await until(() => home.saw("GET /api/workspace"), "the poll");
  const reads = run.keychain.length;
  await run.choose("lab");
  release();
  await late;
  await new Promise(done => setTimeout(done, 2300));
  assert.equal(home.saw("home-password"), 1);
  assert.ok(!run.keychain.slice(reads).some(([, profile]) => profile === homeFile));
});

mac("Forget Saved Credentials acts on the shown profile only", async run => {
  await run.choose("work");
  await run.settings({op: "forget"});
  assert.deepEqual(run.keychain.filter(([op]) => op === "forget").map(([, profile]) => profile.split("/").at(-1)), ["work.json"]);
  // Its sign-in stays blocked; the other profile's does not.
  const {home} = run.clients;
  Object.assign(home.replies, signedOut("h".repeat(64)));
  const reads = run.keychain.length;
  await run.choose("home");
  await until(() => run.keychain.length > reads, "the lookup for the other profile");
  assert.match(run.keychain.at(-1)[1], /client\.json$/);
});

const admin = name => ({admin_url: "https://" + name + ".example/console/"});

mac("an Admin window closes with its profile, and a late one never opens", async run => {
  const {home, work} = run.clients;
  home.replies["GET /api/access"] = admin("home");
  work.replies["GET /api/access"] = admin("work");
  assert.deepEqual(await run.ask("/api/access"), admin("home"));
  assert.equal(run.menu.admin.visible, true);
  assert.deepEqual(await run.ask("/api/open-admin", undefined, run.page), {state: "not_found"});
  const open = () => run.handle(Object.assign(new Request(run.page + "/api/open-admin", {method: "POST"}), {initiatorOrigin: run.page}));
  assert.equal((await open()).status, 200);
  const window = run.windows.at(-1);
  assert.equal(window.options.title, "TeamUp Admin");
  // A session that was asked for before the switch is not handed out after it.
  const session = home.hold("POST /api/admin/session");
  home.replies["POST /api/admin/session"] = {...admin("home"), session: {access_token: "t".repeat(43), username: "homer", expires_at: 9}};
  const sender = window.webContents;
  const issued = run.ipc["teamup:admin-sign-in"]({sender, senderFrame: {parent: null, url: admin("home").admin_url}});
  await until(() => home.saw("/api/admin/session"), "the session request");
  await run.choose("work");
  assert.equal(window.gone, true);
  assert.equal(run.menu.admin.visible, false);
  session();
  assert.deepEqual(await issued, {status: 403, payload: null});
  // Open Admin, still asking for the address when the window leaves.
  const access = work.hold("GET /api/access");
  const opening = open();
  await until(() => work.saw("/api/access"), "the address");
  const count = run.windows.length;
  await run.choose("home");
  access();
  assert.notEqual((await opening).status, 200);
  assert.equal(run.windows.length, count);
  assert.equal(run.menu.admin.visible, false);
  assert.deepEqual(run.dialogs, []);
  const partitions = run.partitions.filter(name => name.startsWith("teamup-admin"));
  assert.deepEqual([...new Set(partitions)].length, partitions.length);
});

mac("the Connection menu shows and changes the shown profile", async run => {
  const {home, work} = run.clients;
  home.replies["GET /api/connection"] = {state: "ready", intent: "connected"};
  work.replies["GET /api/connection"] = {state: "disconnected", intent: "disconnected"};
  await run.ask("/api/connection");
  assert.deepEqual([run.menu["connection-disconnect"].enabled, run.menu["connection-reconnect"].enabled], [true, false]);
  const release = home.hold("POST /api/connection");
  run.click("connection-disconnect");
  await until(() => home.saw("POST /api/connection"), "the disconnect");
  await run.choose("work");
  assert.deepEqual([run.menu["connection-disconnect"].enabled, run.menu["connection-reconnect"].enabled], [false, true]);
  home.replies["POST /api/connection"] = {status: 503, body: {state: "unavailable"}};
  home.replies["GET /api/connection"] = {status: 503, body: {state: "unavailable"}};
  release();
  await settle();
  await new Promise(done => setTimeout(done, 50));
  assert.deepEqual(run.dialogs, [], "the failure of a profile that is not shown opens no dialog");
  assert.deepEqual([run.menu["connection-disconnect"].enabled, run.menu["connection-reconnect"].enabled], [false, true]);
  assert.equal(work.saw("POST /api/connection"), 0);
  work.replies["POST /api/connection"] = {state: "connecting", intent: "connected"};
  run.click("connection-reconnect");
  await until(() => work.saw("POST /api/connection"), "the reconnect");
});

mac("the window does not move under an open password sheet", async run => {
  run.clients.home.replies["GET /api/login"] = {state: "ready"};
  await run.settings({op: "password"});
  const sheet = run.windows.at(-1);
  assert.equal(sheet.options.title, "Change Password");
  await run.choose("work", {error: "switching"});
  assert.equal(run.page, run.origin("home"));
  sheet.destroy();
  await run.choose("work");
});

mac("a disconnect that finishes late does not change the menu of the next profile", async run => {
  const {home, work} = run.clients;
  home.replies["GET /api/connection"] = work.replies["GET /api/connection"] = {state: "ready", intent: "connected"};
  home.replies["POST /api/connection"] = {state: "disconnected", intent: "disconnected"};
  await run.ask("/api/connection");
  const release = home.hold("POST /api/connection");
  run.click("connection-disconnect");
  await until(() => home.saw("POST /api/connection"), "the disconnect");
  await run.choose("work");
  release();
  await new Promise(done => setTimeout(done, 50));
  assert.deepEqual([run.menu["connection-disconnect"].enabled, run.menu["connection-reconnect"].enabled], [true, false]);
  // It did take effect where it was asked for.
  home.replies["GET /api/connection"] = home.replies["POST /api/connection"];
  await run.choose("home");
  assert.deepEqual([run.menu["connection-disconnect"].enabled, run.menu["connection-reconnect"].enabled], [false, true]);
});

const updating = {
  ...macos, packaged: true,
  fakes: options => {
    const protocol = require("../../../../client/macos/desktop/console-protocol.cjs");
    return {...macos.fakes(options), "./console-protocol.cjs": {
      ...protocol, requestUpdateStop: (endpoint, limits) => protocol.requestUpdateStop(endpoint, {...limits, timeoutMs: 50}),
    }};
  },
};
const stopping = "POST /api/connection/stop-for-update";

test("macOS: the window does not move once an update is being prepared", unix, async t => {
  const run = await start(t, updating);
  const {home} = run.clients;
  assert.equal((await run.ask("/api/workspace")).owner, "home");
  home.replies[stopping] = {state: "stopping"};
  const release = home.hold(stopping);
  const update = run.settings({op: "update"});
  await until(() => home.saw("stop-for-update"), "the stop");
  const waiting = run.settings({op: "select", id: "work"});
  await rm(home.socket);
  release();
  await update;
  assert.deepEqual(run.left, ["quit"]);
  assert.deepEqual(await waiting, {error: "switching"});
  assert.equal(await run.selected(), "default");
  assert.ok(!run.launches.includes("work"));
});

test("macOS: a profile whose update stop was not confirmed opens again on return", unix, async t => {
  const run = await start(t, updating);
  const {home} = run.clients;
  assert.equal((await run.ask("/api/workspace")).owner, "home");
  home.replies[stopping] = {state: "stopping"};
  await run.settings({op: "update"});
  assert.deepEqual(run.dialogs, ["TeamUp could not confirm the Client stopped."]);
  assert.notEqual((await run.ask("/api/workspace")).owner, "home", "its Client may be stopping");
  await run.choose("work");
  await run.choose("home");
  assert.equal((await run.ask("/api/workspace")).owner, "home");
});

test("macOS: an update ends the personal Servers of profiles that are not shown", unix, async t => {
  const run = await start(t, updating);
  const {home} = run.clients;
  home.replies[stopping] = {state: "stopping"};
  assert.equal((await run.ask("/api/workspace")).owner, "home");
  run.answers.personal = ({configs}) => ({running: configs.map(config => config === run.paths.lab)});
  run.answers.stop_personal = () => ({stopped: [false]});
  const release = home.hold(stopping);
  const update = run.settings({op: "update"});
  await until(() => home.saw("stop-for-update"), "the stop");
  assert.ok(!run.asked.some(({op}) => op === "personal"), "the shown Client can still refuse");
  await rm(home.socket);
  release();
  await update;
  // One of them did not end: the app stays, and starts it again.
  assert.deepEqual([run.left, run.dialogs], [[], ["TeamUp could not confirm the Client stopped."]]);
  assert.deepEqual(run.asked.at(-1), {op: "stop_personal", configs: [run.paths.lab]});
  await until(() => run.launches.includes("lab"), "its Client starts again");
  while ((await run.catalog()).restart) await settle();
  assert.equal(run.page, run.origin("home"));
});

test("macOS: an update that goes ahead starts no stopped Client again before the app quits", unix, async t => {
  const run = await start(t, updating);
  const {home} = run.clients;
  home.replies[stopping] = {state: "stopping"};
  assert.equal((await run.ask("/api/workspace")).owner, "home");
  run.answers.personal = ({configs}) => ({running: configs.map(config => config === run.paths.lab)});
  run.answers.stop_personal = () => ({stopped: [true]});
  const release = home.hold(stopping);
  const update = run.settings({op: "update"});
  await until(() => home.saw("stop-for-update"), "the stop");
  await rm(home.socket);
  release();
  await update;
  await new Promise(done => setTimeout(done, 50));
  assert.deepEqual([run.left, run.dialogs], [["quit"], []]);
  assert.ok(!run.launches.includes("lab"), "its Server would run while the app is replaced");
  // The note stays for the next start of the app.
  assert.deepEqual((await run.catalog()).restart, [run.paths.lab]);
});

test("macOS: the start of the app brings back the Clients that an update stopped", unix, async t => {
  const run = await start(t, macos, {restart: ["lab"]});
  await until(() => run.launches.includes("lab"), "its Client starts");
  while ((await run.catalog()).restart) await settle();
  assert.equal(run.page, run.origin("home"));
  assert.ok(!run.launches.includes("work"));
});

mac("Open Admin that fails after its profile was left says nothing", async run => {
  const {home} = run.clients;
  home.replies["GET /api/access"] = {status: 503, body: {state: "unavailable"}};
  const release = home.hold("GET /api/access");
  run.click("admin");
  await until(() => home.saw("/api/access"), "the address");
  await run.choose("work");
  release();
  await new Promise(done => setTimeout(done, 50));
  assert.deepEqual(run.dialogs, []);
  await run.choose("home");
  run.click("admin");
  await until(() => run.dialogs.length, "the failure of the shown profile");
});

test("macOS: an Admin window that fails after its profile was left says nothing", unix, async t => {
  const failures = [];
  const run = await start(t, {...macos, fakes: options => ({...macos.fakes(options), "./admin-window.cjs": {
    createAdminWindow: () => ({
      open: () => new Promise((_, reject) => failures.push(() => reject(new Error("not loaded")))),
      close() {}, signIn() {},
    }),
  }})});
  const {home} = run.clients;
  home.replies["GET /api/access"] = admin("home");
  run.click("admin");
  await until(() => failures.length === 1, "the Admin window");
  await run.choose("work");
  failures[0]();
  await settle();
  assert.deepEqual(run.dialogs, []);
  await run.choose("home");
  run.click("admin");
  await until(() => failures.length === 2, "the next Admin window");
  failures[1]();
  await until(() => run.dialogs.length, "the failure of the shown profile");
});
