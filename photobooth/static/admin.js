// Copyright (C) 2026 Jonas Brehmer

const $ = (selector) => document.querySelector(selector);
const settingsForm = $("#settings-form");
const booleanSettings = new Set(["save_on_camera", "gpio_flash_enabled"]);
const settingsAutosave = setupSettingAutosave(settingsForm, async (name, value) => {
  await api("/api/config", { [name]: booleanSettings.has(name) ? value === "true" : value });
  if (name === "language") window.location.reload();
});
let renderedSessions;
let bootTime = null;

for (const trigger of document.querySelectorAll("[data-admin-panel]")) {
  trigger.addEventListener("click", () => document.getElementById(trigger.dataset.adminPanel).showModal());
}

async function api(path, body) {
  const multipart = body instanceof FormData;
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body && !multipart ? { "Content-Type": "application/json" } : {},
    body: multipart ? body : body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || t("Request failed ({status})", { status: response.status }));
  return data;
}

function say(panel, message) {
  const dialog = document.getElementById(panel);
  dialog.querySelector("[data-admin-message]").textContent = message;
  if (!dialog.open) $("#message").textContent = message;
}

async function refresh() {
  const settingsVersion = settingsAutosave.version;
  try {
    const state = await api("/api/admin/state");
    $("#status").textContent = boothMessage(state.status);
    $("#admin-session").textContent = state.session?.name || t("None");
    $("#admin-capture-status").textContent = state.busy
      ? t("In progress")
      : state.gallery_capture_blocked ? t("CAPTURE PAUSED · SESSION CLOSED")
        : state.phase === "result" ? t("Showing result") : t("Idle");
    $("#admin-flash").textContent = state.config?.gpio_flash_enabled === false
      ? t("Off") : state.flash_available ? t("Ready") : t("Unavailable");
    $("#admin-uploads").textContent = t("{count} queued", { count: state.queued_uploads.toLocaleString(boothLanguage) });
    const singleMinimum = state.minimum_single_countdown_seconds;
    settingsForm.elements.countdown_seconds.min = singleMinimum;
    $("#single-countdown-help").textContent = t("Minimum: {singleMinimum} s based on camera timing.", { singleMinimum });
    const minimum = state.minimum_sequence_countdown_seconds;
    settingsForm.elements.sequence_countdown_seconds.min = minimum;
    $("#sequence-countdown-help").textContent =
      t("Minimum setting: {minimum} s based on camera timing. The first photo always gets at least 3 s.", { minimum });
    if (settingsVersion === settingsAutosave.version) {
      const ratioInput = settingsForm.elements.capture_aspect_ratio;
      if (!ratioInput.options.length) {
        for (const ratio of state.capture_aspect_ratios) ratioInput.add(new Option(ratio, ratio));
      }
      for (const [key, value] of Object.entries(state.config || {})) {
        const input = settingsForm.elements.namedItem(key);
        if (input && !settingsAutosave.hasDraft(key) && document.activeElement !== input) input.value = value;
      }
      $("#settings-fields").disabled = false;
    }
    renderSessions(state.sessions || [], state.session, state.locked_session);
    $("#gallery-events-loading").hidden = !state.gallery_events_loading;
    $("#saved-sessions-section").hidden = !!state.gallery_events_loading;
    renderGalleryEvents(state.gallery_events || []);
    renderWifi(state.wifi);
    renderFooterLogos(state.footer_logos || [], state.active_footer_logo);
    const overlaySession = state.session;
    $("#overlay-status").textContent = overlaySession
      ? overlaySession.overlay
        ? t("{session}: overlay configured ({overlay})", { session: overlaySession.name, overlay: overlaySession.overlay })
        : t("{session}: no overlay configured", { session: overlaySession.name })
      : t("Choose or start a session to configure its overlay.");
    $("#overlay-file").disabled = !overlaySession || state.busy;
    $("#overlay-form button").disabled = !overlaySession || state.busy;
    $("#remove-overlay").disabled = !overlaySession || !overlaySession.overlay || state.busy;
    $("#pause-overlay").textContent = overlaySession?.overlay_paused ? t("Resume overlay") : t("Pause overlay");
    $("#pause-overlay").disabled = !overlaySession || !overlaySession.overlay || state.busy;
    renderHost(state.host_info || {});
    $("#admin-network-status").textContent = state.wifi?.hotspot
      ? t("Hotspot active · {ssid}", { ssid: state.wifi.hotspot.ssid })
      : state.wifi?.ssid || "";
    const captureDisabled = !state.session || state.busy || state.gallery_capture_blocked;
    $("#capture-one").disabled = captureDisabled;
    $("#capture-four").disabled = captureDisabled;
    $("#stop-session").hidden = !state.session;
    $("#stop-session").disabled = state.busy;
  } catch (error) {
    $("#status").textContent = boothMessage(error.message);
  }
}

function formatBytes(bytes) {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const index = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${(bytes / (1024 ** index)).toLocaleString(boothLanguage, { maximumFractionDigits: index ? 1 : 0, minimumFractionDigits: index ? 1 : 0 })} ${units[index]}`;
}

function renderHost(host) {
  bootTime = Number.isFinite(host.uptime_seconds) ? performance.now() - host.uptime_seconds * 1000 : null;
  renderUptime();
  const disk = host.disk || {};
  const percent = Math.max(0, Math.min(100, Number(disk.used_percent || 0)));
  $("#disk-chart").style.setProperty("--usage", `${percent}%`);
  $("#disk-summary").textContent = t("{percent}% used · {used} of {total}", { percent, used: formatBytes(disk.used_bytes), total: formatBytes(disk.total_bytes) });
  $("#disk-detail").textContent = t("{free} free · {path}", { free: formatBytes(disk.free_bytes), path: disk.path || t("data volume") });
  const online = !!host.internet_connected;
  $("#admin-internet-status").textContent = online ? t("Online") : t("Offline");
  $("#admin-internet-indicator").classList.toggle("online", online);
  $("#admin-internet-indicator").classList.toggle("offline", !online);
}

function renderUptime() {
  const counter = $("#admin-uptime");
  if (bootTime === null) {
    counter.textContent = "—";
    return;
  }
  const elapsed = Math.floor((performance.now() - bootTime) / 1000);
  const days = Math.floor(elapsed / 86400);
  const hours = Math.floor(elapsed / 3600) % 24;
  const minutes = Math.floor(elapsed / 60) % 60;
  const seconds = elapsed % 60;
  const clock = [hours, minutes, seconds].map((part) => String(part).padStart(2, "0")).join(":");
  const value = days ? t("{days}d {clock}", { days, clock }) : clock;
  if (counter.textContent !== value) counter.textContent = value;
}

function renderSessions(sessions, active, locked) {
  const snapshot = JSON.stringify([sessions, active?.id, locked?.id]);
  if (snapshot === renderedSessions) return;
  renderedSessions = snapshot;
  const list = $("#sessions");
  list.replaceChildren();
  if (!sessions.length) { list.textContent = t("No saved sessions"); return; }
  sessions.forEach((session) => {
    const row = document.createElement("div"); row.className = "session-admin-row";
    const info = document.createElement("div");
    const name = document.createElement("strong"); name.textContent = session.name;
    const detail = document.createElement("small"); detail.textContent = `${session.created_at ? new Date(session.created_at).toLocaleString(boothLanguage) : session.id}${session.id === active?.id ? t(" · Active") : ""}${session.id === locked?.id ? t(" · Locked to display") : ""}`;
    info.append(name, detail);
    const actions = document.createElement("div"); actions.className = "session-admin-actions";
    const activate = document.createElement("button"); activate.type = "button"; activate.className = "secondary"; activate.textContent = t("Use");
    activate.addEventListener("click", async () => { try { await api("/api/session/select", { id: session.id }); say("sessions-panel", t("Active session: {name}", { name: session.name })); refresh(); } catch (error) { say("sessions-panel", boothMessage(error.message)); } });
    const download = document.createElement("a"); download.href = `/api/admin/session-download/${encodeURIComponent(session.id)}`; download.textContent = t("Download ZIP");
    const hide = document.createElement("button"); hide.type = "button"; hide.className = "secondary"; hide.textContent = session.hidden ? t("Show at startup") : t("Hide at startup");
    hide.addEventListener("click", async () => { try { await api("/api/admin/session-hidden", { session_id: session.id, hidden: !session.hidden }); say("sessions-panel", session.hidden ? t("Session restored to startup list") : t("Session hidden from startup list")); refresh(); } catch (error) { say("sessions-panel", boothMessage(error.message)); } });
    const pin = document.createElement("button"); pin.type = "button"; pin.className = "secondary"; pin.textContent = session.id === locked?.id ? t("Unpin display") : t("Pin display");
    pin.addEventListener("click", async () => { try { await api("/api/admin/session-lock", { session_id: session.id === locked?.id ? null : session.id }); say("sessions-panel", session.id === locked?.id ? t("Session unpinned; kiosk returned to selection") : t("Display pinned to {name}", { name: session.name })); refresh(); } catch (error) { say("sessions-panel", boothMessage(error.message)); } });
    const remove = document.createElement("button"); remove.type = "button"; remove.className = "danger"; remove.textContent = t("Delete");
    remove.addEventListener("click", async () => {
      if (!confirm(t("Delete “{name}” and all of its saved captures? This cannot be undone.", { name: session.name }))) return;
      try { await api("/api/admin/session-delete", { session_id: session.id }); say("sessions-panel", t("Deleted {name} and its captures", { name: session.name })); refresh(); } catch (error) { say("sessions-panel", boothMessage(error.message)); }
    });
    actions.append(activate, download, hide, pin, remove); row.append(info, actions); list.append(row);
  });
}

let renderedGalleryEvents;

function renderGalleryEvents(events) {
  const snapshot = JSON.stringify(events);
  if (snapshot === renderedGalleryEvents) return;
  renderedGalleryEvents = snapshot;
  $("#gallery-events-section").hidden = !events.length;
  const list = $("#gallery-events");
  list.replaceChildren();
  for (const event of events) {
    const row = document.createElement("div");
    row.className = "session-admin-row";
    const info = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = event.name;
    const date = document.createElement("small");
    date.textContent = new Date(event.created_at).toLocaleString(boothLanguage);
    info.append(name, date);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = t("Join");
    button.addEventListener("click", async () => {
      try {
        await api("/api/session/join-gallery", { id: event.id });
        say("sessions-panel", t("Active session: {name}", { name: event.name }));
        refresh();
      } catch (error) {
        say("sessions-panel", boothMessage(error.message));
      }
    });
    row.append(info, button);
    list.append(row);
  }
}

let renderedFooterLogos;

async function updateFooterLogos(path, body, message) {
  const status = $("#footer-logo-message");
  try {
    await api(`/api/admin/footer-logos${path}`, body);
    status.textContent = message;
    await refresh();
    return true;
  } catch (error) {
    status.textContent = boothMessage(error.message);
    return false;
  }
}

function renderFooterLogos(logos, activeId) {
  const snapshot = JSON.stringify([logos, activeId]);
  if (snapshot === renderedFooterLogos) return;
  renderedFooterLogos = snapshot;
  const focusedLogo = document.activeElement?.dataset.logo;
  const standardList = $("#standard-logo-list");
  const list = $("#footer-logo-list");
  standardList.replaceChildren();
  list.replaceChildren();
  for (const { id, name: label, standard } of logos) {
    const name = standard ? t(label) : label;
    const active = id === activeId;
    const card = document.createElement("div");
    card.className = "footer-logo-card";
    const preview = document.createElement("img");
    preview.className = "footer-logo-preview";
    preview.src = `/api/footer-logos/${encodeURIComponent(id)}`;
    preview.alt = "";
    const caption = document.createElement("span");
    caption.textContent = name;
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "footer-logo-choice";
    toggle.dataset.logo = id;
    toggle.setAttribute("aria-pressed", String(active));
    toggle.append(preview, caption);
    toggle.addEventListener("click", () => updateFooterLogos(
      "/active", { id: active ? null : id }, active ? t("Logo deactivated") : t("Logo activated")
    ));
    card.append(toggle);
    if (!standard) {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "footer-logo-hide";
      remove.textContent = t("Hide");
      remove.setAttribute("aria-label", t("Hide {name} on this booth", { name }));
      remove.addEventListener("click", async () => {
        if (confirm(t("Hide this logo on this booth?"))
            && await updateFooterLogos("/remove", { id }, t("Logo hidden on this booth"))) {
          $("#footer-logo-file").focus();
        }
      });
      card.append(remove);
    }
    (standard ? standardList : list).append(card);
    if (focusedLogo === id) toggle.focus();
  }
  $("#uploaded-logos").hidden = !list.childElementCount;
}

$("#footer-logo-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const file = $("#footer-logo-file").files[0];
  if (!file) return;
  const button = event.currentTarget.querySelector("button");
  const form = new FormData();
  form.set("logo", file);
  button.disabled = true;
  try {
    if (await updateFooterLogos("", form, t("Logo uploaded"))) $("#footer-logo-file").value = "";
  } finally {
    button.disabled = false;
  }
});

$("#stop-session").addEventListener("click", async () => {
  try {
    await api("/api/admin/session-stop", {});
    say("sessions-panel", t("Active session stopped; kiosk returned to session selection"));
    refresh();
  } catch (error) {
    say("sessions-panel", boothMessage(error.message));
  }
});

$("#event-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/admin/event", { name: $("#event-name").value });
    $("#event-name").value = "";
    say("sessions-panel", t("Event started"));
    refresh();
  } catch (error) {
    say("sessions-panel", boothMessage(error.message));
  }
});

$("#settings-pin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button");
  if (button.disabled) return;
  const status = form.querySelector("[role=status]");
  const pins = Object.fromEntries(new FormData(form));
  button.disabled = true;
  status.dataset.state = "pending";
  status.textContent = t("Changing PIN…");
  try {
    await api("/api/config", pins);
    form.reset();
    status.dataset.state = "saved";
    status.textContent = t("✓ PIN changed");
  } catch (error) {
    status.dataset.state = "error";
    status.textContent = boothMessage(error.message);
  } finally {
    button.disabled = false;
  }
});

async function saveOverlay(remove = false) {
  const state = await api("/api/admin/state");
  if (!state.session) throw new Error(t("Choose or start a session first"));
  const form = new FormData();
  if (remove) form.set("remove", "1");
  else {
    const file = $("#overlay-file").files[0];
    if (!file) throw new Error(t("Choose a PNG or WebP overlay image"));
    form.set("overlay", file);
  }
  const response = await fetch(`/api/admin/session-overlay/${encodeURIComponent(state.session.id)}`, { method: "POST", body: form, cache: "no-store" });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || t("Request failed ({status})", { status: response.status }));
  $("#overlay-file").value = "";
  say("overlay-panel", remove ? t("Session overlay removed") : t("Session overlay saved"));
  refresh();
}

$("#overlay-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try { await saveOverlay(); } catch (error) { say("overlay-panel", boothMessage(error.message)); }
});
$("#remove-overlay").addEventListener("click", async () => {
  try { await saveOverlay(true); } catch (error) { say("overlay-panel", boothMessage(error.message)); }
});
$("#pause-overlay").addEventListener("click", async () => {
  try {
    const state = await api("/api/admin/state");
    if (!state.session?.overlay) throw new Error(t("Choose a session with an overlay first"));
    const paused = !state.session.overlay_paused;
    await api(`/api/admin/session-overlay/${encodeURIComponent(state.session.id)}/pause`, { paused });
    say("overlay-panel", paused ? t("Overlay paused for future captures") : t("Overlay resumed for future captures"));
    refresh();
  } catch (error) { say("overlay-panel", boothMessage(error.message)); }
});

async function capture(count) {
  $("#capture-one").disabled = true;
  $("#capture-four").disabled = true;
  try {
    await api("/api/admin/capture", { count });
    say("capture-panel", count === 1 ? t("Single photo capture started") : t("Four photo capture started"));
    refresh();
  } catch (error) {
    say("capture-panel", boothMessage(error.message));
    refresh();
  }
}

$("#capture-one").addEventListener("click", () => capture(1));
$("#capture-four").addEventListener("click", () => capture(4));
$("#restart").addEventListener("click", async () => {
  if (!confirm(t("Restart the photobooth service?"))) return;
  try {
    await api("/api/restart", {});
    say("system-panel", t("Photobooth is restarting…"));
  } catch (error) {
    say("system-panel", boothMessage(error.message));
  }
});

const shutdownButton = $("#shutdown");
const shutdownDialog = $("#shutdown-dialog");
shutdownButton.addEventListener("click", () => {
  shutdownDialog.returnValue = "";
  shutdownDialog.showModal();
});
shutdownDialog.addEventListener("close", async () => {
  if (shutdownDialog.returnValue !== "shutdown") return;
  const status = $("#shutdown-status");
  shutdownButton.disabled = true;
  status.hidden = false;
  status.textContent = t("Requesting shutdown…");
  try {
    await api("/api/admin/shutdown", {});
    status.textContent = t("Raspberry Pi is shutting down…");
  } catch (error) {
    status.textContent = boothMessage(error.message);
    shutdownButton.disabled = false;
  }
});

setupBluetoothRemote(api);

setInterval(refresh, 2000);
setInterval(renderUptime, 1000);

const wifiFields = $("#wifi-fields");
const wifiForm = $("#wifi-form");
const wifiNetworks = $("#wifi-networks");
const wifiMessage = $("#wifi-message");
let wifiScanResults = [];
let wifiRequest = false;

function renderWifi(wifi) {
  wifiFields.disabled = !wifi.available || wifi.connecting || wifiRequest;
  let status = t("Wi-Fi is unavailable.");
  if (wifi.hotspot) {
    status = t("Hotspot active · {ssid} · {ip}:8081", { ssid: wifi.hotspot.ssid, ip: wifi.hotspot.ip });
  } else if (wifi.ssid) {
    status = t("Connected to {ssid} · {address}:8081", { ssid: wifi.ssid, address: wifi.ip || wifi.hostname });
  } else if (wifi.available) {
    status = t("Wi-Fi is disconnected.");
  }
  const current = wifi.connecting
    ? t("Switching networks. Reopen this page at {hostname}:8081 after joining the new network.", { hostname: wifi.hostname })
    : status;
  if ($("#wifi-current").textContent !== current) $("#wifi-current").textContent = current;
  const result = boothMessage(wifi.message);
  if ($("#wifi-result").textContent !== result) $("#wifi-result").textContent = result;
}

function updateWifiPassword() {
  const open = wifiForm.elements.security.value === "open";
  $("#wifi-password").hidden = open;
  wifiForm.elements.password.disabled = open;
  wifiForm.elements.password.required = !open;
}

$("#wifi-scan").addEventListener("click", async () => {
  wifiRequest = true;
  wifiFields.disabled = true;
  wifiMessage.textContent = t("Scanning for Wi-Fi networks…");
  try {
    const { networks, cached } = await api("/api/admin/wifi/scan", {});
    wifiScanResults = networks;
    wifiNetworks.replaceChildren(new Option(t("Enter a network manually"), ""));
    networks.forEach((network, index) => {
      const label = `${network.ssid} · ${network.security || t("Open")} · ${network.signal}%`;
      const option = new Option(label, index);
      option.disabled = /802\.1X|OWE|WEP/.test(network.security);
      wifiNetworks.add(option);
    });
    wifiMessage.textContent = cached
      ? t("Live scanning is unavailable. Showing any recent results. You can also enter a network name.")
      : networks.length ? t("Select a network or enter its name manually.") : t("No networks found. Enter the name manually or scan again.");
  } catch (error) {
    wifiMessage.textContent = boothMessage(error.message);
  } finally {
    wifiRequest = false;
    wifiFields.disabled = false;
  }
});

wifiNetworks.addEventListener("change", () => {
  if (!wifiNetworks.value) return;
  const network = wifiScanResults[Number(wifiNetworks.value)];
  wifiForm.elements.ssid.value = network.ssid;
  wifiForm.elements.hidden.checked = false;
  wifiForm.elements.password.value = "";
  wifiForm.elements.security.value = !network.security ? "open"
    : network.security.includes("WPA3") && !network.security.includes("WPA2") ? "sae" : "wpa-psk";
  updateWifiPassword();
  (wifiForm.elements.password.disabled ? wifiForm.elements.pin : wifiForm.elements.password).focus();
});

wifiForm.elements.security.addEventListener("change", updateWifiPassword);
wifiForm.elements.ssid.addEventListener("input", () => { wifiNetworks.value = ""; });

wifiForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const values = Object.fromEntries(new FormData(wifiForm));
  values.hidden = wifiForm.elements.hidden.checked;
  wifiRequest = true;
  wifiFields.disabled = true;
  wifiMessage.textContent = "";
  try {
    await api("/api/admin/wifi/connect", values);
    wifiForm.elements.password.value = "";
    wifiForm.elements.pin.value = "";
    wifiMessage.textContent = t("Switch requested. If the page disconnects, join the new network and reopen the admin page. If the switch fails, reconnect to the previous network.");
  } catch (error) {
    wifiMessage.textContent = boothMessage(error.message);
    wifiFields.disabled = false;
  } finally {
    wifiRequest = false;
  }
});

refresh();
