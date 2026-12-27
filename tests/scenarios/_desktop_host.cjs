// Runs a desktop app's own main.cjs in Node with its window in Chromium.
//
// Real: main.cjs, the protocol handler, the settings bridge and its Python
// helper, launch.py, the Clients and Servers, and the Console page. Replaced:
// Electron itself and the macOS Keychain helper. Every page origin
// `teamup://console…` is served as `http://console….localhost:<port>`, so that
// the browser keeps the profiles' pages apart as Electron does.
//
//     node _desktop_host.cjs <main.cjs> <user data directory> <control key>
//
// It prints one JSON line {port, page} once the window is open.
const {EventEmitter} = require("node:events");
const http = require("node:http");
const Module = require("node:module");

// The hosts run in Electron, whose Node has this. An older Node of a runner may not.
URL.parse ??= (...parts) => { try { return new URL(...parts); } catch { return null; } };

const [main, userData, controlKey] = process.argv.slice(2);
const scheme = "teamup://";
const desktopCheck = 'const desktop = location.protocol === "teamup:";';

let handler;
let port;
let navigation;          // The page that loadURL asked for and the browser has not opened yet.
let waiting = [];        // Pages that wait for the next navigation.
const holds = [];        // {path, origin, reached, release}: answers held back by a test.
const seen = [];         // Requests that reached the host, without queries or bodies.
const dialogs = [];
const keychain = new Map();
const keychainReads = [];

const pageUrl = url => url.replace(/^teamup:\/\/([^/]+)/, (_, host) => `http://${host}.localhost:${port}`);

class Contents extends EventEmitter {
  navigationHistory = {clear() {}};
  setWindowOpenHandler() {}
  async executeJavaScriptInIsolatedWorld() {}
  reload() { navigate(currentWindow?.url); }
}
let currentWindow;
class BrowserWindow extends EventEmitter {
  constructor() { super(); this.webContents = new Contents(); currentWindow = this; }
  isDestroyed() { return this.destroyed === true; }
  isMinimized() { return false; }
  show() {} focus() {} restore() {}
  destroy() { this.destroyed = true; this.emit("closed"); }
  async loadURL(url) {
    this.url = url;
    navigate(url);
    setImmediate(() => this.emit("ready-to-show"));
  }
}

function navigate(url) {
  navigation = pageUrl(url);
  for (const answer of waiting.splice(0)) answer();
}

const app = Object.assign(new EventEmitter(), {
  isPackaged: false, name: "TeamUp",
  getPath: () => userData,
  requestSingleInstanceLock: () => true,
  setAppUserModelId() {}, setAboutPanelOptions() {},
  whenReady: async () => {},
  relaunch() { dialogs.push("relaunch"); },
  quit() { dialogs.push("quit"); },
});
const partitions = new Map();
const fakes = {
  electron: {
    app, BrowserWindow,
    Menu: {buildFromTemplate: template => template, setApplicationMenu() {}, getApplicationMenu: () => null},
    dialog: {
      showErrorBox(title) { dialogs.push(title); },
      async showMessageBox({message}) { dialogs.push(message); return {response: 0}; },
      async showOpenDialog() { return {canceled: true, filePaths: []}; },
    },
    ipcMain: {handle() {}},
    protocol: {registerSchemesAsPrivileged() {}},
    safeStorage: {isEncryptionAvailable: () => false},
    session: {fromPartition(name) {
      if (!partitions.has(name)) partitions.set(name, {
        protocol: {handle(_scheme, handle) { if (name === "teamup-console") handler = handle; }, unhandle() {}},
        webRequest: {onBeforeRequest() {}},
        on() {}, setPermissionCheckHandler() {}, setPermissionRequestHandler() {},
      });
      return partitions.get(name);
    }},
    shell: {},
  },
  // One item per profile path, as in the Keychain.
  "./keychain.cjs": {createKeychain: () => ({
    async get(profile) { keychainReads.push(profile); return keychain.get(profile); },
    async put(profile, value) { keychain.set(profile, value); },
    async forget(profile) { keychain.delete(profile); },
  })},
};
const load = Module._load;
Module._load = (id, ...rest) => fakes[id] ?? load(id, ...rest);

const body = async request => {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  return Buffer.concat(chunks);
};

async function control(request, response) {
  if (request.headers.authorization !== "Bearer " + controlKey) return response.writeHead(403).end();
  const {op, path, origin} = JSON.parse((await body(request)).toString() || "{}");
  let answer = {};
  if (op === "hold") {
    const hold = {path, origin, reached: 0};
    hold.released = new Promise(done => { hold.release = done; });
    holds.push(hold);
  } else if (op === "release") {
    for (const hold of holds.splice(0)) hold.release();
  } else if (op === "state") {
    answer = {seen: seen.splice(0), held: holds.map(hold => hold.reached), dialogs, keychainReads,
      page: currentWindow?.url, remembered: [...keychain.keys()]};
  }
  response.writeHead(200, {"Content-Type": "application/json"}).end(JSON.stringify(answer));
}

const server = http.createServer(async (request, response) => {
  try {
    const host = request.headers.host.split(":")[0];
    const url = new URL(request.url, "http://" + request.headers.host);
    if (host === "127.0.0.1") return await control(request, response);
    if (url.pathname === "/__navigate") {
      const answer = () => response.writeHead(200, {"Content-Type": "text/plain"}).end(navigation);
      // A page that is not the one to show moves at once.
      if (navigation) answer(); else waiting.push(answer);
      return;
    }
    const origin = scheme + host.replace(/\.localhost$/, "");
    const from = request.headers.origin
      ? scheme + new URL(request.headers.origin).hostname.replace(/\.localhost$/, "")
      : ["same-origin", undefined].includes(request.headers["sec-fetch-site"]) ? origin : undefined;
    const content = request.method === "POST" ? await body(request) : undefined;
    const target = origin + url.pathname + url.search;
    if (url.pathname === "/") navigation = undefined;
    if (url.pathname.startsWith("/api/")) seen.push([origin, request.method, url.pathname]);
    const answer = await handler(Object.assign(new Request(target, {
      method: request.method, body: content?.length ? content : undefined,
      headers: request.headers["content-type"] ? {"Content-Type": request.headers["content-type"]} : {},
    }), {initiatorOrigin: from}));
    let bytes = Buffer.from(await answer.arrayBuffer());
    for (const hold of holds) {
      if (hold.path === url.pathname && (!hold.origin || hold.origin === origin)) {
        hold.reached++;
        await hold.released;
      }
    }
    if (url.pathname === "/console.js") {
      // Chromium has no teamup: scheme. The page's desktop code runs all the same.
      const source = bytes.toString();
      if (!source.includes(desktopCheck)) throw new Error("console.js changed its desktop check");
      bytes = Buffer.from(source.replace(desktopCheck, "const desktop = true;"));
    }
    response.writeHead(answer.status, Object.fromEntries(answer.headers)).end(bytes);
  } catch (error) {
    if (!response.headersSent) response.writeHead(500);
    response.end();
    console.error("host:", error.stack);
  }
});

server.listen(0, "127.0.0.1", () => {
  port = server.address().port;
  require(main);
  const started = setInterval(() => {
    if (!navigation) return;
    clearInterval(started);
    console.log(JSON.stringify({port, page: navigation}));
  }, 20);
});
