"""Image model discovery, synchronous provider requests and local image outputs."""

import base64
import io
import threading
import time
from pathlib import Path

from PIL import Image, ImageOps

from webapp.providers import GOOGLE_ORIGIN, GROK_ORIGIN, ProviderError, request_json


RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"]


def image_model(model_id, name, minimum, maximum, aspects, resolutions):
    modes = []
    if minimum == 0:
        modes.append("text")
    if maximum:
        modes.append("image")
    return {"id": model_id, "name": name, "modes": modes,
            "min_references": minimum, "max_references": min(4, maximum),
            "aspects": aspects or ["default"], "resolutions": resolutions or ["default"]}


def router_models(data):
    models = []
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        params = item.get("supported_parameters")
        architecture = item.get("architecture") or {}
        if not isinstance(params, dict) or "text" not in architecture.get("input_modalities", []):
            continue
        refs = params.get("input_references") or {}
        low, high = refs.get("min", 0), refs.get("max", 0)
        if type(low) is not int or type(high) is not int or not 0 <= low <= min(high, 4):
            continue
        def choices(key):
            values = (params.get(key) or {}).get("values", [])
            return [v for v in values if isinstance(v, str) and 0 < len(v) <= 20]
        formats = choices("output_format")
        if formats and not set(formats).intersection({"jpeg", "png", "webp"}):
            continue
        model = image_model(item["id"], item.get("name") or item["id"], low, high,
                            choices("aspect_ratio"), [v for v in choices("resolution") if v != "8K"])
        model["input_limits"] = {name: refs[name] for name in ("min_edge", "max_edge", "max_pixels")
                                 if type(refs.get(name)) is int and refs[name] > 0}
        models.append(model)
    return sorted(models, key=lambda m: m["name"])


class ImageCatalog:
    def __init__(self, origin):
        self.origin = origin
        self.lock = threading.Lock()
        self.cached = []
        self.expires = 0

    def get(self, provider, refresh=False):
        if provider == "google":
            return {"models": [image_model(model, name, 0, 4, RATIOS, ["1K", "2K", "4K"])
                               for model, name in (("gemini-nano-banana-3", "Nano Banana 3"),
                                                   ("gemini-3.1-flash-image", "Gemini 3.1 Flash Image"),
                                                   ("gemini-3-pro-image", "Gemini 3 Pro Image"))]}
        if provider == "grok":
            return {"models": [image_model("grok-imagine-image-2.0", "Grok Imagine Image 2.0",
                                           0, 1, RATIOS, ["1K", "2K"])]}
        with self.lock:
            if refresh or time.monotonic() >= self.expires:
                try:
                    data = request_json("GET", self.origin + "/api/v1/images/models")
                    models = router_models(data["data"])
                    if not models:
                        raise ValueError
                except (ProviderError, ValueError, KeyError, TypeError, AttributeError):
                    if self.cached:
                        return {"models": self.cached, "stale": True}
                    raise ProviderError("Could not load OpenRouter image models.") from None
                self.cached = models
                self.expires = time.monotonic() + 3600
            return {"models": self.cached}

    def validate(self, params):
        models = self.get(params["provider"])["models"]
        model = next((m for m in models if m["id"] == params["model"]), None)
        if not model or params["mode"] not in model["modes"]:
            raise ValueError("Select a compatible image model.")
        count = len(params["image_ids"])
        if (bool(count) != (params["mode"] == "image")
                or not model["min_references"] <= count <= model["max_references"]):
            raise ValueError("Check the number of input images for this model.")
        if params["resolution"] not in model["resolutions"] or params["aspect_ratio"] not in model["aspects"]:
            raise ValueError("Select a supported image resolution and aspect ratio.")
        return model


def generate_image(params, paths, key, origin):
    provider = params["provider"]
    images = [base64.b64encode(path.read_bytes()).decode("ascii") for path in paths]
    options = {k: params[k] for k in ("resolution", "aspect_ratio") if params[k] != "default"}
    model, prompt = params["model"], params["prompt"]
    if provider == "google":
        inputs = [{"type": "text", "text": prompt}]
        inputs.extend({"type": "image", "mime_type": "image/png", "data": img} for img in images)
        result = request_json("POST", GOOGLE_ORIGIN + "/v1beta/interactions", key, provider, {
            "model": model, "input": inputs, "store": False,
            "response_format": {"type": "image", "mime_type": "image/png",
                                "aspect_ratio": options["aspect_ratio"], "image_size": options["resolution"]},
        }, timeout=600, headers={"Api-Revision": "2026-05-20"})
        encoded = next((part.get("data") for step in result.get("steps", [])
                        if step.get("type") == "model_output" for part in step.get("content", [])
                        if part.get("type") == "image" and part.get("data")), None)
    else:
        payload = {"model": model, "prompt": prompt, "response_format": "b64_json", **options}
        if provider == "grok":
            url = GROK_ORIGIN + ("/v1/images/edits" if images else "/v1/images/generations")
            payload["resolution"] = options["resolution"].lower()
            if images:
                payload["image"] = {"type": "image_url", "url": "data:image/png;base64," + images[0]}
        else:
            url = origin + "/api/v1/images"
            if images:
                payload["input_references"] = [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + img}}
                    for img in images]
        result = request_json("POST", url, key, provider, payload, timeout=600)
        encoded = next((item.get("b64_json") for item in result.get("data", []) if item.get("b64_json")), None)
    if not isinstance(encoded, str) or not encoded or len(encoded) > 64 * 1024 * 1024:
        raise ProviderError("No usable image was returned. Check the prompt and provider dashboard.")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ProviderError("The provider returned unreadable image data.") from None


def publish_image(raw: bytes, target: Path):
    partial = target.with_suffix(".png.part")
    try:
        with Image.open(io.BytesIO(raw)) as source:
            if source.format not in ("JPEG", "PNG", "WEBP") or source.width * source.height > 25_000_000:
                raise ProviderError("Unsupported image format or image above 25 megapixels.")
            image = ImageOps.exif_transpose(source).convert("RGBA" if source.has_transparency_data else "RGB")
            image.info.clear()
            image.save(partial, "PNG")
        partial.replace(target)
    except (Image.DecompressionBombError, OSError, ValueError):
        raise ProviderError("Could not validate or save the generated image.") from None
    finally:
        partial.unlink(missing_ok=True)
