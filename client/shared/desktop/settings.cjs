"use strict";

const {spawn} = require("node:child_process");
const {randomUUID, createHash} = require("node:crypto");
const {mkdir, readFile, rename, rm, writeFile} = require("node:fs/promises");
const {homedir} = require("node:os");
const {delimiter, join, posix} = require("node:path");
const {isDeepStrictEqual} = require("node:util");

// The page of a host that shows one profile only.
const onlyPage = {origin: "teamup://console", shown: () => true};
// What these operations do cannot change what a pending selection is about.
const passive = new Set(["list", "alternatives", "connection"]);
const openFailures = new Set([
  "socket_path_too_long", "home_unknown", "runtime_missing", "profile_missing", "change_unconfirmed",
]);
const limit = 65536;

const destinationReasons = new Set(["setup_required", "client_unavailable", "unauthorized", "unsupported", "invalid"]);
// The Client's own grammar for an SSH host or alias once the user is removed
// (teamup_client._connection.SSH_HOST), and for an origin it reports.
const sshHost = /^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}$/;
const originShape = /^(https?):\/\/(\[[0-9a-fA-F:.]+\]|[^\s/?#\\@:[\]]+)(?::([1-9][0-9]{0,4}))?$/;
const loopbackHost = /^(localhost|127(?:\.(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])){3}|\[::1\])$/;
// Why a direct HTTPS or loopback HTTP origin could not be used (#572).
const directFailures = new Set(["connection_failed", "certificate_untrusted", "server_unavailable"]);
// Why the personal Server on this computer cannot be used (#574, personal-server.md).
const personalFailures = new Set([
  "personal_server_starting", "personal_server_unavailable", "personal_server_refused", "personal_server_unproven",
  "personal_data_newer", "personal_data_damaged", "personal_data_foreign", "personal_data_not_private",
  "personal_data_no_space", "personal_data_replaced",
]);

function displayText(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 300 &&
    !/[\p{Cc}\p{Cf}]/u.test(value);
}

// Shape check for the destination a Client reports (#573). It copies the
// documented fields one by one and rejects anything else; it never repairs a
// value and never reads a profile, so the Client stays the only place that
// decides what a destination says.
function destinationView(document) {
  if (!document || typeof document !== "object" || Array.isArray(document)) return null;
  const {transport, origin, host, port} = document;
  // The personal Server on this computer has no address to show (#574).
  if (transport === "personal") return {transport};
  if (transport === "ssh") {
    return displayText(host) && sshHost.test(host) && Number.isInteger(port) && port >= 1 && port <= 65535
      ? {transport, host, port} : null;
  }
  if (transport !== "https" && transport !== "http") return null;
  if (!displayText(origin)) return null;
  const shape = originShape.exec(origin);
  if (!shape || shape[1] !== transport || Number(shape[3] ?? 1) > 65535) return null;
  let parsed;
  try { parsed = new URL(origin); } catch { return null; }
  if (parsed.protocol !== transport + ":" || parsed.username || parsed.password ||
      parsed.pathname !== "/" || parsed.search || parsed.hash) return null;
  // An ASCII origin must already be in the form the Client writes. A host with
  // other letters is shown as the Client wrote it.
  if (/^[\x21-\x7e]+$/.test(origin) && parsed.origin !== origin) return null;
  // The Client reports plain HTTP only for this computer.
  if (transport === "http" && !loopbackHost.test(parsed.hostname)) return null;
  return {transport, origin, ...(transport === "http" && document.private_socket === true ? {private_socket: true} : {})};
}

// The profile name as the Live panel may show it: the saved name without
// control and format characters (line breaks, bidirectional overrides,
// zero-width characters), or null when nothing showable is left.
function profileDisplayName(name) {
  if (typeof name !== "string") return null;
  const shown = name.replace(/[\p{Cc}\p{Cf}]/gu, "").trim();
  return displayText(shown) ? shown : null;
}

// Answer for the renderer's Live panel. `read` asks the Client attached to the
// selected profile and resolves that Client's relayed Response, or {reason}
// when there is no Client to ask. An older Client answers an unknown read
// with 404, 409 or a body without the key.
async function destinationAnswer(name, read) {
  const profileName = profileDisplayName(name);
  let reason = "client_unavailable";
  try {
    let answer = await read();
    if (answer instanceof Response) answer = await destinationBody(answer);
    if (destinationReasons.has(answer?.reason)) reason = answer.reason;
    else if ([200, 404, 409].includes(answer?.status)) {
      const body = answer.body;
      if (answer.status === 200 && answer.unreadable) reason = "invalid";
      else if (answer.status === 200 && body && typeof body === "object" && Object.hasOwn(body, "destination")) {
        const destination = destinationView(body.destination);
        if (destination) {
          const direct = Object.hasOwn(destination, "origin") && !destination.private_socket;
          const known = destination.transport === "personal" ? personalFailures : direct ? directFailures : null;
          return {profile_name: profileName, destination, ...(known?.has(body.failure) ? {failure: body.failure} : {})};
        }
        reason = "invalid";
      } else reason = "unsupported";
    } else if ([401, 403].includes(answer?.status)) reason = "unauthorized";
    else if (Number.isInteger(answer?.status)) reason = "invalid";
  } catch { /* The local Client could not be started or reached. */ }
  return {profile_name: profileName, destination: null, reason};
}

// Read one small JSON answer from a relayed Client response.
async function destinationBody(response) {
  try {
    const text = await response.text();
    if (text.length <= 4096) return {status: response.status, body: JSON.parse(text)};
  } catch { /* Fall through: an oversized or undecodable answer is not shown. */ }
  return {status: response.status, unreadable: true};
}

// Operations share one queue, so a read that the page repeats on its own must
// not hold up what a person clicks for as long as a connection test may take.
// A change of connection ends by itself well before its limit (#577).
const helperTimeouts = {summary: 10000, missing: 10000, connection: 10000, other: 115000,
  move: 150000, return: 150000, resume: 150000};

function runHelper(command, request, environment, timeouts = helperTimeouts) {
  return new Promise((resolve, reject) => {
    const child = spawn(command[0], command.slice(1), {
      windowsHide: true, stdio: ["pipe", "pipe", "ignore"],
      timeout: timeouts[request.op] ?? timeouts.other,
      env: environment ?? {...process.env, PATH: [join(homedir(), ".local/bin"), process.env.PATH].join(delimiter)},
    });
    let result = "";
    child.on("error", reject);
    child.stdin.on("error", reject);
    child.stdout.setEncoding("utf8").on("data", chunk => {
      result += chunk;
      if (result.length > 4000000) child.kill();
    });
    child.on("close", code => {
      try {
        if (code !== 0) throw new Error("Settings helper unavailable");
        resolve(JSON.parse(result));
      } catch (error) { reject(error); }
    });
    child.stdin.end(JSON.stringify(request));
  });
}

// `views` moves the window to another profile in place (views.cjs, #575):
// prepare(config), show(config), renew() and ready(), which says whether the
// window can move now. A host without it gives `restart` and opens the selection again.
async function createSettings({base, directory, namespace = "", storage, invoke, actions, restart, views,
    reopen, noConnectionTypes = false}) {
  const key = createHash("sha256").update(JSON.stringify([base, namespace])).digest("hex").slice(0, 16);
  const file = join(directory, "connections-" + key + ".json");
  const original = {id: "default", name: "Original TeamUp profile", mode: "native", config: base};
  let catalog;
  try {
    catalog = JSON.parse(await readFile(file, "utf8"));
    if (!Array.isArray(catalog.profiles)) throw new Error("Invalid connection catalog");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    catalog = {profiles: [], active: original.id};
  }
  const find = id => id === original.id ? original : catalog.profiles.find(p => p.id === id);
  let current = find(catalog.active);
  if (!current) throw new Error("Missing selected profile");
  if (current.mode !== "native") {
    // A saved chat connection no longer opens. Fall back to the original
    // profile without decrypting the stored credential. The record stays in
    // the catalog until the owner removes it.
    current = original;
  }
  let switching = false;
  // The latest choice of a person counts. Every other operation withdraws it.
  let latest = 0;
  // From the last check of a selection until its view is shown.
  let moving = false;
  let providers;
  let moves = false;
  let pending = Promise.resolve();
  // Changes of a connection (#577), each by the path of its profile, which stays
  // the same. `settling`: the host starts no Client for the profile until this
  // promise ends. `notices`: how a change ended that was still open.
  const settling = new Map(), notices = new Map();
  // The catalog marks a profile from before its change until the outcome is known.
  const marked = config => Array.isArray(catalog.changing) && catalog.changing.includes(config);
  function mark(config, open) {
    const {changing, ...rest} = catalog;
    const marks = (Array.isArray(changing) ? changing : []).filter(entry => entry !== config);
    if (open) marks.push(config);
    return marks.length ? {...rest, changing: marks} : rest;
  }

  // Only native connections are supported. A saved record in any other mode,
  // such as a retired chat connection from an earlier build, is
  // listed as unsupported and can only be removed.
  const unsupported = profile => profile.mode !== "native";

  async function persist(next) {
    await mkdir(directory, {recursive: true, mode: 0o700});
    const temporary = file + "." + randomUUID();
    try {
      await writeFile(temporary, JSON.stringify(next), {flag: "wx", mode: 0o600});
      await rename(temporary, file);
      catalog = next;
    } finally {
      await rm(temporary, {force: true});
    }
  }

  function publicProfile({id, name, provider, mode, fields, secret}) {
    return {id, name, provider, mode, fields, remembered: Boolean(secret)};
  }

  function unseal(profile) {
    if (!profile.secret) return "";
    const record = JSON.parse(storage.decryptString(Buffer.from(profile.secret, "base64")));
    if (record.id !== profile.id || record.provider !== profile.provider) throw new Error("Wrong credential scope");
    return record.credential;
  }

  // Whether the profile file of a named connection is gone (#763). The Client's
  // own helper decides. Returns "gone" or the code that refuses a removal, and
  // "failed" when there is no answer. An answer this bridge does not know is
  // no proof of anything.
  async function presence(profile) {
    let result;
    try { result = await invoke({op: "missing", config: profile.config}); }
    catch { return "failed"; }
    if (result?.error !== undefined) {
      switch (result.error) {
        // The helper ran into a failure of its own.
        case "unavailable": return "failed";
        // A helper that predates the question: it misses the provider in it.
        case "invalid_configuration": return "update_required";
        default: return "profile_unconfirmed";
      }
    }
    if (result?.state === "missing") {
      switch (result.client) {
        case "none": return "gone";
        case "running": return "profile_in_use";
        case "not_private": return "profile_not_private";
        default: return "profile_unconfirmed";
      }
    }
    switch (result?.state) {
      case "present": return "profile_present";
      case "blocked": return "profile_blocked";
      case "undecided": return "profile_undecided";
      default: return "profile_unconfirmed";
    }
  }

  async function describe() {
    if (providers) return;
    try {
      const result = await invoke({op: "describe"});
      if (Array.isArray(result.providers)) providers = result.providers;
      moves = result.moves === true && Boolean(views) && !noConnectionTypes;
    } catch { /* Settings actions stay available during runtime failures. */ }
  }

  // Finish or undo a change whose outcome is not known. Null: the helper could
  // not tell, so the mark stays and the next opening of the profile asks again.
  async function resume(config) {
    try {
      const result = await invoke({op: "resume", config});
      return typeof result?.state === "string" ? result : null;
    } catch { return null; }
  }

  // Show in the catalog what the profile is now, and take its mark away. The
  // profile is final, whatever happens here: a catalog that cannot be written
  // keeps the mark, and the next opening writes it. In the queue only.
  async function settle(config, {provider, fields}) {
    const next = mark(config, false);
    const entry = next.profiles.find(p => p.config === config);
    const changed = entry && typeof provider === "string" && fields && {...entry, provider, fields};
    if (changed) next.profiles = next.profiles.map(p => p === entry ? changed : p);
    try { await persist(next); } catch { return; }
    if (changed && current.config === config) current = changed;
  }

  // The app or its helper ended during a change of this profile, or could not
  // tell how it ended: settle it before the profile's Client starts. It is
  // written in the settings queue. Resolves to whether the outcome is known.
  function settleOpen({config}, starting = false) {
    if (!marked(config)) return Promise.resolve(true);
    if (!settling.has(config)) {
      const asked = resume(config);
      const write = async () => {
        const result = await asked;
        if (result) await settle(config, result);
        if (!result) notices.set(config, "change_unconfirmed");
        else if (result.state === "rolled_back") notices.set(config, "migration_rolled_back");
        else notices.delete(config);
        return Boolean(result);
      };
      // At a start Settings waits too. Later, the shown profile keeps its Settings.
      const work = starting ? queue(write) : asked.then(() => queue(write));
      settling.set(config, work);
      work.catch(() => {}).then(() => settling.delete(config));
    }
    return settling.get(config);
  }

  async function connection() {
    const result = await invoke({op: "connection", config: current.config});
    if (result?.error) return {error: result.error};
    return {
      current: destinationView(result?.current), previous: destinationView(result?.previous),
      change: ["move", "return"].includes(result?.change) ? result.change : null,
    };
  }

  // Change how the shown profile reaches its Server (#577). The Client's
  // configuration owner proves the Server and writes the profile. This only
  // asks, keeps a mark while the answer is open, and starts the Client again.
  async function change(op, values) {
    // Not while the password sheet is open or the app prepares for an update.
    if (!views.ready()) return {error: "switching"};
    const {config} = current;
    // An earlier change whose outcome is not known yet stays marked.
    const before = marked(config);
    let release;
    settling.set(config, new Promise(resolve => { release = resolve; }));
    let changed = false;
    try {
      await persist(mark(config, true));
      let result;
      try { result = await invoke({op, config, ...(values ? {values} : {})}); }
      catch { result = {error: "unavailable", lost: true}; }
      if (result?.state === "changed") await settle(config, result);
      else if (result?.stopped || result?.lost) {
        // The helper stopped the Client or gave no answer. What the profile is now
        // decides what the person is told, not the error on the way there.
        const now = await resume(config);
        if (now) await settle(config, now);
        if (!now) result = {error: "change_unconfirmed"};
        else if (now.state === "rolled_back") result = {error: "migration_rolled_back"};
        else if ((now.provider === "https") === (op === "move")) result = {state: "changed"};
        else if (result.error === "unavailable") result = {error: "change_failed"};
      } else if (!before) await persist(mark(config, false));
      changed = result?.state === "changed";
      if (changed) notices.delete(config);
      return changed ? {state: "switching"} : {error: typeof result?.error === "string" ? result.error : "unavailable"};
    } finally {
      settling.delete(config);
      // The page, the sign-in and the menus of the former connection go.
      if (changed) views.renew();
      // Also without a window, because agents need the Client. Its page reports a failure.
      views.prepare(config).catch(() => {});
      release();
    }
  }

  function queue(work) {
    const operation = pending.then(work);
    pending = operation.catch(() => {});
    return operation;
  }

  // Attach to the Client of a saved profile and then move the window to it.
  // Until everything is known to work, nothing changes (#575).
  async function open(profile, choice, saved) {
    const superseded = {error: "superseded", ...saved};
    if (choice !== latest) return superseded;
    // Start no Client for a window that cannot move.
    if (!views.ready()) return {error: "switching", ...saved};
    try {
      if (!await settleOpen(profile)) throw Object.assign(new Error(), {code: "change_unconfirmed"});
      if (choice !== latest) return superseded;
      await views.prepare(profile.config);
    }
    catch (error) {
      if (choice !== latest) return superseded;
      return {error: openFailures.has(error.code) || personalFailures.has(error.code) ? error.code : "client_startup_failed", ...saved};
    }
    return queue(async () => {
      if (choice !== latest) return superseded;
      if (!views.ready()) return {error: "switching", ...saved};
      moving = true;
      try {
        await persist({...catalog, active: profile.id});
        // Settling a change may have replaced the record.
        current = find(profile.id) ?? profile;
        views.show(profile.config);
      } catch (error) { throw Object.assign(error, {saved}); }
      finally { moving = false; }
      return {state: "switching"};
    });
  }

  // Show a profile when there is no previous one to stay on.
  function reveal(profile) {
    current = profile;
    // The launch waits for this.
    settleOpen(profile).catch(() => {});
    views.prepare(profile.config).catch(() => {});  // Its page reports the failure.
    views.show(profile.config);
    return {state: "switching"};
  }

  async function apply(input) {
    if (switching) return {error: "switching"};
    const {op, id} = input;
    if (op === "list") {
      await describe();
      // Only offer connection types this build supports; an older helper that
      // still lists chat providers must not bring them back.
      const supported = (providers ?? []).filter(p => p.mode === "native");
      return {providers: supported, profiles: [original, ...catalog.profiles].map(publicProfile),
        active: current.id, actions: Object.keys(actions), noConnectionTypes,
        ...(moves ? {moves} : {}), ...(notices.has(current.config) ? {notice: notices.get(current.config)} : {})};
    }
    if (op === "connection" || op === "move" || op === "return") {
      if (noConnectionTypes) return {error: "invalid_request"};
      await describe();
      if (!moves) return {error: "update_required"};
      if (op === "connection") return connection();
      if (op === "return") return change(op);
      const {url, ca_file = "", ...more} = input.fields ?? {};
      if (typeof url !== "string" || typeof ca_file !== "string" || Object.keys(more).length) {
        return {error: "invalid_request"};
      }
      return change(op, {url, ca_file});
    }
    if (op === "alternatives") {
      // Saved connections other than the running one, for the SSH offer
      // (#572). The Client's own summary says what each profile file is; the
      // answer carries a name and a transport, never fields or a path.
      // The helper reads at most 65536 bytes, so entries beyond that are not offered.
      let room = 60000;
      const others = noConnectionTypes ? [] :
        [original, ...catalog.profiles].filter(p => p !== current && !unsupported(p) && typeof p.config === "string" &&
          (room -= Buffer.byteLength(JSON.stringify(p.config)) + 1) >= 0);
      // A profile that was changed from SSH can go back to it. It has a key of its
      // own: it is not another connection, and `select` must not name it (#577).
      await describe();
      const here = moves ? await connection().catch(() => null) : null;
      const name = here?.change === "return" && here.previous?.transport === "ssh" && profileDisplayName(current.name);
      const previous = name ? {previous: {id: current.id, name}} : {};
      if (!others.length) return {alternatives: [], ...previous};
      // A helper that cannot run rejects, which `handle` answers as an error.
      const result = await invoke({op: "summary", configs: others.map(p => p.config)});
      // How a helper that predates the operation refuses it.
      if (result?.error === "invalid_configuration") return {alternatives: [], ...previous};
      const destinations = result?.destinations;
      if (!Array.isArray(destinations) || destinations.length !== others.length) return {error: "unavailable"};
      return {alternatives: others.flatMap(({id, name}, index) => {
        const transport = destinationView(destinations[index])?.transport;
        const shown = profileDisplayName(name);
        return transport && shown ? [{id, name: shown, transport}] : [];
      }), ...previous};
    }
    if (Object.hasOwn(actions, op)) return (await actions[op]()) ?? {state: "done"};
    let selected = find(id);
    let profiles = catalog.profiles;
    if (op === "remove") {
      if (!selected || selected === original || (noConnectionTypes && !unsupported(selected))) return {error: "invalid_request"};
      if (views && selected === current && !views.ready()) return {error: "switching"};
      if (!unsupported(selected)) {
        const found = await presence(selected);
        // The person may decide what the helper cannot, and nothing else.
        const decided = found === "profile_undecided" && input.confirm_undecided === true;
        if (found !== "gone" && !decided) return {error: found === "failed" ? "profile_unconfirmed" : found};
      }
      // Removing the selected record must not leave the catalog pointing at
      // it: the app already runs the original profile in its place. Removing
      // any other record leaves the running profile exactly as it is.
      const active = catalog.active === selected.id ? original.id : catalog.active;
      await persist({...mark(selected.config, false), profiles: profiles.filter(p => p.id !== selected.id), active});
      if (selected === current) {
        // The running profile is gone from the list: open the original one.
        if (views) return reveal(original);
        switching = true;
        setImmediate(restart);
        return {state: "switching"};
      }
      return {state: "removed"};
    }
    if (op === "test" || op === "save") {
      // Editing or testing an unsupported record is refused, whatever
      // provider the request names.
      if (id && selected && unsupported(selected)) return {error: "unsupported_connection"};
      const form = providers?.find(x => x.id === input.provider);
      // First run (#571): a save addressed to the original entry publishes
      // the original profile, and a test addressed to it also reports what
      // that save would refuse. Both are accepted only while this process
      // runs that entry, and never on a host without connection types.
      const firstRun = selected === original && current === original && !noConnectionTypes;
      if (!form || form.mode !== "native" || !input.fields || typeof input.fields !== "object" || Array.isArray(input.fields)
          || (id && (!selected || (selected === original && !firstRun)))) return {error: "invalid_request"};
      const fields = {...input.fields};
      const credential = fields.credential || "";
      delete fields.credential;
      if (Object.keys(fields).some(k => !form.fields.some(f => f.id === k && f.type !== "password")) ||
          typeof credential !== "string") return {error: "invalid_request"};
      const same = selected?.provider === form.id && isDeepStrictEqual(selected.fields, fields);
      const secret = credential || (same ? unseal(selected) : "");
      const values = secret ? {...fields, credential: secret} : fields;
      if (firstRun && (credential || input.name !== undefined)) return {error: "invalid_request"};
      // The helper checks the base path of a test marked first_run; one that
      // predates the check ignores both keys and only probes.
      if (op === "test") {
        const result = await invoke({op, provider: form.id, values, ...(firstRun ? {config: base, first_run: true} : {})});
        if (firstRun && result.error === "profile_exists") await reopen?.();
        return result;
      }
      if (firstRun) {
        // The Client configuration owner probes the draft and then publishes
        // by exclusive creation, so it alone decides that nothing is
        // replaced. The catalog is not written: this entry already runs.
        const result = await invoke({op: "setup", provider: form.id, values: fields, config: base});
        // Only a helper that predates the operation rejects it this way.
        if (result.error === "invalid_request") return {error: "update_required"};
        // Created elsewhere meanwhile (#831): the host's setup answer is out of date.
        if (result.error === "profile_exists") await reopen?.();
        if (result.state !== "ready") return result;
        if (reopen) {
          await reopen();
          return {state: "ready"};
        }
        switching = true;
        setImmediate(restart);
        return {state: "switching"};
      }
      const name = typeof input.name === "string" && input.name.trim();
      if (!name || name.length > 64 || [original,...profiles].some(p => p.id !== id &&
          p.name.toLowerCase() === name.toLowerCase())) return {error: "invalid_name"};
      const entry = {id: randomUUID(), name, provider: form.id, mode: form.mode, fields};
      if (secret) {
        if (!storage.isEncryptionAvailable() || (process.platform === "linux" && storage.getSelectedStorageBackend?.() === "basic_text"))
          return {error: "secure_storage_unavailable"};
        entry.secret = storage.encryptString(JSON.stringify({
          id: entry.id, provider: form.id, credential: secret,
        })).toString("base64");
      }
      // A profile that is gone is created again in a folder of its own, like
      // that of a new connection, and leaves no "(previous)" record (#763).
      const found = selected ? await presence(selected) : undefined;
      if (same && ["profile_blocked", "profile_undecided", "profile_unconfirmed"].includes(found)) return {error: found};
      // Neither its Client nor its folder's permissions matter to the new one.
      const gone = ["gone", "profile_in_use", "profile_not_private"].includes(found);
      if (views && gone && selected === current && !views.ready()) return {error: "switching"};
      const keep = same && !gone;
      if (form.mode === "native") {
        entry.config = keep ? selected.config :
          posix.join(posix.dirname(base), "profiles", entry.id.replaceAll("-", "").slice(0, 16), "client.json");
      }
      // Unchanged fields keep the existing profile, so they are only probed (#814).
      const result = await invoke(keep ? {op: "test", provider: form.id, values}
        : {op: "create", provider: form.id, values, config: entry.config});
      if (result.state !== "ready") return result;
      // Preserve the old login, socket and bindings if an edit changes a native destination.
      if (selected?.mode === "native" && !same && !gone) {
        const taken = new Set([...profiles.map(p => p.name), name].map(value => value.toLowerCase()));
        const backup = {...selected};
        for (let i = 1; ; i++) {
          const suffix = i === 1 ? " (previous)" : " (previous " + i + ")";
          const prefix = selected.name.slice(0, 64 - suffix.length).replace(/[\uD800-\uDBFF]$/, "").trimEnd();
          backup.name = prefix + suffix;
          if (!taken.has(backup.name.toLowerCase())) break;
        }
        profiles = profiles.map(p => p === selected ? backup : p);
      } else profiles = profiles.filter(p => p.id !== id);
      profiles = [...profiles, entry];
      if (views) {
        // Saved first and opened after that. Until then the selection stays,
        // and moves along when the new record takes the place of the selected one.
        const replaced = catalog.active !== original.id && !profiles.some(p => p.id === catalog.active);
        await persist({...catalog, profiles, active: replaced ? entry.id : catalog.active});
        if (selected && selected === current) {
          if (gone) return reveal(entry);
          if (keep) {
            current = entry;
            return {state: "current"};
          }
          current = find(selected.id);
        }
        return {open: entry, saved: {saved: true, id: entry.id}};
      }
      selected = entry;
    } else if (op !== "select" || !selected) return {error: "invalid_request"};
    if (selected === current) return {state: "current"};
    if (unsupported(selected)) return {error: "unsupported_connection"};
    if (views) return {open: selected};
    await persist({...catalog, profiles, active: selected.id});
    switching = true;
    setImmediate(restart);
    return {state: "switching"};
  }

  async function handle(request, page = onlyPage) {
    const respond = (body, status=200) => Response.json(body, {status, headers: {"Cache-Control":"no-store"}});
    if (request.url !== page.origin + "/api/settings" || request.initiatorOrigin !== page.origin)
      return respond({error:"forbidden"},403);
    if (request.method !== "POST" || request.headers.get("Content-Type") !== "application/json")
      return respond({error:"invalid_request"},400);
    let input;
    try {
      const bytes = await request.arrayBuffer();
      if (bytes.byteLength > limit) return respond({error:"invalid_request"},413);
      input = JSON.parse(Buffer.from(bytes));
      if (!input || typeof input.op !== "string") throw new Error();
    } catch { return respond({error:"invalid_request"},400); }
    const choice = passive.has(input.op) ? latest : ++latest;
    if (views && input.op === "cancel") return respond(moving ? {error:"switching"} : {state:"cancelled"});
    try {
      // The page may have been replaced while this operation waited.
      const answer = await queue(() => page.shown() ? apply(input) : {error:"switching"});
      return respond(answer.open ? await open(answer.open, choice, answer.saved) : answer);
    } catch (error) { return respond({error:"unavailable", ...error?.saved},503); }
  }

  // An update must not replace a running personal Server (#574, personal-server.md,
  // "Updates"). The catalog notes the Clients that are stopped for it, and the next
  // start of the app starts them again, so that their agents come back.
  let launching = Promise.resolve();
  let updates = 0;
  const noted = () => Array.isArray(catalog.restart) ? catalog.restart : [];

  // Whether every listed Client with a personal Server has ended, apart from the shown
  // one, which the host stops itself. Runs inside the queue, as the host's action does.
  async function stopPersonal() {
    updates++;
    await launching;
    const configs = [original, ...catalog.profiles]
      .filter(p => !unsupported(p) && typeof p.config === "string" && p.config !== current.config).map(p => p.config);
    if (!configs.length) return true;
    const {running} = await invoke({op: "personal", configs});
    if (!Array.isArray(running) || running.length !== configs.length) return false;
    const stopping = configs.filter((_, index) => running[index]);
    if (!stopping.length) return true;
    await persist({...catalog, restart: [...new Set([...noted(), ...stopping])]});
    const {stopped} = await invoke({op: "stop_personal", configs: stopping});
    return Array.isArray(stopped) && stopped.length === stopping.length && stopped.every(ended => ended === true);
  }

  // Start the noted Clients again without showing them. Each is tried once.
  function restartStopped() {
    const configs = noted().filter(config => config !== current.config &&
      [original, ...catalog.profiles].some(p => p.config === config));
    if (!noted().length) return;
    const before = updates;
    launching = Promise.allSettled(configs.map(config => views.prepare(config)));
    launching.then(() => queue(() => {
      // An update that began meanwhile runs first in the queue, and the note is its own now.
      if (updates !== before) return;
      const {restart, ...rest} = catalog;
      return persist(rest);
    })).catch(() => {});
  }

  // Its Client starts only after that, and Settings answers only after that.
  settleOpen(current, true).catch(() => {});

  return {
    // Hosts wait for this before they start the Client of a profile.
    changeSettled: config => settling.get(config),
    get current() { return publicProfile(current); }, config: current.config, handle,
    // The window was closed or its page loaded again: the choice is no longer on screen.
    withdraw() { latest++; },
    stopPersonal, restartStopped,
    destination: read => destinationAnswer(current.name, read),
  };
}

module.exports = {createSettings, runHelper, helperTimeouts, destinationView, destinationAnswer};
