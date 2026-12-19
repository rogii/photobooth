// Copyright (C) 2026 Jonas Brehmer

function watchDashboard(dashboard) {
  const statuses = new Map(Array.from(dashboard.querySelectorAll("[data-stat]"), (node) => [node.dataset.stat, node]));
  const dateFormat = new Intl.DateTimeFormat(document.documentElement.lang, {
    dateStyle: "medium", timeStyle: "medium",
  });
  let editing = false;

  dashboard.addEventListener("input", (event) => {
    if (event.target.closest("form")) editing = true;
  });

  async function refreshBooth() {
    try {
      const response = await fetch(dashboard.dataset.statusUrl, { cache: "no-store" });
      if (!response.ok) return;
      const update = await response.json();
      document.querySelector("#booth-connection").textContent = update.connection_label;
      document.querySelector("#booth-last-seen").textContent = update.last_seen
        ? ` · ${dashboard.dataset.lastSeenLabel.replace("{time}", dateFormat.format(new Date(update.last_seen)))}`
        : "";
      for (const [key, node] of statuses) node.textContent = update.stats[key];
      const changed = update.revision !== dashboard.dataset.revision
        || update.connection !== dashboard.dataset.connection || update.command !== dashboard.dataset.command
        || update.controls !== dashboard.dataset.controls;
      if (changed && !editing) {
        window.location.reload();
      } else if (changed) {
        const message = document.querySelector("#booth-refresh-message");
        message.textContent = dashboard.dataset.changeMessage;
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
  const unavailable = list.querySelector("[data-status-unavailable]");
  const dateFormat = new Intl.DateTimeFormat(document.documentElement.lang, {
    dateStyle: "medium", timeStyle: "medium",
  });
  const cards = Array.from(list.querySelectorAll("[data-booth]"), (card) => ({
    id: card.dataset.booth,
    connection: card.querySelector("[data-connection]"),
    label: card.querySelector("[data-connection-label]"),
    disk: card.querySelector(".booth-disk"),
    lastSeen: card.querySelector("[data-last-seen]"),
    revoke: card.querySelector('[value="revoke"]'),
    stats: card.querySelectorAll("[data-stat]"),
  }));

  function showLastSeen(node, timestamp) {
    if (timestamp) node.dateTime = timestamp;
    else node.removeAttribute("datetime");
    setText(node, timestamp ? dateFormat.format(new Date(timestamp)) : "—");
  }

  function setText(node, value) {
    const text = String(value);
    if (node.textContent !== text) node.textContent = text;
  }

  async function refreshList() {
    try {
      const response = await fetch(list.dataset.statusUrl, {
        cache: "no-store", signal: AbortSignal.timeout(6000),
      });
      if (!response.ok) throw new Error();
      const update = await response.json();
      for (const card of cards) {
        const status = update[card.id];
        if (!status?.stats) continue;
        if (card.connection.dataset.state !== status.state) card.connection.dataset.state = status.state;
        setText(card.label, status.connection);
        showLastSeen(card.lastSeen, status.last_seen);
        card.revoke.hidden = status.state === "revoked";
        for (const node of card.stats) setText(node, status.stats[node.dataset.stat]);
        card.disk.hidden = status.disk_used === null;
        card.disk.value = status.disk_used ?? 0;
        card.disk.dataset.level = status.disk_used >= 95 ? "critical" : status.disk_used >= 80 ? "high" : "normal";
      }
      unavailable.hidden = true;
    } catch {
      unavailable.hidden = false;
    } finally {
      window.setTimeout(refreshList, 2000);
    }
  }

  for (const { lastSeen } of cards) showLastSeen(lastSeen, lastSeen.dateTime);
  window.setTimeout(refreshList, 2000);
}

const dashboard = document.querySelector("#booth-dashboard");
const boothList = document.querySelector("#booth-list");
if (dashboard) watchDashboard(dashboard);
if (boothList) watchBoothList(boothList);
