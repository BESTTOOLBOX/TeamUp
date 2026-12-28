"use strict";

// Why the Client could not start, as a desktop window may show it (#858,
// docs/modules/client-console.md). The launcher reports a reason as its exit
// status. Its output can hold private details and is never read here.
const reasons = new Map([
  [81, "socket_path_too_long"],
  [82, "home_unknown"],
  [83, "runtime_missing"],
  [84, "personal_server_unavailable"],
  [85, "personal_server_refused"],
  [86, "personal_server_unproven"],
  [87, "personal_data_newer"],
  [88, "personal_data_damaged"],
  [89, "personal_data_foreign"],
  [90, "personal_data_not_private"],
  [91, "personal_data_no_space"],
]);
const home = process.platform === "win32" ? "your home folder inside WSL" : "your home folder";
const folder = "the TeamUp data folder, normally .teamup/personal in " + home;
const kept = "Your rooms and messages are still on this computer, in " + folder + ". Do not delete it.";
const untouched = "TeamUp changed nothing in " + folder + ". Do not delete it.";
const texts = {
  socket_path_too_long: "TeamUp could not start the local Client: the path of its local socket is too long for this system. " +
    "In the profile file, set socket_path to a shorter path in a private folder. " +
    "If the profile has managed_ssh, do the same for server_socket. Then try again.",
  home_unknown: "TeamUp could not start the local Client: it did not find the home directory of the user that runs it. " +
    "Give this user a home directory and try again. Or set TEAMUP_DESKTOP_RUNTIME, TEAMUP_DESKTOP_CONFIG and " +
    "TEAMUP_DESKTOP_STATE_DIR to absolute paths (on Windows, paths inside WSL) and open TeamUp again.",
  runtime_missing: "TeamUp could not start the local Client: its runtime is missing or cannot be run. " +
    "Install the TeamUp Client again (on Windows, inside WSL), then try again.",
  // As in console-destination.mjs, which this module cannot load (#574).
  personal_server_unavailable: "TeamUp's own Server on this computer is not running. " + kept +
    " If this message stays, restart this computer.",
  personal_server_refused: "TeamUp's own Server on this computer cannot start. " + kept +
    " The newest file ending in .personal-server.log, below .config/teamup in " + home + ", says why.",
  personal_server_unproven: "Another program answered in place of TeamUp's own Server on this computer, so TeamUp sent it nothing. " +
    kept + " Restart this computer.",
  personal_data_newer: "Your rooms were last opened with a newer version of TeamUp, and this version cannot read them. " +
    kept + " Install the newest version of TeamUp to open them again.",
  personal_data_damaged: "TeamUp cannot read teamup.db, the file with your rooms on this computer. It may be damaged. " +
    untouched + " If you have a copy of the folder, stop TeamUp and put the copy in its place. If not, ask for help before you change anything there.",
  personal_data_foreign: "A file in TeamUp's data folder belongs to another program or to a shared TeamUp Server. " +
    untouched + " If you put a file there, move it back to where it belongs.",
  personal_data_not_private: "TeamUp does not open its data folder, because its permissions are wrong. " + kept +
    " The folder and its files must belong to you and be open to nobody else, and nobody else may be able to change the folders above it.",
  personal_data_no_space: "The disk is full, so TeamUp's own Server on this computer cannot start. " + kept +
    " Free some space.",
};
// Away from the page's own scripts, like a preload script.
const isolatedWorld = 858;

// The reason of a failed `execFile`, or undefined. `localRuntime` says that the
// command was the runtime's own Python, so its absence is the runtime's.
function startupReason(error, {localRuntime = false} = {}) {
  return localRuntime && error?.code === "ENOENT" ? "runtime_missing" : reasons.get(error?.code);
}

// Runs in the page. The general message is the page's own and comes back.
function setNotice(text) {
  const notice = document.querySelector('#client-startup [role="status"]');
  if (!notice) return;
  notice.dataset.general ??= notice.textContent;
  const next = text ?? notice.dataset.general;
  if (notice.textContent !== next) notice.textContent = next;
}

// Keeps the startup message of the current window at the latest reason.
function createStartupNotice() {
  let contents;
  let text = null;
  const apply = async () => {
    try {
      await contents?.executeJavaScriptInIsolatedWorld(isolatedWorld,
        [{code: `(${setNotice})(${JSON.stringify(text)})`}]);
    } catch { /* The window is gone; the next one applies the text itself. */ }
  };
  return {
    attach(webContents) {
      contents = webContents;
      // A new or reloaded page starts with its general message.
      webContents.on("did-finish-load", () => { if (text && contents === webContents) void apply(); });
    },
    show(reason) {
      const next = texts[reason] ?? null;
      if (next === text) return;
      text = next;
      void apply();
    },
  };
}

module.exports = {createStartupNotice, startupReason};
