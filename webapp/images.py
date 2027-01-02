"""Image model discovery, synchronous provider requests and local image outputs."""

import base64
import io
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image, ImageOps

from webapp.pricing import image_base_label, image_prices
from webapp.providers import GOOGLE_ORIGIN, GROK_ORIGIN, ProviderError, request_json


RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"]


def image_model(model_id, name, minimum, maximum, aspects, resolutions):
    modes = []
    if minimum == 0:
        modes.append("text")
    if maximum:
        modes.append("image")
    return {"id": model_id, "name": name, "modes": modes,
            "min_references": minimum, "max_references": min(maximum, 4),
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
    def __init__(self, origin, root: Path | None = None):
        self.origin = origin
        self.lock = threading.Lock()
        self.cached = []
        self.expires = 0
        # Per-model price snapshots keep an old checked time when only some endpoints fail.
        self.prices: dict = {}
        self.price_time = 0.0
        self.price_path = root / "image-prices.json" if root else None
        try:
            saved = json.loads(self.price_path.read_text()) if self.price_path else {}
            if saved.get("origin") == origin and isinstance(saved.get("prices"), dict):
                for model_id, entry in saved["prices"].items():
                    if (isinstance(entry, dict) and isinstance(entry.get("routes"), list)
                            and isinstance(entry.get("checked"), (int, float))):
                        self.prices[model_id] = entry
                times = [entry["checked"] for entry in self.prices.values()]
                self.price_time = max(times, default=0.0)
        except (OSError, ValueError, TypeError):
            pass

    def _decorated(self, models):
        for model in models:
            entry = self.prices.get(model["id"])
            if entry:
                model["price"] = {"routes": entry["routes"]}
                model["price_checked"] = entry["checked"]
                label = image_base_label(model["price"], model.get("resolutions"))
                if label:
                    model["price_label"] = label
        return models

    def _refresh_prices(self, models):
        def load(model):
            model_id = model["id"]
            # IDs are only taken from the catalog and must be safe URL path segments.
            parts = model_id.split("/")
            if len(parts) != 2 or not all(part and part.replace("-", "").replace("_", "").replace(".", "").isalnum()
                                           for part in parts):
                return model_id, None
            try:
                data = request_json("GET", self.origin + "/api/v1/images/models/" +
                                    "/".join(parts) + "/endpoints", timeout=12)
                return model_id, image_prices(data)
            except (ProviderError, TypeError, ValueError):
                return model_id, None

        updated = {}
        checked = 0
        now = time.time()
        with ThreadPoolExecutor(max_workers=8) as pool:
            for future in as_completed([pool.submit(load, model) for model in models]):
                model_id, price = future.result()
                if price:
                    updated[model_id] = {"routes": price["routes"], "checked": now}
                checked += 1
        if updated:
            self.prices.update(updated)
            times = [entry["checked"] for entry in self.prices.values()]
            self.price_time = max(times, default=0.0)
            if self.price_path:
                temporary = self.price_path.with_suffix(".tmp")
                temporary.write_text(json.dumps({"origin": self.origin,
                                                 "checked": self.price_time, "prices": self.prices}))
                temporary.replace(self.price_path)
        return checked

    def _response(self, models, *, stale=False, checked_count=0):
        self._decorated(models)
        return {"models": models, "stale": stale,
                "checked": self.price_time,
                "price_stale": bool(self.price_time) and time.time() - self.price_time > 3600,
                "prices_available": sum(1 for model in models if model.get("price")),
                "prices_requested": checked_count}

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
            refreshed_prices = 0
            if refresh or time.monotonic() >= self.expires:
                try:
                    data = request_json("GET", self.origin + "/api/v1/images/models")
                    models = router_models(data["data"])
                    if not models:
                        raise ValueError
                except (ProviderError, ValueError, KeyError, TypeError, AttributeError):
                    if self.cached:
                        return self._response(self.cached, stale=True)
                    raise ProviderError("Could not load OpenRouter image models.") from None
                self.cached = models
                self.expires = time.monotonic() + 3600
            if refresh:
                refreshed_prices = self._refresh_prices(self.cached)
            return self._response(self.cached, checked_count=refreshed_prices)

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


def _provider_cost(result: dict) -> float | None:
    usage = result.get("usage")
    value = usage.get("cost") if isinstance(usage, dict) else None
    if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value < 1_000_000:
        return None
    return float(value)


def generate_image_result(params, paths, key, origin):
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
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ProviderError("The provider returned unreadable image data.") from None
    return raw, (_provider_cost(result) if provider == "openrouter" else None)


def generate_image(params, paths, key, origin):
    return generate_image_result(params, paths, key, origin)[0]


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
