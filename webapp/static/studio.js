"use strict";

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));
const state = {user: null, ready: false, csrf: "", keys: {}, mode: "text", models: [], jobs: [], selected: null, image: null, sending: false, loading: false};
const providerNames = {openrouter: "OpenRouter", grok: "xAI / Grok", google: "Google / Gemini"};
let pollTimer, toastTimer, modelsRequest = 0, uploadRequest = 0, lastJobs = "", lastPollFailed = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}
function toast(message, error = false) {
  clearTimeout(toastTimer);
  $("#toast").textContent = message;
  $("#toast").classList.toggle("error", error);
  $("#toast").hidden = false;
  toastTimer = setTimeout(() => { $("#toast").hidden = true; }, 6500);
}
async function refreshToken() {
  const response = await fetch("/api/me", {credentials: "same-origin"});
  if (!response.ok) throw new Error("Server restarted. Reload the page.");
  const identity = await response.json();
  state.csrf = identity.csrf;
  state.keys = identity.keys;
  return identity;
}
async function api(path, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  for (let attempt = 0; attempt < 2; attempt++) {
    const headers = {"X-Studio-Request": "1", "X-CSRF-Token": state.csrf, ...options.headers};
    if (options.body && !(options.body instanceof File)) headers["Content-Type"] ??= "application/json";
    let response;
    try { response = await fetch(path, {...options, headers, credentials: "same-origin"}); }
    catch { throw new Error("Connection lost. Check the server. If you submitted a job, check Library before trying again."); }
    const data = await response.json().catch(() => ({}));
    if (response.ok) return data;
    // A server restart issues a new request token; refresh it once and retry.
    if (response.status === 403 && method !== "GET" && attempt === 0) {
      try { await refreshToken(); continue; } catch {}
    }
    throw new Error(typeof data.detail === "string" ? data.detail : "Check the values and try again.");
  }
  throw new Error("The server rejected the request. Reload the page.");
}
async function enterStudio(user) {
  state.user = "local"; state.csrf = user.csrf; state.ready = true;
  state.keys = user.keys || {};
  $("#account-name").textContent = user.username || "Shared workspace";
  renderKeys(); navigate();
  loadModels();
  await pollJobs();
}
async function boot() {
  try {
    const identity = await api("/api/me");
    await enterStudio(identity);
  } catch (error) {
    toast(error.message, true);
    setTimeout(boot, 5000);
  }
}
function navigate() {
  const name = ["create", "library", "settings"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "create";
  $$(".page").forEach(page => { page.hidden = page.id !== `page-${name}`; });
  $$("[data-page]").forEach(link => { link.classList.toggle("active", link.dataset.page === name); if (link.dataset.page === name) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current"); });
  $("#page-name").textContent = name[0].toUpperCase() + name.slice(1);
}
window.addEventListener("hashchange", navigate);
function fillSelect(selector, values, preferred, labels = value => value) {
  const select = $(selector);
  select.replaceChildren(...values.map(value => new Option(labels(value), value)));
  if (values.some(value => String(value) === String(preferred))) select.value = String(preferred);
}
function preferences() {
  try { return JSON.parse(localStorage.getItem(`studio-options:${state.user}:${$("#provider").value}`)) || {}; }
  catch { return {}; }
}
function savePreferences() {
  try { localStorage.setItem(`studio-options:${state.user}:${$("#provider").value}`, JSON.stringify({
    model: $("#model").value, duration: $("#duration").value, resolution: $("#resolution").value, aspect: $("#aspect").value
  })); } catch {}
}
async function loadModels(refresh = false) {
  const sequence = ++modelsRequest;
  const provider = $("#provider").value;
  state.loading = true; state.models = [];
  $("#model").replaceChildren(new Option("Loading models…", ""));
  $("#model-note").textContent = "Loading model capabilities…"; updateGenerate();
  try {
    const result = await api(`/api/models/${provider}?refresh=${refresh}`);
    if (sequence !== modelsRequest || !state.user) return;
    state.models = result.models;
    $("#model-note").textContent = result.stale ? "Using the last saved catalog. Refresh models when your connection is back." : "Options follow the selected model's capabilities.";
    renderModels();
  } catch (error) {
    if (sequence !== modelsRequest) return;
    $("#model-note").textContent = error.message;
    $("#model").replaceChildren(new Option("Models unavailable", ""));
  } finally {
    if (sequence === modelsRequest) { state.loading = false; updateGenerate(); }
  }
}
function renderModels() {
  const models = state.models.filter(model => model.modes.includes(state.mode));
  const previous = $("#model").value || preferences().model;
  $("#model").replaceChildren(...models.map(model => new Option(model.name, model.id)));
  if (models.some(model => model.id === previous)) $("#model").value = previous;
  else {
    const preferred = models.find(model => model.id.includes("grok-imagine-video-1.5-lite")) || models[0];
    if (preferred) $("#model").value = preferred.id;
  }
  renderOptions();
}
function renderOptions() {
  const model = state.models.find(item => item.id === $("#model").value);
  if (!model) { updateGenerate(); return; }
  const saved = preferences();
  fillSelect("#duration", model.durations, $("#duration").value || saved.duration || 8, value => `${value}s`);
  fillSelect("#resolution", model.resolutions, $("#resolution").value || saved.resolution || "720p");
  fillSelect("#aspect", model.aspects, $("#aspect").value || saved.aspect || "16:9");
  const autoAspect = model.automatic_aspect && state.mode === "image";
  $("#aspect").disabled = autoAspect;
  if (autoAspect) $("#aspect").selectedOptions[0].textContent = "From image";
  $("#audio").disabled = !model.audio;
  if (!model.audio) $("#audio").value = "auto";
  updateGenerate();
}
function updateGenerate() {
  $("#key-notice").hidden = Boolean(state.keys[$("#provider").value]);
  $("#generate").disabled = state.sending || state.loading || !$("#model").value || !state.keys[$("#provider").value] || (state.mode === "image" && !state.image);
}
$$("[data-mode]").forEach(button => button.addEventListener("click", () => {
  state.mode = button.dataset.mode;
  $$("[data-mode]").forEach(item => { const active = item === button; item.classList.toggle("selected", active); item.setAttribute("aria-pressed", String(active)); });
  $("#upload-section").hidden = state.mode !== "image";
  renderModels(); updateGenerate();
}));
$("#provider").addEventListener("change", () => { ["#duration", "#resolution", "#aspect"].forEach(id => $(id).replaceChildren()); loadModels(); });
$("#model").addEventListener("change", () => { renderOptions(); savePreferences(); });
["#duration", "#resolution", "#aspect"].forEach(id => $(id).addEventListener("change", savePreferences));
$("#prompt").addEventListener("input", () => { $("#prompt-count").textContent = `${$("#prompt").value.length.toLocaleString()} / 10,000`; });
async function uploadImage(file) {
  if (!file) return;
  if (file.size > 20 * 1024 * 1024) return toast("Choose an image smaller than 20 MB.", true);
  const sequence = ++uploadRequest;
  state.image = null; updateGenerate(); $("#upload-zone strong").textContent = "Uploading image…";
  $("#image-file").disabled = true;
  try {
    const result = await api("/api/uploads", {method: "POST", body: file, headers: {"Content-Type": file.type || "application/octet-stream"}});
    if (sequence !== uploadRequest) return;
    state.image = result.id;
    $("#source-preview").src = result.url;
    $("#upload-name").textContent = file.name;
    $("#upload-details").textContent = `${result.width} × ${result.height} · Ready to animate`;
    $("#upload-preview").hidden = false; $("#upload-zone").hidden = true;
  } catch (error) { if (sequence === uploadRequest) toast(error.message, true); }
  finally {
    if (sequence === uploadRequest) {
      $("#image-file").disabled = false;
      $("#upload-zone strong").textContent = "Choose a source image";
      updateGenerate();
    }
  }
}
$("#image-file").addEventListener("change", event => uploadImage(event.target.files[0]));
$("#remove-image").addEventListener("click", () => {
  uploadRequest++;
  state.image = null; $("#image-file").value = ""; $("#image-file").disabled = false;
  $("#source-preview").removeAttribute("src");
  $("#upload-zone strong").textContent = "Choose a source image";
  $("#upload-preview").hidden = true; $("#upload-zone").hidden = false; updateGenerate();
});
["dragover", "dragleave", "drop"].forEach(name => $("#upload-zone").addEventListener(name, event => {
  event.preventDefault(); $("#upload-zone").classList.toggle("dragging", name === "dragover");
  if (name === "drop") uploadImage(event.dataTransfer.files[0]);
}));
$("#create-form").addEventListener("submit", async event => {
  event.preventDefault(); if (state.sending) return;
  state.sending = true; updateGenerate();
  try {
    const job = await api("/api/jobs", {method: "POST", body: JSON.stringify({
      provider: $("#provider").value, model: $("#model").value, mode: state.mode,
      prompt: $("#prompt").value, duration: Number($("#duration").value),
      resolution: $("#resolution").value, aspect_ratio: $("#aspect").value,
      audio: $("#audio").value, image_id: state.mode === "image" ? state.image : null
    })});
    state.selected = job.id; savePreferences(); showJob(job);
    toast("Added to your queue. Your server will take it from here.");
    await pollJobs();
    if (matchMedia("(max-width:640px)").matches) $(".output-panel").scrollIntoView({behavior: "smooth", block: "start"});
  } catch (error) { toast(error.message, true); }
  finally { state.sending = false; updateGenerate(); }
});
function action(label, callback, className = "") {
  const button = element("button", label, className); button.type = "button";
  button.addEventListener("click", async () => { button.disabled = true; try { await callback(); } catch (error) { toast(error.message, true); } finally { button.disabled = false; } });
  return button;
}
function actionsFor(job, includePreview = false) {
  const row = element("div", undefined, "action-row");
  if (includePreview) row.append(action(job.has_video ? "Watch" : "View job", () => { state.selected = job.id; showJob(job); location.hash = "create"; if (matchMedia("(max-width:640px)").matches) $(".output-panel").scrollIntoView({behavior:"smooth"}); }));
  if (job.has_video) {
    const link = element("a", "Download ↓"); link.href = `/api/jobs/${job.id}/video?download=true`; link.setAttribute("download", ""); row.append(link);
  }
  if (job.can_resume) row.append(action("Resume", async () => { await api(`/api/jobs/${job.id}/resume`, {method:"POST"}); await pollJobs(); toast("Checking the existing request. No new generation submitted."); }));
  if (!["queued", "submitting", "running", "downloading"].includes(job.state)) row.append(action("Delete", async () => {
    if (!confirm("Delete this job and its saved video from your studio?")) return;
    await api(`/api/jobs/${job.id}`, {method:"DELETE"});
    if (state.selected === job.id) { state.selected = null; clearPreview(); }
    await pollJobs();
  }, "danger"));
  return row;
}
function clearPreview() {
  $("#result-video").pause(); $("#result-video").removeAttribute("src"); $("#result-video").load();
  $("#result-video").hidden = true; $("#preview-empty").hidden = false; $("#job-info").hidden = true;
  $("#preview-tip").hidden = false; $("#preview-badge").textContent = "READY WHEN YOU ARE";
  $("#preview-empty h2").textContent = "Your next scene starts here.";
  $("#preview-empty p").textContent = "Your generated video will appear right here, ready to play.";
}
function showJob(job) {
  $("#preview-badge").textContent = job.state.replaceAll("_", " ").toUpperCase();
  $("#job-info").hidden = false; $("#preview-tip").hidden = true;
  $("#job-title").textContent = job.params.prompt;
  $("#job-message").textContent = job.message;
  $("#job-cost").textContent = typeof job.cost === "number" ? `Provider cost: $${job.cost.toFixed(3)}` : "";
  $("#job-progress").hidden = !["submitting", "running", "downloading", "queued"].includes(job.state);
  if (typeof job.progress === "number") $("#job-progress").value = job.progress; else $("#job-progress").removeAttribute("value");
  $("#job-actions").replaceChildren(actionsFor(job));
  const video = $("#result-video");
  if (job.has_video) {
    const src = `/api/jobs/${job.id}/video`;
    if (video.getAttribute("src") !== src) video.src = src;
    video.hidden = false; $("#preview-empty").hidden = true;
  } else {
    if (video.hasAttribute("src")) { video.pause(); video.removeAttribute("src"); video.load(); }
    video.hidden = true; $("#preview-empty").hidden = false;
    $("#preview-empty h2").textContent = ["failed", "interrupted"].includes(job.state) ? "This scene needs attention." : "Your scene is on its way.";
    $("#preview-empty p").textContent = job.state === "queued" ? "Waiting for an available worker." : "Your job is saved in the library.";
  }
  updateClock();
}
function updateClock() {
  const job = state.jobs.find(job => job.id === state.selected);
  if (!job) return;
  const active = ["queued", "submitting", "running", "downloading"].includes(job.state);
  const seconds = Math.max(0, Math.floor((active ? Date.now() / 1000 : job.updated) - job.created));
  $("#job-time").textContent = `${active ? "Elapsed" : "Total"} ${Math.floor(seconds / 60)}m ${seconds % 60}s · ${job.params.duration}s · ${job.params.resolution}`;
}
function card(job) {
  const node = element("article", undefined, "job-card");
  const top = element("div", undefined, "job-card-top");
  top.append(element("span", providerNames[job.provider]), element("span", job.state.replaceAll("_", " "), `status-pill ${job.state}`));
  node.append(top, element("h3", job.params.prompt), element("p", `${job.params.duration}s · ${job.params.resolution} · ${new Date(job.created * 1000).toLocaleString()}`));
  const model = element("p", job.params.model); model.title = job.params.model; node.append(model, actionsFor(job, true)); return node;
}
function empty(title, message) {
  const node = element("div", undefined, "empty-library"); node.append(element("h3", title), element("p", message)); return node;
}
function renderLibrary() {
  const query = $("#library-search").value.toLowerCase(), filter = $("#library-filter").value;
  const jobs = state.jobs.filter(job => (job.params.prompt + job.params.model).toLowerCase().includes(query)).filter(job => filter === "all" || (filter === "active" ? ["queued","submitting","running","downloading"].includes(job.state) : filter === "failed" ? ["failed","interrupted"].includes(job.state) : job.state === filter));
  $("#library-jobs").replaceChildren(...(jobs.length ? jobs.map(card) : [empty("No videos here yet.", "Your scenes will find a home here as you create them.")]));
  const recent = state.jobs.slice(0,3);
  $("#recent-jobs").replaceChildren(...(recent.length ? recent.map(card) : [empty("A blank canvas, for now.", "Your first creation is just a prompt away.")]));
  $("#library-count").textContent = state.jobs.length;
}
$("#library-search").addEventListener("input", renderLibrary);
$("#library-filter").addEventListener("change", renderLibrary);
async function pollJobs() {
  clearTimeout(pollTimer);
  if (!state.user) return;
  try {
    const result = await api("/api/jobs");
    if (!state.user) return;
    state.jobs = result.jobs;
    const serialized = JSON.stringify(result.jobs);
    if (serialized !== lastJobs) {
      lastJobs = serialized; renderLibrary();
      if (!state.selected && result.jobs.length) state.selected = result.jobs[0].id;
      const job = state.jobs.find(item => item.id === state.selected);
      if (job) showJob(job);
    } else if (lastPollFailed) {
      // A transient polling error replaced the job message; restore it.
      const job = state.jobs.find(item => item.id === state.selected);
      if (job) showJob(job);
    }
    lastPollFailed = false;
  } catch (error) { lastPollFailed = true; if (state.user) $("#job-message").textContent = error.message; }
  finally { if (state.user) pollTimer = setTimeout(pollJobs, document.hidden ? 10000 : 3000); }
}
setInterval(updateClock, 1000);
function renderKeys() {
  const urls = {openrouter:"https://openrouter.ai/settings/keys",grok:"https://console.x.ai/",google:"https://aistudio.google.com/apikey"};
  $("#key-forms").replaceChildren(...Object.entries(providerNames).map(([provider, name]) => {
    const form = element("form", undefined, "key-form"), heading = element("div", undefined, "key-heading");
    heading.append(element("h3", name), element("span", state.keys[provider] ? "Connected" : "Not connected", `status-pill ${state.keys[provider] ? "completed" : ""}`));
    const label = element("label", "API key"), input = element("input");
    input.type = "password"; input.autocomplete = "off"; input.maxLength = 4096; input.placeholder = state.keys[provider] ? "Enter a new key to replace the saved one" : "Paste your API key"; label.append(input);
    const row = element("div", undefined, "action-row"), link = element("a", "Get an API key ↗");
    link.href = urls[provider]; link.target = "_blank"; link.rel = "noreferrer"; row.append(link);
    if (state.keys[provider]) row.append(action("Remove", async () => {
      const result = await api(`/api/keys/${provider}`, {method:"PUT",body:JSON.stringify({key:""})});
      state.keys = result.keys; renderKeys(); updateGenerate(); toast("Key removed. Already queued jobs keep their original credentials.");
    }));
    const save = element("button", "Save key"); save.type = "submit"; row.append(save);
    form.append(heading, label, row);
    form.addEventListener("submit", async event => {
      event.preventDefault(); if (!input.value.trim()) return toast("Paste a key first.", true);
      save.disabled = true;
      try {
        const result = await api(`/api/keys/${provider}`, {method:"PUT",body:JSON.stringify({key:input.value.trim()})});
        input.value = ""; state.keys = result.keys; renderKeys(); updateGenerate(); toast(`${name} key saved.`);
      } catch (error) { toast(error.message, true); }
      finally { save.disabled = false; }
    }); return form;
  }));
}
$("#refresh-models").addEventListener("click", async event => {
  event.target.disabled = true;
  try { const result = await api("/api/models/openrouter?refresh=true"); toast(result.stale ? "Using the saved catalog; OpenRouter is unavailable." : `${result.models.length} compatible video models refreshed.`); if ($("#provider").value === "openrouter") await loadModels(); }
  catch(error) { toast(error.message, true); }
  finally { event.target.disabled = false; }
});
boot();
