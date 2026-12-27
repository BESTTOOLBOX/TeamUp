"use strict";

// The profiles that this desktop window opened in this run, and the one that
// it shows (#575, docs/modules/profile-switching.md). Each profile is a view
// with its own page origin; switching loads the page again from another one.
const {createHash} = require("node:crypto");

const baseHost = "console";
// A profile can be created outside this window while the setup screen is shown
// (#831), so a setup answer, like a failed launch, only serves the requests that
// belong to the same attempt.
const attemptReuse = 1000;
// The renderer waits 6.5 seconds. The answer of a launch this slow may have come
// too late for it, and is kept beyond the renderer's 5 second poll.
const slowLaunch = 6000;
const lateAnswerReuse = 10000;

// The Client endpoint of one profile, and the launcher attempts that lead to it.
function createEndpoints({launch, now, shown, report}) {
  let promise = null;
  let failed;
  let running;
  let expires = Infinity;

  function start() {
    const started = now();
    const pending = launch();
    promise = running = pending;
    expires = Infinity;
    const settle = (reason, wait) => {
      if (running === pending) running = null;
      if (promise !== pending) return;
      endpoints.reason = reason;
      report();
      if (wait) expires = now() + wait;
    };
    pending.then(
      endpoint => settle(undefined, endpoint.setupStatus && (now() - started < slowLaunch ? attemptReuse : lateAnswerReuse)),
      error => { failed = pending; settle(error.reason, attemptReuse); });
    return pending;
  }

  const endpoints = {
    // Why the last launch failed (startup.cjs), if it did.
    reason: undefined,
    get() {
      // Only the shown profile starts a Client by itself.
      if (!shown()) return endpoints.usable ?? Promise.resolve(null);
      return promise && now() < expires ? promise : start();
    },
    // Ask the launcher again, unless it is already at work.
    fresh() { return running && running === promise ? running : start(); },
    // A request found this answer stale.
    reset(stale) { if (promise === stale && stale !== failed) promise = null; },
    drop() { promise = null; },
    set(endpoint) { promise = Promise.resolve(endpoint); expires = Infinity; },
    get usable() { return promise === failed ? null : promise; },
  };
  return endpoints;
}

// `create(page)` makes the platform's part of a view: {endpoints, handle,
// enter?, leave?}. `load(url)` loads a page in the window, if there is one.
function createViews({base, create, load, notice, now}) {
  const views = new Map();
  let shown;

  function viewOf(config) {
    if (views.has(config)) return views.get(config);
    const key = config === base ? "" : createHash("sha256").update(config).digest("hex").slice(0, 16);
    const host = baseHost + (key && "-" + key);
    const isShown = () => shown === view;
    const page = {
      config, key, origin: "teamup://" + host, shown: isShown,
      endpoints: launch => createEndpoints({
        launch, now, shown: isShown,
        report: () => { if (isShown()) notice.show(view.endpoints.reason); },
      }),
    };
    const view = {...create(page), config, host, url: page.origin + "/"};
    views.set(config, view);
    return view;
  }

  function activate(next) {
    const previous = shown;
    shown = next;
    previous?.leave?.();
    next.enter?.();
    notice.show(next.endpoints.reason);
    if (previous) load(next.url);
  }

  return {
    get shown() { return shown; },
    // Attach to the profile's Client or start it. The window does not change.
    async prepare(config) {
      let endpoint;
      try { endpoint = await viewOf(config).endpoints.fresh(); }
      catch (error) { throw Object.assign(error, {code: error.reason ?? "client_startup_failed"}); }
      // Only the original profile may be absent: it has the first-run screen.
      if (endpoint.setupStatus && config !== base) throw Object.assign(new Error("The profile is gone."), {code: "profile_missing"});
    },
    show(config) {
      const next = viewOf(config);
      if (next !== shown) activate(next);
    },
    // Show the same profile as after a start of the app: nothing that the window
    // knew about its Client, sign-in or connection remains (#577).
    renew() {
      const {config} = shown;
      views.delete(config);
      activate(viewOf(config));
    },
    async handle(request) {
      const target = new URL(request.url);
      if (target.host === shown.host) return shown.handle(request);
      // The window itself, for example Reload during a switch.
      if (target.pathname === "/" && !request.initiatorOrigin) load(shown.url);
      return Response.json({error: "profile_not_shown"}, {status: 409, headers: {"Cache-Control": "no-store"}});
    },
  };
}

// Whether the page was loaded. Another load that takes its place is no error.
async function loadPage(window, url) {
  try {
    await window.loadURL(url);
    return true;
  } catch (error) {
    if (error.code === "ERR_ABORTED") return false;
    throw error;
  }
}

module.exports = {createViews, loadPage};
