const viewer = document.querySelector("[data-capture-viewer]");
const captures = Array.from(document.querySelectorAll("[data-capture]"));
const image = viewer.querySelector(".capture-viewer-image");
const position = viewer.querySelector("[data-capture-position]");
const previous = viewer.querySelector("[data-previous]");
const next = viewer.querySelector("[data-next]");
const feedback = viewer.querySelector("[data-feedback]");
const upvote = viewer.querySelector("[data-upvote]");
const report = viewer.querySelector("[data-report]");
const status = viewer.querySelector("[data-feedback-status]");
const pending = new Set();
let activeIndex = 0;

function updateFeedback() {
    const capture = captures[activeIndex];
    const inProgress = pending.has(capture);
    const upvoted = capture.hasAttribute("data-upvoted");
    const reported = capture.hasAttribute("data-reported");
    feedback.hidden = !capture.dataset.feedbackUrl;
    upvote.textContent = `${upvoted ? "Upvoted" : "Upvote"} (${capture.dataset.upvotes ?? 0})`;
    upvote.setAttribute("aria-disabled", inProgress || upvoted);
    report.textContent = reported ? "Reported" : "Report";
    report.setAttribute("aria-disabled", inProgress || reported);
}

function showCapture(index) {
    activeIndex = index;
    const capture = captures[index];
    const label = capture.querySelector("img").alt.replace(/^View photo /, "Photo ");
    position.textContent = label;
    image.alt = label;
    image.src = capture.href;
    previous.disabled = index === 0 && !viewer.dataset.previousPage;
    next.disabled = index === captures.length - 1 && !viewer.dataset.nextPage;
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

async function submitFeedback(kind) {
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
            body: new URLSearchParams({csrf: viewer.dataset.csrf, kind}),
        });
        if (!response.ok) throw new Error("Feedback submission failed");
        if (kind === "upvote") {
            const result = await response.json();
            capture.dataset.upvotes = result.upvotes;
            capture.setAttribute("data-upvoted", "");
            message = "Upvote saved.";
        } else {
            capture.setAttribute("data-reported", "");
            message = "Capture reported for review.";
        }
    } catch {
        message = `Could not save your ${kind}. Please try again.`;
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
    upvote.addEventListener("click", () => submitFeedback("upvote"));
    report.addEventListener("click", () => submitFeedback("report"));
    viewer.addEventListener("keydown", (event) => {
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
