// Copyright (C) 2026 Jonas Brehmer

(() => {
  const panel = document.querySelector("[data-update-progress]");
  if (!panel) return;
  const message = panel.querySelector("[data-update-message]");
  const meter = panel.querySelector("[data-update-meter]");
  const button = document.querySelector("#install-booth-update");
  const labels = {
    requested: t("Waiting to check for updates…"),
    downloading: t("Downloading software update…"),
    verifying: t("Verifying software update…"),
    installing: t("Installing software update…"),
    waiting: t("Waiting for the current capture to finish…"),
    restarting: t("Restarting the booth…"),
    rolling_back: t("Restoring the previous release…"),
    retrying: t("Download interrupted. Waiting to retry…"),
    installed: t("Software update complete."),
    rolled_back: t("The previous release was restored."),
    failed: t("The update could not be installed."),
    up_to_date: t("No newer eligible release is available."),
    unavailable: t("Could not check for an update. Try again."),
    pin_required: t("Reopen Local Admin with your PIN to request an update."),
  };
  const busy = new Set([
    "requested", "downloading", "verifying", "installing", "waiting", "restarting", "rolling_back", "retrying",
  ]);
  let submitting = false;
  let lastResponse = Date.now();
  let keepResultUntil = 0;

  function show({phase, percent}, retain = false) {
    const active = busy.has(phase);
    if (retain) keepResultUntil = Date.now() + 20000;
    if (!phase && Date.now() < keepResultUntil) return;
    if (button) button.disabled = submitting || active;
    panel.hidden = !Object.hasOwn(labels, phase);
    const text = panel.hidden ? "" : labels[phase];
    if (message.textContent !== text) message.textContent = text;
    meter.hidden = !active;
    if (phase === "downloading" && Number.isInteger(percent)) {
      meter.max = 100;
      meter.value = percent;
    } else {
      meter.removeAttribute("value");
    }
  }

  async function poll() {
    try {
      const response = await fetch("/api/device-update-progress", {cache: "no-store", signal: AbortSignal.timeout(3000)});
      if (!response.ok) throw new Error();
      const status = await response.json();
      lastResponse = Date.now();
      if (!submitting) show(status);
    } catch {
      // The app may be offline during the restart. Keep the last update phase visible.
      if (Date.now() - lastResponse > 390000) show({});
    } finally {
      setTimeout(poll, 750);
    }
  }

  button?.addEventListener("click", async () => {
    submitting = button.disabled = true;
    let status;
    try {
      const response = await fetch("/api/local-admin/software-update", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: "{}",
        signal: AbortSignal.timeout(5000),
      });
      status = response.ok ? await response.json() : {phase: response.status === 401 ? "pin_required" : "unavailable"};
    } catch {
      status = {phase: "unavailable"};
    } finally {
      submitting = false;
    }
    show(status, !busy.has(status.phase));
  });
  poll();
})();
