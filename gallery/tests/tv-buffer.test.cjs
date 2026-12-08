const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

test("the TV keeps one preview and shows it only when Gallery advances", async () => {
    const source = fs.readFileSync(path.join(__dirname, "../static/tv-display.js"), "utf8");
    const timers = new Map();
    const images = [];
    const responses = [];
    const requests = [];
    const elements = {};
    let now = 0;
    let timerId = 0;
    let visible;
    const element = id => elements[id] ??= {
        dataset: {},
        replaceChildren(image) {
            visible = image;
        },
    };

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
        document: {getElementById: element, addEventListener() {}},
        Date: {now: () => now},
        Image: TestImage,
        AbortController,
        setTimeout(callback, delay) {
            timers.set(++timerId, {callback, at: now + delay});
            return timerId;
        },
        clearTimeout: id => timers.delete(id),
        fetch(_url, request) {
            requests.push(JSON.parse(request.body));
            const response = responses.shift();
            assert.ok(response);
            return Promise.resolve(response);
        },
    });

    async function refresh(data, status = 200) {
        responses.push({status, ok: status === 200, json: async () => data});
        const [id, timer] = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
        timers.delete(id);
        now = timer.at;
        await timer.callback();
    }

    const slide = {revision: 1, seconds: 1, live: false, current_allowed: true};
    await refresh({...slide, photo_id: "first", photo_url: "/first", offer: "1"});
    images[0].finish();

    await refresh({...slide, photo_id: "first", photo_url: "/first", buffer_photo_url: "/next"});
    assert.equal(requests.at(-1).current, "first");
    assert.equal(requests.at(-1).advance, false);
    assert.equal(images.length, 2);
    images[1].finish();
    assert.equal(visible, images[0]);

    await refresh({...slide, photo_id: "next", photo_url: "/next", offer: "2"});
    assert.equal(requests.at(-1).advance, true);
    assert.equal(images.length, 2);
    assert.equal(visible, images[1]);

    await refresh({...slide, photo_id: "next", photo_url: "/next", buffer_photo_url: "/third"});
    assert.equal(requests.at(-1).offer, "2");
    assert.equal(images[2].src, "/third");
    await refresh(null, 401);
    assert.equal(visible, undefined);
    assert.equal(images[2].src, undefined);
});
