"use strict";
for (const form of document.querySelectorAll("[data-oauth]")) {
  form.addEventListener("submit", () => { form.querySelector("button").textContent = "Opening sign-in…"; });
}
const active = document.querySelector("[data-active]");
const worker = document.querySelector("[data-heartbeat]");
const progress = document.getElementById("progress");
const log = document.getElementById("events");
let cursor = Number(log?.lastElementChild?.dataset.id || 0);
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
        for (const event of data.events) {
          if (event.sequence <= cursor) continue;
          cursor = event.sequence;
          const item = document.createElement("li");
          item.textContent = new Date(event.timestamp * 1000).toISOString() + " · " + event.code.replaceAll("_"," ");
          log?.append(item);
        }
        if (progress) progress.textContent = data.status + " · " + (log?.lastElementChild?.textContent || "Waiting for progress");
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
