"use strict";

// Media stays in the draft independently of the active provider and inclusion switches.
const inputs = {images:false, video:false, track:false, audio:null, uploading:false};
let trackRequest = 0, mediaPage = 1, mediaRequest = 0, catalogs = null;
const favorites = new Set();
try { for (const id of JSON.parse(localStorage.getItem("studio-favorites") || "[]")) favorites.add(id); } catch {}

function composerMode() {
  return inputs.video ? "video" : inputs.images ? "image" : "text";
}
function frameMode(model) {
  const role = $("#image-role").value;
  return role === "frames" || (role === "auto" && !inputs.video && !inputs.track &&
    state.images.length <= 1 && model?.modes.includes("image"));
}
function videoMode(model) {
  return composerMode() !== "image" ? composerMode() : frameMode(model) ? "image" : "references";
}
function refreshInputs() {
  if (state.output !== "video") return;
  state.mode = composerMode();
  syncModeUI();
  syncImages();
  if (currentModel()) updateOptionControls();
  else updateGenerate();
}
function enableVideo() {
  if (!inputs.video && $("#provider").value === "grok" && $("#task").value === "generate")
    $("#task").value = "edit";
  inputs.video = true;
}
function syncInputPanels() {
  const video = state.output === "video";
  for (const key of ["images","video","track"]) {
    const button = $(`#use-${key}`);
    button.setAttribute("aria-pressed", String(inputs[key]));
    button.textContent = `${inputs[key] ? "✓" : "＋"} ${{images:"Images",video:"Video",track:"Audio"}[key]}`;
  }
  const local = $("#video-kind").value === "file", localTrack = $("#track-kind").value === "file";
  $("#video-upload-block").hidden = !local;
  $(".video-url-field").hidden = local;
  $("#video-url").disabled = !video || !inputs.video || local;
  $("#track-section").hidden = !video || !inputs.track;
  $("#track-link").hidden = localTrack;
  $("#track-url").disabled = !video || !inputs.track || localTrack;
  $("#track-zone").hidden = !localTrack || !!inputs.audio;
  $("#track-preview").hidden = !localTrack || !inputs.audio;
  if (!video || !inputs.video || !local) $("#video-source-preview").pause();
  if (!video || !inputs.track || !localTrack) $("#track-player").pause();
  if (!video) {
    $("#compatibility").hidden = $("#estimate").hidden = $("#video-advanced").hidden = true;
    $("#seed").disabled = true;
  }
}
for (const key of ["images","video","track"]) {
  $(`#use-${key}`).addEventListener("click", () => {
    if (key === "video" && !inputs.video) enableVideo();
    else inputs[key] = !inputs[key];
    refreshInputs();
  });
}
for (const id of ["#image-role","#video-kind","#track-kind","#audio"]) $(id).addEventListener("change", refreshInputs);
$("#track-url").addEventListener("input", updateGenerate);

function incompatibility(model, provider, settings = false) {
  const mode = videoMode(model), count = inputs.images ? state.images.length : 0;
  const task = inputs.video ? $("#task").value : "generate";
  const local = inputs.video && $("#video-kind").value === "file";
  const duration = Number($("#duration").value);
  if (!model.modes.includes(mode)) return "This model does not support the selected input type.";
  if (inputs.images && frameMode(model)) {
    if (inputs.video || inputs.track) return "Select Reference images to combine images with video or audio.";
    if (count > 2) return "Frames accepts two images at most. Choose Reference images for more.";
    if (count === 2 && !model.last_frame) return "This model cannot use a last frame.";
    if (settings && count === 2 && model.id.includes("gemini-omni") && duration > 10) return "Use up to 10 seconds with two frames.";
  } else if (inputs.images) {
    if (!model.max_references || count > model.max_references) return "This model cannot use this many reference images.";
    if (inputs.video && !model.mixed_tasks?.includes(task)) return "This model cannot combine images and video for this task.";
  }
  if (inputs.video) {
    if (!model.tasks?.includes(task)) return "This video task is unavailable. Choose another task or model.";
    if (local && !model.video_upload) return "This model requires a public HTTPS video link. Your local file is kept.";
    if (!local && provider === "google") return "Direct Gemini requires a local MP4.";
    if (local && state.clip && provider !== "openrouter") {
      const seconds = state.clip.seconds;
      if (state.clip.mime && state.clip.mime !== "video/mp4") return "Use Trim video to convert this clip to MP4.";
      const max = provider === "google" && task === "generate" ? 3 : provider === "grok" && task === "edit" ? 8.7 : 15;
      if (seconds && seconds > max) return `Trim this clip to ${max} seconds or less.`;
      if (provider === "grok" && task === "extend" && seconds && seconds < 2) return "Grok Extend needs at least 2 seconds.";
    }
    if (settings && task === "extend" && provider !== "openrouter" && (duration > 10 || duration < (provider === "google" ? 3 : 2)))
      return `Choose ${provider === "google" ? 3 : 2}–10 seconds to extend.`;
  }
  if (inputs.track) {
    if (!model.audio_reference || task !== "generate") return "This task cannot use an audio reference.";
    if ($("#track-kind").value === "file" && !model.audio_upload) return "This model requires an HTTPS audio link.";
    if (settings && model.audio && $("#audio").value === "off") return "Enable audio or switch off the track.";
  }
  if (settings) {
    if (!model.durations.includes(duration) || !model.resolutions.includes($("#resolution").value) ||
        !model.aspects.includes($("#aspect").value)) return "The output settings are not supported.";
    if (provider === "grok" && (mode === "references" || (mode === "image" && count === 2)) &&
        ($("#resolution").value === "1080p" || (model.id === "grok-imagine-video" && duration > 10)))
      return "Choose up to 720p for Grok references, and up to 10 seconds for legacy Grok.";
  }
  return "";
}
function playgroundReady(model, provider) {
  const issue = model ? incompatibility(model, provider, true) : "";
  const selected = [];
  if (inputs.images) selected.push(`${state.images.length} ${frameMode(model) ? "frame(s)" : "reference image(s)"}`);
  if (inputs.video) selected.push($("#video-kind").value === "file" ? "local clip" : "video link");
  if (inputs.track) selected.push($("#track-kind").value === "file" ? "local audio" : "audio link");
  $("#sources-summary").textContent = selected.length ? `Included: ${selected.join(" · ")}. Switch off to keep an input for later.`
    : "Start with a prompt or combine inputs. Switch an input off to keep it for later.";
  $("#compatibility").hidden = !issue;
  $("#compatibility").textContent = issue + (issue ? " Your inputs are saved in this tab. Try Find compatible models." : "");
  if (!$("#match-panel").hidden && catalogs) renderMatches();
  return !issue && (!inputs.images || (state.images.length && !state.imageUploading)) &&
    (!inputs.video || (!state.videoUploading && ($("#video-kind").value === "file" ? state.video : $("#video-url").value.trim()))) &&
    (!inputs.track || (!inputs.uploading && ($("#track-kind").value === "file" ? inputs.audio : $("#track-url").value.trim())));
}
function syncAdvanced(model) {
  const video = state.output === "video";
  $("#video-advanced").hidden = !video || !(model.seed || model.enhancement);
  $("#seed").parentElement.hidden = $("#seed").disabled = !video || !model.seed;
  $("#enhance").parentElement.hidden = $("#enhance").disabled = !video || !model.enhancement;
  $("#favorite-model").textContent = favorites.has(`${$("#provider").value}:${model.id}`) ? "★ Remove favorite" : "☆ Add favorite";
}
let estimateTimer, estimateSequence = 0, lastEstimateKey = "";
function estimateAmount(value) {
  if (value >= 1) return `$${value.toFixed(2)}`;
  if (value >= 0.01) return `$${value.toFixed(3)}`;
  return `$${value.toFixed(4)}`;
}
function estimatePayload() {
  const model = currentModel();
  if (!model) return null;
  const provider = $("#provider").value;
  if (state.output === "image") {
    return {output:"image", provider, model:model.id, resolution:$("#resolution").value,
      image_count:state.mode === "image" ? state.images.length : 0};
  }
  return {output:"video", provider, model:model.id, resolution:$("#resolution").value,
    duration:Number($("#duration").value) || 0, audio:$("#audio").value,
    task:inputs.video ? $("#task").value : "generate",
    image_count:inputs.images ? state.images.length : 0,
    video:!!inputs.video, audio_reference:!!inputs.track,
    video_seconds:inputs.video && $("#video-kind").value === "file" ? state.clip?.seconds ?? null : null};
}
function estimateSource(result, prefix) {
  if (!result.checked) return `${prefix}.`;
  const when = new Date(result.checked * 1000).toLocaleString([], {month:"short", day:"numeric", hour:"2-digit", minute:"2-digit"});
  return result.stale ? `${prefix}; saved rates from ${when}. Refresh to update.` : `${prefix}, checked ${when}.`;
}
function scheduleEstimate() {
  const estimate = $("#estimate");
  const payload = estimatePayload();
  if (!payload) { estimate.hidden = true; lastEstimateKey = ""; return; }
  const key = JSON.stringify(payload);
  if (key === lastEstimateKey) return;
  lastEstimateKey = key;
  clearTimeout(estimateTimer);
  const sequence = ++estimateSequence;
  estimate.hidden = false;
  estimate.textContent = "Checking price…";
  estimateTimer = setTimeout(async () => {
    try {
      const result = await api("/api/estimate", {method:"POST", body:JSON.stringify(payload)});
      if (sequence !== estimateSequence) return;
      if (!result.available) {
        estimate.textContent = `${result.reason || "Price unavailable for these settings."}${result.checked
          ? ` Last checked ${new Date(result.checked * 1000).toLocaleString([], {month:"short", day:"numeric", hour:"2-digit", minute:"2-digit"})}.` : ""}`;
        return;
      }
      estimate.textContent = `${result.starting ? "Estimated from" : "Estimated cost"}: ${estimateAmount(result.usd)} · ${estimateSource(result, result.source || "OpenRouter list rates")} Final charges may differ.`;
    } catch {
      if (sequence !== estimateSequence) return;
      lastEstimateKey = "";
      estimate.textContent = "Price check unavailable. You can still generate; final charges may differ.";
    }
  }, 180);
}
function advancedPayload() {
  return {
    audio_id: inputs.track && $("#track-kind").value === "file" ? inputs.audio?.id : null,
    audio_url: inputs.track && $("#track-kind").value === "url" ? $("#track-url").value.trim() : null,
    seed: !$("#seed").disabled && $("#seed").value ? $("#seed").valueAsNumber : null,
    prompt_enhancement: !$("#enhance").disabled && $("#enhance").value || null
  };
}
$("#favorite-model").addEventListener("click", () => {
  const model = currentModel(); if (!model) return;
  const id = `${$("#provider").value}:${model.id}`;
  if (favorites.has(id)) favorites.delete(id); else favorites.add(id);
  try { localStorage.setItem("studio-favorites", JSON.stringify([...favorites])); } catch {}
  syncAdvanced(model); if (catalogs) renderMatches();
});
function renderMatches() {
  const list = $("#match-list");
  const settings = $("#match-settings").checked;
  const feature = $("#match-feature").value;
  const matches = catalogs.filter(({provider,model}) =>
    (!$("#match-connected").checked || state.keys[provider]) &&
    (!feature || (feature === "4K" ? model.resolutions.some(r => r.toUpperCase() === "4K")
      : feature === "mixed_tasks" ? model.mixed_tasks?.length : model[feature])) &&
    (!$("#match-favorites").checked || favorites.has(`${provider}:${model.id}`)) &&
    !incompatibility(model, provider, settings));
  list.replaceChildren(...matches.map(({provider,model}) => {
    const star = favorites.has(`${provider}:${model.id}`) ? "★ " : "";
    const label = `${star}${providerNames[provider]}${provider === "openrouter" ? "" : " direct"} · ${model.name}${model.price_label ? ` · ${model.price_label}` : ""}${state.keys[provider] ? "" : " · Key needed"}`;
    return action(label, async () => {
      $("#match-panel").hidden = true;
      $("#provider").value = provider;
      await loadModels(false, model.id);
      if (currentModel()?.id === model.id) savePreferences();
    });
  }));
  if (!matches.length) list.textContent = settings ? "No match. Try turning off the output settings filter." : "No matching model. Change the task, input type or filters.";
}
$("#find-models").addEventListener("click", async () => {
  const panel = $("#match-panel");
  panel.hidden = !panel.hidden;
  if (panel.hidden) return;
  catalogs = null;
  $("#match-list").textContent = "Checking all providers…";
  const results = await Promise.allSettled(Object.keys(providerNames).map(async provider => {
    const result = await api(`/api/models/${provider}`);
    return result.models.map(model => ({provider,model}));
  }));
  catalogs = results.flatMap(result => result.status === "fulfilled" ? result.value : []);
  if (results.some(result => result.status === "rejected")) toast("Some model catalogs are unavailable.", true);
  renderMatches();
});
for (const id of ["#match-favorites","#match-connected","#match-settings","#match-feature"]) $(id).addEventListener("change", () => { if (catalogs) renderMatches(); });

function clearTrack() {
  trackRequest++;
  inputs.audio = null; inputs.uploading = false;
  $("#track-player").pause(); $("#track-player").removeAttribute("src"); $("#track-player").load();
  $("#track-file").disabled = false;
  $("#track-zone strong").textContent = "Choose or drop audio";
  refreshInputs();
}
async function uploadTrack(file) {
  if (!file || inputs.uploading) return;
  if (file.size > 20 * 1024 * 1024) return toast("Choose audio up to 20 MB.", true);
  const request = ++trackRequest;
  inputs.uploading = true; $("#track-file").disabled = true;
  $("#track-zone strong").textContent = "Checking audio…"; updateGenerate();
  try {
    const result = await api("/api/uploads/audio", {method:"POST",body:file});
    if (request !== trackRequest) return;
    inputs.audio = result; $("#track-player").src = result.url;
  } catch (error) { toast(error.message, true); }
  finally {
    if (request === trackRequest) {
      inputs.uploading = false; $("#track-file").disabled = false;
      $("#track-zone strong").textContent = "Choose or drop audio"; refreshInputs();
    }
  }
}
$("#track-file").addEventListener("change", event => { uploadTrack(event.target.files[0]); event.target.value = ""; });
$("#remove-track").addEventListener("click", clearTrack);
function dropMedia(files) {
  const images = files.filter(file => file.type.startsWith("image/"));
  if (images.length) addImages(images);
  if (state.output === "image") return;
  const clip = files.find(file => file.type.startsWith("video/"));
  const track = files.find(file => file.type.startsWith("audio/"));
  if (clip && !state.video && !state.videoUploading) {
    enableVideo(); $("#video-kind").value = "file"; uploadVideo(clip);
  }
  if (track && !inputs.audio) {
    inputs.track = true; $("#track-kind").value = "file"; uploadTrack(track);
  }
  refreshInputs();
}

async function pickSource(job) {
  if (state.videoUploading || state.imageUploading) return toast("Wait until uploads and trimming finish.", true);
  if (job.has_image && state.images.length >= 4) return toast("Remove an image first.", true);
  if (job.has_video && state.video && !confirm("Replace the local clip in this draft?")) return;
  const request = job.has_image ? ++uploadRequest : ++videoRequest;
  const flag = job.has_image ? "imageUploading" : "videoUploading";
  state[flag] = true; updateGenerate();
  try {
    const result = await api(`/api/jobs/${job.id}/source`, {method:"POST"});
    if (request !== (job.has_image ? uploadRequest : videoRequest)) return;
    if (job.has_image) {
      if (state.images.length >= 4) return;
      inputs.images = true;
      state.images.push({...result,name:`image_${job.id.slice(0,8)}.png`});
      renderImages();
      if (result.resized) toast("The edit copy was resized to fit the upload limit.");
    } else {
      enableVideo(); $("#video-kind").value = "file";
      originalClip = {...result,name:`video_${job.id.slice(0,8)}.mp4`};
      selectClip(result,originalClip.name);
    }
  } finally {
    $("#media-dialog").close();
    if (request === (job.has_image ? uploadRequest : videoRequest)) state[flag] = false;
    refreshInputs();
  }
}
async function showMedia(page) {
  const request = ++mediaRequest;
  const list = $("#media-options");
  list.textContent = "Loading…";
  try {
    const result = await api(`/api/library?status=completed&page=${page}`);
    if (request !== mediaRequest) return;
    mediaPage = result.page;
    $("#media-page").textContent = `${mediaPage} / ${result.pages}`;
    $("#media-prev").disabled = mediaPage === 1; $("#media-next").disabled = mediaPage === result.pages;
    list.replaceChildren(...result.jobs.filter(job => job.has_image || job.has_video).map(job => {
      const button = action("", () => pickSource(job));
      const preview = element(job.has_image ? "img" : "video");
      if (job.has_video) { preview.muted = true; preview.preload = "metadata"; }
      preview.src = `/api/jobs/${job.id}/${job.has_image ? "image" : "video"}`;
      button.append(preview, element("span",`${job.has_image ? "Image" : "Video"} · ${job.params.prompt.slice(0,45)}`));
      return button;
    }));
    if (!list.children.length) list.textContent = "No completed media yet.";
  } catch (error) { list.textContent = error.message; }
}
$("#pick-media").addEventListener("click", () => { $("#media-dialog").showModal(); showMedia(1); });
$("#close-media").addEventListener("click", () => $("#media-dialog").close());
$("#media-prev").addEventListener("click", () => showMedia(mediaPage - 1));
$("#media-next").addEventListener("click", () => showMedia(mediaPage + 1));

async function extractFrame(video) {
  if (video.readyState < 2 || !video.videoWidth) return toast("Play or seek the clip first.", true);
  if (state.images.length >= 4 || state.imageUploading) return toast("Wait for uploads or remove an image first.", true);
  video.pause();
  const canvas = document.createElement("canvas");
  canvas.width = video.videoWidth; canvas.height = video.videoHeight;
  canvas.getContext("2d").drawImage(video, 0, 0);
  const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
  if (!blob) return toast("Could not read this video frame.", true);
  if (state.output !== "video") await setOutput("video");
  await addImages([new File([blob], `frame-${video.currentTime.toFixed(2)}.png`, {type:"image/png"})]);
  $("#images-section").scrollIntoView({behavior:"smooth", block:"center"});
}
$("#extract-source").addEventListener("click", () => extractFrame(clipPlayer));

async function reuseSettings(job) {
  if (state.imageUploading || state.videoUploading || inputs.uploading || state.sending)
    return toast("Wait until the current request finishes.", true);
  if (!confirm("Replace this draft with the saved prompt, settings and local inputs? Private URLs must be entered again.")) return;
  const p = job.params, still = p.output === "image";
  const ids = p.image_id ? [p.image_id, p.last_image_id].filter(Boolean) : p.image_ids || [];
  resetUploads();
  state.images = ids.map((id, i) => ({id, url:`/api/uploads/${id}`, name:`Source ${i+1}`}));
  inputs.images = !still && !!ids.length;
  inputs.video = p.mode === "video";
  inputs.track = !!(p.audio_id || p.has_audio_url);
  $("#video-kind").value = p.video_id ? "file" : "url";
  $("#track-kind").value = p.audio_id ? "file" : "url";
  $("#image-role").value = p.image_id ? "frames" : ids.length ? "references" : "auto";
  $("#task").value = p.task || "generate";
  if (p.audio_id) {
    inputs.audio = {id:p.audio_id, url:`/api/uploads/${p.audio_id}`};
    $("#track-player").src = inputs.audio.url;
  }
  if (p.video_id) {
    originalClip = {id:p.video_id, url:`/api/uploads/${p.video_id}`, name:"Saved source", mime:p.clip_mime, seconds:p.clip_seconds};
    selectClip(originalClip, originalClip.name);
    $("#video-details").textContent = "Saved clip";
  }
  $("#prompt").value = p.prompt; $("#prompt").dispatchEvent(new Event("input"));
  $("#provider").value = job.provider;
  $("#seed").value = p.seed ?? ""; $("#enhance").value = String(p.prompt_enhancement ?? "");
  location.hash = "create"; navigate();
  const loading = setOutput(still ? "image" : "video", still ? p.mode : "text");
  renderImages();
  await loading;
  if (!Array.from($("#model").options).some(option => option.value === p.model)) {
    $("#model").value = ""; updateGenerate();
    return toast("The saved model is unavailable. Choose another model.", true);
  }
  $("#model").value = p.model; renderOptions();
  for (const [id,value] of [["duration",p.duration],["resolution",p.resolution],["aspect",p.aspect_ratio],["audio",p.audio]]) {
    if (value != null && Array.from($(`#${id}`).options).some(o => o.value === String(value))) $(`#${id}`).value = value;
  }
  updateOptionControls();
  if ((inputs.video && !p.video_id) || p.has_audio_url) toast("Re-enter private reference links before generating.");
  $("#create-form").scrollIntoView({behavior:"smooth"});
}
