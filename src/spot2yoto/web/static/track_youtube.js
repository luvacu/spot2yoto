"use strict";

const youtubeHosts = new Set(["youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"]);
const watchUrl = id => `https://www.youtube.com/watch?v=${id}`;

function youtubeVideoId(value) {
  value = value.trim();
  const link = /^https:\/\/[a-z0-9.-]+(?::[0-9]+)?(\/[^?#]*)?(?=[?#]|$)/i.exec(value);
  if (!link || /[\\\s\x00-\x1f]/.test(value)) return "";

  let url;
  try {
    url = new URL(value);
  } catch {
    return "";
  }
  if (url.port) return "";

  const pathname = link[1] ?? "";
  const path = pathname.split("/");
  let id = "";
  if (url.hostname === "youtu.be" && path.length === 2) {
    id = path[1];
  } else if (youtubeHosts.has(url.hostname)) {
    if (pathname === "/watch") id = url.searchParams.get("v") ?? "";
    else if (path.length === 3 && ["shorts", "live", "embed"].includes(path[1])) id = path[2];
  } else if (url.hostname === "www.youtube-nocookie.com" && path.length === 3 && path[1] === "embed") {
    id = path[2];
  }
  return id.length === 11 && /^[A-Za-z0-9_-]+$/.test(id) ? id : "";
}

const editor = document.querySelector("#youtube-dialog");
const form = editor.querySelector("form");
const input = form.elements.youtube_url;
const player = editor.querySelector("iframe");
const previewLink = editor.querySelector("[data-preview-link]");
const status = editor.querySelector("#youtube-preview-status");
const save = editor.querySelector('[type="submit"]');
let savedId = "";

function updatePreview() {
  const id = youtubeVideoId(input.value);
  const invalid = Boolean(input.value.trim() && !id);
  input.setCustomValidity(invalid ? "Enter a valid HTTPS link to a YouTube video." : "");
  save.disabled = !id || id === savedId;
  if (invalid) status.textContent = input.validationMessage;
  else if (!id) status.textContent = "Paste a YouTube video link to preview it.";
  else status.textContent = id === savedId ? "Saved video" : "Preview this video before saving.";
  showYoutubeVideo(id);
}

function showYoutubeVideo(id) {
  player.hidden = !id;
  previewLink.hidden = !id;
  if (id) {
    const embed = `https://www.youtube-nocookie.com/embed/${id}`;
    if (player.getAttribute("src") !== embed) player.src = embed;
    previewLink.href = watchUrl(id);
  } else {
    player.removeAttribute("src");
    previewLink.removeAttribute("href");
  }
}

document.addEventListener("click", event => {
  const button = event.target.closest("[data-youtube-edit]");
  if (!button) return;
  savedId = button.dataset.videoId;
  editor.querySelector("h2").textContent = button.dataset.title;
  form.action = button.dataset.saveUrl;
  form.elements.track_id.value = button.dataset.trackId;
  form.elements.diff_cell.value = button.closest(".diff-line").id;
  input.value = savedId ? watchUrl(savedId) : "";
  updatePreview();
  editor.showModal();
  input.focus();
});

input.addEventListener("input", updatePreview);
editor.querySelector("[data-close-youtube]").addEventListener("click", () => editor.close());
editor.addEventListener("close", () => player.removeAttribute("src"));
