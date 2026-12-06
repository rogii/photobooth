const viewer = document.querySelector("[data-capture-viewer]");
const captureMessages = JSON.parse(viewer.dataset.messages);
const captures = Array.from(document.querySelectorAll("[data-capture]"));
const image = viewer.querySelector(".capture-viewer-image");
const position = viewer.querySelector("[data-capture-position]");
const previous = viewer.querySelector("[data-previous]");
const next = viewer.querySelector("[data-next]");
const feedback = viewer.querySelector("[data-feedback]");
const upvote = viewer.querySelector("[data-upvote]");
const report = viewer.querySelector("[data-report]");
const reportDialog = document.querySelector("[data-report-dialog]");
const reportForm = reportDialog.querySelector("[data-report-form]");
const reportReason = reportForm.elements.reason;
const status = viewer.querySelector("[data-feedback-status]");
const previewContent = viewer.querySelector("[data-preview-content]");
const slideshowContent = viewer.querySelector("[data-viewer-slideshow]");
const openSlideshow = viewer.querySelector("[data-open-slideshow]");
const backToCapture = slideshowContent?.querySelector("[data-back-to-capture]");
const popupPlayer = slideshowContent && createSlideshow(slideshowContent.querySelector(".slideshow"));
const pending = new Set();
let activeIndex = 0;
let reportCapture;

function updateFeedback() {
    const capture = captures[activeIndex];
    const inProgress = pending.has(capture);
    const upvoted = capture.hasAttribute("data-upvoted");
    const reported = capture.hasAttribute("data-reported");
    feedback.hidden = !capture.dataset.feedbackUrl;
    upvote.textContent = captureMessages.voteCount
        .replace("{action}", upvoted ? captureMessages.upvoted : captureMessages.upvote)
        .replace("{count}", capture.dataset.upvotes ?? 0);
    upvote.setAttribute("aria-disabled", inProgress || upvoted);
    report.textContent = reported ? captureMessages.reported : captureMessages.report;
    report.setAttribute("aria-disabled", inProgress || reported);
}

function showCapture(index) {
    activeIndex = index;
    const capture = captures[index];
    const label = capture.querySelector("img").dataset.previewLabel;
    position.textContent = label;
    image.alt = label;
    image.src = capture.href;
    previous.disabled = index === 0 && !viewer.dataset.previousPage;
    next.disabled = index === captures.length - 1 && !viewer.dataset.nextPage;
    if (openSlideshow) openSlideshow.hidden = !capture.hasAttribute("data-slideshow-capture");
    status.textContent = "";
    updateFeedback();
    if (!viewer.open) viewer.showModal();
}

function navigate(step) {
    const index = activeIndex + step;
    if (index >= 0 && index < captures.length) {
        showCapture(index);
    } else {
        const page = step < 0 ? viewer.dataset.previousPage : viewer.dataset.nextPage;
        if (page) window.location.assign(page);
    }
}

function showPreview() {
    if (!slideshowContent || slideshowContent.hidden) return;
    popupPlayer.stop();
    slideshowContent.hidden = true;
    previewContent.hidden = false;
    if (viewer.open) openSlideshow.focus();
}

async function submitFeedback(kind, reason = "") {
    const capture = captures[activeIndex];
    const button = kind === "upvote" ? upvote : report;
    if (button.getAttribute("aria-disabled") === "true" || !capture.dataset.feedbackUrl) return;

    pending.add(capture);
    status.textContent = "";
    updateFeedback();
    let message;
    try {
        const response = await fetch(capture.dataset.feedbackUrl, {
            method: "POST",
            body: new URLSearchParams({csrf: viewer.dataset.csrf, kind, reason}),
        });
        if (!response.ok) throw new Error("Feedback submission failed");
        if (kind === "upvote") {
            const result = await response.json();
            capture.dataset.upvotes = result.upvotes;
            capture.setAttribute("data-upvoted", "");
            message = captureMessages.upvoteSaved;
        } else {
            capture.setAttribute("data-reported", "");
            if (reportCapture === capture) reportForm.reset();
            message = captureMessages.reportSaved;
        }
    } catch {
        message = kind === "upvote" ? captureMessages.upvoteFailed : captureMessages.reportFailed;
    } finally {
        pending.delete(capture);
        if (viewer.open && captures[activeIndex] === capture) {
            updateFeedback();
            status.textContent = message;
        }
    }
}

if (typeof viewer.showModal === "function") {
    captures.forEach((capture, index) => {
        capture.addEventListener("click", (event) => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.defaultPrevented) return;
            event.preventDefault();
            showCapture(index);
        });
    });

    previous.addEventListener("click", () => navigate(-1));
    next.addEventListener("click", () => navigate(1));
    openSlideshow?.addEventListener("click", () => {
        const capture = captures[activeIndex];
        if (!capture.hasAttribute("data-slideshow-capture")) return;
        previewContent.hidden = true;
        slideshowContent.hidden = false;
        backToCapture.focus();
        popupPlayer.start(capture.getAttribute("href"));
    });
    backToCapture?.addEventListener("click", showPreview);
    viewer.addEventListener("close", showPreview);
    upvote.addEventListener("click", () => submitFeedback("upvote"));
    report.addEventListener("click", () => {
        if (report.getAttribute("aria-disabled") === "true") return;
        const capture = captures[activeIndex];
        if (reportCapture !== capture) reportForm.reset();
        reportReason.setCustomValidity("");
        reportCapture = capture;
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
        submitFeedback("report", reason);
    });
    viewer.addEventListener("keydown", (event) => {
        if (slideshowContent && !slideshowContent.hidden) return;
        if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
            event.preventDefault();
            navigate(event.key === "ArrowLeft" ? -1 : 1);
        }
    });
    viewer.addEventListener("click", (event) => {
        if (event.target === viewer) viewer.close();
    });

    const anchor = window.location.hash;
    if (anchor === "#first-capture" || anchor === "#last-capture") {
        history.replaceState(history.state, "", window.location.pathname + window.location.search);
        const index = anchor === "#first-capture" ? 0 : captures.length - 1;
        captures[index].focus();
        showCapture(index);
    }
}
