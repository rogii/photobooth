const $ = (selector) => document.querySelector(selector);
if (new URLSearchParams(location.search).get("hide_cursor") === "1") {
  document.documentElement.classList.add("hide-cursor");
}

let state = null;
let connected = false;
let refreshPending = false;
let serverInstanceId = null;
let photoWallVersion = null;
let gallerySession = null;
let photoWallPhotos = [];
let photoWallRequest = false;
let galleryLayout = "";
const maxHistoryPhotos = 11;
let pickerOpen = false;
let capsLock = false;
let adminHoldTimer = null;
let adminHoldTarget = null;
const wifiDialog = $("#kiosk-wifi-dialog");
const wifiFrame = $("#kiosk-wifi-frame");

function canOpenWifiSetup() {
  return Boolean(state?.kiosk_wifi_available && state.host_info?.hotspot);
}

function openWifiSetup() {
  if (!canOpenWifiSetup() || wifiDialog.open || !adminPinDialog.classList.contains("hidden")) return;
  cancelAdminHold();
  wifiFrame.src = "/kiosk/wifi";
  wifiDialog.showModal();
}

$("#picker-wifi-setup").addEventListener("click", openWifiSetup);
wifiDialog.addEventListener("close", () => wifiFrame.removeAttribute("src"));

function showAdminPin() {
  const trigger = adminHoldTarget;
  cancelAdminHold();
  if (trigger.closest(".hidden")) return;
  adminPinDialog.classList.remove("hidden");
  adminPinKeypad.reset(state?.admin_pin_length ?? 4);
}

function openAdminPanel() {
  const adminUrl = new URL(window.location.href);
  adminUrl.port = "8081";
  adminUrl.pathname = "/local-admin";
  adminUrl.search = "";
  adminUrl.hash = "";
  window.location.assign(adminUrl.toString());
}

function startAdminHold(trigger) {
  if (adminHoldTimer !== null || !adminPinDialog.classList.contains("hidden")) return;
  adminHoldTarget = trigger;
  trigger.classList.add("holding");
  adminHoldTimer = window.setTimeout(showAdminPin, 1200);
}

function cancelAdminHold() {
  if (adminHoldTimer !== null) window.clearTimeout(adminHoldTimer);
  adminHoldTimer = null;
  adminHoldTarget?.classList.remove("holding");
  adminHoldTarget = null;
}

async function api(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || t("Request failed ({status})", { status: response.status }));
  return data;
}

function render(current) {
  if (current.language && current.language !== boothLanguage) {
    window.location.reload();
    return;
  }
  state = current;
  const cameraFailed = !current.demo && !current.camera_available;
  $("#camera-error").classList.toggle("hidden", !cameraFailed);
  const cameraDetail = $("#camera-error-detail");
  const cameraMessage = boothMessage(current.camera_error || "The camera is not responding.");
  if (cameraDetail.textContent !== cameraMessage) cameraDetail.textContent = cameraMessage;
  $("#event").textContent = current.session?.name || "";
  const logo = $("#footer-logo");
  const logoUrl = current.gallery_logo
    ? `/api/session/gallery-logo/${encodeURIComponent(current.gallery_logo)}`
    : current.active_footer_logo ? `/api/footer-logos/${encodeURIComponent(current.active_footer_logo)}` : "";
  if (logoUrl) {
    if (logo.getAttribute("src") !== logoUrl) logo.src = logoUrl;
  } else {
    logo.removeAttribute("src");
  }
  logo.classList.toggle("hidden", !logoUrl);
  $("#event-footer").classList.toggle("hidden", !current.session);
  for (const indicator of document.querySelectorAll("[data-update-available]")) {
    const message = current.available_update ? t("Update available") : "";
    if (indicator.textContent !== message) indicator.textContent = message;
    indicator.hidden = !message;
    indicator.title = current.available_update || "";
  }
  $("#capture-count").textContent = Number(current.capture_count || 0).toLocaleString(boothLanguage);
  const queuedUploads = Number(current.queued_uploads || 0);
  const heldUploads = Number(current.gallery_held_uploads || 0);
  const galleryClosed = !!current.gallery_session_closed;
  const captureBlocked = !!current.gallery_capture_blocked;
  const galleryUploadConfigured = !!current.gallery_upload_configured;
  $("#upload-indicator").classList.toggle("pending", queuedUploads > 0 || galleryClosed || captureBlocked);
  const uploadOffLabel = current.capture_layout === "event-sidebar" ? t("UPLOAD") : t("GALLERY UPLOAD OFF");
  $("#upload-status").textContent = !galleryUploadConfigured
    ? uploadOffLabel
    : captureBlocked ? t("CAPTURE PAUSED · SESSION CLOSED") : galleryClosed ? t("GALLERY SESSION CLOSED")
      : queuedUploads > 0 ? t("GALLERY UPLOADS PENDING") : t("GALLERY UP TO DATE");
  $("#upload-count").textContent = galleryClosed && heldUploads > 0
    ? t("{count} waiting", { count: heldUploads.toLocaleString(boothLanguage) })
    : queuedUploads > 0 ? t("{count} queued", { count: queuedUploads.toLocaleString(boothLanguage) }) : "";
  const selfieStatus = current.selfie_button_status;
  const showSelfieWakePrompt = current.session && current.phase === "idle" &&
    !cameraFailed && current.selfie_button_configured && selfieStatus !== "connected";
  $("#selfie-wake-prompt").classList.toggle("hidden", !showSelfieWakePrompt);
  $("#selfie-stat").classList.toggle("hidden", !selfieStatus);
  $("#selfie-stat").toggleAttribute("data-connected", selfieStatus === "connected");
  $("#selfie-divider").classList.toggle("hidden", !selfieStatus);
  const selfieLabel = selfieStatus === "connected" ? t("CONNECTED") : selfieStatus === "disconnected" ? t("DISCONNECTED") : "";
  if ($("#selfie-status").textContent !== selfieLabel) $("#selfie-status").textContent = selfieLabel;
  const online = !!current.host_info?.internet_connected;
  const hotspot = current.host_info?.hotspot;
  const wifiSetupAvailable = canOpenWifiSetup();
  $("#picker-hotspot").classList.toggle("hidden", !hotspot || wifiSetupAvailable);
  $("#picker-hotspot").textContent = hotspot ? t("Hotspot active · {ssid} · {ip}:8081", { ssid: hotspot.ssid, ip: hotspot.ip }) : "";
  $("#picker-wifi-setup").classList.toggle("hidden", !wifiSetupAvailable);
  $("#internet-status").textContent = hotspot ? t("HOTSPOT ACTIVE") : online ? t("ONLINE") : t("OFFLINE");
  const networkLabel = current.capture_layout === "event-sidebar" ? "" : t("INTERNET");
  $("#network-detail").textContent = wifiSetupAvailable ? t("WI-FI SETUP") : hotspot ? hotspot.ssid : networkLabel;
  $("#admin-access").setAttribute("aria-label", wifiSetupAvailable
    ? t("Open Wi-Fi setup, or hold to open the local admin panel")
    : t("Hold to open the local admin panel"));
  $("#internet-indicator").classList.toggle("offline", !hotspot && !online);

  if (gallerySession !== current.session?.id) {
    gallerySession = current.session?.id;
    photoWallPhotos = [];
    photoWallVersion = null;
    galleryLayout = "";
  }
  const capturing = current.phase === "countdown" || current.phase === "capturing";
  $("#empty").classList.toggle("hidden", !!current.session);
  $("#photo-wall").classList.toggle("hidden", !current.session);
  renderPhotoWall();
  const lead = $(".lead-photo img");
  const loadingResult = current.phase === "result" &&
    (photoWallVersion !== current.photo_wall_version || (lead && !lead.complete));
  $("#overlay").classList.toggle("hidden", !capturing && !loadingResult);
  const captureTrigger = $(".capture-trigger");
  captureTrigger.classList.toggle("capture-trigger-busy", current.busy || capturing || loadingResult);
  captureTrigger.textContent = captureBlocked ? t("Choose an open session") : t("Press the button");
  $("#first-capture").textContent = captureBlocked
    ? t("This Gallery session is closed. Choose an open session to take photos.")
    : t("Press the button to take your first photo.");
  const downloading = current.status === "Downloading four photos";
  const detail = $("#capture-detail");
  const preparingCollage = current.status === "Preparing collage" ||
    (loadingResult && detail.classList.contains("sequence-finish"));
  const finishingSequence = downloading || preparingCollage;
  $("#photo-position").classList.toggle("hidden",
    finishingSequence || current.phase === "result" || current.photo_total < 2 || current.photo_number < 1);
  $("#photo-position").textContent = current.photo_total > 1 && current.photo_number > 0
    ? t("PHOTO {photo_number} / {photo_total}", { photo_number: current.photo_number, photo_total: current.photo_total })
    : "";
  const showingCapture = current.phase === "capturing";
  const preparing = capturing && current.prepare_elapsed != null;
  const showProgress = preparing || loadingResult;
  const progress = $("#capture-progress");
  progress.classList.toggle("hidden", !showProgress);
  if (preparing && current.photo_number === current.photo_total && current.prepare_estimate > 0) {
    progress.value = Math.min(0.95, current.prepare_elapsed / current.prepare_estimate);
  } else if (!loadingResult) {
    progress.removeAttribute("value");
  }
  $("#countdown").classList.toggle("hidden", !capturing || !current.countdown);
  $("#countdown").textContent = capturing ? current.countdown : "";
  detail.classList.toggle("hidden", !showProgress && !showingCapture);
  detail.classList.toggle("sequence-finish", finishingSequence);
  detail.textContent = downloading ? t("Downloading four photos…")
    : preparingCollage ? t("Preparing collage…")
    : current.photo_total === 4 ? t("Taking photo…")
    : t("Preparing your photo…");
  $("#error").textContent = current.status.startsWith("Capture failed") ? boothMessage(current.status) : "";
  if (!current.session && !current.locked_session) {
    showSessionPicker(current.sessions || [], current.gallery_events || [], current.gallery_events_loading);
  }
  if (current.session) closeSessionPicker();
}

function showSessionPicker(sessions, galleryEvents, galleryLoading) {
  const dialog = $("#session-dialog");
  if (!pickerOpen) {
    pickerOpen = true;
    dialog.classList.remove("hidden");
    $("#picker-options").classList.remove("hidden");
    $("#new-session-form").classList.add("hidden");
  }
  const list = $("#session-list");
  const savedChoices = sessions.map(({ id, name, created_at, origin }) => ({ id, name, created_at, origin }));
  const signature = JSON.stringify([galleryLoading, savedChoices, galleryEvents]);
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  list.replaceChildren();
  if (galleryLoading || (!sessions.length && !galleryEvents.length)) {
    const empty = document.createElement("p");
    empty.className = "session-empty";
    empty.setAttribute("role", "status");
    empty.textContent = galleryLoading ? t("Checking the Gallery for events…") : t("No saved sessions or shared events yet.");
    list.append(empty);
    return;
  }
  const choices = [
    ...galleryEvents.map((session) => ({session, shared: true})),
    ...savedChoices.map((session) => ({session, shared: false})),
  ];
  choices.forEach(({session, shared}) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "session-choice";
    button.dataset.origin = shared || session.origin === "gallery" ? "gallery" : "local";
    button.innerHTML = `
      <strong></strong>
      <small class="session-choice-meta"><span class="session-origin"></span><time hidden></time></small>
    `;
    button.querySelector("strong").textContent = session.name;
    button.querySelector(".session-origin").textContent = shared
      ? t("Join Gallery event")
      : button.dataset.origin === "gallery" ? t("From Gallery") : t("Created locally");
    const date = new Date(session.created_at);
    if (session.created_at && !Number.isNaN(date.getTime())) {
      const timestamp = button.querySelector("time");
      timestamp.dateTime = session.created_at;
      timestamp.textContent = date.toLocaleString(boothLanguage);
      timestamp.hidden = false;
    }
    button.addEventListener("click", async () => {
      try {
        await api(shared ? "/api/session/join-gallery" : "/api/session/select", { id: session.id });
        closeSessionPicker();
        await refresh();
      } catch (error) { $("#picker-error").textContent = boothMessage(error.message); }
    });
    list.append(button);
  });
}

function closeSessionPicker() {
  pickerOpen = false;
  $("#session-dialog").classList.add("hidden");
}

function openNewSessionForm() {
  $("#picker-options").classList.add("hidden");
  $("#new-session-form").classList.remove("hidden");
  $("#picker-error").textContent = "";
  $("#session-input").focus();
}

function returnToSessionOptions() {
  $("#new-session-form").classList.add("hidden");
  $("#picker-options").classList.remove("hidden");
  $("#picker-error").textContent = "";
}

function renderKeyboard() {
  const keyboard = $("#onscreen-keyboard");
  keyboard.replaceChildren();
  ["1234567890", "qwertyuiop", "asdfghjklå", "zxcvbnmäö.-"].forEach((chars) => {
    const row = document.createElement("div"); row.className = "keyboard-row";
    [...chars].forEach((lowerChar) => {
      const char = capsLock ? lowerChar.toLocaleUpperCase("sv-SE") : lowerChar;
      const key = document.createElement("button"); key.type = "button"; key.className = "key-button"; key.textContent = char;
      key.addEventListener("click", () => insertPickerText(char)); row.append(key);
    }); keyboard.append(row);
  });
  const row = document.createElement("div"); row.className = "keyboard-row";
  const caps = document.createElement("button");
  caps.type = "button"; caps.className = `key-button wide${capsLock ? " selected" : ""}`; caps.textContent = t("⇧ Caps"); caps.setAttribute("aria-pressed", String(capsLock));
  caps.addEventListener("click", () => { capsLock = !capsLock; renderKeyboard(); });
  row.append(caps);
  [["⌫", "wide", () => { const input = $("#session-input"); input.value = input.value.slice(0, -1); syncPickerName(); }], [t("Space"), "space", () => insertPickerText(" ")], [t("Clear"), "wide", () => { $("#session-input").value = ""; syncPickerName(); }]].forEach(([label, size, action]) => {
    const key = document.createElement("button"); key.type = "button"; key.className = `key-button ${size}`; key.textContent = label;
    key.addEventListener("click", () => { action(); syncPickerName(); }); row.append(key);
  }); keyboard.append(row);
}

function insertPickerText(text) {
  const input = $("#session-input");
  const start = input.selectionStart ?? input.value.length;
  const end = input.selectionEnd ?? input.value.length;
  input.setRangeText(text, start, end, "end");
  syncPickerName();
  input.focus();
}

function syncPickerName() { $("#create-session").disabled = !$("#session-input").value.trim(); }

async function createSession() {
  try {
    await api("/api/session", { name: $("#session-input").value });
    closeSessionPicker(); await refresh();
  } catch (error) { $("#picker-error").textContent = boothMessage(error.message); }
}

function setConnectionStatus(isConnected) {
  connected = isConnected;
  $("#connection-status").classList.toggle("hidden", isConnected);
}


function contactSheetRows(wall, aspectRatio) {
  if (!wall.clientHeight) return 2;

  const style = getComputedStyle(wall);
  const gap = parseFloat(style.gap);
  const width = wall.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const height = wall.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
  // Each history column gets one quarter of the grid width after both column gaps.
  const thumbnailHeight = (width - 2 * gap) / 4 / aspectRatio;
  return Math.max(1, Math.min(Math.floor(maxHistoryPhotos / 2), Math.floor(
    (height + gap) / (thumbnailHeight + gap)
  )));
}

function renderPhotoWall() {
  const wall = $("#photo-wall");
  const name = state.capture_layout || "side-gallery";
  const [ratioWidth, ratioHeight] = (state.capture_aspect_ratio || "16:9").split(":").map(Number);
  const aspectRatio = ratioWidth / ratioHeight;
  wall.style.setProperty("--capture-ratio", aspectRatio);
  const screen = $("#screen");
  if (screen.dataset.layout !== name) screen.dataset.layout = name;
  if (screen.dataset.font !== state.event_font) screen.dataset.font = state.event_font || "system";
  const capacities = { filmstrip: 4, spotlight: 2, "print-table": 2 };
  let slots = capacities[name] || Number(state.photo_wall_columns) || 3;
  if (name === "event-sidebar") {
    const gap = parseFloat(getComputedStyle(wall).columnGap);
    // The history row has one quarter of the grid height after the gap.
    const thumbnailWidth = (wall.clientHeight - gap) / 4 * aspectRatio;
    slots = Math.max(1, Math.min(maxHistoryPhotos, Math.round(
      (wall.clientWidth + gap) / (thumbnailWidth + gap)
    )));
  }
  if (name === "contact-sheet") slots = 2 * contactSheetRows(wall, aspectRatio);
  const capturing = state.phase === "countdown" || state.phase === "capturing";
  // Keep the old lead in the rail until the saved result arrives.
  const awaitingResult = state.phase === "result" && photoWallVersion !== state.photo_wall_version;
  const reserveLead = capturing || awaitingResult;
  const historyStack = name === "side-gallery" ? $("#side-gallery-history") : wall;
  const overflowSlots = name === "side-gallery" ? 1 : 0;
  const photos = photoWallPhotos.slice(0, slots + overflowSlots + (reserveLead ? 0 : 1));
  const layout = JSON.stringify([name, slots, reserveLead, photos.map(photo => photo.url)]);
  $("#first-capture").classList.toggle("hidden", reserveLead || photos.length > 0 || !photoWallVersion);
  if (layout === galleryLayout) return;
  galleryLayout = layout;

  const existing = new Map(Array.from(wall.querySelectorAll(".photo-frame"), frame => [frame.dataset.url, frame]));
  const oldLead = wall.querySelector(".lead-photo img");
  const before = oldLead?.getBoundingClientRect();
  wall.style.setProperty("--history-slots", slots);
  if (name === "contact-sheet") wall.style.setProperty("--contact-sheet-rows", slots / 2);
  photos.forEach((photo, index) => {
    const lead = !reserveLead && index === 0;
    const frame = existing.get(photo.url) || document.createElement("div");
    const image = frame.firstElementChild || new Image();
    if (!image.parentNode) {
      frame.dataset.url = photo.url;
      image.src = photo.url;
      frame.append(image);
    }
    const parent = lead ? wall : historyStack;
    if (frame.parentNode !== parent) parent.append(frame);
    existing.delete(photo.url);
    if (lead) image.getAnimations().forEach(animation => animation.cancel());
    frame.className = lead ? "photo-frame lead-photo" : "photo-frame history-photo";
    const position = reserveLead ? index + 1 : index;
    frame.style.setProperty("--position", position);
    frame.dataset.position = position;
    if (name === "contact-sheet" && !lead) {
      frame.style.setProperty("--contact-sheet-row", Math.ceil(position / 2));
      frame.style.setProperty("--contact-sheet-column", position % 2 ? 2 : 3);
    }
    image.alt = lead ? t("Latest capture") : t("Previous capture {position}", { position });
  });
  for (const frame of existing.values()) frame.remove();
  if (capturing && oldLead?.isConnected && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    const after = oldLead.getBoundingClientRect();
    if (after.width && after.height) {
      oldLead.animate([
        { transform: `translate(${before.x - after.x}px, ${before.y - after.y}px) scale(${before.width / after.width})` },
        { transform: "none" },
      ], { duration: 300, easing: "ease-out" });
    }
  }
}

async function updatePhotoWall() {
  const version = state?.photo_wall_version;
  if (!state?.session || !version || version === photoWallVersion || photoWallRequest) return;
  photoWallRequest = true;
  try {
    const columns = Number(state.photo_wall_columns) || 3;
    const rows = Math.max(2, Math.ceil((maxHistoryPhotos + 1) / columns));
    const data = await api(`/api/photo-wall?rows=${rows}`);
    if (state.photo_wall_version === version) {
      photoWallPhotos = data.photos || [];
      photoWallVersion = version;
      renderPhotoWall();
    }
  } catch (error) {
    $("#error").textContent = boothMessage(error.message);
  } finally {
    photoWallRequest = false;
  }
}

async function refresh() {
  if (refreshPending) return;
  refreshPending = true;
  try {
    const current = await api("/api/state");
    if (serverInstanceId !== null && current.server_instance_id !== serverInstanceId) {
      window.location.reload();
      return;
    }
    serverInstanceId = current.server_instance_id ?? serverInstanceId;
    setConnectionStatus(true);
    render(current);
    updatePhotoWall();
  } catch (error) {
    setConnectionStatus(false);
    $("#error").textContent = boothMessage(error.message);
  } finally {
    refreshPending = false;
  }
}

async function capture(count) {
  if (!connected || !state?.session || state.busy) return;
  try {
    await api("/api/capture", { count });
    await refresh();
  } catch (error) {
    if (error instanceof TypeError) setConnectionStatus(false);
    $("#error").textContent = boothMessage(error.message);
  }
}

document.addEventListener("keydown", (event) => {
  if (!connected || wifiDialog.open || !$("#admin-pin-dialog").classList.contains("hidden")) return;
  if (event.key.toLowerCase() === (state?.keys?.single || "a").toLowerCase()) capture(1);
  if (event.key.toLowerCase() === (state?.keys?.sequence || "b").toLowerCase()) capture(4);
});

refresh();
renderKeyboard();
$("#session-input").addEventListener("input", syncPickerName);
$("#start-new-session").addEventListener("click", openNewSessionForm);
$("#back-to-sessions").addEventListener("click", returnToSessionOptions);
$("#create-session").addEventListener("click", createSession);
setInterval(refresh, 250);
const adminPinDialog = $("#admin-pin-dialog");
const networkStatus = $("#admin-access");
networkStatus.addEventListener("click", openWifiSetup);
networkStatus.addEventListener("keyup", (event) => {
  if ((event.key === "Enter" || event.key === " ") && adminHoldTarget === networkStatus) openWifiSetup();
});
for (const trigger of [$("#admin-access"), $("#camera-admin-access"), $("#selfie-admin-access")]) {
  trigger.addEventListener("pointerdown", (event) => {
    if (!event.isPrimary || (event.pointerType === "mouse" && event.button !== 0)) return;
    event.preventDefault();
    startAdminHold(trigger);
  });
  trigger.addEventListener("contextmenu", (event) => event.preventDefault());
  trigger.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    if (!event.repeat) startAdminHold(trigger);
  });
  for (const name of ["pointerup", "pointercancel", "pointerleave", "keyup", "blur"]) {
    trigger.addEventListener(name, () => {
      if (adminHoldTarget === trigger) cancelAdminHold();
    });
  }
}

adminPinDialog.addEventListener("click", (event) => {
  if (event.target !== adminPinDialog || adminPinKeypad.isPending()) return;
  adminPinDialog.classList.add("hidden");
});
const adminPinKeypad = setupPinKeypad($("#admin-pin-form"), async (pin) => {
  try {
    await api("/api/admin/unlock", { pin });
    openAdminPanel();
  } catch (error) {
    adminPinKeypad.reset(state?.admin_pin_length ?? 4);
    if (error.message === "Invalid PIN") throw new Error(t("Incorrect PIN. Try again."));
    throw error;
  }
});
