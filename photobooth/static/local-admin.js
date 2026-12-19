// Copyright (C) 2026 Jonas Brehmer

const $ = (selector) => document.querySelector(selector);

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

function say(message, isError = false) {
  const output = $("#message");
  output.textContent = message;
  output.classList.toggle("error", isError);
}

const photoApi = $("[data-photo-api]").dataset.photoApi;
const photoGrid = $("#photo-grid");
const togglePhotoSelection = $("#toggle-photo-selection");
const captureView = $("#capture-view");
const purgeDialog = $("#purge-confirmation");
const captureSettingsForm = $("#capture-settings-form");
const captureSettings = captureSettingsForm && setupSettingAutosave(captureSettingsForm, async (name, value) => {
  if (name === "language") {
    await api("/api/local-admin/language", { language: value });
    window.location.reload();
    return;
  }
  const config = await api("/api/local-admin/capture-aspect-ratio", { [name]: value });
  setPhotoAspectRatio(config.capture_aspect_ratio);
});

let movingPhotos = false;
let photoRequestId = 0;

function setPhotoAspectRatio(ratio) {
  photoGrid.style.setProperty("--capture-aspect-ratio", ratio.replace(":", " / "));
}

async function refreshPhotos() {
  const requestId = ++photoRequestId;
  const settingsVersion = captureSettings?.version;
  photoGrid.replaceChildren();
  updatePhotoActions();
  $("#photo-summary").textContent = t("Loading photos…");
  try {
    const sessionId = $("#session-filter").value;
    const query = new URLSearchParams({ view: captureView.value });
    if (sessionId) query.set("session_id", sessionId);
    const data = await api(`${photoApi}/photos?${query}`);
    if (requestId !== photoRequestId) return;
    if (settingsVersion === captureSettings?.version) {
      setPhotoAspectRatio(data.capture_aspect_ratio);
      if (captureSettingsForm && !captureSettings.hasDraft("capture_aspect_ratio")) {
        captureSettingsForm.elements.capture_aspect_ratio.value = data.capture_aspect_ratio;
      }
    }
    const filter = $("#session-filter");
    const selected = filter.value;
    filter.replaceChildren(new Option(t("All sessions"), ""));
    data.sessions.forEach((item) => filter.add(new Option(item.name, item.id)));
    filter.value = data.sessions.some((item) => item.id === selected) ? selected : "";

    $("#photo-summary").textContent = boothPlural("{count} photo", "{count} photos", data.photos.length);
    if (!data.photos.length) {
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = t("No photos found for this selection.");
      photoGrid.append(empty);
    }
    data.photos.forEach((photo) => {
      const card = document.createElement("button");
      card.className = "photo-card";
      card.type = "button";
      card.dataset.sessionId = photo.session_id;
      card.dataset.relativePath = photo.relative_path;
      card.setAttribute("aria-pressed", "false");
      card.addEventListener("click", () => {
        card.setAttribute("aria-pressed", String(card.getAttribute("aria-pressed") !== "true"));
        updatePhotoActions();
      });
      const urlPath = photo.relative_path.split("/").map(encodeURIComponent).join("/");
      const imageUrl = `${photoApi}/photo/${encodeURIComponent(photo.session_id)}/${urlPath}`;
      const image = document.createElement("img");
      image.src = imageUrl;
      image.alt = "";
      image.loading = "lazy";
      const meta = document.createElement("span");
      meta.className = "photo-meta";
      const name = document.createElement("span");
      name.className = "photo-name";
      name.textContent = photo.name;
      const session = document.createElement("span");
      session.textContent = `${photo.session_name} · ${photo.relative_path}`;
      meta.append(name, session);
      card.append(image, meta);
      photoGrid.append(card);
    });
    updatePhotoActions();
  } catch (error) {
    if (requestId !== photoRequestId) return;
    $("#photo-summary").textContent = boothMessage(error.message);
    say(boothMessage(error.message), true);
  }
}

function updatePhotoActions() {
  const photos = photoGrid.querySelectorAll(".photo-card");
  const selected = photoGrid.querySelectorAll('.photo-card[aria-pressed="true"]').length;
  togglePhotoSelection.disabled = movingPhotos || photos.length === 0;
  togglePhotoSelection.textContent = photos.length > 0 && selected === photos.length
    ? t("Unselect all")
    : t("Select all");
  $("#delete-selected").disabled = movingPhotos || selected === 0;
  const deletedView = captureView.value === "deleted";
  $("#delete-selected").hidden = deletedView;
  $("#purge-selected").hidden = !deletedView;
  $("#purge-selected").disabled = movingPhotos || selected === 0;
  $("#delete-selected").textContent = selected ? t("Move {selected} selected to Deleted", { selected }) : t("Move selected to Deleted");
}

$("#session-filter").addEventListener("change", refreshPhotos);
captureView.addEventListener("change", refreshPhotos);
$("#refresh").addEventListener("click", refreshPhotos);
togglePhotoSelection.addEventListener("click", () => {
  const selectAll = Boolean(photoGrid.querySelector('.photo-card[aria-pressed="false"]'));
  photoGrid.querySelectorAll(".photo-card").forEach((card) => {
    card.setAttribute("aria-pressed", String(selectAll));
  });
  updatePhotoActions();
});
function selectedPhotos() {
  return [...photoGrid.querySelectorAll('.photo-card[aria-pressed="true"]')].map((card) => ({
    session_id: card.dataset.sessionId,
    relative_path: card.dataset.relativePath,
  }));
}

async function removePhotos(permanently, pin = "") {
  const photos = selectedPhotos();
  if (movingPhotos || !photos.length) return;
  movingPhotos = true;
  updatePhotoActions();
  try {
    if (permanently) {
      const { purged } = await api(`${photoApi}/purge-photos`, { photos, confirm: true, pin });
      say(boothPlural("Permanently deleted {count} capture.", "Permanently deleted {count} captures.", purged));
    } else {
      const { moved } = await api(`${photoApi}/delete-photos`, { photos });
      say(boothPlural("Moved {count} capture to Deleted.", "Moved {count} captures to Deleted.", moved));
    }
    await refreshPhotos();
  } catch (error) {
    say(boothMessage(error.message), true);
  } finally {
    movingPhotos = false;
    updatePhotoActions();
  }
}

$("#delete-selected").addEventListener("click", () => removePhotos(false));
$("#purge-selected").addEventListener("click", () => purgeDialog.showModal());
purgeDialog.querySelector("form").addEventListener("submit", (event) => {
  if (event.submitter === $("#confirm-purge")) {
    const pin = new FormData(event.currentTarget).get("pin") || "";
    removePhotos(true, pin);
  }
});
purgeDialog.addEventListener("close", () => purgeDialog.querySelector("form").reset());

if ($("#kiosk-link")) {
  $("#open-settings").addEventListener("click", () => $("#settings-panel").showModal());
  setupBluetoothRemote(api);
  const kioskUrl = new URL(window.location.href);
  kioskUrl.port = "8080";
  kioskUrl.pathname = "/";
  kioskUrl.search = "";
  kioskUrl.hash = "";
  $("#kiosk-link").href = kioskUrl.toString();

  const pinDialog = $("#change-pin-dialog");
  const pinTitle = $("#change-pin-title");
  const pinInstructions = pinDialog.querySelector("p");
  let newPin = "";

  function startPinChange() {
    newPin = "";
    pinTitle.textContent = t("Enter new PIN");
    pinInstructions.textContent = t("Choose a four-digit admin PIN.");
    changePinKeypad.reset(4);
  }

  const changePinKeypad = setupPinKeypad(pinDialog.querySelector("form"), async (pin) => {
    if (!newPin) {
      newPin = pin;
      pinTitle.textContent = t("Confirm new PIN");
      pinInstructions.textContent = t("Enter the same PIN again.");
      return;
    }
    if (newPin !== pin) {
      startPinChange();
      throw new Error(t("The PINs did not match. Choose a new PIN and try again."));
    }
    await api("/api/local-admin/pin", { admin_pin: newPin, confirm_pin: pin });
    pinDialog.close();
    say(t("Admin PIN updated."));
  });

  $("#change-pin").addEventListener("click", () => {
    pinDialog.showModal();
    startPinChange();
  });
  $("#cancel-pin-change").addEventListener("click", () => pinDialog.close());
  pinDialog.addEventListener("cancel", (event) => {
    if (changePinKeypad.isPending()) event.preventDefault();
  });
  pinDialog.addEventListener("close", () => { newPin = ""; });

  const systemActions = [
    { id: "exit-kiosk", label: t("Exit to desktop"), description: t("The kiosk browser will close and the photobooth service will keep running."), message: t("Closing the kiosk browser…") },
    { id: "reboot", label: t("Restart"), description: t("The photobooth will be unavailable while the Raspberry Pi restarts."), message: t("Raspberry Pi is restarting…") },
    { id: "shutdown", label: t("Shut down"), description: t("The photobooth will be unavailable until the Raspberry Pi is powered on again."), message: t("Raspberry Pi is shutting down…") },
  ];
  const confirmation = $("#system-confirmation");
  const confirmButton = $("#confirm-system-action");
  const systemButtons = systemActions.map(({ id }) => document.getElementById(id));
  let selectedAction;

  systemActions.forEach((action, index) => {
    const button = systemButtons[index];
    button.addEventListener("click", () => {
      selectedAction = action;
      $("#system-confirmation-title").textContent = t("{action}?", { action: button.textContent });
      $("#system-confirmation-description").textContent = action.description;
      confirmButton.textContent = action.label;
      confirmButton.classList.toggle("danger", button.classList.contains("danger"));
      confirmation.showModal();
    });
  });
  confirmation.querySelector("form").addEventListener("submit", async (event) => {
    if (event.submitter !== confirmButton) return;
    event.preventDefault();
    const { id, message } = selectedAction;
    confirmation.close();
    systemButtons.forEach((button) => { button.disabled = true; });
    say(message);
    try {
      await api(`/api/local-admin/${id}`, {});
    } catch (error) {
      say(boothMessage(error.message), true);
      systemButtons.forEach((button) => { button.disabled = false; });
    }
  });
}

refreshPhotos();
