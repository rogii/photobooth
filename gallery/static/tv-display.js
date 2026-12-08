"use strict";

(() => {
    const player = document.getElementById("tv-player");
    const slide = document.getElementById("tv-slide");
    const message = document.getElementById("tv-message");
    const status = document.getElementById("tv-status");
    const code = document.getElementById("tv-code");
    const connection = document.getElementById("tv-connection");
    const refreshMs = 2500;
    const authorizationMs = 30000;
    let pairing = false;
    let revision = null;
    let shown = null;
    let pending = null;
    let buffered = null;
    let acknowledgeSoon = false;
    let interrupted = null;
    let reconnect = true;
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
        clearBuffer();
        acknowledgeSoon = false;
        shown = null;
        player.dataset.live = "false";
        slide.replaceChildren();
    }

    function expireAuthorization() {
        authorizedUntil = 0;
        interrupted = null;
        reconnect = true;
        clearTimeout(authorizationTimer);
        clearSlides();
        connection.hidden = true;
        showMessage(player.dataset.reconnecting);
    }

    function delayUntilRefresh() {
        if (acknowledgeSoon) {
            return 50;
        }
        if (!pairing && shown && !pending) {
            return Math.min(refreshMs, Math.max(50, advanceAt - Date.now()));
        }
        return refreshMs;
    }

    function schedule(delay) {
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(tick, delay);
    }

    function clearBuffer() {
        if (buffered) {
            buffered.image.removeAttribute("src");
            buffered = null;
        }
    }

    function bufferSlide(data) {
        if (buffered?.url === data.buffer_photo_url) {
            return;
        }
        clearBuffer();
        if (!data.buffer_photo_url) {
            return;
        }
        const image = new Image();
        const candidate = {url: data.buffer_photo_url, image};
        buffered = candidate;
        image.onerror = () => {
            if (buffered === candidate) {
                clearBuffer();
            }
        };
        image.src = candidate.url;
    }

    function loadSlide(data) {
        if (pending?.photo_id === data.photo_id && pending.live === data.live) {
            return;
        }
        cancelPending();
        const preloaded = !data.live && buffered?.url === data.photo_url ? buffered.image : null;
        if (preloaded) {
            buffered = null;
        } else {
            clearBuffer();
        }
        const image = preloaded || new Image();
        const candidate = {
            ...data,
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
            acknowledgeSoon = true;
            if (candidate.live && shown && !shown.live) {
                interrupted = {id: shown.photo_id, remaining: Math.max(0, advanceAt - Date.now())};
            }
            shown = candidate;
            const resume = !candidate.live && !candidate.regular_break && interrupted?.id === candidate.photo_id;
            advanceAt = Date.now() + (resume ? interrupted.remaining : candidate.seconds * 1000);
            if (!candidate.live) {
                interrupted = null;
            }
            slide.replaceChildren(image);
            player.dataset.live = String(candidate.live);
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
        if (!preloaded) {
            image.src = data.photo_url;
        } else if (image.complete) {
            if (image.naturalWidth) {
                image.onload();
            } else {
                image.src = data.photo_url;
            }
        }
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
        const {status: result, data} = await post(player.dataset.stateUrl, {
            current: shown?.photo_id, offer: shown?.offer, live: shown?.live, advance, reconnect, buffer: true,
        });
        if (result === 401 || result === 403) {
            expireAuthorization();
            pairing = true;
            return 0;
        }
        if (!data) {
            throw new Error("Display refresh failed");
        }
        acknowledgeSoon = false;
        if (Date.now() >= authorizedUntil || (shown && !data.current_allowed)) {
            clearSlides();
        }
        reconnect = false;
        connection.hidden = true;
        authorizedUntil = Date.now() + authorizationMs;
        clearTimeout(authorizationTimer);
        authorizationTimer = setTimeout(expireAuthorization, authorizationMs);
        if (revision !== data.revision) {
            cancelPending();
            clearBuffer();
            revision = data.revision;
            if (shown) {
                advanceAt = Date.now() + data.seconds * 1000;
            }
        }
        if (!data.photo_id) {
            clearSlides();
            interrupted = null;
            showMessage(data.has_assignments ? player.dataset.waitPhoto : player.dataset.waitEvent);
        } else if (data.photo_id !== shown?.photo_id || data.live !== shown.live) {
            if (!shown) {
                showMessage(player.dataset.waitPhoto);
            }
            loadSlide(data);
        } else if (advance) {
            shown.offer = data.offer;
            acknowledgeSoon = Boolean(data.offer);
            advanceAt = Date.now() + data.seconds * 1000;
        }
        if (!pending) {
            bufferSlide(data);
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
            reconnect = true;
            clearBuffer();
            if (!shown || Date.now() >= authorizedUntil) {
                expireAuthorization();
            } else {
                connection.hidden = false;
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
