"use strict";

(() => {
    const player = document.getElementById("tv-player");
    const slide = document.getElementById("tv-slide");
    const message = document.getElementById("tv-message");
    const status = document.getElementById("tv-status");
    const code = document.getElementById("tv-code");
    const refreshMs = 2500;
    const authorizationMs = 30000;
    let pairing = false;
    let eventId = null;
    let revision = null;
    let shown = null;
    let pending = null;
    let slideSeconds = 5;
    let advanceAt = 0;
    let authorizedUntil = 0;
    let authorizationTimer;
    let refreshTimer;
    let busy = false;

    function showMessage(text, pairingCode = "") {
        status.textContent = text;
        code.textContent = pairingCode;
        code.hidden = !pairingCode;
        message.hidden = false;
    }

    function cancelPending() {
        if (pending) {
            const {image, timeout} = pending;
            pending = null;
            clearTimeout(timeout);
            image.removeAttribute("src");
        }
    }

    function clearSlides() {
        cancelPending();
        shown = null;
        slide.replaceChildren();
    }

    function expireAuthorization() {
        authorizedUntil = 0;
        clearTimeout(authorizationTimer);
        clearSlides();
        showMessage(player.dataset.reconnecting);
    }

    function delayUntilRefresh() {
        if (!pairing && shown && !pending) {
            return Math.min(refreshMs, Math.max(50, advanceAt - Date.now()));
        }
        return refreshMs;
    }

    function schedule(delay) {
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(tick, delay);
    }

    function loadSlide(photoId, url) {
        if (pending?.id === photoId) {
            return;
        }
        cancelPending();
        const image = new Image();
        const candidate = {
            id: photoId,
            image,
            timeout: setTimeout(() => {
                if (pending === candidate) {
                    cancelPending();
                }
            }, 10000),
        };
        pending = candidate;
        image.alt = "";
        image.onload = () => {
            if (pending !== candidate) {
                return;
            }
            if (Date.now() >= authorizedUntil) {
                expireAuthorization();
                return;
            }
            clearTimeout(candidate.timeout);
            pending = null;
            shown = photoId;
            advanceAt = Date.now() + slideSeconds * 1000;
            slide.replaceChildren(image);
            message.hidden = true;
            if (!busy) {
                schedule(delayUntilRefresh());
            }
        };
        image.onerror = () => {
            if (pending === candidate) {
                clearTimeout(candidate.timeout);
                pending = null;
                advanceAt = Date.now() + refreshMs;
            }
        };
        image.src = url;
    }

    async function post(url, payload) {
        const controller = new AbortController();
        const deadline = setTimeout(() => controller.abort(), 4500);
        try {
            const result = await fetch(url, {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify(payload),
                cache: "no-store",
                signal: controller.signal,
            });
            return {status: result.status, data: result.ok ? await result.json() : null};
        } finally {
            clearTimeout(deadline);
        }
    }

    async function refreshPairing() {
        const {status: result, data} = await post(player.dataset.pairUrl, {});
        if (result === 429) {
            showMessage(player.dataset.rateLimited);
            return 30000;
        }
        if (!data) {
            throw new Error("Pairing request failed");
        }
        if (data.state === "paired") {
            pairing = false;
            showMessage(player.dataset.reconnecting);
            return 0;
        }
        showMessage(player.dataset.pairing, data.code);
        return refreshMs;
    }

    async function refreshPlayback() {
        const advance = Boolean(shown && !pending && Date.now() >= advanceAt);
        const {status: result, data} = await post(player.dataset.stateUrl, {current: shown, advance});
        if (result === 401 || result === 403) {
            expireAuthorization();
            pairing = true;
            return 0;
        }
        if (!data) {
            throw new Error("Display refresh failed");
        }
        if (Date.now() >= authorizedUntil || eventId !== data.event_id || (shown && !data.current_allowed)) {
            clearSlides();
        }
        authorizedUntil = Date.now() + authorizationMs;
        clearTimeout(authorizationTimer);
        authorizationTimer = setTimeout(expireAuthorization, authorizationMs);
        if (revision !== data.revision) {
            revision = data.revision;
            slideSeconds = data.slide_seconds;
            advanceAt = Date.now() + slideSeconds * 1000;
        }
        eventId = data.event_id;
        if (!data.photo_id) {
            clearSlides();
            showMessage(eventId ? player.dataset.waitPhoto : player.dataset.waitEvent);
        } else if (data.photo_id !== shown) {
            if (!shown) {
                showMessage(player.dataset.waitPhoto);
            }
            loadSlide(data.photo_id, data.photo_url);
        } else if (advance) {
            advanceAt = Date.now() + slideSeconds * 1000;
        }
        return delayUntilRefresh();
    }

    async function tick() {
        if (busy) {
            return;
        }
        busy = true;
        let delay = refreshMs;
        try {
            delay = pairing ? await refreshPairing() : await refreshPlayback();
        } catch {
            if (!shown || Date.now() >= authorizedUntil) {
                expireAuthorization();
            }
        } finally {
            busy = false;
            schedule(delay);
        }
    }

    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) {
            if (authorizedUntil && Date.now() >= authorizedUntil) {
                expireAuthorization();
            }
            if (!busy) {
                schedule(0);
            }
        }
    });
    schedule(0);
})();
