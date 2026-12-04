"use strict";

const $ = (id) => document.getElementById(id);
const show = (id, on = true) => { $(id).hidden = !on; };

function showError(id, message) {
  $(id).textContent = message;
  show(id, Boolean(message));
}

async function api(method, path, body) {
  const options = { method, credentials: "same-origin", headers: { "X-SpotiLike": "1" } };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const res = await fetch(path, options);
  let data = {};
  try { data = await res.json(); } catch (_) { /* not JSON */ }
  if (!res.ok) {
    const err = new Error(data.error || `${res.status} ${res.statusText}`);
    err.status = res.status;
    throw err;
  }
  return data;
}

let pairTimer = null;
let statusTimer = null;
let lastStatus = null;

async function boot() {
  let state;
  try {
    state = await api("GET", "/api/state");
  } catch (_) {
    $("loading").textContent = "Can't reach SpotiLike. Retrying…";
    setTimeout(boot, 3000);
    return;
  }
  $("footer").textContent = `SpotiLike ${state.version}`;
  show("loading", false);
  if (state.paired) startApp(); else showPairing();
}

function showPairing() {
  clearTimeout(statusTimer);
  show("app", false);
  show("pair");
  show("pair-start");
  show("pair-wait", false);
}

$("pair-start").addEventListener("click", async () => {
  showError("pair-error", "");
  try {
    await api("POST", "/api/pair");
  } catch (e) {
    showError("pair-error", e.message);
    return;
  }
  show("pair-start", false);
  show("pair-wait");
  pollPairing();
});

async function pollPairing() {
  let result;
  try { result = await api("GET", "/api/pair"); } catch (_) { result = { status: "retry" }; }
  if (result.status === "approved") {
    show("pair", false);
    startApp();
  } else if (result.status === "waiting" || result.status === "retry") {
    if (result.seconds) $("pair-seconds").textContent = `${result.seconds} s left.`;
    pairTimer = setTimeout(pollPairing, 1000);
  } else {
    show("pair-wait", false);
    show("pair-start");
    showError("pair-error", "No button press in time. Try again.");
  }
}

$("pair-cancel").addEventListener("click", async () => {
  clearTimeout(pairTimer);
  await api("DELETE", "/api/pair").catch(() => {});
  show("pair-wait", false);
  show("pair-start");
});

function startApp() {
  show("app");
  refresh();
  loadDevices();
}

async function refresh() {
  clearTimeout(statusTimer);
  try {
    const status = await api("GET", "/api/status");
    render(status);
    show("offline", false);
  } catch (e) {
    if (e.status === 401) { showPairing(); return; }
    show("offline");
  }
  statusTimer = setTimeout(refresh, document.hidden ? 15000 : 3000);
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !$("app").hidden) refresh();
});

function setInput(id, value) {
  if (document.activeElement !== $(id)) $(id).value = value;
}

function render(s) {
  lastStatus = s;
  const w = s.wifi;
  const setupMode = w.hotspot;
  show("setup", setupMode);
  show("now", !setupMode);
  show("spotify", !setupMode);
  show("button-card", !setupMode);

  const p = s.playback;
  $("track").textContent = p ? (p.name || "Something's playing") : "Nothing playing";
  $("artists").textContent = p ? (p.playing ? p.artists : `${p.artists} · Paused`) : "";
  const liked = $("liked");
  if (p && !p.likeable) {
    liked.textContent = "Can't like this one";
    liked.className = "badge";
  } else if (p && p.liked !== null) {
    liked.textContent = p.liked ? "♥ Liked" : "Not liked";
    liked.className = p.liked ? "badge liked" : "badge";
  }
  liked.hidden = !(p && (!p.likeable || p.liked !== null));
  let err = s.error;
  if (s.rate_limited_for > 0) err = `Spotify asked us to slow down; resuming in ${s.rate_limited_for} s.`;
  showError("error", err);
  $("button-status").textContent = s.button.connected
    ? "Button connected."
    : "Button not connected. Check its USB cable.";

  const needClient = !s.settings.client_id;
  show("sp-connected", s.spotify.connected);
  show("sp-rescope", s.spotify.connected && !s.spotify.can_control);
  show("sp-need-client", needClient && !s.spotify.connected);
  show("sp-login", !s.spotify.connected && !needClient);
  if (needClient) $("sp-app").open = true;
  if (s.spotify.connected) {
    show("sp-start");
    show("sp-open", false);
  }
  $("redirect-uri").textContent = s.login.paste_uri;
  $("callback-uri").textContent = s.login.callback_uri;
  $("sp-host").textContent = new URL(s.login.callback_uri).host;
  show("sp-auto-box", s.login.auto);
  if (!s.login.auto) $("sp-paste-box").open = true;
  setInput("client-id", s.settings.client_id);
  setInput("brightness", s.settings.brightness);
  for (const select of document.querySelectorAll(".gesture")) {
    if (document.activeElement !== select) select.value = s.settings.gestures[select.dataset.gesture];
  }
  setInput("tap-window", s.settings.tap_window_ms);
  setInput("hold", s.settings.hold_ms);
  showTimings();

  for (const el of document.querySelectorAll(".hs-ssid")) el.textContent = w.hotspot_ssid;
  $("hs-pass").textContent = w.hotspot_password;
  const home = `http://${s.hostname}.local/`;
  $("home-link").textContent = home;
  $("home-link").href = home;
  let wifiText;
  if (!w.enabled) wifiText = "Wi-Fi is managed by the system (setup hotspot not enabled).";
  else if (w.busy) wifiText = "Connecting…";
  else if (w.hotspot) wifiText = `Setup hotspot ${w.hotspot_ssid} is on.`;
  else if (w.online) wifiText = `Connected to ${w.ssid || "the network"}${w.address ? ` (${w.address})` : ""}.`;
  else wifiText = "Not connected.";
  $("wifi-status").textContent = wifiText;
  show("wifi-change-box", w.enabled && !w.hotspot);
  if (setupMode) {
    renderNetworks(w.networks);
    if (w.error) showError("wifi-error", w.error);
  }
}

function renderNetworks(networks) {
  const select = $("wifi-ssid");
  const key = JSON.stringify(networks.map((n) => n.ssid));
  if (select.dataset.key === key || document.activeElement === select) return;
  const previous = select.value;
  select.dataset.key = key;
  select.replaceChildren();
  for (const n of networks) {
    const option = new Option(`${n.ssid}${n.secure ? "" : " (open)"}`, n.ssid);
    select.add(option);
  }
  select.add(new Option("Other (type the name)…", "__other__"));
  if ([...select.options].some((o) => o.value === previous)) select.value = previous;
  show("wifi-other-label", select.value === "__other__");
}

$("wifi-ssid").addEventListener("change", () => {
  show("wifi-other-label", $("wifi-ssid").value === "__other__");
});

$("wifi-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  showError("wifi-error", "");
  const choice = $("wifi-ssid").value;
  const ssid = choice === "__other__" ? $("wifi-other").value.trim() : choice;
  try {
    await api("POST", "/api/wifi/connect", { ssid, password: $("wifi-password").value });
  } catch (e) {
    showError("wifi-error", e.message);
    return;
  }
  $("joining-ssid").textContent = ssid;
  show("wifi-form", false);
  show("wifi-joining");
});

$("wifi-change").addEventListener("click", async () => {
  const w = lastStatus && lastStatus.wifi;
  if (!w || !confirm(`SpotiLike will leave ${w.ssid || "this network"} and start the setup hotspot ${w.hotspot_ssid}. Continue?`)) return;
  try {
    await api("POST", "/api/wifi/setup");
  } catch (e) {
    alert(e.message);
    return;
  }
  const msg = $("wifi-change-msg");
  msg.textContent = `In a few seconds, join the Wi-Fi network ${w.hotspot_ssid} (password ${w.hotspot_password}) on this device. The setup page should open by itself; if not, go to http://10.42.0.1/.`;
  show("wifi-change-msg");
});

async function startLogin(method) {
  const { url } = await api("POST", "/api/spotify/login", { method });
  return url;
}

$("sp-relogin").addEventListener("click", async () => {
  if (!lastStatus.login.auto) {
    alert("Disconnect Spotify, then log in again.");
    return;
  }
  try {
    window.location.href = await startLogin("auto");
  } catch (e) {
    alert(e.message);
  }
});

$("sp-auto").addEventListener("click", async () => {
  showError("sp-error", "");
  try {
    window.location.href = await startLogin("auto");
  } catch (e) {
    showError("sp-error", e.message);
  }
});

$("sp-start").addEventListener("click", async () => {
  showError("sp-error", "");
  try {
    const url = await startLogin("paste");
    $("sp-open").href = url;
    show("sp-start", false);
    show("sp-open");
  } catch (e) {
    showError("sp-error", e.message);
  }
});

async function finishPaste() {
  showError("sp-error", "");
  try {
    await api("POST", "/api/spotify/finish", { url: $("sp-url").value });
  } catch (e) {
    showError("sp-error", e.message);
    return;
  }
  $("sp-url").value = "";
  refresh();
}

$("sp-finish").addEventListener("submit", (ev) => {
  ev.preventDefault();
  finishPaste();
});

$("sp-url").addEventListener("paste", () => {
  setTimeout(() => {
    if ($("sp-url").value.includes("code=")) finishPaste();
  }, 0);
});

$("sp-logout").addEventListener("click", async () => {
  if (!confirm("Disconnect Spotify from this button?")) return;
  await api("POST", "/api/spotify/logout").catch((e) => alert(e.message));
  refresh();
});

$("client-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  showError("client-error", "");
  try {
    await api("POST", "/api/settings", { client_id: $("client-id").value.trim() });
    $("client-id").blur();
    refresh();
  } catch (e) {
    showError("client-error", e.message);
  }
});

function seconds(ms) {
  return `${(ms / 1000).toFixed(2).replace(/\.?0+$/, "")} s`;
}

function showTimings() {
  $("tap-window-value").textContent = seconds(Number($("tap-window").value));
  $("hold-value").textContent = seconds(Number($("hold").value));
}

async function saveButton(change) {
  showError("button-error", "");
  try {
    await api("POST", "/api/settings", change);
  } catch (e) {
    showError("button-error", e.message);
  }
}

for (const select of document.querySelectorAll(".gesture")) {
  select.addEventListener("change", () => {
    saveButton({ gestures: { [select.dataset.gesture]: select.value } });
    select.blur();
  });
}

for (const [id, key] of [["tap-window", "tap_window_ms"], ["hold", "hold_ms"]]) {
  $(id).addEventListener("input", showTimings);
  $(id).addEventListener("change", () => {
    saveButton({ [key]: Number($(id).value) });
    $(id).blur();
  });
}

$("brightness").addEventListener("change", async () => {
  await api("POST", "/api/settings", { brightness: Number($("brightness").value) }).catch(() => {});
  $("brightness").blur();
});

async function loadDevices() {
  let result;
  try { result = await api("GET", "/api/devices"); } catch (_) { return; }
  const list = $("devices");
  list.replaceChildren();
  for (const d of result.devices) {
    const li = document.createElement("li");
    const text = document.createElement("span");
    const seen = d.last_seen ? new Date(d.last_seen * 1000).toLocaleDateString() : "";
    text.textContent = `${d.label}${d.current ? " (this device)" : ""}${seen ? ` · ${seen}` : ""}`;
    li.append(text);
    if (!d.current) {
      const remove = document.createElement("button");
      remove.textContent = "Remove";
      remove.className = "small-button";
      remove.addEventListener("click", async () => {
        await api("POST", "/api/devices/revoke", { id: d.id }).catch((e) => alert(e.message));
        loadDevices();
      });
      li.append(remove);
    }
    list.append(li);
  }
}

$("unpair").addEventListener("click", async () => {
  if (!confirm("Unpair this device? You'll need to press the button to pair it again.")) return;
  await api("POST", "/api/unpair").catch(() => {});
  showPairing();
});

boot();
