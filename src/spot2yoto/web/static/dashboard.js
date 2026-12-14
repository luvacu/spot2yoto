"use strict";
for (const form of document.querySelectorAll("[data-oauth]")) {
  form.addEventListener("submit", () => { form.querySelector("button").textContent = "Opening sign-in…"; });
}
const active = document.querySelector("[data-active]");
const previewStatus = active?.querySelector("[data-running-label]");
const worker = document.querySelector("[data-heartbeat]");
const progress = document.getElementById("progress");
const log = document.getElementById("events");
const descending = Boolean(log?.closest("table").querySelector('[aria-sort="descending"]'));
let cursor = Number(log?.dataset.cursor ?? 0);
let latestMessage = (descending ? log?.firstElementChild : log?.lastElementChild)
  ?.querySelector(".event-summary")?.textContent;
function insertEvent(event) {
  const index = Array.from(log.rows).findIndex(row => {
    const difference = event.timestamp - Number(row.dataset.timestamp)
      || event.sequence - Number(row.dataset.id);
    return descending ? difference > 0 : difference < 0;
  });
  const row = log.insertRow(index);
  row.setAttribute("role", "row");
  row.dataset.id = event.sequence;
  row.dataset.timestamp = event.timestamp;

  const timestamp = document.createElement("time");
  timestamp.dateTime = event.datetime;
  timestamp.textContent = event.date + " ";
  const time = document.createElement("span");
  time.textContent = event.time;
  timestamp.append(time);
  row.insertCell().append(timestamp);

  const level = document.createElement("span");
  level.className = "log-level log-level-" + event.severity;
  level.textContent = event.severity;
  row.insertCell().append(level);

  const message = row.insertCell();
  for (const cell of row.cells) cell.setAttribute("role", "cell");
  message.className = "log-message";
  const summary = document.createElement("div");
  summary.className = "event-summary";
  summary.textContent = event.message;
  message.append(summary);
  for (const note of event.notes) {
    const paragraph = document.createElement("p");
    paragraph.className = "log-note";
    paragraph.textContent = note;
    message.append(paragraph);
  }
  if (event.track_diff_html) {
    // The server renders this fragment with the same autoescaped template as the run page.
    message.insertAdjacentHTML("beforeend", event.track_diff_html);
  }
}

async function poll() {
  let delay = active ? 3000 : 30000;
  if (!document.hidden) {
    try {
      const url = active ? active.dataset.active + "?after=" + cursor : "/status";
      const response = await fetch(url, {redirect:"manual", cache:"no-store"});
      if (response.status === 401 || response.type === "opaqueredirect") {
        location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (active) {
        if (!["running", "queued"].includes(data.status)) {
          if (!document.querySelector("input:checked")) location.reload();
          return;
        }
        if (previewStatus && data.status === "running") {
          previewStatus.textContent = previewStatus.dataset.runningLabel;
        }
        if (data.events.length) document.getElementById("empty-log")?.remove();
        for (const event of data.events) {
          if (event.sequence <= cursor) continue;
          cursor = event.sequence;
          if (log) insertEvent(event);
          latestMessage = event.message;
        }
        if (progress) progress.textContent = data.status + " · " + (latestMessage || "Waiting for progress");
      } else {
        const age = Date.now()/1000 - data.worker.heartbeat;
        worker.textContent = age < 90 && age >= 0 ? "Online" : "Offline";
        if (data.worker.active_run_id) location.reload();
      }
    } catch {
      delay = 30000;
      if (progress) progress.textContent = "Status refresh failed. Retrying shortly.";
    }
  } else delay = 30000;
  setTimeout(poll, delay);
}
if (worker || active) setTimeout(poll, 3000);
