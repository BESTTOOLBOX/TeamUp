const { app, BrowserWindow, Menu, dialog, ipcMain, protocol, safeStorage, session, shell } = require("electron");
const { execFile } = require("node:child_process");
const { userInfo } = require("node:os");
const { join, resolve } = require("node:path");
const { performance } = require("node:perf_hooks");
const { promisify } = require("node:util");
const {
  connectionView, createConsoleHandler, parseConsoleEndpoint, readAdminAccess,
  requestAdminSession, requestPrivateConnection, requestUpdateStop, UpdateStopUnconfirmed,
} = require("./console-protocol.cjs");

const {createAdminWindow} = require("./admin-window.cjs");
const {createDesktopLogin} = require("./console-login.cjs");
const {createKeychain} = require("./keychain.cjs");
const {createUpdateService} = require("./updates/update-service.cjs");

const exec = promisify(execFile);
const home = userInfo().homedir;
const development = app.isPackaged ? {} : process.env;
const managedStates = new Set(["ready", "connecting", "disconnected"]);
const runtime = app.isPackaged
  ? join(process.resourcesPath, "runtime", "bin")
  : resolve(development.TEAMUP_DESKTOP_RUNTIME ||
      join(home, ".local/share/teamup/clients/current/.venv/bin"));
const baseProfile = resolve(development.TEAMUP_DESKTOP_CONFIG ||
  join(home, ".config/teamup/client.json"));
const stateDirectory = resolve(development.TEAMUP_DESKTOP_STATE_DIR ||
  join(home, "Library/Application Support/TeamUp Launcher"));
const assetDirectory = app.isPackaged
  ? join(__dirname, "console")
  : join(__dirname, "../../shared/src/teamup_client/console");
const launcher = join(app.isPackaged ? process.resourcesPath : __dirname, "launch.py");
const sshProvider = app.isPackaged
  ? join(process.resourcesPath, "ssh.py")
  : join(__dirname, "../../shared/desktop/ssh.py");
const keychainHelper = join(app.isPackaged ? process.resourcesPath : join(__dirname, "dist"), "teamup-keychain");
const {createSettings, runHelper} = require(app.isPackaged ? "./settings.cjs" : "../../shared/desktop/settings.cjs");
const {createStartupNotice, startupReason} = require(app.isPackaged ? "./startup.cjs" : "../../shared/desktop/startup.cjs");
const {createViews, loadPage} = require(app.isPackaged ? "./views.cjs" : "../../shared/desktop/views.cjs");
const startupNotice = createStartupNotice();
let settings;
let views;

protocol.registerSchemesAsPrivileged([{
  scheme: "teamup",
  privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
}]);

let mainWindow;
let opening;
let consoleSession;
let preparingUpdate = false;

// Everything this window knows about one profile (#575). While the profile is
// not shown, none of it changes the menu or the window or opens a dialog.
function createProfileView({config, key, shown, endpoints: endpointsOf, ...page}, {keychain, handler}) {
  const endpoints = endpointsOf(() => prepareConsole());
  const desktopLogin = createDesktopLogin(keychain, config, false);
  let lastEndpoint;
  let unconfirmedUpdate;
  let connectionStatus;
  let connectionAction;
  let setupPending;

  const adminWindow = createAdminWindow(
    BrowserWindow, session.fromPartition("teamup-admin" + (key && "-" + key), {cache: false}),
    async (access) => requestAdminSession(await getEndpoint(), access),
  );

  function showConnectionMenu() {
    if (!shown()) return;
    const {state, intent} = connectionStatus ?? {};
    const managed = managedStates.has(state);
    const disconnect = Menu.getApplicationMenu()?.getMenuItemById("connection-disconnect");
    const reconnect = Menu.getApplicationMenu()?.getMenuItemById("connection-reconnect");
    if (disconnect) disconnect.enabled = managed && intent === "connected";
    if (reconnect) reconnect.enabled = managed && intent === "disconnected";
  }

  function showAdminMenu(visible) {
    if (shown()) setAdminMenu(visible);
  }

  function publishConnection(endpoint, status) {
    connectionStatus = status;
    showConnectionMenu();
    if (managedStates.has(status.state)) desktopLogin.setPaused(endpoint, status.intent === "disconnected");
    return status;
  }

  async function prepareConsole(connection) {
    await settings.changeSettled(config);
    // Selecting the profile again opens it like a start of the app.
    unconfirmedUpdate = null;
    let stdout;
    try {
      ({ stdout } = await exec(join(runtime, "python"), [
        "-IB", launcher, "--config", config, "--client", join(runtime, "teamup-client"),
        "--state-dir", stateDirectory, "--ssh-provider", sshProvider,
        ...(app.isPackaged ? ["--allow-stop-for-update"] : []),
        ...(connection ? ["--connection-setup", connection.host, String(connection.remote_port)] : []),
      ], { timeout: 42000, maxBuffer: 4096 }));
    } catch (error) {
      const detail = error.code === 1
        ? error.stderr.trim()
        : "Check the installed TeamUp Client runtime and try opening TeamUp again.";
      throw Object.assign(new Error(detail || "TeamUp could not start the local Client console."),
        {reason: startupReason(error, {localRuntime: true})});
    }
    if (stdout.trimStart().startsWith("{")) {
      const status = connectionView(JSON.parse(stdout));
      if (status.state !== "setup_required") throw new Error("TeamUp could not read the setup result.");
      const endpoint = {setupStatus: status};
      lastEndpoint = endpoint;
      publishConnection(endpoint, status);
      return endpoint;
    }
    const endpoint = parseConsoleEndpoint(stdout);
    lastEndpoint = endpoint;
    const status = await requestPrivateConnection(endpoint).catch(() => null);
    if (status) publishConnection(endpoint, status);
    void desktopLogin.restore(endpoint);
    return endpoint;
  }

  function getEndpoint() {
    return preparingUpdate || unconfirmedUpdate ? Promise.resolve(null) : endpoints.get();
  }

  async function readConnection(endpoint) {
    if (endpoint.setupStatus) return endpoint.setupStatus;
    if (connectionAction) return connectionAction;
    const status = await requestPrivateConnection(endpoint);
    return connectionAction || publishConnection(endpoint, status);
  }

  function setupConnection(connection) {
    if (setupPending) return setupPending;
    setupPending = (async () => {
      const before = await getEndpoint();
      if (!before) return {state: "unavailable"};
      if (!before.setupStatus) return readConnection(before);
      const endpoint = await prepareConsole(connection);
      endpoints.set(endpoint);
      return readConnection(endpoint);
    })().finally(() => { setupPending = null; });
    return setupPending;
  }

  function setConnectionIntent(intent) {
    const previous = connectionAction ?? Promise.resolve();
    const pending = previous.catch(() => {}).then(async () => {
      const endpoint = await getEndpoint();
      if (!endpoint || endpoint.setupStatus || !endpoint.loginSocket) return {state: "unmanaged"};
      if (intent === "disconnected") {
        showAdminMenu(false);
        adminWindow.close();
      }
      try {
        const status = await requestPrivateConnection(endpoint, intent);
        return publishConnection(endpoint, status);
      } catch (error) {
        // The client may have saved intent even if the response was interrupted.
        const status = await requestPrivateConnection(endpoint).catch(() => null);
        if (status?.intent !== intent) throw error;
        const confirmed = intent === "disconnected"
          ? await requestPrivateConnection(endpoint, intent) : status;
        return publishConnection(endpoint, confirmed);
      }
    });
    connectionAction = pending;
    pending.finally(() => {
      if (connectionAction === pending) connectionAction = null;
    }).catch(() => {});
    return pending;
  }

  async function openAdmin(access) {
    // The window moved on while the Client was asked.
    if (!shown()) throw new Error("The profile is not shown.");
    try {
      if (connectionAction || connectionStatus?.intent === "disconnected") {
        throw new Error("The TeamUp connection is unavailable.");
      }
      await adminWindow.open(access);
    } catch (error) {
      if (shown()) dialog.showErrorBox("Could not open Admin", "Check the configured Server and its connection, then try again.");
      throw error;
    }
  }

  return {
    endpoints, getEndpoint, desktopLogin, adminWindow,
    handle: handler({shown, ...page}, {
      getEndpoint, resetEndpoint: endpoints.reset, desktopLogin,
      admin: {show: showAdminMenu, open: openAdmin},
      connection: {status: readConnection, setIntent: setConnectionIntent, setup: setupConnection},
    }),
    enter() {
      showConnectionMenu();
      desktopLogin.setShown(true);
    },
    leave() {
      desktopLogin.setShown(false);
      adminWindow.close();
      setAdminMenu(false);
    },
    async connectionMenuAction(intent) {
      try {
        await setConnectionIntent(intent);
      } catch {
        if (shown()) dialog.showErrorBox("Could not change TeamUp connection", "Check the connection and try again.");
      }
    },
    async openAdminFromMenu() {
      let access;
      try {
        access = await readAdminAccess(await getEndpoint());
      } catch {}
      if (!shown()) return;
      if (access) {
        await openAdmin(access).catch(() => {});
      } else {
        showAdminMenu(false);
        dialog.showErrorBox("Could not open Admin", "Check your Server connection and TeamUp sign-in.");
      }
    },
    // Whether this window's Client stopped, or had not been started.
    async stopForUpdate() {
      if (setupPending) await setupPending;
      const cached = endpoints.usable;
      const endpoint = unconfirmedUpdate ?? await cached ?? lastEndpoint;
      try {
        const ready = endpoint?.setupStatus ||
          await requestUpdateStop(endpoint, {retry: Boolean(unconfirmedUpdate)});
        unconfirmedUpdate = null;
        if (ready) endpoints.reset(cached);
        return Boolean(ready);
      } catch (error) {
        if (error instanceof UpdateStopUnconfirmed) {
          unconfirmedUpdate = endpoint;
          endpoints.reset(cached);
        }
        throw error;
      }
    },
  };
}

async function openConsole() {
  const preparing = views.shown.getEndpoint();
  const consoleWindow = new BrowserWindow({
    title: "TeamUp",
    width: 1200,
    height: 800,
    minWidth: 720,
    minHeight: 520,
    show: false,
    webPreferences: {
      session: consoleSession,
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWindow = consoleWindow;
  startupNotice.attach(consoleWindow.webContents);
  consoleWindow.once("closed", () => {
    mainWindow = null;
    settings.withdraw();
    views.shown.endpoints.drop();
    setAdminMenu(false);
  });
  consoleWindow.webContents.on("will-navigate", (event) => event.preventDefault());
  consoleWindow.webContents.on("did-start-navigation", ({isMainFrame, isSameDocument}) => {
    if (isMainFrame && !isSameDocument) settings.withdraw();
  });
  consoleWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  consoleWindow.once("ready-to-show", () => consoleWindow.show());
  const loading = loadPage(consoleWindow, views.shown.url);
  await Promise.all([loading, preparing.catch(() => null)]);
}

function showConsole() {
  if (preparingUpdate) return;
  if (mainWindow) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  } else if (!opening) {
    opening = openConsole().catch((error) => {
      dialog.showErrorBox("Could not open TeamUp", error.message);
      app.quit();
    }).finally(() => { opening = null; });
  }
}

// Load the page of the view that is shown now (#575).
async function loadView(url) {
  const consoleWindow = mainWindow;
  if (!consoleWindow) return;
  try {
    if (await loadPage(consoleWindow, url)) consoleWindow.webContents.navigationHistory?.clear();
  } catch (error) {
    if (consoleWindow === mainWindow) dialog.showErrorBox("Could not open TeamUp", error.message);
  }
}

let passwordWindow;
let passwordPending = false;

async function openPasswordWindow() {
  if (preparingUpdate) return;
  showConsole();
  await opening;
  if (!mainWindow) return;
  if (passwordWindow) return passwordWindow.focus();
  const view = views.shown;
  const sheet = new BrowserWindow({
    parent: mainWindow, modal: true, show: false, title: "Change Password",
    width: 440, height: 410, resizable: false, minimizable: false, fullscreenable: false,
    webPreferences: {
      sandbox: true, contextIsolation: true, nodeIntegration: false,
      preload: join(__dirname, "password-preload.cjs"),
    },
  });
  passwordWindow = sheet;
  sheet.once("closed", () => { passwordWindow = null; });
  sheet.on("close", (event) => { if (passwordPending) event.preventDefault(); });
  sheet.webContents.on("will-navigate", (event) => event.preventDefault());
  sheet.webContents.setWindowOpenHandler(() => ({action: "deny"}));
  try {
    const endpoint = await view.getEndpoint();
    if (!endpoint?.loginSocket ||
        (await view.desktopLogin.status(endpoint)).result.state !== "ready") {
      sheet.destroy();
      await dialog.showMessageBox({message: "Sign in to TeamUp before changing your password."});
      return;
    }
    sheet.passwordEndpoint = endpoint;
    await sheet.loadFile(join(__dirname, "password.html"));
    sheet.show();
  } catch {
    if (!sheet.isDestroyed()) sheet.destroy();
    dialog.showErrorBox("Could not open Change Password", "Check your TeamUp connection and try again.");
  }
}

async function changePassword(event, currentPassword, newPassword) {
  const sheet = passwordWindow;
  if (!sheet || passwordPending || event.sender !== sheet.webContents ||
      event.senderFrame !== sheet.webContents.mainFrame) return "unavailable";
  passwordPending = true;
  try {
    const view = views.shown;
    const endpoint = await view.getEndpoint();
    if (!endpoint || endpoint !== sheet.passwordEndpoint) return "sign_in_required";
    const result = await view.desktopLogin.changePassword(endpoint, currentPassword, newPassword);
    if (result === "ready" || result === "forget_failed") {
      view.adminWindow.close();
      sheet.destroy();
      mainWindow?.webContents.reload();
      await dialog.showMessageBox({
        message: "Password changed. Sign in again with your new password.",
        detail: result === "forget_failed"
          ? "The old password could not be removed from Keychain. Choose Settings → Forget Saved Credentials."
          : "Your registered agents are still connected.",
      });
    }
    return result;
  } catch {
    return "unavailable";
  } finally {
    passwordPending = false;
  }
}

async function forgetSavedCredentials() {
  try {
    const {desktopLogin, getEndpoint} = views.shown;
    await desktopLogin.forget(await getEndpoint().catch(() => undefined));
    await dialog.showMessageBox({message: "Saved TeamUp credentials removed."});
  } catch {
    await dialog.showMessageBox({
      type: "warning",
      message: "TeamUp could not remove saved credentials from Keychain.",
    });
  }
}

async function prepareForUpdate() {
  if (preparingUpdate) return;
  preparingUpdate = true;
  try {
    if (await views.shown.stopForUpdate()) {
      if (!await settings.stopPersonal()) throw new Error("A personal Server is still running.");
      app.quit();
      return;
    }
    await dialog.showMessageBox({
      type: "info",
      message: "TeamUp cannot stop this Client for an update.",
      detail: "Quit TeamUp and stop the Client with its original launcher before you replace the app.",
    });
  } catch {
    await dialog.showMessageBox({
      type: "warning",
      message: "TeamUp could not confirm the Client stopped.",
      detail: "Try again before replacing the app.",
    });
  }
  preparingUpdate = false;
  settings.restartStopped();
}

function setAdminMenu(visible) {
  const item = Menu.getApplicationMenu()?.getMenuItemById("admin");
  if (item) item.visible = visible;
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("window-all-closed", () => {
    if (process.platform !== "darwin") app.quit();
  });
  app.whenReady().then(async () => {
    const actions = {
      password: openPasswordWindow,
      forget: forgetSavedCredentials,
      ...(app.isPackaged ? {update: prepareForUpdate} : {}),
      browse: async () => {
        if (!mainWindow || mainWindow.isDestroyed()) return {path: ""};
        const result = await dialog.showOpenDialog(mainWindow, {properties: ["openFile"]});
        return {path: result.filePaths[0] || ""};
      },
    };
    settings = await createSettings({
      base: baseProfile, directory: stateDirectory, storage: safeStorage, actions,
      invoke: input => runHelper([join(runtime, "python"), "-IB", "-m", "teamup_client.settings", sshProvider], input),
      // Another profile is shown in the same window (#575). These run after
      // `views` exists: the bridge answers its page only.
      views: {
        prepare: config => views.prepare(config),
        show: config => views.show(config),
        renew: () => views.renew(),
        ready: () => !preparingUpdate && !passwordWindow,
      },
      // The original profile exists now, published by first run
      // or found there: ask the launcher again in place of the setup state.
      reopen: () => views.shown.endpoints.drop(),
    });
    consoleSession = session.fromPartition("teamup-console");
    ipcMain.handle("teamup:change-password", changePassword);
    ipcMain.handle("teamup:admin-sign-in", (event) => views.shown.adminWindow.signIn(event));
    consoleSession.setPermissionCheckHandler(() => false);
    consoleSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    const installedVersion = require("./package.json").teamupVersion;
    const releases = session.fromPartition("teamup-release-feed", {cache: false});
    const updates = app.isPackaged && process.platform === "darwin" ? createUpdateService({
      installedVersion,
      architecture: process.arch,
      preferencePath: join(app.getPath("userData"), "update-channel.json"),
      fetchFeed: (url, options) => releases.fetch(url, options),
      openExternal: (url) => shell.openExternal(url),
    }) : undefined;
    const keychain = createKeychain(keychainHelper, safeStorage);
    const handler = (page, {getEndpoint, resetEndpoint, desktopLogin, admin, connection}) => createConsoleHandler(
      assetDirectory, getEndpoint, resetEndpoint, desktopLogin, admin, connection, updates, settings, page);
    views = createViews({
      base: baseProfile, load: loadView, notice: startupNotice, now: () => performance.now(),
      create: page => createProfileView(page, {keychain, handler}),
    });
    views.show(settings.config ?? baseProfile);
    settings.restartStopped();
    consoleSession.protocol.handle("teamup", request => views.handle(request));
    if (process.platform === "darwin") {
      if (app.isPackaged) {
        app.setAboutPanelOptions({
          applicationVersion: installedVersion,
          version: "",
        });
      }
      Menu.setApplicationMenu(Menu.buildFromTemplate([
        {label: app.name, submenu: [
          {role: "about"},
          {type: "separator"},
          {role: "services"},
          {type: "separator"},
          {role: "hide"},
          {role: "hideOthers"},
          {role: "unhide"},
          {type: "separator"},
          {role: "quit"},
        ]},
        {role: "editMenu"},
        {label: "View", submenu: [
          {id: "admin", label: "Admin", visible: false, click: () => { void views.shown.openAdminFromMenu(); }},
          {role: "reload"},
          {role: "forceReload"},
          {role: "toggleDevTools"},
          {type: "separator"},
          {role: "resetZoom"},
          {role: "zoomIn"},
          {role: "zoomOut"},
          {type: "separator"},
          {role: "togglefullscreen"},
        ]},
        {label: "Connection", submenu: [
          {id: "connection-disconnect", label: "Disconnect", enabled: false,
            click: () => { void views.shown.connectionMenuAction("disconnected"); }},
          {id: "connection-reconnect", label: "Reconnect", enabled: false,
            click: () => { void views.shown.connectionMenuAction("connected"); }},
        ]},
        {role: "windowMenu"},
      ]));
    }
    app.on("activate", showConsole);
    app.on("second-instance", showConsole);
    showConsole();
  }).catch(() => {
    dialog.showErrorBox("Could not start TeamUp",
      "Check access to the desktop settings directory and the saved connection catalog. Your profiles have not been replaced.");
    app.quit();
  });
}
