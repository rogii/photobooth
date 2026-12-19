// Copyright (C) 2026 Jonas Brehmer

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const fitTvGrid = require("../static/tv-grid.js");

function startPlayer(defaultResponse) {
    const source = fs.readFileSync(path.join(__dirname, "../static/tv-display.js"), "utf8");
    const timers = new Map();
    const images = [];
    const responses = [];
    const requests = [];
    const powerRequests = [];
    const elements = {};
    const bodyClasses = new Set();
    let now = 0;
    let timerId = 0;
    const makeElement = () => ({
        dataset: {},
        children: [],
        replaceChildren(image) {
            this.image = image;
            this.children = image ? [image] : [];
        },
        append(...nodes) {
            this.children.push(...nodes);
            for (const node of nodes) node.parent = this;
        },
        removeAttribute(name) {
            delete this[name];
        },
        remove() {
            if (this.parent) this.parent.children = this.parent.children.filter(node => node !== this);
        },
    });
    const element = id => elements[id] ??= makeElement();
    element("tv-player").dataset.powerReadyUrl = "/tv/power-ready";
    element("tv-connection").hidden = true;
    element("tv-connection-retry").dataset.countdown = "Retrying in {seconds} s";

    class TestImage {
        constructor() {
            images.push(this);
        }

        finish() {
            this.complete = true;
            this.naturalWidth = 100;
            this.onload?.();
        }

        removeAttribute(name) {
            delete this[name];
        }
    }

    vm.runInNewContext(source, {
        window: {location: {hash: "#device=" + "a".repeat(64)}},
        document: {
            getElementById: element, createElement: makeElement, addEventListener() {},
            body: {classList: {
                remove: name => bodyClasses.delete(name),
                toggle: (name, force) => force ? bodyClasses.add(name) : bodyClasses.delete(name),
            }},
        },
        Date: {now: () => now},
        performance: {now: () => now},
        Image: TestImage,
        AbortController,
        setTimeout(callback, delay) {
            timers.set(++timerId, {callback, at: now + delay});
            return timerId;
        },
        clearTimeout: id => timers.delete(id),
        fetch(url, request) {
            if (url === "/tv/power-ready") {
                powerRequests.push({time: now, ...JSON.parse(request.body)});
                return Promise.resolve({status: 204, ok: true, json: async () => null});
            }
            requests.push(JSON.parse(request.body));
            const response = responses.shift() ?? defaultResponse;
            assert.ok(response);
            return Promise.resolve(response);
        },
    });

    async function refresh(data, status = 200) {
        responses.push({status, ok: status === 200, json: async () => data});
        return step();
    }

    async function step() {
        const [id, timer] = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
        timers.delete(id);
        now = timer.at;
        await timer.callback();
        return now;
    }

    return {element, images, refresh, requests, powerRequests, step, bodyClasses};
}

test("the TV clears its photos outside slideshow hours and reconnects when playback resumes", async () => {
    const {element, images, refresh, requests, bodyClasses} = startPlayer();
    const slide = {revision: 1, seconds: 10, live: false, photo_id: "first", photo_url: "/first"};
    await refresh(slide);
    images[0].finish();
    assert.equal(element("tv-slide").image, images[0]);

    await refresh({scheduled_off: true});
    assert.equal(element("tv-slide").image, undefined);
    assert.equal(element("tv-message").hidden, true);
    await refresh(null, 503);
    assert.equal(bodyClasses.has("tv-scheduled-off"), true);

    await refresh(slide);
    assert.equal(requests.at(-1).reconnect, true);
    assert.equal(bodyClasses.has("tv-scheduled-off"), false);
    images[1].finish();
    assert.equal(element("tv-slide").image, images[1]);
});

test("the TV hides the warning and keeps the slide during a brief outage", async () => {
    const {element, images, refresh} = startPlayer();
    const slide = {revision: 1, seconds: 10, live: false, current_allowed: true, photo_id: "first", photo_url: "/first"};
    const popup = element("tv-connection");
    await refresh(slide);
    images[0].finish();

    await refresh(null, 503);
    assert.equal(popup.hidden, true);
    assert.equal(element("tv-slide").image, images[0]);
    await refresh(slide);
    assert.equal(popup.hidden, true);
    assert.equal(element("tv-slide").image, images[0]);
});

test("the TV still expires authorization and shows the retry countdown after ten minutes offline", async () => {
    const {element, images, refresh, step} = startPlayer({status: 503, ok: false});
    const slide = {revision: 1, seconds: 10, live: false, current_allowed: true, photo_id: "first", photo_url: "/first"};
    await refresh(slide);
    images[0].finish();
    const disconnectedAt = await step();
    const popup = element("tv-connection");
    const countdown = element("tv-connection-retry");
    while (await step() < 30000) {}
    assert.equal(element("tv-slide").image, undefined);
    assert.equal(popup.hidden, true);
    while (await step() < disconnectedAt + 597500) {}
    assert.equal(popup.hidden, true);
    assert.equal(await step(), disconnectedAt + 600000);
    assert.equal(popup.hidden, false);
    assert.equal(element("tv-message").hidden, true);
    assert.equal(countdown.textContent, "Retrying in 3 s");
    await step();
    assert.equal(countdown.textContent, "Retrying in 2 s");
    await step();
    assert.equal(countdown.textContent, "Retrying in 1 s");
    await refresh(slide);
    assert.equal(popup.hidden, true);
});

test("the local player keeps advancing and resets its warning timer when sync recovers", async () => {
    const {element, images, refresh, step} = startPlayer();
    const slide = {revision: 1, seconds: 1, live: false, current_allowed: true, photo_id: "first", photo_url: "/first"};
    await refresh(slide);
    images[0].finish();
    await refresh({...slide, sync_delay_ms: 5000});
    assert.equal(element("tv-connection").hidden, true);
    await refresh({...slide, photo_id: "second", photo_url: "/second", sync_delay_ms: 4050});
    images[1].finish();
    assert.equal(element("tv-slide").image, images[1]);
    const popup = element("tv-connection");
    assert.equal(popup.hidden, true);
    const recovery = {...slide, photo_id: "second", photo_url: "/second", sync_delay_ms: null};
    await refresh(recovery);
    assert.equal(popup.hidden, true);
});

test("a successful local sync restarts the full ten-minute warning period", async () => {
    const offline = {revision: 1, sync_delay_ms: 5000};
    const {element, refresh, step} = startPlayer({status: 200, ok: true, json: async () => offline});
    const popup = element("tv-connection");
    await step();
    while (await step() < 597500) {}
    assert.equal(popup.hidden, true);
    assert.equal(await refresh({...offline, sync_delay_ms: null}), 600000);
    const disconnectedAgain = await step();
    assert.equal(popup.hidden, true);
    while (await step() < disconnectedAgain + 597500) {}
    assert.equal(popup.hidden, true);
    assert.equal(await step(), disconnectedAgain + 600000);
    assert.equal(popup.hidden, false);
});

test("the TV keeps one preview and shows it only when Gallery advances", async () => {
    const {element, images, refresh, requests} = startPlayer();
    const regular = element("tv-slide");
    const slide = {revision: 1, seconds: 1, live: false, current_allowed: true};
    await refresh({...slide, photo_id: "first", photo_url: "/first", offer: "1"});
    assert.equal(requests.at(-1).device, "a".repeat(64));
    images[0].finish();

    await refresh({...slide, photo_id: "first", photo_url: "/first", buffer_photo_url: "/next"});
    assert.equal(requests.at(-1).current, "first");
    assert.equal(requests.at(-1).device, undefined);
    assert.equal(requests.at(-1).advance, false);
    assert.equal(images.length, 2);
    images[1].finish();
    assert.equal(regular.image, images[0]);

    await refresh({...slide, photo_id: "next", photo_url: "/next", offer: "2"});
    assert.equal(requests.at(-1).advance, true);
    assert.equal(images.length, 2);
    assert.equal(regular.image, images[1]);

    await refresh({...slide, photo_id: "next", photo_url: "/next", buffer_photo_url: "/third"});
    assert.equal(requests.at(-1).offer, "2");
    assert.equal(images[2].src, "/third");
    await refresh(null, 401);
    assert.equal(regular.image, undefined);
    assert.equal(images[2].src, undefined);
});

test("the interrupted regular slide gets its full interval after consecutive Live captures", async () => {
    const {element, images, refresh, requests} = startPlayer();
    const regular = element("tv-slide");
    const foreground = element("tv-live-slide");
    const player = element("tv-player");
    const photo = {revision: 1, seconds: 1, live: false, current_allowed: true, photo_id: "regular", photo_url: "/regular"};
    const live = {...photo, seconds: 2, live: true, backdrop_allowed: true, photo_id: "live", photo_url: "/live"};

    await refresh(photo);
    images[0].finish();
    await refresh(photo);
    assert.equal(await refresh(live), 1000);
    images[1].finish();
    assert.equal(player.dataset.live, "true");
    assert.equal(regular.image, images[0]);
    assert.equal(foreground.image, images[1]);

    await refresh(live);
    assert.equal(requests.at(-1).backdrop, "regular");
    const nextLive = {...live, photo_id: "next-live", photo_url: "/next-live"};
    await refresh(nextLive);
    images[2].finish();
    await refresh(nextLive);
    assert.equal(foreground.image, images[2]);
    assert.equal(regular.image, images[0]);

    const returnedAt = await refresh({...photo, backdrop_allowed: true});
    assert.equal(player.dataset.live, "false");
    assert.equal(regular.image, images[0]);
    assert.equal(foreground.image, undefined);
    assert.equal(images.length, 3);
    assert.ok(await refresh(photo) < returnedAt + 1000);
    assert.equal(requests.at(-1).advance, false);
    assert.equal(await refresh(photo), returnedAt + 1000);
    assert.equal(requests.at(-1).advance, true);
});

test("Gallery can withdraw the backdrop while the authorized Live capture is displayed", async () => {
    const {element, images, refresh} = startPlayer();
    const regular = element("tv-slide");
    const foreground = element("tv-live-slide");
    const photo = {revision: 1, seconds: 10, live: false, current_allowed: true, photo_id: "regular", photo_url: "/regular"};
    const live = {...photo, live: true, photo_id: "live", photo_url: "/live"};

    await refresh(photo);
    images[0].finish();
    await refresh(live);
    images[1].finish();
    await refresh({...live, backdrop_allowed: false});
    assert.equal(regular.image, undefined);
    assert.equal(foreground.image, images[1]);
    await refresh(null, 401);
    assert.equal(foreground.image, undefined);
});

test("a saved screen rotation applies on the next player check-in", async () => {
    const {element, images, refresh} = startPlayer();
    const player = element("tv-player");
    const regular = element("tv-slide");
    const photo = {revision: 1, seconds: 10, live: false, current_allowed: true, photo_id: "regular", photo_url: "/regular"};

    await refresh({...photo, rotation_degrees: 0});
    images[0].finish();
    assert.equal(player.dataset.rotation, "0");

    await refresh({...photo, revision: 2, rotation_degrees: 90});
    assert.equal(player.dataset.rotation, "90");
    assert.equal(regular.image, images[0]);
    await refresh({...photo, revision: 3, rotation_degrees: 270});
    assert.equal(player.dataset.rotation, "270");
});

test("the power request is confirmed only after the TV shows a five-second countdown", async () => {
    const command = {id: "queued-command", action: "shutdown"};
    const state = {revision: 1, has_assignments: false, power: command};
    const {element, refresh, powerRequests, step} = startPlayer({status: 200, ok: true, json: async () => state});
    const popup = element("tv-power");
    const number = element("tv-power-seconds");
    await refresh(state);
    assert.equal(popup.hidden, false);
    assert.equal(number.textContent, "5");

    for (const second of [4, 3]) {
        await step();
        assert.equal(number.textContent, String(second));
    }
    await step(); // Regular player check-in at 2.5 seconds.
    await step();
    await step();
    assert.equal(number.textContent, "1");
    assert.equal(powerRequests.length, 0);

    while (!powerRequests.length) await step();
    assert.equal(number.textContent, "0");
    assert.deepEqual(powerRequests, [{time: 5000, id: command.id, device: "a".repeat(64)}]);
});

test("a branded grid stays behind Live and withdraws tiles that Gallery revokes", async () => {
    const {element, images, refresh, requests} = startPlayer();
    const regular = element("tv-slide");
    const foreground = element("tv-live-slide");
    const tiles = ["a", "b", "c", "d"].map(id => ({id, url: `/${id}/tile`}));
    const board = {
        layout: "grid4", board: {name: "Example event", logo: "/logo", tiles},
        revision: 1, seconds: 5, photo_id: "a", live: false, current_allowed: true,
    };
    await refresh(board);
    for (const image of images.slice(1)) image.finish();
    const grid = regular.image;
    assert.equal(grid.dataset.layout, "grid4");
    assert.equal(grid.children[0].children[1].textContent, "Example event");
    assert.equal(grid.children[1].children.length, 4);

    const live = {
        layout: "grid4", revision: 1, seconds: 2, photo_id: "live", photo_url: "/live", live: true,
        current_allowed: true, backdrop_allowed: true, visible_tiles: ["a", "b", "d"],
    };
    await refresh(live);
    assert.deepEqual(requests.at(-1).visible_tiles, ["a", "b", "c", "d"]);
    assert.equal(grid.children[1].children.length, 3);
    images.at(-1).finish();
    assert.equal(foreground.image, images.at(-1));
    assert.equal(regular.image, grid);
    assert.equal(element("tv-player").dataset.live, "true");
});

test("a full single-frame grid holds its images as the QR corner and availability change", async () => {
    const {element, images, refresh, requests} = startPlayer();
    const tiles = ["a", "b", "c", "d"].map(id => ({id, url: `/${id}/tile`}));
    const page = {
        layout: "grid4", board: {name: "Example event", logo: null, tiles, hold: true},
        revision: 1, seconds: 1, photo_id: "a", live: false, current_allowed: true, visible_tiles: tiles.map(tile => tile.id),
        event_qr: {corner: "bottom-left", url: "/event-qr"},
    };
    await refresh(page);
    for (const image of images) image.finish();
    const frame = element("tv-slide").image;
    await refresh(page);
    await refresh({...page, event_qr: {...page.event_qr, corner: "top-right"}});
    assert.equal(requests.at(-1).advance, false);
    assert.equal(element("tv-slide").image, frame);
    assert.equal(images.length, 4);
    assert.equal(element("tv-event-qr").dataset.corner, "top-right");
    assert.equal(element("tv-event-qr-image").src, "/event-qr");
    await refresh({...page, event_qr: null});
    assert.equal(element("tv-event-qr").hidden, true);
    assert.equal(element("tv-event-qr-image").src, undefined);
});

test("adaptive fitting respects original ratios and uses more area than a fixed grid", () => {
    const ratios = [16/9, 9/16, 16/9, 9/16];
    const width = 900;
    const height = 600;
    const boxes = fitTvGrid(ratios, width, height, 8);
    assert.equal(boxes.length, ratios.length);
    let area = 0;
    for (const [index, box] of boxes.entries()) {
        assert.ok(Math.abs(box.width / box.height - ratios[index]) < 0.0001);
        assert.ok(box.x >= -0.01 && box.y >= -0.01);
        assert.ok(box.x + box.width <= width + 0.01 && box.y + box.height <= height + 0.01);
        for (const other of boxes.slice(0, index)) {
            assert.ok(other.x + other.width <= box.x + 0.01 || box.x + box.width <= other.x + 0.01 ||
                other.y + other.height <= box.y + 0.01 || box.y + box.height <= other.y + 0.01);
        }
        area += box.width * box.height;
    }
    const fixedWidth = (width - 8) / 2;
    const fixedHeight = (height - 8) / 2;
    const fixedArea = ratios.reduce((sum, ratio) => sum + Math.min(fixedWidth / ratio, fixedHeight) ** 2 * ratio, 0);
    assert.ok(area > fixedArea);
});
