// The views of the desktop window (#575): which profile a page belongs to,
// which one is served, and when a launcher runs.
const assert = require("node:assert/strict");
const {createHash} = require("node:crypto");
const test = require("node:test");
const {createViews, loadPage} = require("../../../../client/shared/desktop/views.cjs");

const base = "/home/test/client.json", work = "/home/test/profiles/work/client.json", lab = "/home/test/profiles/lab/client.json";
const originOf = config => config === base ? "teamup://console"
  : "teamup://console-" + createHash("sha256").update(config).digest("hex").slice(0, 16);
const tick = () => new Promise(done => setImmediate(done));

function fixture() {
  const run = {now: 0, loads: [], notices: [], launches: [], events: [], served: []};
  run.views = createViews({
    base, now: () => run.now, load: url => run.loads.push(url), notice: {show: reason => run.notices.push(reason)},
    create: page => ({
      endpoints: page.endpoints(() => new Promise((resolve, reject) => run.launches.push({config: page.config, resolve, reject}))),
      handle: request => { run.served.push([page.config, request.url]); return new Response("ok"); },
      enter: () => run.events.push("enter " + page.config),
      leave: () => run.events.push("leave " + page.config),
    }),
  });
  run.ask = (config, path = "/api/workspace", initiatorOrigin = originOf(config)) =>
    run.views.handle(Object.assign(new Request(originOf(config) + path), {initiatorOrigin}));
  return run;
}

test("each profile has its own page origin and the original one keeps its own", () => {
  const {views} = fixture();
  for (const config of [base, work, lab]) {
    views.show(config);
    assert.equal(views.shown.url, originOf(config) + "/");
  }
});

test("only the shown profile is served, whoever asks", async () => {
  const run = fixture();
  run.views.show(base);
  assert.deepEqual(run.loads, [], "the first view is loaded by the window that opens");
  assert.equal((await run.ask(base)).status, 200);
  run.views.show(work);
  assert.deepEqual(run.loads, [originOf(work) + "/"]);
  assert.deepEqual(run.events, ["enter " + base, "leave " + base, "enter " + work]);
  run.served = [];
  for (const [config, path] of [[base, "/api/workspace"], [base, "/api/login"], [base, "/api/settings"], [base, "/console.js"], [lab, "/api/room"]]) {
    const refused = await run.ask(config, path);
    assert.equal(refused.status, 409);
    assert.deepEqual(await refused.json(), {error: "profile_not_shown"});
  }
  assert.deepEqual(run.served, []);
  assert.deepEqual(run.loads.length, 1);
  assert.equal((await run.ask(work)).status, 200);
});

test("a page of a profile that is no longer shown is replaced when the window asks for it", async () => {
  const run = fixture();
  run.views.show(base);
  run.views.show(work);
  assert.equal((await run.ask(base, "/", null)).status, 409);
  assert.deepEqual(run.loads, [originOf(work) + "/", originOf(work) + "/"]);
  // A script cannot cause that.
  await run.ask(base, "/", originOf(base));
  assert.equal(run.loads.length, 2);
});

test("opening a profile leaves the window alone and says why it failed", async () => {
  const run = fixture();
  run.views.show(base);
  const outcome = async (config, settle) => {
    const pending = run.views.prepare(config).then(() => "opened", error => error.code);
    settle(run.launches.at(-1));
    return pending;
  };
  assert.equal(await outcome(work, ({resolve}) => resolve({port: 1})), "opened");
  assert.equal(await outcome(work, ({reject}) => reject(new Error("private detail"))), "client_startup_failed");
  assert.equal(await outcome(work, ({reject}) => reject(Object.assign(new Error(), {reason: "runtime_missing"}))), "runtime_missing");
  assert.equal(await outcome(work, ({resolve}) => resolve({setupStatus: {}})), "profile_missing");
  assert.equal(await outcome(base, ({resolve}) => resolve({setupStatus: {}})), "opened");
  assert.equal(run.views.shown.url, originOf(base) + "/");
  assert.deepEqual(run.loads, []);
  // The hidden view's failure did not reach the text of the shown one.
  assert.ok(!run.notices.includes("runtime_missing"));
});

test("a launch at work is shared, and coming back asks the launcher again", async () => {
  const run = fixture();
  run.views.show(base);
  const first = run.views.prepare(work), second = run.views.prepare(work);
  assert.equal(run.launches.length, 1);
  run.launches[0].resolve({port: 1});
  await Promise.all([first, second]);
  run.views.show(work);
  assert.equal((await run.views.shown.endpoints.get()).port, 1);
  assert.equal(run.launches.length, 1, "the page uses the answer of that launch");
  const back = run.views.prepare(base);
  assert.equal(run.launches.length, 2);
  run.launches[1].resolve({port: 2});
  await back;
});

test("a profile that is not shown starts no Client by itself", async () => {
  const run = fixture();
  run.views.show(base);
  const {endpoints} = run.views.shown;
  const kept = endpoints.get();
  run.launches[0].resolve({port: 1});
  assert.equal((await kept).port, 1);
  run.views.show(work);
  assert.equal(await endpoints.get(), await kept, "a late step still finds its own Client");
  endpoints.reset(kept);
  assert.equal(await endpoints.get(), null);
  assert.equal(run.launches.length, 1);
});

test("the startup text follows the profile that is shown", async () => {
  const run = fixture();
  run.views.show(base);
  void run.views.shown.endpoints.get().catch(() => {});
  run.launches[0].reject(Object.assign(new Error(), {reason: "home_unknown"}));
  await tick();
  assert.equal(run.notices.at(-1), "home_unknown");
  run.views.show(work);
  assert.equal(run.notices.at(-1), undefined);
  run.views.show(base);
  assert.equal(run.notices.at(-1), "home_unknown");
});

test("an interrupted page load is no error, any other failure is", async () => {
  const window = code => ({loadURL: async () => { if (code) throw Object.assign(new Error(code), {code}); }});
  assert.equal(await loadPage(window(), "x"), true);
  assert.equal(await loadPage(window("ERR_ABORTED"), "x"), false);
  await assert.rejects(loadPage(window("ERR_FAILED"), "x"));
});

test("renewing the shown profile keeps its origin and nothing else (#577)", async () => {
  const run = fixture();
  run.views.show(base);
  const before = run.views.shown;
  void before.endpoints.get().catch(() => {});
  run.views.renew();
  const {shown} = run.views;
  assert.notEqual(shown, before);
  assert.equal(shown.url, before.url);
  assert.deepEqual(run.loads, [shown.url]);
  // The menu and the Admin window of the former view go.
  assert.deepEqual(run.events, ["enter " + base, "leave " + base, "enter " + base]);
  // An answer for the former view changes nothing, and the new one asks again.
  const notices = run.notices.length;
  run.launches[0].reject(Object.assign(new Error(), {reason: "home_unknown"}));
  await tick();
  assert.equal(run.notices.length, notices);
  void shown.endpoints.get().catch(() => {});
  assert.equal(run.launches.length, 2);
});
