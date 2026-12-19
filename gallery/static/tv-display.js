// Copyright (C) 2026 Jonas Brehmer

"use strict";

(() => {
    const player = document.getElementById("tv-player");
    const slide = document.getElementById("tv-slide");
    const liveSlide = document.getElementById("tv-live-slide");
    const message = document.getElementById("tv-message");
    const status = document.getElementById("tv-status");
    const code = document.getElementById("tv-code");
    const connection = document.getElementById("tv-connection");
    const connectionRetry = document.getElementById("tv-connection-retry");
    const powerPopup = document.getElementById("tv-power");
    const powerTitle = document.getElementById("tv-power-title");
    const powerSeconds = document.getElementById("tv-power-seconds");
    const qrFrame = document.getElementById("tv-event-qr");
    const qrImage = document.getElementById("tv-event-qr-image");
    const releaseFooter = document.getElementById("tv-release");
    const releaseVersion = document.getElementById("tv-version");
    const releaseArrow = document.getElementById("tv-update-available");
    const refreshMs = 2500;
    const authorizationMs = 30000;
    const connectionWarningMs = 10 * 60 * 1000;
    let pairing = false;
    let revision = null;
    let shown = null;
    let pending = null;
    let buffered = null;
    let acknowledgeSoon = false;
    let regular = null;
    let reconnect = true;
    let advanceAt = 0;
    let authorizedUntil = 0;
    let authorizationTimer;
    let refreshTimer;
    let connectionTimer;
    let disconnectedAt = null;
    let syncRetryAt = null;
    let busy = false;
    const device = /^#device=([a-f0-9]{64})$/.exec(window.location.hash)?.[1];
    let deviceLinked = false;
    let power = null;
    let powerTimer;
    let activeQr = null;
    let scheduledOff = false;
    const boardObserver = typeof ResizeObserver === "function" ? new ResizeObserver(() => fitBoard(regular)) : null;

    function showRelease(release) {
        if (!releaseFooter) return;
        const installed = release?.installed;
        const available = release?.available?.label;
        const label = installed ? releaseFooter.dataset.versionLabel.replace("{version}", installed) : "";
        if (releaseVersion.textContent !== label) releaseVersion.textContent = label;
        releaseFooter.hidden = !installed;
        releaseArrow.hidden = !available;
        releaseArrow.title = available ? `${releaseArrow.getAttribute("aria-label")} · ${available}` : "";
    }

    function showEventQr(qr) {
        if (!qr) {
            if (activeQr) qrImage.removeAttribute("src");
            activeQr = null;
            qrFrame.hidden = true;
            return;
        }
        qrFrame.dataset.corner = qr.corner;
        qrFrame.hidden = false;
        if (activeQr !== qr.url) {
            activeQr = qr.url;
            qrImage.src = qr.url;
        }
        qrImage.onerror = () => showEventQr(null);
    }

    function clearPower() {
        clearTimeout(powerTimer);
        power = null;
        powerPopup.hidden = true;
    }

    async function updatePowerCountdown() {
        const request = power;
        if (!request) return;
        const remaining = request.until - performance.now();
        powerSeconds.textContent = String(Math.max(0, Math.ceil(remaining / 1000)));
        if (remaining > 0) {
            powerTimer = setTimeout(updatePowerCountdown, Math.min(remaining, 1000));
            return;
        }
        try {
            const response = await post(player.dataset.powerReadyUrl, {id: request.id, device});
            if (response.status === 204 || power !== request) return;
            if (response.status === 401 || response.status === 403) {
                clearPower();
                return;
            }
        } catch {
            // Gallery must receive confirmation before the device can act.
        }
        if (power === request) powerTimer = setTimeout(updatePowerCountdown, 1000);
    }

    function showPower(request) {
        if (!request) {
            if (power) clearPower();
            return;
        }
        if (power?.id === request.id) return;
        clearPower();
        power = {id: request.id, until: performance.now() + 5000};
        powerTitle.textContent = request.action === "restart" ? player.dataset.powerRestarting : player.dataset.powerShuttingDown;
        powerPopup.hidden = false;
        updatePowerCountdown();
    }

    function showMessage(text, pairingCode = "") {
        status.textContent = text;
        code.textContent = pairingCode;
        code.hidden = !pairingCode;
        message.hidden = false;
    }

    function cancelPending() {
        if (pending) {
            const {assets, timeout} = pending;
            pending = null;
            clearTimeout(timeout);
            for (const asset of assets) asset.removeAttribute("src");
        }
    }

    function clearSlides() {
        cancelPending();
        clearBuffer();
        acknowledgeSoon = false;
        shown = null;
        clearRegular();
        clearLive();
        showEventQr(null);
    }

    function clearRegular() {
        boardObserver?.disconnect();
        regular = null;
        slide.replaceChildren();
    }

    function clearLive() {
        player.dataset.live = "false";
        liveSlide.replaceChildren();
    }

    function expireAuthorization() {
        showRelease(null);
        clearPower();
        authorizedUntil = 0;
        reconnect = true;
        clearTimeout(authorizationTimer);
        clearSlides();
        if (connection.hidden && !scheduledOff) {
            showMessage(player.dataset.reconnecting);
        } else {
            message.hidden = true;
        }
    }

    function delayUntilRefresh() {
        if (acknowledgeSoon) {
            return 50;
        }
        if (!pairing && shown && !shown.board?.hold && !pending) {
            return Math.min(refreshMs, Math.max(50, advanceAt - Date.now()));
        }
        return refreshMs;
    }

    function updateConnectionWarning(disconnected) {
        const now = performance.now();
        disconnectedAt = disconnected ? (disconnectedAt ?? now) : null;
        connection.hidden = disconnectedAt === null || now - disconnectedAt < connectionWarningMs;
    }

    function schedule(delay) {
        clearTimeout(refreshTimer);
        clearTimeout(connectionTimer);
        refreshTimer = setTimeout(tick, delay);
        if (!connection.hidden) {
            const retryAt = syncRetryAt ?? performance.now() + delay;
            function updateCountdown() {
                const remaining = retryAt - performance.now();
                if (remaining <= 0) {
                    connectionRetry.textContent = player.dataset.reconnecting;
                    return;
                }
                const seconds = Math.ceil(remaining / 1000);
                connectionRetry.textContent = connectionRetry.dataset.countdown.replace("{seconds}", seconds);
                const untilNextSecond = remaining - (seconds - 1) * 1000;
                connectionTimer = setTimeout(updateCountdown, untilNextSecond);
            }
            updateCountdown();
        }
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

    function boardKey(data) {
        return data.board ? JSON.stringify([data.layout, data.board.name, data.board.logo, data.board.tiles]) : data.photo_url;
    }

    function fitBoard(board) {
        if (!board?.cells || !board.tiles.length) return;
        const {cells, tiles} = board;
        const width = cells.clientWidth;
        const height = cells.clientHeight;
        const size = `${width}:${height}:${tiles.length}`;
        if (!width || !height || board.fittedSize === size) return;
        const gap = Math.min(12, Math.max(3, Math.min(width, height) * .013));
        const boxes = window.fitTvGrid(tiles.map(tile => tile.image.naturalWidth / tile.image.naturalHeight), width, height, gap);
        if (boxes.length !== tiles.length) return;
        for (const [index, box] of boxes.entries()) {
            const style = tiles[index].cell.style;
            style.left = `${box.x}px`;
            style.top = `${box.y}px`;
            style.width = `${box.width}px`;
            style.height = `${box.height}px`;
        }
        cells.dataset.fitted = "";
        board.fittedSize = size;
    }

    function presentSlide(candidate) {
        if (Date.now() >= authorizedUntil) {
            expireAuthorization();
            return;
        }
        clearTimeout(candidate.timeout);
        pending = null;
        acknowledgeSoon = true;
        shown = candidate;
        advanceAt = Date.now() + candidate.seconds * 1000;
        if (candidate.live) {
            liveSlide.replaceChildren(candidate.node);
            player.dataset.live = "true";
        } else {
            if (regular?.node !== candidate.node) {
                boardObserver?.disconnect();
                slide.replaceChildren(candidate.node);
                if (candidate.cells) boardObserver?.observe(candidate.cells);
            }
            regular = candidate;
            fitBoard(regular);
            clearLive();
        }
        showEventQr(candidate.event_qr);
        message.hidden = true;
        if (!busy) schedule(delayUntilRefresh());
    }

    function loadBoard(data, key) {
        if (regular?.key === key && regular.tiles.length === data.board.tiles.length) {
            presentSlide({...regular, ...data});
            return;
        }
        const frame = document.createElement("article");
        frame.className = "tv-board";
        frame.dataset.layout = data.layout;
        const identity = document.createElement("header");
        identity.className = "tv-board-identity";
        const title = document.createElement("h1");
        title.textContent = data.board.name;
        const assets = [];
        if (data.board.logo) {
            const logo = new Image();
            logo.alt = "";
            logo.onerror = () => logo.remove();
            logo.src = data.board.logo;
            identity.append(logo);
            assets.push(logo);
        }
        identity.append(title);
        const cells = document.createElement("div");
        cells.className = "tv-board-tiles";
        frame.append(identity, cells);
        const tiles = data.board.tiles.map(({id, url}) => {
            const image = new Image();
            image.alt = "";
            const cell = document.createElement("div");
            cell.append(image);
            cells.append(cell);
            assets.push(image);
            return {id, url, image, cell, loaded: false};
        });
        const candidate = {...data, node: frame, key, assets, tiles, cells};
        pending = candidate;
        let unfinished = tiles.length;
        function finish() {
            if (pending !== candidate) return;
            candidate.tiles = tiles.filter(tile => tile.loaded);
            if (!candidate.tiles.length) {
                cancelPending();
                advanceAt = Date.now() + refreshMs;
                return;
            }
            for (const tile of tiles) {
                if (!tile.loaded) {
                    tile.image.removeAttribute("src");
                    tile.cell.remove();
                }
            }
            presentSlide(candidate);
        }
        candidate.timeout = setTimeout(finish, 10000);
        for (const tile of tiles) {
            tile.image.onload = () => {
                tile.loaded = true;
                if (!--unfinished) finish();
            };
            tile.image.onerror = () => {
                if (!--unfinished) finish();
            };
            tile.image.src = tile.url;
        }
    }

    function loadSlide(data) {
        const key = boardKey(data);
        if (pending?.photo_id === data.photo_id && pending.live === data.live && pending.key === key) {
            return;
        }
        cancelPending();
        if (data.board) {
            clearBuffer();
            loadBoard(data, key);
            return;
        }
        const returning = !data.live && [regular, shown].find(
            photo => photo?.photo_id === data.photo_id && photo.photo_url === data.photo_url
        )?.image;
        const preloaded = returning || (!data.live && buffered?.url === data.photo_url ? buffered.image : null);
        if (preloaded && preloaded === buffered?.image) {
            buffered = null;
        } else {
            clearBuffer();
        }
        const image = preloaded || new Image();
        const candidate = {
            ...data,
            image,
            node: image,
            assets: [image],
            key,
            timeout: setTimeout(() => {
                if (pending === candidate) {
                    cancelPending();
                }
            }, 10000),
        };
        pending = candidate;
        image.alt = "";
        image.onload = () => {
            if (pending === candidate) presentSlide(candidate);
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
        const advance = Boolean(shown && !shown.board?.hold && !pending && Date.now() >= advanceAt);
        const backdrop = regular && regular !== shown ? regular.photo_id : undefined;
        const reported = regular?.tiles;
        const {status: result, data} = await post(player.dataset.stateUrl, {
            device: deviceLinked ? undefined : device,
            power_device: device,
            backdrop,
            grids: true,
            visible_tiles: reported?.map(tile => tile.id),
            current: shown?.photo_id, offer: shown?.offer, live: shown?.live, advance, reconnect, buffer: true,
            release_status: true,
        });
        if (result === 401 || result === 403) {
            deviceLinked = false;
            syncRetryAt = null;
            if (scheduledOff) {
                scheduledOff = false;
                document.body.classList.remove("tv-scheduled-off");
            }
            expireAuthorization();
            pairing = true;
            return 0;
        }
        if (!data) {
            throw new Error("Display refresh failed");
        }
        syncRetryAt = typeof data.sync_delay_ms === "number" ? performance.now() + data.sync_delay_ms : null;
        const rotation = String(data.rotation_degrees ?? 0);
        if (player.dataset.rotation !== rotation) {
            player.dataset.rotation = rotation;
        }
        deviceLinked = true;
        showRelease(data.release);
        showPower(data.power);
        const wasScheduledOff = scheduledOff;
        scheduledOff = data.scheduled_off === true;
        if (scheduledOff !== wasScheduledOff) {
            document.body.classList.toggle("tv-scheduled-off", scheduledOff);
        }
        if (scheduledOff) {
            if (!wasScheduledOff) clearSlides();
            message.hidden = true;
            reconnect = true;
            authorizedUntil = 0;
            clearTimeout(authorizationTimer);
            return refreshMs;
        }
        acknowledgeSoon = false;
        if (Date.now() >= authorizedUntil || (shown && !shown.live && !data.current_allowed)) {
            clearSlides();
        } else {
            if (backdrop && data.backdrop_allowed !== true) {
                clearRegular();
            }
            if (shown?.live && !data.current_allowed) {
                shown = null;
                clearLive();
            }
            if (reported && regular?.tiles === reported && data.visible_tiles) {
                const allowed = new Set(data.visible_tiles);
                for (const tile of reported) {
                    if (!allowed.has(tile.id)) {
                        tile.image.removeAttribute("src");
                        tile.cell.remove();
                    }
                }
                regular.tiles = reported.filter(tile => allowed.has(tile.id));
                fitBoard(regular);
            }
        }
        reconnect = false;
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
            showMessage(data.has_assignments ? player.dataset.waitPhoto : player.dataset.waitEvent);
        } else if (data.photo_id !== shown?.photo_id || data.live !== shown.live || boardKey(data) !== shown.key) {
            if (!shown && !regular) {
                showMessage(player.dataset.waitPhoto);
            }
            if (activeQr !== data.event_qr?.url) showEventQr(null);
            loadSlide(data);
        } else {
            showEventQr(data.event_qr);
            if (shown.board?.hold && !data.board?.hold) {
                advanceAt = Date.now() + data.seconds * 1000;
            }
            shown.board = data.board;
            if (advance) {
                shown.offer = data.offer;
                acknowledgeSoon = Boolean(data.offer);
                advanceAt = Date.now() + data.seconds * 1000;
            }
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
        clearTimeout(connectionTimer);
        if (!connection.hidden && syncRetryAt === null) {
            connectionRetry.textContent = player.dataset.reconnecting;
        }
        let delay = refreshMs;
        try {
            delay = pairing ? await refreshPairing() : await refreshPlayback();
            updateConnectionWarning(syncRetryAt !== null);
        } catch {
            if (releaseArrow) {
                releaseArrow.hidden = true;
                releaseArrow.title = "";
            }
            reconnect = true;
            syncRetryAt = null;
            clearBuffer();
            updateConnectionWarning(true);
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
