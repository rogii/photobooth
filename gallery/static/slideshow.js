const player = document.querySelector("#slideshow");
const stage = document.querySelector(".slideshow-stage");
const liveCard = document.querySelector("#slide-live-card");
const liveImage = document.querySelector("#slide-live-image");
const message = document.querySelector("#slide-message");
const previous = document.querySelector("#slide-previous");
const next = document.querySelector("#slide-next");
const play = document.querySelector("#slide-play");
const shuffle = document.querySelector("#slide-shuffle");
const live = document.querySelector("#slide-live");
const interval = document.querySelector("#slide-interval");
const fullscreen = document.querySelector("#slide-fullscreen");
const position = document.querySelector("#slide-position");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const transition = player.dataset.transition;
const liveSeconds = Number(player.dataset.liveSeconds);

let image = document.querySelector("#slide-image");
let pendingImage;
let outgoingImage;
let photos = [];
let order = [];
let index = 0;
let playing = false;
let shuffled = false;
let liveEnabled = false;
let livePrimed = false;
let livePhoto;
let liveQueue = [];
let photoRevision;
let photoRequest;
let pollTimer;
let unavailable = false;
let seconds = interval.valueAsNumber;
let timer;
let controlsTimer;
let viewportFullscreen = false;

function isFullscreen() {
  return document.fullscreenElement === player || viewportFullscreen;
}

function revealControls() {
  clearTimeout(controlsTimer);
  player.classList.remove("controls-idle");
  if (isFullscreen()) {
    controlsTimer = setTimeout(() => player.classList.add("controls-idle"), 3000);
  }
}

function updateFullscreen() {
  const active = isFullscreen();
  player.classList.toggle("is-fullscreen", active);
  fullscreen.textContent = active ? "Exit full screen" : "Full screen";
  revealControls();
}

async function toggleFullscreen() {
  if (viewportFullscreen) {
    viewportFullscreen = false;
    updateFullscreen();
  } else if (document.fullscreenElement === player) {
    await document.exitFullscreen();
  } else {
    if (player.requestFullscreen) {
      try {
        await player.requestFullscreen();
        return;
      } catch {
        // Use the full viewport when the browser declines fullscreen.
      }
    }
    viewportFullscreen = true;
    updateFullscreen();
  }
}

function shuffledCopy(items) {
  const copy = [...items];
  for (let index = copy.length - 1; index > 0; index--) {
    const other = Math.floor(Math.random() * (index + 1));
    [copy[index], copy[other]] = [copy[other], copy[index]];
  }
  return copy;
}

function scheduleNext() {
  clearTimeout(timer);
  if (livePhoto ? liveImage.complete : playing && order.length > 1 && !pendingImage) {
    timer = setTimeout(() => step(1, true), (livePhoto ? liveSeconds : seconds) * 1000);
  }
}

function transitionPhoto(outgoing, direction) {
  const movement = {
    fade: [{ opacity: 0 }, { opacity: 1 }],
    slide: [{ transform: `translateX(${direction * 100}%)` }, { transform: "translateX(0)" }],
    zoom: [{ opacity: 0, transform: "scale(1.08)" }, { opacity: 1, transform: "scale(1)" }],
  }[transition];
  if (outgoing.hidden || livePhoto || reducedMotion.matches || !movement || !image.animate) {
    outgoing.remove();
    return;
  }
  outgoingImage = outgoing;
  const animation = image.animate(movement, { duration: 360, easing: "ease-out" });
  if (transition === "slide") {
    outgoing.animate([{ transform: "translateX(0)" }, { transform: `translateX(${direction * -100}%)` }],
      { duration: 360, easing: "ease-out" });
  }
  animation.onfinish = () => {
    outgoing.remove();
    if (outgoingImage === outgoing) outgoingImage = undefined;
  };
}

function showBackground(photo, direction) {
  if (!photo) {
    pendingImage = undefined;
    outgoingImage?.remove();
    image.hidden = true;
    image.removeAttribute("src");
    return;
  }
  const alt = `Photo ${index + 1} of ${order.length}`;
  if (image.getAttribute("src") === photo) {
    pendingImage = undefined;
    image.alt = alt;
    return;
  }
  if (pendingImage?.getAttribute("src") === photo) {
    pendingImage.alt = alt;
    return;
  }
  const incoming = new Image();
  incoming.className = "slideshow-photo";
  incoming.alt = alt;
  pendingImage = incoming;
  function showLoaded(event) {
    if (incoming !== pendingImage) return;
    pendingImage = undefined;
    if (event.type === "load") {
      outgoingImage?.remove();
      const outgoing = image;
      for (const animation of outgoing.getAnimations?.() || []) animation.cancel();
      outgoing.removeAttribute("id");
      outgoing.setAttribute("aria-hidden", "true");
      image = incoming;
      image.id = "slide-image";
      stage.append(image);
      transitionPhoto(outgoing, direction);
    } else if (image.hidden && !livePhoto) {
      message.textContent = "This photo could not be loaded.";
      message.hidden = false;
    }
    if (!livePhoto) scheduleNext();
  }
  for (const event of ["load", "error"]) incoming.addEventListener(event, showLoaded, { once: true });
  incoming.src = photo;
  if (!livePhoto) scheduleNext();
}

function showLiveCapture() {
  if (liveImage.getAttribute("src") === (livePhoto || null)) return;
  liveCard.hidden = true;
  stage.classList.remove("behind-live");
  if (livePhoto) liveImage.src = livePhoto;
  else liveImage.removeAttribute("src");
}

function showSlide(emptyMessage = "No photos yet.", direction = 1) {
  const photo = order[index];
  showBackground(livePhoto === photo && image.hidden ? undefined : photo, direction);
  showLiveCapture();
  message.hidden = Boolean(photo || livePhoto);
  if (!photo && !livePhoto) {
    message.textContent = emptyMessage;
  }
  position.textContent = livePhoto ? `New capture · ${order.length} total` : photo ? `${index + 1} of ${order.length}` : "";
  for (const button of [previous, next, play, shuffle]) {
    button.disabled = order.length < 2;
  }
}

async function step(direction, automatic = false) {
  const current = order[index];
  const currentLive = livePhoto;
  await refreshPhotos();
  if (unavailable || livePhoto !== currentLive || order[index] !== current) return;
  if (automatic && livePhoto) {
    livePhoto = liveQueue.shift();
  } else if (!automatic || playing) {
    livePhoto = undefined;
    liveQueue = [];
    if (order.length > 1) index = (index + direction + order.length) % order.length;
  }
  showSlide(undefined, direction);
  scheduleNext();
}

function updatePhotos(updated) {
  const current = order[index];
  const currentLive = livePhoto;
  const hadMultiple = order.length > 1;
  const available = new Set(updated);
  const known = new Set(photos);
  const added = updated.filter((photo) => !known.has(photo));
  if (shuffled) {
    const visited = order.slice(0, index + 1).filter((photo) => available.has(photo));
    const upcoming = order.slice(index + 1).filter((photo) => available.has(photo));
    for (const photo of added) {
      upcoming.splice(Math.floor(Math.random() * (upcoming.length + 1)), 0, photo);
    }
    order = [...visited, ...upcoming];
  } else {
    order = updated;
  }
  photos = updated;
  const retained = order.indexOf(current);
  index = retained >= 0 ? retained : Math.min(index, Math.max(0, order.length - 1));
  liveQueue = liveQueue.filter((photo) => available.has(photo));
  if (liveEnabled && livePrimed) liveQueue.push(...added);
  if (!available.has(livePhoto)) livePhoto = liveQueue.shift();
  showSlide();
  if (hadMultiple !== (order.length > 1) || currentLive !== livePhoto) scheduleNext();
}

async function fetchPhotos() {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4000);
  try {
    const headers = photoRevision ? { "If-None-Match": photoRevision } : {};
    const response = await fetch(player.dataset.photosUrl, { cache: "no-store", headers, signal: controller.signal });
    if (response.status === 404) {
      unavailable = true;
      playing = false;
      liveEnabled = false;
      live.disabled = true;
      live.setAttribute("aria-pressed", "false");
      play.textContent = "Play";
      updatePhotos([]);
      showSlide("This slideshow is unavailable. Return to the event to sign in again.");
      return;
    }
    if (response.status !== 304) {
      if (!response.ok) throw new Error("Cannot load photos.");
      const data = await response.json();
      updatePhotos(data.photos);
      photoRevision = response.headers.get("ETag");
    }
    livePrimed = liveEnabled;
  } catch {
    if (!photos.length && !unavailable) showSlide("Unable to load photos. Trying again…");
  } finally {
    clearTimeout(timeout);
  }
}

function refreshPhotos() {
  clearTimeout(pollTimer);
  if (!unavailable && !photoRequest) {
    photoRequest = fetchPhotos().finally(() => {
      photoRequest = undefined;
      if (!unavailable) pollTimer = setTimeout(refreshPhotos, liveEnabled ? 1000 : 10000);
    });
  }
  return photoRequest;
}

previous.addEventListener("click", () => step(-1));
next.addEventListener("click", () => step(1));
play.addEventListener("click", () => {
  playing = !playing;
  play.textContent = playing ? "Pause" : "Play";
  if (!livePhoto) scheduleNext();
});
shuffle.addEventListener("click", () => {
  const current = order[index];
  shuffled = !shuffled;
  order = shuffled ? shuffledCopy(photos) : photos;
  index = Math.max(0, order.indexOf(current));
  shuffle.setAttribute("aria-pressed", String(shuffled));
  showSlide();
  if (!livePhoto) scheduleNext();
});
live.addEventListener("click", () => {
  liveEnabled = !liveEnabled;
  livePrimed = false;
  live.setAttribute("aria-pressed", String(liveEnabled));
  if (!liveEnabled) {
    liveQueue = [];
    livePhoto = undefined;
    showSlide();
    scheduleNext();
  }
  refreshPhotos();
});
interval.addEventListener("change", () => {
  if (interval.validity.valid) seconds = interval.valueAsNumber;
  else interval.value = seconds;
  if (!livePhoto) scheduleNext();
});
liveImage.addEventListener("load", () => {
  if (!livePhoto) return;
  liveCard.hidden = false;
  stage.classList.add("behind-live");
  scheduleNext();
});
liveImage.addEventListener("error", () => {
  if (livePhoto) scheduleNext();
});
fullscreen.addEventListener("click", toggleFullscreen);
document.addEventListener("fullscreenchange", updateFullscreen);
for (const event of ["pointermove", "pointerdown", "focusin"]) {
  player.addEventListener(event, () => {
    if (isFullscreen()) revealControls();
  });
}
document.addEventListener("keydown", (event) => {
  if (isFullscreen()) revealControls();
  if (viewportFullscreen && event.key === "Escape") {
    viewportFullscreen = false;
    updateFullscreen();
  }
  if (event.altKey || event.ctrlKey || event.metaKey || event.target.closest?.("input, textarea, select, [contenteditable]")) return;
  if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    event.preventDefault();
    step(event.key === "ArrowLeft" ? -1 : 1);
  }
});

refreshPhotos();
