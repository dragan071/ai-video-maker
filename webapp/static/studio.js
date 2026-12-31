"use strict";

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));
const state = {
  user: null, ready: false, csrf: "", keys: {}, mode: "text", models: [], jobs: [],
  selected: null, output: "video", images: [], video: null,
  sending: false, loading: false, imageUploading: false, videoUploading: false
};
const providerNames = {openrouter: "OpenRouter", grok: "xAI / Grok", google: "Google / Gemini"};
const taskNames = {generate: "Generate / reference", edit: "Edit video", extend: "Extend video"};
const taskHints = {
  generate: "Uses the source clip as a reference for a new video.",
  edit: "Transforms the source clip. Duration rules depend on the model.",
  extend: "Continues the source clip; duration sets the added segment."
};
let pollTimer, toastTimer, modelsRequest = 0, uploadRequest = 0, videoRequest = 0;
let lastJobs = "", lastPollFailed = false;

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
function syncKeyStatus(keys) {
  if (!keys || !Object.keys(providerNames).some(name => keys[name] !== state.keys[name])) return;
  state.keys = keys;
  renderKeys(true);
  updateGenerate();
}
async function refreshToken() {
  const response = await fetch("/api/me", {credentials: "same-origin"});
  if (!response.ok) throw new Error("Server restarted. Reload the page.");
  const identity = await response.json();
  state.csrf = identity.csrf;
  syncKeyStatus(identity.keys);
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
    throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : "Check the values and try again."), {status:response.status});
  }
  throw new Error("The server rejected the request. Reload the page.");
}
async function enterStudio(user) {
  state.user = "local"; state.csrf = user.csrf; state.ready = true;
  state.keys = user.keys || {};
  $("#account-name").textContent = user.username || "Shared workspace";
  syncModeUI(); renderKeys(); navigate();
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
  if (name === "library") loadLibrary();
  if (name === "settings") loadStorage();
  if (name !== "create") { $("#result-video").pause(); $("#video-source-preview").pause(); }
}
window.addEventListener("hashchange", navigate);
function fillSelect(selector, values, preferred, labels = value => value) {
  const select = $(selector);
  select.replaceChildren(...values.map(value => new Option(labels(value), value)));
  if (values.some(value => String(value) === String(preferred))) select.value = String(preferred);
}
function preferenceKey() {
  return `studio-options:${state.user}:${$("#provider").value}` + (state.output === "image" ? ":image" : "");
}
function preferences() {
  try { return JSON.parse(localStorage.getItem(preferenceKey())) || {}; }
  catch { return {}; }
}
function savePreferences() {
  try {
    const saved = {
      model: $("#model").value, duration: $("#duration").value,
      resolution: $("#resolution").value, aspect: $("#aspect").value
    };
    if (state.mode === "video" && $("#task").value) saved.task = $("#task").value;
    localStorage.setItem(preferenceKey(), JSON.stringify(saved));
  } catch {}
}
function currentModel() {
  return state.models.find(model => model.id === $("#model").value);
}
function supportsMode(model, mode) {
  return model.modes.includes(mode) || (mode === "image" && model.modes.includes("references"));
}
function requestMode() {
  if (state.output === "image") return state.mode;
  if (state.mode !== "image") return state.mode;
  const modes = currentModel()?.modes || [];
  return state.images.length > 1 || !modes.includes("image") ||
    (modes.includes("references") && $("#as-reference").checked) ? "references" : "image";
}
function imageLimit() {
  return Math.max(1, ...state.models.map(model => model.max_references || 0));
}
function syncImages() {
  const count = state.images.length;
  const modes = currentModel()?.modes || [];
  const limit = imageLimit();
  $("#images-file").multiple = limit > 1;
  $("#images-zone").hidden = count >= limit;
  if (state.output === "image") {
    $("#reference-choice").hidden = true;
    const model = currentModel();
    const required = Math.max(1, model?.min_references || 0);
    $("#images-hint").textContent = count > (model?.max_references || 0)
      ? "Remove extra images or choose another provider."
      : `Add ${required === limit ? required : `${required}–${limit}`} image${limit > 1 ? "s" : ""}. Describe what to change and what to keep.`;
    const limits = model?.input_limits || {};
    if (limits.min_edge) $("#images-hint").textContent += ` Minimum side: ${limits.min_edge}px.`;
    if (limits.max_edge) $("#images-hint").textContent += ` Maximum side: ${limits.max_edge}px.`;
    if (limits.max_pixels) $("#images-hint").textContent += ` Up to ${limits.max_pixels.toLocaleString()} pixels.`;
    return;
  }
  $("#reference-choice").hidden = count !== 1 || !modes.includes("image") || !modes.includes("references");
  $("#images-hint").textContent = !count
    ? limit > 1 ? `One image sets the first frame when supported. Add up to ${limit} for references.` : "This provider accepts one image."
    : !modes.includes(requestMode()) || count > limit ? "Choose a model with reference support on OpenRouter or remove extra images."
    : requestMode() === "image" ? "Using this image as the first frame."
    : `Using ${count} reference image${count === 1 ? "" : "s"} to guide the scene.`;
}
function syncModeUI() {
  const still = state.output === "image";
  $("#create-form").classList.toggle("still", still);
  $$("[data-output]").forEach(button => button.setAttribute("aria-pressed", String(button.dataset.output === state.output)));
  $('[data-mode="video"]').hidden = still;
  $('[data-mode="text"]').textContent = still ? "Generate" : "Text → video";
  $('[data-mode="image"]').textContent = still ? "Edit image" : "Images → video";
  $("#duration").parentElement.hidden = still;
  $(".audio-row").hidden = still;
  $("#generate").firstChild.textContent = still ? (state.mode === "image" ? "Edit image " : "Generate image ") : "Generate video ";
  $("#preview-tip p").textContent = still ? "Describe the subject, composition and light. Paste a copied image to start editing."
    : "Start with a short clip to explore a look. Give the camera one clear direction.";
  if (!state.selected) $("#preview-empty p").textContent = still ? "Your generated image will appear here." : "Your generated video will appear here, ready to play.";
  $("#images-section").hidden = state.mode !== "image";
  $("#video-section").hidden = state.mode !== "video";
  $("#video-task-row").hidden = state.mode !== "video";
  $("#video-url").disabled = state.mode !== "video";
  const copy = still ? {
    text: ["A sunlit pottery studio overlooking the sea, photographed on film…", "Describe your image, or paste a copied image to edit it."],
    image: ["Change the lighting to golden hour. Keep the composition and details…", "The original image will stay unchanged."]
  } : {
    text: ["A quiet mountain lake at sunrise. Mist drifts across the water as the camera slowly moves forward…",
           "Describe the scene, or paste a copied image to animate it."],
    image: ["The camera slowly pushes in as mist drifts across the lake…",
            "Describe how the image should move, and what should stay the same."],
    references: ["Keep the character and style from the reference images in a new scene…",
                 "Describe the scene and which details from each reference image matter."],
    video: ["Turn this scene into a snowy winter night, keeping the camera move…",
            "Describe how the source video should change, continue or be used."]
  };
  $("#prompt").placeholder = copy[requestMode()][0];
  $("#prompt-hint").textContent = copy[requestMode()][1];
}
async function setOutput(output, mode = "text") {
  state.selected = null;
  state.output = output;
  state.models = [];
  $("#duration").disabled = output === "image";
  $("#audio").disabled = output === "image";
  $("#audio").value = "auto";
  ["#duration", "#resolution", "#aspect"].forEach(id => $(id).replaceChildren());
  setMode(mode);
  clearPreview();
  previewAspect(output === "image" ? "1:1" : "16:9");
  await loadModels();
}
$$("[data-output]").forEach(button => button.addEventListener("click", () => {
  if (button.dataset.output !== state.output) setOutput(button.dataset.output);
}));
function updateModeButtons() {
  $$("[data-mode]").forEach(button => {
    button.disabled = state.loading || !state.models.some(model => supportsMode(model, button.dataset.mode));
  });
}
function setMode(mode) {
  state.mode = mode;
  $$("[data-mode]").forEach(item => {
    const active = item.dataset.mode === mode;
    item.classList.toggle("selected", active);
    item.setAttribute("aria-pressed", String(active));
  });
  syncModeUI();
  renderModels();
}
async function loadModels(refresh = false) {
  clearModelSearch();
  const sequence = ++modelsRequest;
  const provider = $("#provider").value;
  state.loading = true; state.models = [];
  $("#model").replaceChildren(new Option("Loading models…", ""));
  $("#model-note").textContent = "Loading model capabilities…"; updateModeButtons(); updateGenerate();
  try {
    const result = await api(`/api/${state.output === "image" ? "images/" : ""}models/${provider}?refresh=${refresh}`);
    if (sequence !== modelsRequest || !state.user) return;
    state.models = result.models;
    $("#model-note").textContent = result.stale ? "Using the last saved catalog. Refresh models when your connection is back." : "Options follow the selected model's capabilities.";
    renderModels();
  } catch (error) {
    if (sequence !== modelsRequest) return;
    state.models = [];
    $("#model-note").textContent = error.message;
    $("#model").replaceChildren(new Option("Models unavailable", ""));
  } finally {
    if (sequence === modelsRequest) { state.loading = false; updateModeButtons(); updateGenerate(); }
  }
}
function renderModels() {
  clearModelSearch();
  let models = state.models.filter(model => supportsMode(model, state.mode));
  if (state.mode === "image" && state.images.length > 1) {
    const compatible = models.filter(model => model.max_references >= state.images.length);
    if (compatible.length) models = compatible;
  }
  if (!models.length && state.models.length) {
    const fallback = ["text", "image", "video"].find(mode => state.models.some(model => supportsMode(model, mode)));
    if (fallback && fallback !== state.mode) { setMode(fallback); return; }
  }
  const previous = $("#model").value || preferences().model;
  if (!models.length) {
    $("#model").replaceChildren(new Option("No models for this mode", ""));
    $("#model-note").textContent = state.loading ? "Loading model capabilities…" : "No models support this mode with the selected provider.";
    updateGenerate();
    return;
  }
  $("#model").replaceChildren(...models.map(model => new Option(model.name, model.id)));
  if (models.some(model => model.id === previous)) $("#model").value = previous;
  else {
    const preferred = (state.mode === "video" ? models.find(model => model.video_upload && model.id.includes("1.2"))
      : models.find(model => model.id.includes(state.output === "image" ? "gemini-nano-banana-3" : "grok-imagine-video-1.5-lite"))) || models[0];
    if (preferred) $("#model").value = preferred.id;
  }
  renderOptions();
}
function clearModelSearch() {
  $("#model-search").value = "";
  $("#model-matches").hidden = true;
  $("#model-matches").replaceChildren();
}
$("#model-search").addEventListener("input", event => {
  const query = event.target.value.trim().toLowerCase();
  const list = $("#model-matches");
  list.hidden = !query;
  const options = Array.from($("#model").options).filter(option => option.value &&
    `${option.text} ${option.value}`.toLowerCase().includes(query));
  list.replaceChildren(...options.map(option => action(option.text, () => {
    $("#model").value = option.value;
    $("#model").dispatchEvent(new Event("change"));
    $("#model").focus();
  })));
  if (!options.length) list.textContent = "No compatible models match.";
});
$("#model-search").addEventListener("keydown", event => {
  if (event.key === "Escape") { event.preventDefault(); clearModelSearch(); }
  if (event.key === "Enter") { event.preventDefault(); $("#model-matches button")?.click(); }
});
function renderOptions() {
  const model = currentModel();
  if (!model) { updateGenerate(); return; }
  const saved = preferences();
  const still = state.output === "image";
  if (!still) fillSelect("#duration", model.durations, $("#duration").value || saved.duration || 8, value => `${value}s`);
  const label = value => value === "default" ? "Model default" : value;
  fillSelect("#resolution", model.resolutions, $("#resolution").value || saved.resolution || (still ? "1K" : "720p"), label);
  fillSelect("#aspect", model.aspects, $("#aspect").value || saved.aspect || (still ? "1:1" : "16:9"), label);
  if (state.mode === "video") {
    const tasks = Array.isArray(model.tasks) && model.tasks.length ? model.tasks : ["generate"];
    const preferred = [$("#task").value, saved.task].find(task => task && tasks.includes(task));
    const task = preferred || (tasks.includes("generate") ? "generate" : tasks[0]);
    fillSelect("#task", tasks, task, value => taskNames[value] || value);
    $("#task").disabled = tasks.length < 2;
  }
  updateOptionControls();
}
function previewAspect(aspect) {
  const stage = $("#preview-stage");
  const [width, height] = String(aspect).split(":").map(Number);
  const portrait = width > 0 && height > width;
  stage.classList.toggle("portrait", portrait);
  stage.classList.toggle("square", width === height);
  stage.style.aspectRatio = portrait ? `${width} / ${height}` : "";
  stage.style.width = portrait ? `min(100%, ${72 * width / height}vh, 420px)` : "";
}
$("#result-video").addEventListener("loadedmetadata", event => {
  const {videoWidth, videoHeight} = event.target;
  previewAspect(`${videoWidth}:${videoHeight}`);
});
function updateOptionControls() {
  const model = currentModel();
  if (!model) { updateGenerate(); return; }
  const task = state.mode === "video" ? $("#task").value : "generate";
  const directGrok = state.mode === "video" && $("#provider").value === "grok";
  const xaiTask = state.mode === "video" && (directGrok || model.id.startsWith("x-ai/")) && ["edit", "extend"].includes(task);
  const autoAspect = xaiTask || (model.automatic_aspect && state.mode === "image");
  $("#aspect").disabled = autoAspect;
  syncModeUI();
  if (state.mode === "image") syncImages();
  if (!state.selected) {
    const source = autoAspect && requestMode() === "image" && state.images[0];
    previewAspect(source ? `${source.width}:${source.height}` : $("#aspect").value);
  }
  const option = $("#aspect").selectedOptions[0];
  if (option) option.textContent = !autoAspect ? (option.value === "default" ? "Model default" : option.value)
    : requestMode() === "image" ? "From image" : state.mode === "video" ? "From video" : "Automatic";
  if (directGrok && task === "extend") {
    fillSelect("#duration", model.durations.filter(v => v >= 2 && v <= 10), $("#duration").value, value => `${value}s`);
  }
  $("#duration").disabled = state.output === "image" || (xaiTask && task === "edit");
  $("#resolution").disabled = xaiTask;
  const audioLocked = !model.audio || Boolean(model.audio_always) || xaiTask;
  $("#audio").disabled = audioLocked;
  if (audioLocked) $("#audio").value = "auto";
  $("#audio").title = model.audio_always ? "This model always generates audio." : xaiTask ? "This model manages audio for edit and extend tasks." : "";
  if (state.mode === "video") {
    $("#task-hint").textContent = taskHints[task] || "";
    updateVideoSourceUI(model);
  }
  updateGenerate();
}
function updateVideoSourceUI(model) {
  const uploadAllowed = Boolean(model && model.video_upload);
  const direct = $("#provider").value === "grok";
  if (uploadAllowed && state.video) $("#video-url").value = "";
  $("#local-video").hidden = uploadAllowed || !state.models.some(item => item.video_upload);
  $("#video-file").accept = direct ? "video/mp4" : "video/mp4,video/webm";
  $("#video-zone span:last-of-type").textContent = direct ? "MP4 · up to 50 MB" : "MP4 or WebM · up to 50 MB";
  $("#video-upload-block").hidden = !uploadAllowed;
  if (!uploadAllowed) $("#video-source-preview").pause();
  $("#video-hint").textContent = direct
    ? `Upload an MP4 (H.264, H.265 or AV1) or paste its HTTPS URL. ${$("#task").value === "edit" ? "Edit: up to 8.7 seconds." : "Extend: source 2–15 seconds, add 2–10 seconds."}`
    : uploadAllowed
    ? "Upload a local clip (Gemini Omni) or paste a public HTTPS video URL. Large uploads can take a moment."
    : "This model needs a public HTTPS video URL." + (state.video ? " Your local clip is kept for compatible models." : " Select Gemini Omni for local files.");
}
$("#local-video").addEventListener("click", () => {
  const model = state.models.find(m => m.video_upload && m.id.includes("1.2")) || state.models.find(m => m.video_upload);
  if (model) { $("#model").value = model.id; renderOptions(); $("#video-file").focus(); }
});
function updateGenerate() {
  const provider = $("#provider").value;
  const model = currentModel();
  const modeReady = state.mode === "image"
    ? state.images.length > 0 && !state.imageUploading && model?.modes.includes(requestMode())
      && (state.output === "image" ? state.images.length >= model.min_references && state.images.length <= model.max_references
        : requestMode() !== "references" || state.images.length <= model.max_references)
    : state.mode === "video" ? !state.videoUploading && (Boolean(model?.video_upload && state.video) || Boolean($("#video-url").value.trim()))
    : true;
  $("#key-notice").hidden = Boolean(state.keys[provider]);
  $("#generate").disabled = state.sending || state.loading || !model || !state.keys[provider] || !modeReady;
}
$$("[data-mode]").forEach(button => button.addEventListener("click", () => {
  if (!button.disabled) setMode(button.dataset.mode);
}));
$("#provider").addEventListener("change", () => { ["#duration", "#resolution", "#aspect"].forEach(id => $(id).replaceChildren()); loadModels(); });
$("#model").addEventListener("change", () => { clearModelSearch(); renderOptions(); savePreferences(); });
$("#as-reference").addEventListener("change", updateOptionControls);
$("#task").addEventListener("change", () => { updateOptionControls(); savePreferences(); });
["#duration", "#resolution", "#aspect"].forEach(id => $(id).addEventListener("change", () => { savePreferences(); updateOptionControls(); }));
$("#prompt").addEventListener("input", () => { $("#prompt-count").textContent = `${$("#prompt").value.length.toLocaleString()} / 10,000`; });
function hasFileDrag(event) {
  const types = event.dataTransfer && event.dataTransfer.types;
  return Boolean(types && Array.from(types).includes("Files"));
}
function bindDropTarget(target, accepts, onDrop) {
  let depth = 0;
  const clear = () => { depth = 0; target.classList.remove("dragging"); };
  target.addEventListener("dragenter", event => {
    if (!hasFileDrag(event) || !accepts()) return;
    event.preventDefault(); depth += 1; target.classList.add("dragging");
  });
  target.addEventListener("dragover", event => {
    if (!hasFileDrag(event) || !accepts()) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    target.classList.add("dragging");
  });
  target.addEventListener("dragleave", () => {
    if (!target.classList.contains("dragging")) return;
    depth = Math.max(0, depth - 1);
    if (!depth) target.classList.remove("dragging");
  });
  target.addEventListener("drop", event => {
    if (!hasFileDrag(event) || !accepts()) return;
    event.preventDefault(); clear();
    const files = Array.from(event.dataTransfer.files || []);
    if (files.length) onDrop(files);
  });
  return clear;
}
const clearImageDrop = bindDropTarget($("#create-form"),
  () => state.mode !== "video",
  files => addImages(files));
const clearVideoDrop = bindDropTarget($("#video-zone"),
  () => state.mode === "video" && $("#video-upload-block").hidden === false,
  files => uploadVideo(files[0]));
window.addEventListener("dragover", event => { if (hasFileDrag(event)) event.preventDefault(); });
window.addEventListener("drop", event => {
  if (!hasFileDrag(event)) return;
  event.preventDefault(); clearImageDrop(); clearVideoDrop();
});
function renderImages() {
  const list = $("#images-preview");
  list.replaceChildren(...state.images.map(image => {
    const item = element("div", undefined, "reference-item");
    const img = document.createElement("img");
    img.src = image.url; img.alt = image.name;
    const remove = element("button", "×");
    remove.type = "button"; remove.setAttribute("aria-label", `Remove ${image.name}`);
    remove.addEventListener("click", () => {
      state.images = state.images.filter(entry => entry.id !== image.id);
      if (!state.images.length) $("#as-reference").checked = false;
      renderImages();
    });
    const label = element("small", image.name); label.title = image.name;
    item.append(img, remove, label);
    return item;
  }));
  list.hidden = !state.images.length;
  if (state.mode === "image") renderModels();
}
async function addImages(files) {
  const incoming = Array.from(files || []);
  if (!incoming.length || state.imageUploading) return;
  if (state.loading || !state.models.length) return toast("Wait for models to load.", true);
  const limit = imageLimit();
  const available = limit - state.images.length;
  if (limit === 1 && incoming.length > available) return toast("Use OpenRouter for multiple images, or select one image.", true);
  if (available <= 0) return toast(`You can add up to ${limit} images.`, true);
  if (incoming.length > available) toast(`Only ${available} more image(s) can be added.`, true);
  const selected = incoming.slice(0, available);
  if (state.mode === "text") setMode("image");
  const sequence = ++uploadRequest;
  state.imageUploading = true; $("#images-file").disabled = true; updateGenerate();
  try {
    for (const file of selected) {
      if (sequence !== uploadRequest) break;
      if (file.size > 20 * 1024 * 1024) { toast(`Skipped ${file.name}: images must be under 20 MB.`, true); continue; }
      $("#images-zone strong").textContent = `Uploading ${file.name}…`;
      const result = await api("/api/uploads", {method: "POST", body: file, headers: {"Content-Type": file.type || "application/octet-stream"}});
      if (sequence !== uploadRequest) break;
      state.images.push({id: result.id, url: result.url, name: file.name, width: result.width, height: result.height});
      renderImages();
    }
  } catch (error) { if (sequence === uploadRequest) toast(error.message, true); }
  finally {
    if (sequence === uploadRequest) {
      state.imageUploading = false;
      $("#images-file").disabled = false;
      $("#images-file").value = "";
      $("#images-zone strong").textContent = "Choose, drop or paste images";
      updateGenerate();
    }
  }
}
$("#images-file").addEventListener("change", event => {
  const files = Array.from(event.target.files || []);
  event.target.value = "";
  addImages(files);
});
document.addEventListener("paste", event => {
  if ($("#page-create").hidden || !state.ready) return;
  const images = Array.from(event.clipboardData?.files || []).filter(file => file.type.startsWith("image/"));
  if (!images.length) return;
  event.preventDefault();
  if (state.mode === "video") setMode("image");
  addImages(images);
});
let originalClip = null, trimStop = null;
$("#trim-form").addEventListener("submit", event => event.preventDefault());
function clearVideoSelection() {
  videoRequest++;
  originalClip = null; trimStop = null;
  $("#trim-controls").hidden = true; $("#trim-controls").open = false;
  state.video = null; state.videoUploading = false;
  const input = $("#video-file"); input.value = ""; input.disabled = false;
  const preview = $("#video-source-preview");
  if (preview.hasAttribute("src")) { preview.pause(); preview.removeAttribute("src"); preview.load(); }
  $("#video-preview").hidden = true; $("#video-zone").hidden = false;
  $("#video-zone strong").textContent = "Choose a source video";
  updateGenerate();
}
function selectClip(result, name) {
  state.video = result.id;
  trimStop = null;
  $("#video-source-preview").src = result.url;
  $("#video-name").textContent = name;
  $("#video-details").textContent = result.bytes >= 1048576
    ? `${(result.bytes / 1048576).toFixed(1)} MB · Ready`
    : `${Math.max(1, Math.round(result.bytes / 1024))} KB · Ready`;
  $("#video-preview").hidden = false; $("#video-zone").hidden = true;
  $("#trim-controls").hidden = false;
  $("#trim-start").value = "0"; $("#trim-end").value = "";
  $("#restore-clip").hidden = !originalClip || result.id === originalClip.id;
}
const clipPlayer = $("#video-source-preview");
clipPlayer.addEventListener("loadedmetadata", () => {
  if (Number.isFinite(clipPlayer.duration)) $("#trim-end").value = clipPlayer.duration.toFixed(3);
});
clipPlayer.addEventListener("timeupdate", () => {
  if (trimStop !== null && clipPlayer.currentTime >= trimStop) { clipPlayer.pause(); trimStop = null; }
});
function trimRange() {
  const start = $("#trim-start").valueAsNumber, end = $("#trim-end").valueAsNumber;
  if (!(start >= 0 && end > start && end - start <= 300 && end - start >= 0.1)
      || (Number.isFinite(clipPlayer.duration) && end > clipPlayer.duration + 0.001)) {
    toast("Choose a valid range within the video (0.1–300 seconds).", true);
    return null;
  }
  return {start, end};
}
$("#preview-trim").addEventListener("click", async () => {
  const range = trimRange(); if (!range) return;
  try { clipPlayer.currentTime = range.start; trimStop = range.end; await clipPlayer.play(); }
  catch { toast("This browser cannot preview the source clip.", true); }
});
$("#restore-clip").addEventListener("click", () => {
  if (!state.videoUploading && originalClip) selectClip(originalClip, originalClip.name);
});
$("#apply-trim").addEventListener("click", async () => {
  const range = trimRange(); if (!range || !state.video || state.videoUploading) return;
  const sequence = ++videoRequest;
  clipPlayer.pause();
  state.videoUploading = true; updateGenerate();
  $("#apply-trim").textContent = "Trimming…";
  try {
    const result = await api(`/api/uploads/${state.video}/trim`, {method:"POST", body: JSON.stringify(range)});
    if (sequence === videoRequest) selectClip(result, `Trimmed · ${originalClip?.name || "video.mp4"}`);
  } catch (error) { if (sequence === videoRequest) toast(error.message, true); }
  finally {
    if (sequence === videoRequest) { state.videoUploading = false; updateGenerate(); }
    $("#apply-trim").textContent = "Apply trim";
  }
});
async function uploadVideo(file) {
  if (!file) return;
  if (file.size > 50 * 1024 * 1024) return toast("Choose a video smaller than 50 MB.", true);
  const sequence = ++videoRequest;
  state.videoUploading = true; state.video = null; $("#video-url").value = "";
  $("#video-zone strong").textContent = "Uploading video…"; $("#video-file").disabled = true;
  updateGenerate();
  try {
    const result = await api("/api/uploads/videos", {method: "POST", body: file, headers: {"Content-Type": file.type || "application/octet-stream"}});
    if (sequence !== videoRequest) return;
    originalClip = {...result, name:file.name};
    selectClip(result, file.name);
  } catch (error) { if (sequence === videoRequest) toast(error.message, true); }
  finally {
    if (sequence === videoRequest) {
      state.videoUploading = false;
      $("#video-file").disabled = false;
      $("#video-zone strong").textContent = "Choose a source video";
      updateGenerate();
    }
  }
}
$("#video-file").addEventListener("change", event => uploadVideo(event.target.files[0]));
$("#remove-video").addEventListener("click", clearVideoSelection);
$("#video-url").addEventListener("input", () => {
  if (currentModel()?.video_upload && $("#video-url").value.trim() && (state.video || state.videoUploading)) clearVideoSelection();
  updateGenerate();
});
let pendingSubmission = null;
async function submitJob(path, payload) {
  const signature = JSON.stringify(payload);
  if (pendingSubmission?.signature !== signature) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    pendingSubmission = {signature, request_id: Array.from(bytes, b => b.toString(16).padStart(2,"0")).join("")};
  }
  payload.request_id = pendingSubmission.request_id;
  const send = () => api(path, {method:"POST", body: JSON.stringify(payload)});
  try {
    let result;
    try { result = await send(); }
    catch (error) {
      if (error.status !== 409) throw error;
      if (!confirm(`${error.message} Submit again and spend additional credit?`)) return null;
      result = await api(path, {method:"POST", body: JSON.stringify({...payload, allow_repeat:true})});
    }
    if (!result?.id || !result.params || !result.state) throw new Error("Incomplete server response. Check Library before retrying.");
    pendingSubmission = null;
    return result;
  } catch (error) {
    if (error.status && error.status < 500) pendingSubmission = null;
    throw error;
  }
}
$("#create-form").addEventListener("submit", async event => {
  event.preventDefault(); if ($("#generate").disabled) return;
  const mode = requestMode();
  state.sending = true; updateGenerate();
  try {
    const still = state.output === "image";
    const local = state.mode === "video" && currentModel().video_upload && state.video;
    const job = await submitJob(still ? "/api/images/jobs" : "/api/jobs", {
      provider: $("#provider").value, model: $("#model").value, mode,
      prompt: $("#prompt").value,
      resolution: $("#resolution").value, aspect_ratio: $("#aspect").value,
      ...(still ? {image_ids: mode === "image" ? state.images.map(item => item.id) : []} : {
      duration: Number($("#duration").value),
      audio: $("#audio").value,
      image_id: mode === "image" ? state.images[0].id : null,
      image_ids: mode === "references" ? state.images.map(item => item.id) : [],
      video_id: local || null,
      video_url: state.mode === "video" && !local ? $("#video-url").value.trim() : null,
      task: state.mode === "video" ? ($("#task").value || "generate") : "generate"
      })
    });
    if (!job) return;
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
function forgetUploads(ids) {
  const removed = new Set(ids);
  if (removed.has(state.video)) clearVideoSelection();
  else if (removed.has(originalClip?.id)) { originalClip = null; $("#restore-clip").hidden = true; }
  if (state.images.some(image => removed.has(image.id))) {
    state.images = state.images.filter(image => !removed.has(image.id));
    if (!state.images.length) $("#as-reference").checked = false;
    renderImages();
  }
}
function actionsFor(job, includePreview = false) {
  const row = element("div", undefined, "action-row");
  if (includePreview) row.append(action(job.has_video ? "Watch" : job.has_image ? "View image" : "View job", () => {
    state.selected = job.id; showJob(job); location.hash = "create"; navigate();
    $(".output-panel").scrollIntoView({behavior:"smooth", block:"start"});
  }));
  else row.append(action("Close preview", () => { state.selected = null; clearPreview(); }));
  if (!includePreview && (job.has_image || job.has_video)) {
    row.append(action("Fullscreen", async () => {
      const stage = $("#preview-stage");
      try { await stage.requestFullscreen(); }
      catch { stage.classList.add("expanded"); }
      $("#exit-fullscreen").focus();
    }));
  }
  if (job.has_image) {
    if (navigator.clipboard?.write && window.ClipboardItem) row.append(action("Copy image", async () => {
      const png = fetch(`/api/jobs/${job.id}/image`).then(response => {
        if (!response.ok) throw new Error("Image no longer available.");
        return response.blob();
      });
      await navigator.clipboard.write([new ClipboardItem({"image/png": png})]);
      toast("Image copied. Paste it into Create to use it.");
    }));
    const useImage = async output => {
      if (state.imageUploading) return toast("Wait for uploads to finish.", true);
      if (state.images.length && !confirm("Replace the current input images with this one?")) return;
      const source = await api(`/api/jobs/${job.id}/source`, {method:"POST"});
      if (source.resized) toast(`Edit copy resized to ${source.width} × ${source.height} to fit 20 MB. Original unchanged.`);
      state.images = [{...source, name:`image_${job.id.slice(0,8)}.png`}];
      $("#as-reference").checked = false;
      location.hash = "create"; navigate();
      $("#prompt").value = ""; $("#prompt").dispatchEvent(new Event("input"));
      const loading = setOutput(output, "image");
      renderImages();
      $("#prompt").focus();
      $("#create-form").scrollIntoView({behavior:"smooth"});
      await loading;
    };
    row.append(action("Edit image", () => useImage("image")), action("Animate image", () => useImage("video")));
    for (const format of ["png","jpeg","webp"]) {
      const link = element("a", `↓ ${format.toUpperCase()}`);
      link.href = `/api/jobs/${job.id}/image?download=true&format=${format}`;
      link.setAttribute("download",""); row.append(link);
    }
  }
  if (job.has_video) {
    const link = element("a", "Download ↓"); link.href = `/api/jobs/${job.id}/video?download=true`; link.setAttribute("download", ""); row.append(link);
  }
  if (job.can_resume) row.append(action("Resume", async () => { await api(`/api/jobs/${job.id}/resume`, {method:"POST"}); await pollJobs(); toast("Checking the existing request. No new generation submitted."); }));
  if (!["queued", "submitting", "running", "downloading"].includes(job.state)) row.append(action("Delete", async () => {
    if (!confirm("Delete this job and its saved result from your studio?")) return;
    const result = await api(`/api/jobs/${job.id}`, {method:"DELETE"});
    forgetUploads(result.removed_uploads);
    if (state.selected === job.id) { state.selected = null; clearPreview(); }
    await pollJobs();
    if (!$("#page-library").hidden) await loadLibrary();
  }, "danger"));
  return row;
}
function exitPreview() {
  const stage = $("#preview-stage");
  if (document.fullscreenElement === stage) document.exitFullscreen();
  stage.classList.remove("expanded");
}
$("#exit-fullscreen").addEventListener("click", exitPreview);
document.addEventListener("keydown", event => { if (event.key === "Escape") exitPreview(); });
function clearPreview() {
  exitPreview();
  $("#result-image").hidden = true; $("#result-image").removeAttribute("src");
  updateOptionControls();
  $("#result-video").pause(); $("#result-video").removeAttribute("src"); $("#result-video").load();
  $("#result-video").hidden = true; $("#preview-empty").hidden = false; $("#job-info").hidden = true;
  $("#preview-tip").hidden = false; $("#preview-badge").textContent = "READY WHEN YOU ARE";
  $("#preview-empty h2").textContent = "Your next scene starts here.";
  $("#preview-empty p").textContent = state.output === "image" ? "Your generated image will appear here." : "Your generated video will appear here, ready to play.";
}
$("#result-image").addEventListener("load", event => {
  const image = event.target;
  if (!image.hidden) previewAspect(`${image.naturalWidth}:${image.naturalHeight}`);
});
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
  const image = $("#result-image");
  image.hidden = !job.has_image;
  if (!job.has_image) image.removeAttribute("src");
  if (job.has_video) {
    const src = `/api/jobs/${job.id}/video`;
    if (video.getAttribute("src") !== src) { previewAspect(job.params.aspect_ratio); video.src = src; }
    video.hidden = false; $("#preview-empty").hidden = true;
  } else {
    if (video.hasAttribute("src")) { video.pause(); video.removeAttribute("src"); video.load(); }
    video.hidden = true; $("#preview-empty").hidden = job.has_image;
    if (job.has_image) {
      const src = `/api/jobs/${job.id}/image`;
      if (image.getAttribute("src") !== src) image.src = src;
      updateClock(); return;
    }
    previewAspect(job.params.preview_aspect || job.params.aspect_ratio);
    $("#preview-empty h2").textContent = ["failed", "interrupted"].includes(job.state) ? "This scene needs attention." : "Your scene is on its way.";
    $("#preview-empty p").textContent = job.state === "queued" ? "Waiting for an available worker." : "Your job is saved in the library.";
  }
  updateClock();
}
function jobDetails(job) {
  const p = job.params;
  if (p.output === "image") return `${p.mode === "image" ? "Image edit" : "Image"} · ${p.aspect_ratio} · ${p.resolution}`;
  if (p.mode === "video" && p.task === "edit" && (job.provider === "grok" || p.model.startsWith("x-ai/"))) return "Video edit · Source duration";
  return `${p.duration}s · ${p.resolution}`;
}
function updateClock() {
  const job = state.jobs.find(job => job.id === state.selected);
  if (!job) return;
  const active = ["queued", "submitting", "running", "downloading"].includes(job.state);
  const seconds = Math.max(0, Math.floor((active ? Date.now() / 1000 : job.updated) - job.created));
  $("#job-time").textContent = `${active ? "Elapsed" : "Total"} ${Math.floor(seconds / 60)}m ${seconds % 60}s · ${jobDetails(job)}`;
}
function card(job) {
  const node = element("article", undefined, "job-card");
  const top = element("div", undefined, "job-card-top");
  top.append(element("span", providerNames[job.provider]), element("span", job.state.replaceAll("_", " "), `status-pill ${job.state}`));
  if (job.has_image) {
    const img = element("img"); img.alt = "Generated image"; img.loading = "lazy";
    img.src = `/api/jobs/${job.id}/image`; node.append(img);
  }
  const modeLabel = job.params.mode === "references" ? "Reference images"
    : job.params.mode === "video" ? `Video · ${job.params.task || "generate"}` : "";
  node.append(top, element("h3", job.params.prompt), element("p", `${modeLabel ? `${modeLabel} · ` : ""}${jobDetails(job)} · ${new Date(job.created * 1000).toLocaleString()}`));
  const model = element("p", job.params.model); model.title = job.params.model; node.append(model, actionsFor(job, true)); return node;
}
function empty(title, message) {
  const node = element("div", undefined, "empty-library"); node.append(element("h3", title), element("p", message)); return node;
}
let libraryPage = 1, libraryRequest = 0, libraryTimer;
async function loadLibrary(page = libraryPage) {
  const sequence = ++libraryRequest;
  const query = new URLSearchParams({page, q:$("#library-search").value, media:$("#library-type").value, status:$("#library-filter").value});
  try {
    const result = await api(`/api/library?${query}`);
    if (sequence !== libraryRequest) return;
    libraryPage = result.page;
    $("#library-jobs").replaceChildren(...(result.jobs.length ? result.jobs.map(card) : [empty("No matching creations.", "Try another filter or create something new.")]));
    $("#page-count").textContent = `${result.total} jobs · ${result.page} / ${result.pages}`;
    $("#previous-page").disabled = result.page === 1;
    $("#next-page").disabled = result.page >= result.pages;
  } catch (error) { if (sequence === libraryRequest) toast(error.message, true); }
}
$("#previous-page").addEventListener("click", () => loadLibrary(libraryPage - 1));
$("#next-page").addEventListener("click", () => loadLibrary(libraryPage + 1));
$("#library-search").maxLength = 500;
$("#library-search").addEventListener("input", () => {
  clearTimeout(libraryTimer); libraryTimer = setTimeout(() => loadLibrary(1), 250);
});
for (const id of ["#library-filter","#library-type"]) $(id).addEventListener("change", () => loadLibrary(1));
function renderLibrary() {
  if (!$("#page-library").hidden) loadLibrary();
  const recent = state.jobs.filter(job => ["queued","submitting","running","downloading"].includes(job.state));
  $("#queue-heading").hidden = !recent.length;
  $("#recent-jobs").replaceChildren(...recent.map(card));
  $("#library-count").textContent = state.total ?? state.jobs.length;
}
async function loadStorage() {
  try {
    const info = await api("/api/storage");
    const mb = bytes => (bytes / 1048576).toFixed(1);
    $("#storage-info").textContent = `${mb(info.bytes)} MB of media · ${info.unused} unused uploads older than 24 hours (${mb(info.unused_bytes)} MB)`;
    $("#cleanup-uploads").disabled = !info.unused;
  } catch (error) { $("#storage-info").textContent = error.message; }
}
$("#cleanup-uploads").addEventListener("click", async () => {
  if (!confirm("Remove uploads older than 24 hours that no job uses? This can include drafts on other devices.")) return;
  $("#cleanup-uploads").disabled = true;
  try {
    const result = await api("/api/storage/cleanup", {method:"POST"});
    forgetUploads(result.removed_uploads);
    toast(`Removed ${result.removed} unused uploads.`);
  } catch (error) { toast(error.message, true); }
  finally { await loadStorage(); }
});
let pollSequence = 0;
async function pollJobs() {
  const sequence = ++pollSequence;
  clearTimeout(pollTimer);
  if (!state.user) return;
  try {
    const selected = state.selected;
    const result = await api("/api/jobs" + (selected ? `?selected=${selected}` : ""));
    if (!state.user || sequence !== pollSequence) return;
    syncKeyStatus(result.keys);
    state.jobs = result.jobs;
    state.total = result.total;
    const serialized = JSON.stringify([result.jobs, result.total]);
    if (serialized !== lastJobs) {
      lastJobs = serialized; renderLibrary();
      const job = state.jobs.find(item => item.id === state.selected);
      if (job) showJob(job);
      else if (state.selected && selected === state.selected) { state.selected = null; clearPreview(); }
    } else if (lastPollFailed) {
      // A transient polling error replaced the job message; restore it.
      const job = state.jobs.find(item => item.id === state.selected);
      if (job) showJob(job);
    }
    lastPollFailed = false;
  } catch (error) { lastPollFailed = true; if (state.user) $("#job-message").textContent = error.message; }
  finally { if (state.user && sequence === pollSequence) pollTimer = setTimeout(pollJobs, document.hidden ? 10000 : 3000); }
}
setInterval(updateClock, 1000);
function renderKeys(preserveInputs = false) {
  $("#key-transport-warning").hidden = window.isSecureContext;
  const existing = preserveInputs ? $$(".key-form input") : [];
  const focused = existing.find(input => input === document.activeElement);
  const urls = {openrouter:"https://openrouter.ai/settings/keys",grok:"https://console.x.ai/",google:"https://aistudio.google.com/apikey"};
  $("#key-forms").replaceChildren(...Object.entries(providerNames).map(([provider, name], index) => {
    const form = element("form", undefined, "key-form"), heading = element("div", undefined, "key-heading");
    heading.append(element("h3", name), element("span", state.keys[provider] ? "Connected" : "Not connected", `status-pill ${state.keys[provider] ? "completed" : ""}`));
    const label = element("label", "API key"), input = existing[index] || element("input");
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
  focused?.focus({preventScroll: true});
}
function resetUploads() {
  uploadRequest++; videoRequest++;
  state.images = [];
  state.imageUploading = false;
  $("#images-file").value = ""; $("#images-file").disabled = false;
  $("#as-reference").checked = false;
  $("#images-zone strong").textContent = "Choose, drop or paste images";
  renderImages();
  $("#video-url").value = "";
  clearVideoSelection();
  updateGenerate();
}
$("#clear-library").addEventListener("click", async event => {
  const button = event.currentTarget;
  const clearKeys = $("#clear-keys").checked;
  const message = clearKeys
    ? "Delete ALL jobs, images, videos, uploads and saved API keys? This cannot be undone."
    : "Delete ALL jobs, images, videos and uploads? Saved API keys will be kept. This cannot be undone.";
  if (!confirm(message)) return;
  button.disabled = true;
  try {
    const result = await api("/api/library/clear", {method: "POST", body: JSON.stringify({keys: clearKeys})});
    state.keys = result.keys; state.jobs = []; state.selected = null; lastJobs = "";
    resetUploads(); clearPreview(); renderKeys(); renderLibrary();
    pendingSubmission = null; loadStorage();
    $("#clear-keys").checked = false;
    toast(clearKeys ? "Library and saved API keys cleared." : "Library cleared. Saved API keys were kept.");
    await pollJobs();
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
});
$("#refresh-models").addEventListener("click", async event => {
  event.target.disabled = true;
  try {
    const [videos, images] = await Promise.all([
      api("/api/models/openrouter?refresh=true"), api("/api/images/models/openrouter?refresh=true")
    ]);
    toast(videos.stale || images.stale ? "Using a saved catalog; refresh later." : `${videos.models.length} video and ${images.models.length} image models refreshed.`);
    if ($("#provider").value === "openrouter") await loadModels();
  }
  catch(error) { toast(error.message, true); }
  finally { event.target.disabled = false; }
});
boot();
