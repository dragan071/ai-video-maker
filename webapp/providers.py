"""Provider adapters and capability discovery for the LAN application."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import httpx

from google_api import GOOGLE_ASPECT_RATIOS, GOOGLE_VIDEO_MODELS
from grok_api import ASPECT_RATIOS, VIDEO_MODELS, GrokVideoClient
from image_input import encode_image
from webapp.media import validate_video
from webapp.pricing import video_base_label


GROK_ORIGIN = "https://api.grok.com"
GOOGLE_ORIGIN = "https://generativelanguage.googleapis.com"
OPENROUTER_ORIGINS = (
    "https://openrouter.ai", "https://eu.openrouter.ai", "https://us.openrouter.ai"
)
CATALOG_VERSION = 6
# OpenRouter's /videos/models image roles often describe frame_images only.
# These exact model pages also document reference-to-video / subject references.
REFERENCE_MODELS = {
    "heygen/heygen-video-1",
    "meta/muse-video-2", "x-ai/grok-imagine-video", "google/gemini-omni-1.2-flash",
    "alibaba/wan-3.0", "alibaba/happywan", "alibaba/happyhorse-1.0", "alibaba/happyhorse-1.1",
    "bytedance/seedance-2.0", "bytedance/seedance-2.0-mini", "bytedance/seedance-2.0-fast",
    "bytedance/seedance-2.5", "bytedance/seedance-2.5-flash",
}

MIXED_MODELS = {
    "heygen/heygen-video-1", "google/gemini-omni-1.2-flash", "alibaba/happywan",
    "bytedance/seedance-2.0", "bytedance/seedance-2.0-mini", "bytedance/seedance-2.0-fast",
    "bytedance/seedance-2.5", "bytedance/seedance-2.5-flash",
}


def validate_inputs(model, params):
    mode = params["mode"]
    count = len(params.get("image_ids") or [])
    task = params.get("task", "generate")
    if count and mode not in ("references", "video"):
        raise ValueError("Select reference images or a video with references.")
    if count > model.get("max_references", 0):
        raise ValueError("Too many reference images for this model.")
    if mode == "video" and count and task not in model.get("mixed_tasks", []):
        raise ValueError("This model cannot combine images and video for that task.")
    if params.get("last_image_id"):
        if mode != "image" or not model.get("last_frame"):
            raise ValueError("This model cannot use a closing frame with these inputs.")
        if "gemini-omni" in model["id"] and params["duration"] > 10:
            raise ValueError("Gemini accepts up to 10 seconds with two frames.")
    if params.get("audio_id") or params.get("audio_url"):
        if params.get("audio_id") and params.get("audio_url"):
            raise ValueError("Choose one audio source.")
        if (not model.get("audio_reference") or task != "generate" or mode == "image"
                or params.get("audio") == "off"):
            raise ValueError("Use a compatible reference model and enable audio. Frames cannot be combined with a track.")
        if params.get("audio_id") and not model.get("audio_upload"):
            raise ValueError("This model needs a public HTTPS audio URL.")
    if params.get("seed") is not None and not model.get("seed"):
        raise ValueError("Seed is not supported by this model.")
    if params.get("prompt_enhancement") is not None and not model.get("enhancement"):
        raise ValueError("Prompt enhancement is not supported by this model.")
    if params["provider"] == "google" and mode == "video":
        if params.get("video_url"):
            raise ValueError("Direct Gemini requires a local MP4.")
        if task == "extend" and params["duration"] > 10:
            raise ValueError("Gemini can add up to 10 seconds.")
    if params["provider"] == "grok" and (mode == "references" or params.get("last_image_id")):
        if params["resolution"] == "1080p" or (model["id"] == "grok-imagine-video" and params["duration"] > 10):
            raise ValueError("Grok references support up to 720p and legacy Grok up to 10 seconds.")


def image_uri(path):
    data, mime = encode_image(path)
    return f"data:{mime};base64,{data}"


def reference_limit(model_id, inputs):
    for descriptor in inputs if isinstance(inputs, list) else []:
        if not isinstance(descriptor, dict) or descriptor.get("type") != "image":
            continue
        options = descriptor.get("supported_inputs")
        role = options.get("role") if isinstance(options, dict) else None
        roles = role.get("values") if isinstance(role, dict) else None
        if model_id in REFERENCE_MODELS or (isinstance(roles, list) and "reference" in roles):
            limit = descriptor.get("max_items", 4)
            return min(4, limit) if type(limit) is int and limit > 0 else 0
    return 0


class ProviderError(Exception):
    def __init__(self, message: str, terminal: bool = False):
        super().__init__(message)
        self.terminal = terminal


def same_origin(url: str, origin: str) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and not parsed.username and not parsed.password
            and parsed.netloc == urlsplit(origin).netloc)


def request_json(method: str, url: str, key: str = "", provider: str = "",
                 payload: dict | None = None, timeout: int = 60, headers: dict | None = None):
    auth = {"x-goog-api-key": key} if provider == "google" else {"Authorization": f"Bearer {key}"}
    if not key:
        auth = {}
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.request(method, url, json=payload,
                                      headers={**auth, **(headers or {})})
            if response.is_error or response.is_redirect:
                # Keep URLs, signed links and keys out of browser errors/logs.
                detail = ""
                try:
                    error = response.json().get("error", "")
                    detail = error.get("message", "") if isinstance(error, dict) else str(error)
                except (ValueError, AttributeError):
                    pass
                detail = str(detail).replace(key, "[redacted]") if key else str(detail)
                detail = re.sub(r"https?://\S+", "[provider URL]", detail, flags=re.I)[:400]
                raise ProviderError(f"{provider or 'Provider'} API error (HTTP {response.status_code}). {detail}")
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError
            return result
    except httpx.HTTPError:
        raise ProviderError("The provider connection failed. Check the job before submitting again.") from None
    except (ValueError, TypeError):
        raise ProviderError("The provider returned an unreadable response.") from None


class Catalog:
    def __init__(self, root: Path, origin: str):
        self.path = root / "model-catalog.json"
        self.origin = origin
        self.lock = threading.Lock()
        self.cached: list = []
        self.fetched = 0.0
        try:
            saved = json.loads(self.path.read_text())
            if (saved.get("origin") == origin
                    and saved.get("version") == CATALOG_VERSION
                    and isinstance(saved.get("models"), list)
                    and isinstance(saved.get("fetched"), (int, float))):
                self.cached = saved["models"]
                self.fetched = float(saved["fetched"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def get(self, provider: str, refresh: bool = False) -> dict:
        if provider != "openrouter":
            source = VIDEO_MODELS if provider == "grok" else GOOGLE_VIDEO_MODELS
            ratios = ASPECT_RATIOS if provider == "grok" else GOOGLE_ASPECT_RATIOS
            models = [{
                "id": key, "name": value["label"],
                "durations": list(range(1 if provider == "grok" else 3, 16)),
                "resolutions": list(value["resolutions"]),
                "aspects": list(ratios), "modes": ["text", "image"],
                "tasks": ["generate"], "video_upload": False, "audio_always": False,
                "audio": provider == "grok", "automatic_aspect": provider == "grok",
            } for key, value in source.items()]
            for model in models:
                if model["id"] in ("grok-imagine-video", "grok-imagine-video-1.5", "gemini-omni-1.2-flash"):
                    model["modes"].append("references")
                    model.update(max_references=4, last_frame=model["id"] != "grok-imagine-video")
                if model["id"] == "gemini-omni-1.2-flash":
                    model["modes"].append("video")
                    model.update(tasks=["generate", "edit", "extend"], video_upload=True,
                                 mixed_tasks=["generate", "edit", "extend"], audio_always=True)
                if model["id"] == "grok-imagine-video":
                    model["modes"].append("video")
                    model.update(tasks=["edit", "extend"], video_upload=True)
            return {"models": models, "stale": False}
        def response(models, stale):
            decorated = []
            for model in models:
                entry = dict(model)
                label = video_base_label(entry.get("rates"))
                if label:
                    entry["price_label"] = label
                decorated.append(entry)
            return {"models": decorated, "stale": stale, "checked": self.fetched}
        with self.lock:
            if not refresh and self.cached and time.time() - self.fetched < 3600:
                return response(self.cached, False)
            try:
                result = request_json("GET", self.origin + "/api/v1/videos/models")
                raw_models = result.get("data")
                if not isinstance(raw_models, list):
                    raise ProviderError("OpenRouter returned an unreadable model catalog.")
                models = []
                for item in raw_models:
                    if not isinstance(item, dict):
                        continue
                    model_id = item.get("id")
                    if not isinstance(model_id, str) or not model_id:
                        continue
                    raw_required = item.get("required_input_modalities") or []
                    required = ({x for x in raw_required if isinstance(x, str)}
                                if isinstance(raw_required, list) else set())
                    # Audio or unknown required inputs are not supported by this studio.
                    if required - {"text", "image", "video"}:
                        continue
                    raw_frames = item.get("supported_frame_images") or []
                    frames = ([f for f in raw_frames if isinstance(f, str)]
                              if isinstance(raw_frames, list) else [])
                    input_types = set()
                    raw_inputs = item.get("input_modalities")
                    if isinstance(raw_inputs, list):
                        for descriptor in raw_inputs:
                            if (isinstance(descriptor, dict)
                                    and isinstance(descriptor.get("type"), str)):
                                input_types.add(descriptor["type"])
                    if not input_types:
                        input_types |= required
                    max_references = reference_limit(model_id, raw_inputs)
                    has_video = "video" in input_types
                    raw_tasks = item.get("supported_tasks")
                    if raw_tasks is None:
                        tasks = ["generate"]
                    elif isinstance(raw_tasks, list):
                        tasks = list(dict.fromkeys(
                            task for task in raw_tasks
                            if task in ("generate", "edit", "extend")))
                    else:
                        tasks = []
                    if not tasks:
                        continue
                    raw_durations = item.get("supported_durations")
                    durations = (sorted({d for d in raw_durations
                                         if isinstance(d, int) and not isinstance(d, bool) and d > 0})
                                 if isinstance(raw_durations, list) else [])
                    raw_resolutions = item.get("supported_resolutions")
                    resolutions = ([r for r in raw_resolutions if isinstance(r, str)]
                                   if isinstance(raw_resolutions, list) else [])
                    raw_aspects = item.get("supported_aspect_ratios")
                    aspects = ([a for a in raw_aspects if isinstance(a, str)]
                               if isinstance(raw_aspects, list) else [])
                    if not durations or not resolutions or not aspects:
                        continue
                    # Only models exposing generate_audio accept the audio toggle. Some
                    # always-audio models report generate_audio but omit the parameter.
                    raw_outputs = item.get("output_modalities")
                    if isinstance(raw_outputs, list):
                        output_parameters = set()
                        for descriptor in raw_outputs:
                            if (isinstance(descriptor, dict)
                                    and descriptor.get("type") == "video"
                                    and isinstance(descriptor.get("supported_parameters"), dict)):
                                output_parameters.update(descriptor["supported_parameters"])
                        has_audio_toggle = "generate_audio" in output_parameters
                    else:
                        has_audio_toggle = bool(item.get("generate_audio"))
                    modes = []
                    if "generate" in tasks and not (required & {"image", "video"}):
                        modes.append("text")
                    if "first_frame" in frames and "video" not in required and "generate" in tasks:
                        modes.append("image")
                    if max_references and "generate" in tasks and "video" not in required:
                        modes.append("references")
                    if has_video and "image" not in required:
                        modes.append("video")
                    if not modes:
                        continue
                    name = item.get("name")
                    if not isinstance(name, str) or not name:
                        name = model_id
                    audio_always = model_id.startswith("google/gemini-omni-")
                    heygen = model_id == "heygen/heygen-video-1"
                    mixed = model_id in MIXED_MODELS and has_video and max_references and "generate" in tasks
                    track = "audio" in input_types and (heygen or model_id.startswith("bytedance/seedance-2."))
                    models.append({
                        "id": model_id, "name": name,
                        "durations": durations, "resolutions": resolutions,
                        "aspects": aspects, "modes": modes, "tasks": tasks,
                        "max_references": max_references if "references" in modes else 0,
                        "last_frame": "last_frame" in frames and "image" in modes,
                        "mixed_tasks": ["generate"] if mixed else [],
                        "audio_reference": track, "audio_upload": track and heygen,
                        "seed": item.get("seed") is True,
                        "enhancement": heygen and "prompt_enhancement" in (item.get("allowed_passthrough_parameters") or []),
                        "rates": item.get("pricing_skus") or {},
                        "video_upload": has_video and model_id in ("google/gemini-omni-1.2-flash", "google/gemini-omni-1.1-flash"),
                        "audio_always": audio_always or heygen,
                        "audio": bool(has_audio_toggle and not audio_always),
                        "automatic_aspect": model_id.startswith("x-ai/grok"),
                    })
                if not models:
                    raise ProviderError("No compatible video models were returned.")
                self.cached = sorted(models, key=lambda m: m["name"])
                self.fetched = time.time()
                temporary = self.path.with_suffix(".tmp")
                temporary.write_text(json.dumps({
                    "version": CATALOG_VERSION, "origin": self.origin,
                    "fetched": self.fetched, "models": self.cached
                }))
                temporary.replace(self.path)
                return response(self.cached, False)
            except (ProviderError, OSError, TypeError, ValueError, AttributeError):
                if self.cached:
                    return response(self.cached, True)
                raise ProviderError("Could not load OpenRouter models. Check the server's internet connection.") from None

    def validate(self, params: dict):
        models = self.get(params["provider"])["models"]
        model = next((m for m in models if m["id"] == params["model"]), None)
        if model is None:
            raise ValueError("Choose a supported video model.")
        for key, allowed in (
            ("mode", "modes"), ("duration", "durations"),
            ("resolution", "resolutions"), ("aspect_ratio", "aspects")
        ):
            if params[key] not in model[allowed]:
                raise ValueError(f"The selected {key.replace('_', ' ')} is not supported by this model.")
        validate_inputs(model, params)
        if params["provider"] == "google" and params["audio"] == "off":
            raise ValueError("This Google model generates audio automatically.")
        if not model["audio"] and params["audio"] != "auto":
            raise ValueError("This model does not expose an audio toggle. Select Automatic.")
        if params["mode"] == "video":
            task = params.get("task", "generate")
            if task not in (model.get("tasks") or ["generate"]):
                raise ValueError("The selected video task is not supported by this model.")
            if params["provider"] == "grok" and task == "extend" and not 2 <= params["duration"] <= 10:
                raise ValueError("Grok extensions must add 2 to 10 seconds.")
            if ((params["provider"] == "grok" or model["id"].startswith("x-ai/"))
                    and task in ("edit", "extend") and params["audio"] != "auto"):
                raise ValueError("This model manages audio automatically for edit and extend tasks.")
            if params.get("video_id") and not model.get("video_upload"):
                raise ValueError("This model needs a public HTTPS video URL. Local video upload is available with OpenRouter Gemini Omni models.")
        return model


def video_part(data: dict) -> dict:
    steps = data.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict) or step.get("type") != "model_output":
                continue
            content = step.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if isinstance(part, dict) and part.get("type") == "video":
                    return part
    raise ProviderError("Google returned no video. Check the response in Google AI Studio.")


class Providers:
    def __init__(self, origin: str = OPENROUTER_ORIGINS[0]):
        if origin not in OPENROUTER_ORIGINS:
            raise ValueError("OPENROUTER_API_ORIGIN must be an official OpenRouter origin.")
        self.origin = origin

    def submit(self, params: dict, key: str, image: Path | None, job_id: str,
               references: list[Path] | None = None, video: Path | None = None,
               last_image: Path | None = None, audio_file: Path | None = None) -> dict:
        provider = params["provider"]
        mode = params.get("mode", "text")
        if provider == "grok" and mode == "video":
            task = params["task"]
            if task not in ("edit", "extend") or params["model"] != "grok-imagine-video":
                raise ProviderError("Unsupported Grok video operation.")
            source = params.get("video_url")
            if video:
                source = "data:video/mp4;base64," + base64.b64encode(video.read_bytes()).decode("ascii")
            if not source:
                raise ProviderError("Provide a source clip.")
            payload = {"model": params["model"], "prompt": params["prompt"], "video": {"url": source}}
            if task == "extend":
                payload["duration"] = params["duration"]
            endpoint = "extensions" if task == "extend" else "edits"
            result = request_json("POST", f"{GROK_ORIGIN}/v1/videos/{endpoint}", key, provider,
                                  payload, timeout=300)
            if not isinstance(result.get("request_id"), str) or not result["request_id"]:
                raise ProviderError("Grok returned no request ID.")
            return {"id": result["request_id"]}
        if provider == "grok" and (references or last_image):
            payload = {k: params[k] for k in ("model", "prompt", "duration", "resolution", "aspect_ratio")}
            if references:
                payload["reference_images"] = [{"url": image_uri(path)} for path in references]
            if last_image:
                payload["image"] = {"url": image_uri(image)}
                payload["last_frame"] = {"url": image_uri(last_image)}
            if params["audio"] != "auto":
                payload["generate_audio"] = params["audio"] == "on"
            result = request_json("POST", GROK_ORIGIN + "/v1/videos/generations", key, provider,
                                  payload, timeout=300)
            if not isinstance(result.get("request_id"), str) or not result["request_id"]:
                raise ProviderError("Grok returned no request ID.")
            return {"id": result["request_id"]}
        if provider == "grok":
            client = GrokVideoClient(key)
            request_id = client.create_video(
                prompt=params["prompt"], model=params["model"], duration=params["duration"],
                aspect_ratio=params["aspect_ratio"], resolution=params["resolution"],
                generate_audio=params["audio"] != "off", image_path=image,
            )
            return {"id": request_id}
        if provider == "google":
            media = []
            if video:
                media.append({"type": "video", "mime_type": "video/mp4",
                              "data": base64.b64encode(video.read_bytes()).decode("ascii")})
            for path in [image, last_image, *(references or [])]:
                if path:
                    data, mime = encode_image(path)
                    media.append({"type": "image", "data": data, "mime_type": mime})
            inputs = media + [{"type": "text", "text": params["prompt"]}] if media else params["prompt"]
            payload = {
                "model": params["model"], "input": inputs,
                "response_format": {"type": "video", "duration": f'{params["duration"]}s',
                                    "resolution": params["resolution"],
                                    "aspect_ratio": params["aspect_ratio"], "delivery": "uri"},
                "store": True,
            }
            if video or references:
                task = params.get("task", "generate")
                payload["generation_config"] = {"video_config": {
                    "task": "reference_to_video" if task == "generate" else task}}
            result = request_json("POST", GOOGLE_ORIGIN + "/v1beta/interactions", key, provider,
                                  payload, timeout=1200)
            if result.get("status") not in (None, "completed"):
                raise ProviderError("Google did not complete the generation. Check Google AI Studio.")
            part = video_part(result)
            uri = part.get("uri", "")
            if not same_origin(uri, GOOGLE_ORIGIN):
                raise ProviderError("Google returned an unexpected video URI.")
            match = re.search(r"/files/([A-Za-z0-9_-]+)(?::download)?$", urlsplit(uri).path)
            if not match:
                raise ProviderError("Google returned an unsupported file URI.")
            interaction_id = result.get("id")
            if not isinstance(interaction_id, str):
                interaction_id = None
            return {"id": interaction_id, "file_id": match.group(1)}
        payload = {k: params[k] for k in ("model", "prompt", "duration", "resolution", "aspect_ratio")}
        model_id = params["model"]
        if params.get("seed") is not None:
            payload["seed"] = params["seed"]
        if params.get("prompt_enhancement") is not None:
            payload["provider"] = {"options": {"heygen": {"prompt_enhancement": params["prompt_enhancement"]}}}
        xai_model = model_id.startswith("x-ai/")
        gemini_model = model_id.startswith("google/gemini-omni-")
        task = (params.get("task", "generate") or "generate") if mode == "video" else "generate"
        if (params["audio"] != "auto" and not gemini_model
                and not (mode == "video" and xai_model and task in ("edit", "extend"))):
            payload["generate_audio"] = params["audio"] == "on"
        if mode == "image" and image:
            encoded, mime = encode_image(image)
            payload["frame_images"] = [{
                "type": "image_url", "frame_type": "first_frame",
                "image_url": {"url": f"data:{mime};base64,{encoded}"},
            }]
            if last_image:
                payload["frame_images"].append({"type": "image_url", "frame_type": "last_frame",
                                                "image_url": {"url": image_uri(last_image)}})
            if xai_model:
                payload.pop("aspect_ratio")
        elif mode == "references":
            if not references:
                raise ProviderError("No reference images were provided.")
            if xai_model:
                payload.pop("aspect_ratio")
        elif mode == "video":
            source_url = params.get("video_url")
            if video:
                raw = Path(video).read_bytes()
                if len(raw) > 50 * 1024 * 1024:
                    raise ProviderError("The reference video is larger than the 50 MB limit.")
                mime = "video/webm" if Path(video).suffix.lower() == ".webm" else "video/mp4"
                encoded = base64.b64encode(raw).decode("ascii")
                source_url = f"data:{mime};base64,{encoded}"
            elif isinstance(source_url, str):
                try:
                    parsed = urlsplit(source_url)
                    valid_url = (parsed.scheme == "https" and bool(parsed.hostname)
                                 and not parsed.username and not parsed.password)
                except ValueError:
                    valid_url = False
                if not valid_url:
                    raise ProviderError("Enter a public HTTPS video URL.")
            else:
                raise ProviderError("No reference video was provided.")
            payload["input_references"] = [{
                "type": "video_url",
                "video_url": {"url": source_url},
            }]
            # Gemini Omni defaults a lone video reference to editing, so state the task.
            if task != "generate" or gemini_model:
                payload["task"] = task
            if xai_model and task in ("edit", "extend"):
                payload.pop("resolution", None)
                payload.pop("aspect_ratio", None)
                if task == "edit":
                    payload.pop("duration", None)
        if references:
            payload["input_references"] = [
                {"type": "image_url", "image_url": {"url": image_uri(path)}} for path in references
            ] + payload.get("input_references", [])
        audio_url = params.get("audio_url")
        if audio_file:
            audio_url = "data:audio/mpeg;base64," + base64.b64encode(audio_file.read_bytes()).decode("ascii")
        if audio_url:
            payload.setdefault("input_references", []).append({"type": "audio_url", "audio_url": {"url": audio_url}})
        result = request_json("POST", self.origin + "/api/v1/videos", key, provider,
                              payload, timeout=300 if mode in ("references", "video") else 60,
                              headers={"Idempotency-Key": job_id})
        job = result.get("id")
        polling_url = result.get("polling_url")
        if (not isinstance(job, str) or not job or not same_origin(polling_url, self.origin)):
            raise ProviderError("OpenRouter returned an unexpected polling URL. Check the request in OpenRouter.")
        return {"id": job, "polling_url": polling_url, "origin": self.origin}

    def poll(self, provider: str, remote: dict, key: str) -> dict:
        if provider == "grok":
            data = request_json("GET", GROK_ORIGIN + "/v1/videos/" + quote(remote["id"], safe=""),
                                key, provider)
            if data.get("status") == "done":
                video = data.get("video")
                url = video.get("url") if isinstance(video, dict) else None
                if not isinstance(url, str) or not url.strip():
                    raise ProviderError("Grok returned no download URL.")
                return {"ready": True, "url": url}
            status = data.get("status")
        elif provider == "google":
            file_id = quote(remote["file_id"], safe="")
            data = request_json("GET", GOOGLE_ORIGIN + "/v1beta/files/" + file_id, key, provider)
            state = data.get("state")
            status = state.lower() if isinstance(state, str) else ""
            if status == "active":
                return {"ready": True, "url": GOOGLE_ORIGIN +
                        "/download/v1beta/files/" + file_id + ":download?alt=media"}
        else:
            origin = remote["origin"]
            url = remote["polling_url"]
            if origin not in OPENROUTER_ORIGINS or not same_origin(url, origin):
                raise ProviderError("Unexpected OpenRouter polling host.")
            data = request_json("GET", url, key, provider)
            status = data.get("status")
            if status == "completed":
                urls = data.get("unsigned_urls")
                if (not isinstance(urls, list) or not urls or not isinstance(urls[0], str)
                        or not same_origin(urls[0], origin)):
                    raise ProviderError("OpenRouter returned no authenticated download URL.")
                usage = data.get("usage")
                return {"ready": True, "url": urls[0], "origin": origin,
                        "cost": usage.get("cost") if isinstance(usage, dict) else None}
        if status in ("failed", "expired", "cancelled"):
            raise ProviderError(f"The provider marked this job as {status}. Check your provider dashboard.", terminal=True)
        progress = data.get("progress")
        if not isinstance(progress, (int, float)) or not 0 <= progress <= 100:
            progress = None
        return {"ready": False, "progress": progress}

    def download(self, provider: str, result: dict, key: str, target: Path, stop: threading.Event):
        url = result["url"]
        headers = {}
        if provider == "openrouter":
            if not same_origin(url, result["origin"]):
                raise ProviderError("Unexpected OpenRouter download host.")
            headers = {"Authorization": f"Bearer {key}"}
        elif provider == "google":
            if not same_origin(url, GOOGLE_ORIGIN):
                raise ProviderError("Unexpected Google download host.")
            headers = {"x-goog-api-key": key}
        partial = target.with_suffix(".mp4.part")
        try:
            with httpx.Client(timeout=120, follow_redirects=False) as client:
                for _ in range(6):
                    parsed = urlsplit(url)
                    host = parsed.hostname or ""
                    trusted = (
                        host in ("openrouter.ai", "eu.openrouter.ai", "us.openrouter.ai")
                        if provider == "openrouter" else
                        any(host == base or host.endswith("." + base)
                            for base in (("googleapis.com", "googleusercontent.com")
                                         if provider == "google" else
                                         ("x.ai", "grok.com", "xaiusercontent.com")))
                    )
                    if parsed.scheme != "https" or parsed.username or parsed.password or not trusted:
                        raise ProviderError("The provider returned an unexpected download host.")
                    with client.stream("GET", url, headers=headers) as response:
                        if response.is_redirect:
                            if provider == "openrouter":
                                raise ProviderError("Unexpected redirect from the OpenRouter content endpoint.")
                            next_url = urljoin(url, response.headers.get("location", ""))
                            if urlsplit(next_url).netloc != parsed.netloc:
                                headers = {}
                            url = next_url
                            continue
                        if response.is_error:
                            raise ProviderError(f"Download failed (HTTP {response.status_code}). Use Resume to try again.")
                        size = 0
                        prefix = b""
                        with partial.open("wb") as output:
                            for chunk in response.iter_bytes(1024 * 1024):
                                if stop.is_set():
                                    raise InterruptedError
                                size += len(chunk)
                                if size > 1024 * 1024 * 1024:
                                    raise ProviderError("Video exceeds the 1 GB download limit.")
                                if len(prefix) < 64:
                                    prefix += chunk[:64 - len(prefix)]
                                output.write(chunk)
                        if not size or b"ftyp" not in prefix:
                            raise ProviderError("The download was not a valid MP4 container.")
                        try:
                            validate_video(partial)
                        except ValueError as exc:
                            raise ProviderError(str(exc)) from None
                        partial.replace(target)
                        return
                raise ProviderError("Too many redirects while downloading the video.")
        except httpx.HTTPError:
            raise ProviderError("Download connection lost. Use Resume to download the existing video.") from None
        finally:
            partial.unlink(missing_ok=True)
