const player = document.querySelector("#slideshow");
const image = document.querySelector("#slide-image");
const message = document.querySelector("#slide-message");
const previous = document.querySelector("#slide-previous");
const next = document.querySelector("#slide-next");
const play = document.querySelector("#slide-play");
const shuffle = document.querySelector("#slide-shuffle");
const interval = document.querySelector("#slide-interval");
const fullscreen = document.querySelector("#slide-fullscreen");
const position = document.querySelector("#slide-position");

let photos = [];
let order = [];
let index = 0;
let playing = false;
let shuffled = false;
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
  if (playing && order.length > 1 && image.complete) {
    timer = setTimeout(() => step(1), seconds * 1000);
  }
}

function showSlide(emptyMessage = "No photos yet.") {
  const photo = order[index];
  const changed = image.getAttribute("src") !== (photo || null);
  image.hidden = !photo;
  message.hidden = Boolean(photo);
  position.textContent = photo ? `${index + 1} of ${order.length}` : "";
  image.alt = photo ? `Photo ${index + 1} of ${order.length}` : "Event photo";
  if (photo && changed) {
    image.src = photo;
  } else if (!photo) {
    image.removeAttribute("src");
    message.textContent = emptyMessage;
  }
  for (const button of [previous, next, play, shuffle]) {
    button.disabled = order.length < 2;
  }
  if (changed) scheduleNext();
}

function step(direction) {
  if (order.length < 2) return;
  index = (index + direction + order.length) % order.length;
  showSlide();
}

function updatePhotos(updated) {
  const current = order[index];
  const hadMultiple = order.length > 1;
  if (shuffled) {
    const available = new Set(updated);
    const known = new Set(photos);
    order = order.filter((photo) => available.has(photo));
    order.push(...shuffledCopy(updated.filter((photo) => !known.has(photo))));
  } else {
    order = updated;
  }
  photos = updated;
  const retained = order.indexOf(current);
  index = retained >= 0 ? retained : Math.min(index, Math.max(0, order.length - 1));
  showSlide();
  if (hadMultiple !== (order.length > 1)) scheduleNext();
}

async function refreshPhotos() {
  try {
    const response = await fetch(player.dataset.photosUrl, { cache: "no-store" });
    if (response.status === 404) {
      playing = false;
      play.textContent = "Play";
      updatePhotos([]);
      showSlide("This slideshow is unavailable. Return to the event to sign in again.");
      return;
    }
    if (!response.ok) throw new Error("Cannot load photos.");
    const data = await response.json();
    updatePhotos(data.photos);
  } catch {
    if (!photos.length) showSlide("Unable to load photos. Trying again…");
  }
  setTimeout(refreshPhotos, 10000);
}

previous.addEventListener("click", () => step(-1));
next.addEventListener("click", () => step(1));
play.addEventListener("click", () => {
  playing = !playing;
  play.textContent = playing ? "Pause" : "Play";
  scheduleNext();
});
shuffle.addEventListener("click", () => {
  const current = order[index];
  shuffled = !shuffled;
  order = shuffled ? shuffledCopy(photos) : photos;
  index = Math.max(0, order.indexOf(current));
  shuffle.setAttribute("aria-pressed", String(shuffled));
  showSlide();
  scheduleNext();
});
interval.addEventListener("change", () => {
  if (interval.validity.valid) seconds = interval.valueAsNumber;
  else interval.value = seconds;
  scheduleNext();
});
for (const event of ["load", "error"]) image.addEventListener(event, scheduleNext);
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
