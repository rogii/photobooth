// Copyright (C) 2026 Jonas Brehmer

{
  const form = document.querySelector("#gallery-environment-form");
  const fields = form.querySelector("fieldset");
  const status = form.querySelector("[data-gallery-environment-status]");

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const settings = Object.fromEntries(new FormData(form));
    fields.disabled = true;
    status.textContent = "";
    try {
      const response = await fetch(form.action, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settings),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      if (!result.restarting) {
        window.location.reload();
        return;
      }
      status.textContent = t("Restarting the booth for the selected Gallery…");
      for (let attempt = 0; attempt < 30; attempt++) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        try {
          const response = await fetch("/api/state", { cache: "no-store", signal: AbortSignal.timeout(3000) });
          if (!response.ok) continue;
          const state = await response.json();
          if (state.server_instance_id !== result.server_instance_id && state.gallery_environment === settings.environment) {
            window.location.reload();
            return;
          }
        } catch {
          // Requests can fail while the booth restarts.
        }
      }
      status.textContent = t("The booth has not reconnected yet. Refresh this page to check the selected Gallery.");
    } catch (error) {
      status.textContent = boothMessage(error.message);
    } finally {
      fields.disabled = false;
      if (form.elements.pin) form.elements.pin.value = "";
      form.elements.dev_token.value = "";
    }
  });
}
