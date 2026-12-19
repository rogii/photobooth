// Copyright (C) 2026 Jonas Brehmer

function createSlideshow(player, onPhotoChange = () => {}) {
  const stage = player.querySelector(".slideshow-stage");
  const liveCard = player.querySelector("#slide-live-card");
  const liveImage = player.querySelector("#slide-live-image");
  const message = player.querySelector("#slide-message");
  const previous = player.querySelector("#slide-previous");
  const next = player.querySelector("#slide-next");
  const play = player.querySelector("#slide-play");
  const popup = player.hasAttribute("data-popup-slideshow");
  const dialog = popup ? player.closest("dialog") : null;
  const shuffle = player.querySelector("#slide-shuffle");
  const live = player.querySelector("#slide-live");
  const interval = player.querySelector("#slide-interval");
  const fullscreen = player.querySelector("#slide-fullscreen");
  const position = player.querySelector("#slide-position");
  const captureTimeLabel = player.querySelector("[data-slide-capture-time]");
  const captureTime = captureTimeLabel?.querySelector("time");
  const captureDateFormat = captureTime && new Intl.DateTimeFormat(document.documentElement.lang || undefined, {
    dateStyle: "medium", timeStyle: "medium",
  });
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const transition = player.dataset.transition;
  const liveSeconds = Number(player.dataset.liveSeconds);
  const messages = JSON.parse(player.dataset.messages);

  let image = player.querySelector("#slide-image");
  let pendingImage;
  let outgoingImage;
  let photos = [];
  let captureTimes = {};
  let order = [];
  let index = 0;
  let playing = false;
  let previewPages;
  let visiblePhoto;
  let shuffled = false;
  let liveEnabled = false;
  let liveCursor = null;
  let liveGeneration = 0;
  let livePhoto;
  let liveQueue = [];
  let photoRevision;
  let photoRequest;
  let pollTimer;
  let unavailable = false;
  let seconds = interval?.valueAsNumber;
  let timer;
  let controlsTimer;
  let viewportFullscreen = false;
  let active = false;
  let run = 0;
  let startAt;
  let photoController;

  function format(template, values) {
    return template.replace(/\{(\w+)\}/g, (_, key) => values[key]);
  }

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
    fullscreen.textContent = active ? messages.exitFullscreen : messages.fullscreen;
    revealControls();
  }

  async function toggleFullscreen() {
    if (viewportFullscreen) {
      viewportFullscreen = false;
      updateFullscreen();
    } else if (document.fullscreenElement === player) {
      await document.exitFullscreen();
    } else {
      const generation = run;
      if (player.requestFullscreen) {
        try {
          await player.requestFullscreen();
          return;
        } catch {
          // Use the full viewport when the browser declines fullscreen.
        }
      }
      if (generation !== run) return;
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

  function browsingOrder(items) {
    return popup ? [...items].reverse() : items;
  }

  function notifyVisiblePhoto() {
    const displayed = livePhoto ? null : image.getAttribute("src");
    const photo = active && photos.includes(displayed) ? displayed : null;
    if (photo !== visiblePhoto) {
      visiblePhoto = photo;
      onPhotoChange(photo, !previewPages);
    }
  }

  function showCaptureTime() {
    if (!captureTime) return;
    const displayed = liveCard.hidden ? image.getAttribute("src") : liveImage.getAttribute("src");
    const timestamp = captureTimes[displayed];
    captureTimeLabel.hidden = !timestamp;
    if (timestamp) {
      captureTime.dateTime = timestamp;
      captureTime.textContent = captureDateFormat.format(new Date(timestamp));
    }
  }

  function setPlaying(value) {
    playing = value;
    if (play) play.textContent = playing ? messages.pause : messages.play;
  }

  function setLive(value) {
    liveEnabled = value;
    liveCursor = null;
    liveGeneration++;
    if (!liveEnabled) {
      liveQueue = [];
      livePhoto = undefined;
    }
    live?.setAttribute("aria-pressed", String(liveEnabled));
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
      dialog?.style.removeProperty("--capture-ratio");
      return;
    }
    const alt = format(messages.photo, {number: index + 1, total: order.length});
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
        dialog?.style.setProperty("--capture-ratio", image.naturalWidth / image.naturalHeight);
        transitionPhoto(outgoing, direction);
        showCaptureTime();
        notifyVisiblePhoto();
      } else if (image.hidden && !livePhoto) {
        message.textContent = messages.loadError;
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

  function showSlide(emptyMessage = messages.empty, direction = 1) {
    const photo = order[index];
    showBackground(livePhoto === photo && image.hidden ? undefined : photo, direction);
    showLiveCapture();
    showCaptureTime();
    message.hidden = Boolean(photo || livePhoto);
    if (!photo && !livePhoto) {
      message.textContent = emptyMessage;
    }
    const counts = {number: index + 1, total: order.length};
    if (livePhoto) position.textContent = format(messages.newCapture, counts);
    else position.textContent = photo ? format(messages.position, counts) : "";
    const wraps = (!popup || playing) && order.length > 1;
    const atStart = !previewPages?.hasPage("previous") && !wraps && index === 0;
    const atEnd = !previewPages?.hasPage("next") && !wraps && index >= order.length - 1;
    if (popup) {
      previous.setAttribute("aria-disabled", String(atStart));
      next.setAttribute("aria-disabled", String(atEnd));
    } else {
      previous.disabled = atStart;
      next.disabled = atEnd;
    }
    if (play) {
      play.disabled = shuffle.disabled = order.length < 2;
      live.disabled = interval.disabled = unavailable;
    }
    notifyVisiblePhoto();
  }

  async function step(direction, automatic = false) {
    if (automatic && livePhoto) {
      livePhoto = liveQueue.shift();
      showSlide();
      scheduleNext();
      return;
    }
    const generation = run;
    const current = order[index];
    const currentLive = livePhoto;
    await refreshPhotos();
    if (generation !== run || unavailable || livePhoto !== currentLive || order[index] !== current) return;
    if (automatic && !playing) return;
    if (previewPages) {
      let captures = previewPages.getCaptures();
      const target = captures.photos.indexOf(current) + direction;
      if (target < 0 || target >= captures.photos.length) {
        await previewPages.loadPage(direction < 0 ? "previous" : "next");
        if (generation !== run || order[index] !== current) return;
        captures = previewPages.getCaptures();
      }
      photos = order = captures.photos;
      captureTimes = captures.captureTimes;
      index = order.indexOf(current);
    }
    livePhoto = undefined;
    liveQueue = [];
    const target = index + direction;
    if (target >= 0 && target < order.length) index = target;
    else if ((!popup || playing) && order.length > 1) {
      index = (target + order.length) % order.length;
    }
    showSlide(undefined, direction);
    scheduleNext();
  }

  function updatePhotos(updated, arrivals = [], liveUnavailable = false) {
    const current = order[index] ?? startAt;
    startAt = undefined;
    const currentLive = livePhoto;
    if (liveUnavailable) {
      liveQueue = [];
      livePhoto = undefined;
    }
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
      order = browsingOrder(updated);
    }
    photos = updated;
    const retained = order.indexOf(current);
    index = retained >= 0 ? retained : Math.min(index, Math.max(0, order.length - 1));
    liveQueue = liveQueue.filter((photo) => available.has(photo));
    if (liveEnabled) liveQueue.push(...arrivals.filter((photo) => available.has(photo)));
    if (!available.has(livePhoto)) livePhoto = liveQueue.shift();
    showSlide();
    if (hadMultiple !== (order.length > 1) || currentLive !== livePhoto) scheduleNext();
  }

  async function fetchPhotos(generation) {
    const controller = new AbortController();
    photoController = controller;
    const timeout = setTimeout(() => controller.abort(), 4000);
    try {
      const headers = photoRevision ? { "If-None-Match": photoRevision } : {};
      const url = new URL(player.dataset.photosUrl, document.baseURI);
      const requestedLive = liveGeneration;
      if (liveEnabled) url.searchParams.set("live_cursor", liveCursor ?? "");
      const response = await fetch(url, { cache: "no-store", headers, signal: controller.signal });
      if (generation !== run) return;
      if (response.status === 404) {
        unavailable = true;
        setPlaying(false);
        setLive(false);
        updatePhotos([]);
        showSlide(messages.unavailable);
        return;
      }
      if (response.status !== 304) {
        if (!response.ok) throw new Error("Cannot load photos.");
        const data = await response.json();
        if (generation !== run) return;
        if (data.capture_times) captureTimes = data.capture_times;
        const refreshLive = liveEnabled && requestedLive === liveGeneration && data.live_cursor !== undefined;
        if (refreshLive) {
          liveCursor = data.live_available ? data.live_cursor : null;
        }
        if (data.photos || (refreshLive && (data.live.length || !data.live_available))) {
          updatePhotos(data.photos ?? photos, refreshLive ? data.live : [], refreshLive && !data.live_available);
        }
        photoRevision = response.headers.get("ETag");
      }
    } catch {
      if (generation === run && !unavailable) {
        liveCursor = null;
        liveQueue = [];
        if (!photos.length) showSlide(messages.retry);
      }
    } finally {
      clearTimeout(timeout);
    }
  }

  function refreshPhotos() {
    clearTimeout(pollTimer);
    if (active && !previewPages && !unavailable && !photoRequest) {
      const generation = run;
      photoRequest = fetchPhotos(generation).finally(() => {
        if (generation !== run) return;
        photoRequest = undefined;
        photoController = undefined;
        if (!unavailable) pollTimer = setTimeout(refreshPhotos, liveEnabled ? 1000 : 10000);
      });
    }
    return photoRequest;
  }

  previous.addEventListener("click", () => {
    if (previous.getAttribute("aria-disabled") !== "true") step(-1);
  });
  next.addEventListener("click", () => {
    if (next.getAttribute("aria-disabled") !== "true") step(1);
  });
  play?.addEventListener("click", () => {
    setPlaying(!playing);
    showSlide();
    if (!livePhoto) scheduleNext();
  });
  shuffle?.addEventListener("click", () => {
    const current = order[index];
    shuffled = !shuffled;
    order = shuffled ? shuffledCopy(photos) : browsingOrder(photos);
    index = Math.max(0, order.indexOf(current));
    shuffle.setAttribute("aria-pressed", String(shuffled));
    showSlide();
    if (!livePhoto) scheduleNext();
  });
  live?.addEventListener("click", () => {
    setLive(!liveEnabled);
    showSlide();
    scheduleNext();
    refreshPhotos();
  });
  interval?.addEventListener("change", () => {
    if (interval.validity.valid) seconds = interval.valueAsNumber;
    else interval.value = seconds;
    if (!livePhoto) scheduleNext();
  });
  liveImage.addEventListener("load", () => {
    if (!livePhoto) return;
    liveCard.hidden = false;
    stage.classList.add("behind-live");
    showCaptureTime();
    notifyVisiblePhoto();
    scheduleNext();
  });
  liveImage.addEventListener("error", () => {
    if (livePhoto) scheduleNext();
  });
  if (fullscreen) {
    fullscreen.addEventListener("click", toggleFullscreen);
    document.addEventListener("fullscreenchange", () => {
      if (active) updateFullscreen();
    });
    for (const event of ["pointermove", "pointerdown", "focusin"]) {
      player.addEventListener(event, () => {
        if (isFullscreen()) revealControls();
      });
    }
  }
  document.addEventListener("keydown", (event) => {
    if (!active || event.defaultPrevented) return;
    if (dialog && !dialog.contains(event.target)) return;
    if (isFullscreen()) revealControls();
    if (viewportFullscreen && event.key === "Escape") {
      event.preventDefault();
      viewportFullscreen = false;
      updateFullscreen();
      return;
    }
    if (event.altKey || event.ctrlKey || event.metaKey || event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      step(event.key === "ArrowLeft" ? -1 : 1);
    }
  });

  function start(photo, preview, initialCaptureTimes = {}) {
    if (active) stop();
    active = true;
    previewPages = preview;
    captureTimes = initialCaptureTimes;
    startAt = photo;
    if (photo) {
      photos = preview?.photos ?? [photo];
      order = photos;
      index = order.indexOf(photo);
    }
    unavailable = false;
    if (interval) {
      interval.value = interval.defaultValue;
      seconds = interval.valueAsNumber;
    }
    showSlide(messages.loading);
    refreshPhotos();
  }

  function stop() {
    run++;
    active = false;
    setPlaying(false);
    previewPages = undefined;
    shuffled = false;
    setLive(false);
    photos = [];
    captureTimes = {};
    order = [];
    index = 0;
    photoController?.abort();
    photoController = undefined;
    photoRequest = undefined;
    photoRevision = undefined;
    clearTimeout(timer);
    clearTimeout(pollTimer);
    clearTimeout(controlsTimer);
    viewportFullscreen = false;
    player.classList.remove("is-fullscreen", "controls-idle");
    if (document.fullscreenElement === player) document.exitFullscreen().catch(() => {});
    if (fullscreen) fullscreen.textContent = messages.fullscreen;
    shuffle?.setAttribute("aria-pressed", "false");
    showSlide(messages.loading);
  }

  return {start, stop};
}

const standalonePlayer = document.querySelector("[data-standalone-slideshow]");
if (standalonePlayer) createSlideshow(standalonePlayer).start();
