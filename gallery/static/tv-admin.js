// Copyright (C) 2026 Jonas Brehmer

"use strict";

(() => {
    const list = document.querySelector("#tv-list");
    const unavailable = list.querySelector("[data-status-unavailable]");
    const dates = new Intl.DateTimeFormat(document.documentElement.lang, {dateStyle: "medium", timeStyle: "medium"});
    const cards = new Map(Array.from(list.querySelectorAll("[data-tv]"), card => [card.dataset.tv, card]));

    function showDate(node, timestamp) {
        if (timestamp) node.dateTime = new Date(timestamp).toISOString();
        else node.removeAttribute("datetime");
        node.textContent = timestamp ? dates.format(new Date(timestamp)) : "—";
    }

    function updateCard(card, status) {
        card.querySelector("[data-state]").textContent = status.state;
        card.querySelector("[data-player-contact]").hidden = !status.last_seen;
        showDate(card.querySelector("[data-last-seen]"), status.last_seen);
        card.querySelector("[data-current-capture]").hidden = !status.current_capture;
        card.querySelector("[data-capture-name]").textContent = status.current_capture || "";
        card.querySelector("[data-device-missing]").hidden = Boolean(status.device_seen);
        card.querySelector("[data-device-details]").hidden = !status.device_seen;
        card.querySelector("[data-device-state]").textContent = status.device_state;
        showDate(card.querySelector("[data-device-seen]"), status.device_seen);
        showDate(card.querySelector("[data-package-lists-at]"), status.package_lists_at * 1000);
        for (const field of card.querySelectorAll("[data-stat]")) {
            field.textContent = status.stats[field.dataset.stat];
        }
        const controls = card.querySelector("[data-tv-controls]");
        if (controls) controls.hidden = status.revoked;
        const power = card.querySelector("[data-tv-power]");
        if (power) {
            power.hidden = !status.power.supported;
            for (const button of power.querySelectorAll("button")) button.disabled = !status.power.enabled;
            const message = power.querySelector("[data-power-message]");
            message.textContent = status.power.message;
            message.hidden = !status.power.message;
        }
    }

    async function read(url) {
        const response = await fetch(url, {cache: "no-store", signal: AbortSignal.timeout(6000)});
        if (!response.ok) throw new Error();
        return response;
    }

    async function addCards() {
        const response = await read(list.dataset.listUrl);
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        for (const card of page.querySelectorAll("#tv-list [data-tv]")) {
            if (cards.has(card.dataset.tv)) continue;
            cards.set(card.dataset.tv, card);
            list.append(card);
            list.querySelector("[data-tv-empty]")?.remove();
        }
    }

    async function refresh() {
        try {
            const response = await read(list.dataset.statusUrl);
            const statuses = await response.json();
            if (Object.keys(statuses).some(id => !cards.has(id))) await addCards();
            for (const [id, status] of Object.entries(statuses)) {
                if (cards.has(id)) updateCard(cards.get(id), status);
            }
            unavailable.hidden = true;
        } catch {
            unavailable.hidden = false;
        } finally {
            window.setTimeout(refresh, 5000);
        }
    }

    list.addEventListener("submit", event => {
        const form = event.target;
        if (!form.matches("[data-tv-power]")) return;
        const confirmation = event.submitter?.dataset.confirm;
        if (!confirmation || !window.confirm(confirmation)) {
            event.preventDefault();
        } else {
            form.elements.confirmed.value = "1";
        }
    });

    refresh();
})();
