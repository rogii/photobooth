// Copyright (C) 2026 Jonas Brehmer

const viewer = document.querySelector("[data-capture-viewer]");
const captureMessages = JSON.parse(viewer.dataset.messages);
const grid = document.querySelector("[data-capture-grid]");
const pageStatus = document.querySelector("[data-capture-page-status]");
const pageLinks = {
    previous: document.querySelector('[data-capture-page="previous"]'),
    next: document.querySelector('[data-capture-page="next"]'),
};
const pageRequests = new Map();
const upvote = viewer.querySelector("[data-upvote]");
const report = viewer.querySelector("[data-report]");
const download = viewer.querySelector("[data-download]");
const reportDialog = document.querySelector("[data-report-dialog]");
const reportForm = reportDialog.querySelector("[data-report-form]");
const reportReason = reportForm.elements.reason;
const status = viewer.querySelector("[data-feedback-status]");
const reactions = new Map();
let displayedPhoto;
let reportPhoto;

function captureLinks() {
    return Array.from(grid.querySelectorAll("[data-capture]"));
}

function captureList() {
    const entries = captureLinks().map((link) => [link.getAttribute("href"), link.dataset.capturedAt]);
    return {photos: entries.map(([url]) => url), captureTimes: Object.fromEntries(entries)};
}

async function fetchCapturePage(direction, link) {
    observer?.unobserve(link);
    pageStatus.textContent = pageStatus.dataset.loading;
    try {
        const response = await fetch(link.href, {signal: AbortSignal.timeout(10000)});
        if (!response.ok) throw new Error("Could not load capture page.");
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const cards = page.querySelectorAll("[data-capture-grid] > .capture-card");
        if (!cards.length && !page.querySelector("[data-capture-page-status]")) {
            throw new Error("Capture page is unavailable.");
        }
        const known = new Set(captureLinks().map((capture) => capture.getAttribute("href")));
        const added = Array.from(cards).filter((card) =>
            !known.has(card.querySelector("[data-capture]").getAttribute("href")));
        if (direction === "next") grid.append(...added);
        else grid.prepend(...added);
        const following = page.querySelector(`[data-capture-page="${direction}"]`);
        if (following) {
            link.href = following.getAttribute("href");
            if (direction === "next") observer?.observe(link);
        } else {
            link.hidden = true;
        }
        pageStatus.textContent = "";
        return added;
    } catch {
        pageStatus.textContent = pageStatus.dataset.error;
        return null;
    }
}

function hasCapturePage(direction) {
    const link = pageLinks[direction];
    return Boolean(link && !link.hidden);
}

function loadCapturePage(direction) {
    if (!hasCapturePage(direction)) return Promise.resolve([]);
    if (!pageRequests.has(direction)) {
        const request = fetchCapturePage(direction, pageLinks[direction]).finally(() => pageRequests.delete(direction));
        pageRequests.set(direction, request);
    }
    return pageRequests.get(direction);
}

const observer = "IntersectionObserver" in window ? new IntersectionObserver(([entry]) => {
    if (entry.isIntersecting) loadCapturePage("next");
}, {rootMargin: "0px 0px 320px"}) : null;

for (const [direction, link] of Object.entries(pageLinks)) {
    if (!link) continue;
    link.textContent = link.dataset.loadLabel;
    link.addEventListener("click", async (event) => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.defaultPrevented) return;
        event.preventDefault();
        const added = await loadCapturePage(direction);
        const nearest = direction === "next" ? added?.[0] : added?.at(-1);
        if (document.activeElement === link || (link.hidden && document.activeElement === document.body)) {
            nearest?.querySelector("[data-capture]").focus();
        }
    });
}
if (pageLinks.next) observer?.observe(pageLinks.next);

function feedbackUrl(photo) {
    return new URL("feedback", new URL(photo, document.baseURI));
}

function renderFeedback() {
    const state = reactions.get(displayedPhoto);
    upvote.hidden = !displayedPhoto;
    report.hidden = !displayedPhoto;
    const label = state?.upvoted ? captureMessages.upvoted : captureMessages.upvote;
    upvote.textContent = state?.ready ? captureMessages.voteCount
        .replace("{action}", label).replace("{count}", state.upvotes) : label;
    upvote.setAttribute("aria-disabled", !state?.ready || state.pending || state.upvoted);
    report.textContent = state?.reported ? captureMessages.reported : captureMessages.report;
    report.setAttribute("aria-disabled", !state?.ready || state.pending || state.reported);
}

async function changeFeedbackPhoto(photo) {
    displayedPhoto = photo;
    if (reportDialog.open && reportPhoto !== photo) reportDialog.close();
    status.textContent = "";
    renderFeedback();
    if (!photo || reactions.has(photo)) return;
    const state = {};
    reactions.set(photo, state);
    try {
        const response = await fetch(feedbackUrl(photo), {cache: "no-store"});
        if (!response.ok) throw new Error("Feedback is unavailable");
        Object.assign(state, await response.json(), {ready: true});
    } catch {
        reactions.delete(photo);
    }
    if (displayedPhoto === photo) renderFeedback();
}

function changeDisplayedPhoto(photo, canGiveFeedback) {
    if (photo) {
        const url = new URL(photo, document.baseURI);
        url.searchParams.set("download", "1");
        download.href = url.href;
    } else {
        download.removeAttribute("href");
    }
    download.hidden = !photo;
    changeFeedbackPhoto(canGiveFeedback ? photo : null);
}

async function submitFeedback(photo, kind, reason = "") {
    const state = reactions.get(photo);
    const alreadySent = kind === "upvote" ? state?.upvoted : state?.reported;
    if (photo !== displayedPhoto || !state?.ready || state.pending || alreadySent) return;
    state.pending = true;
    status.textContent = "";
    renderFeedback();
    let message;
    try {
        const response = await fetch(feedbackUrl(photo), {
            method: "POST",
            body: new URLSearchParams({csrf: viewer.dataset.csrf, kind, reason}),
        });
        if (!response.ok) throw new Error("Feedback submission failed");
        if (kind === "upvote") {
            state.upvotes = (await response.json()).upvotes;
            state.upvoted = true;
            message = captureMessages.upvoteSaved;
        } else {
            state.reported = true;
            if (reportPhoto === photo) reportForm.reset();
            message = captureMessages.reportSaved;
        }
    } catch {
        message = kind === "upvote" ? captureMessages.upvoteFailed : captureMessages.reportFailed;
    } finally {
        state.pending = false;
        if (viewer.open && displayedPhoto === photo) {
            renderFeedback();
            status.textContent = message;
        }
    }
}

if (typeof viewer.showModal === "function") {
    const player = createSlideshow(viewer.querySelector("[data-popup-slideshow]"), changeDisplayedPhoto);

    function showCapture(capture) {
        const photo = capture.getAttribute("href");
        const {photos, captureTimes} = captureList();
        const preview = capture.hasAttribute("data-slideshow-capture") ? undefined : {
            photos,
            hasPage: hasCapturePage,
            getCaptures: captureList,
            async loadPage(direction) {
                if (await loadCapturePage(direction) === null) status.textContent = pageStatus.dataset.error;
            },
        };
        viewer.showModal();
        player.start(photo, preview, captureTimes);
    }

    grid.addEventListener("click", (event) => {
        const capture = event.target.closest("[data-capture]");
        if (!capture || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.defaultPrevented) return;
        event.preventDefault();
        showCapture(capture);
    });

    viewer.addEventListener("click", (event) => {
        if (event.target === viewer) viewer.close();
    });
    viewer.addEventListener("close", () => {
        if (!viewer.open) player.stop();
    });
    upvote.addEventListener("click", () => submitFeedback(displayedPhoto, "upvote"));
    report.addEventListener("click", () => {
        if (report.getAttribute("aria-disabled") === "true") return;
        if (reportPhoto !== displayedPhoto) reportForm.reset();
        reportReason.setCustomValidity("");
        reportPhoto = displayedPhoto;
        report.focus();
        reportDialog.showModal();
    });
    reportDialog.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
            event.preventDefault();
            reportDialog.close();
        }
    });
    reportDialog.querySelector("[data-cancel-report]").addEventListener("click", () => reportDialog.close());
    reportReason.addEventListener("input", () => reportReason.setCustomValidity(""));
    reportForm.addEventListener("submit", (event) => {
        event.preventDefault();
        const reason = reportReason.value.trim();
        if (!reason) {
            reportReason.setCustomValidity(captureMessages.reasonRequired);
            reportReason.reportValidity();
            return;
        }
        reportDialog.close();
        submitFeedback(reportPhoto, "report", reason);
    });

    const anchor = window.location.hash;
    if (anchor === "#first-capture" || anchor === "#last-capture") {
        history.replaceState(history.state, "", window.location.pathname + window.location.search);
        const captures = captureLinks();
        const capture = anchor === "#first-capture" ? captures[0] : captures.at(-1);
        capture.focus();
        showCapture(capture);
    }
}
