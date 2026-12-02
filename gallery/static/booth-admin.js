function watchDashboard(dashboard) {
  const statuses = new Map(Array.from(dashboard.querySelectorAll("[data-stat]"), (node) => [node.dataset.stat, node]));
  let editing = false;

  dashboard.addEventListener("input", (event) => {
    if (event.target.closest("form")) editing = true;
  });

  async function refreshBooth() {
    try {
      const response = await fetch(dashboard.dataset.statusUrl, { cache: "no-store" });
      if (!response.ok) return;
      const update = await response.json();
      document.querySelector("#booth-connection").textContent = update.connection;
      document.querySelector("#booth-last-seen").textContent = update.last_seen
        ? ` · Last seen ${new Date(update.last_seen).toLocaleString()}`
        : "";
      for (const [key, node] of statuses) node.textContent = update.stats[key];
      const changed = update.revision !== dashboard.dataset.revision
        || update.connection !== dashboard.dataset.connection || update.command !== dashboard.dataset.command
        || update.controls !== dashboard.dataset.controls;
      if (changed && !editing) {
        window.location.reload();
      } else if (changed) {
        const message = document.querySelector("#booth-refresh-message");
        message.textContent = "The booth reported a change. Reload this page to review the current settings and request status.";
        message.hidden = false;
      }
    } catch {
      // A later poll can recover from a temporary network interruption.
    } finally {
      window.setTimeout(refreshBooth, 5000);
    }
  }

  window.setTimeout(refreshBooth, 5000);
}

function watchBoothList(list) {
  async function refreshList() {
    try {
      const response = await fetch(list.dataset.statusUrl, { cache: "no-store" });
      if (!response.ok) return;
      const update = await response.json();
      for (const node of list.querySelectorAll("[data-booth-connection]")) {
        const status = update[node.dataset.boothConnection];
        if (status) node.textContent = status;
      }
    } catch {
      // Keep the last statuses until a poll succeeds.
    } finally {
      window.setTimeout(refreshList, 5000);
    }
  }

  window.setTimeout(refreshList, 5000);
}

const dashboard = document.querySelector("#booth-dashboard");
const boothList = document.querySelector("#booth-list");
if (dashboard) watchDashboard(dashboard);
if (boothList) watchBoothList(boothList);
