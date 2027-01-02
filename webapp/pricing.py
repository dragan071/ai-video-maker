"""Public OpenRouter catalog pricing. Never turn token prices into invented costs."""

from __future__ import annotations

import math
import re


def money(value: float) -> str:
    """Compact USD display for model menus and notices."""
    if value >= 1:
        text = f"{value:.2f}"
    elif value >= 0.01:
        text = f"{value:.3f}"
    else:
        text = f"{value:.4f}"
    return "$" + text.rstrip("0").rstrip(".")


def _amount(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def image_prices(data: dict) -> dict | None:
    """Keep provider routes separate: a lower input rate may not match the cheapest output."""
    routes = []
    for endpoint in data.get("endpoints", []):
        if not isinstance(endpoint, dict):
            continue
        lines = endpoint.get("pricing")
        if not isinstance(lines, list):
            continue
        output = []
        inputs = []
        for line in lines:
            if not isinstance(line, dict) or line.get("unit") != "image":
                continue
            amount = line.get("cost_usd")
            if type(amount) not in (float, int) or not math.isfinite(amount) or amount < 0:
                continue
            if line.get("billable") == "output_image":
                output.append({"usd": amount, "variant": str(line.get("variant") or "")})
            elif line.get("billable") == "input_image":
                inputs.append({"usd": amount, "variant": str(line.get("variant") or "")})
        if output:
            routes.append({"provider": endpoint.get("provider_name") or "Provider",
                           "output": output, "input": inputs})
    if not routes:
        return None
    return {"routes": routes}


def _variant_lines(lines: list[dict], resolution: str) -> tuple[list[dict], bool]:
    """Pick lines that explicitly match a requested resolution; flag fallback guesses."""
    res = resolution.lower()
    matching = [line for line in lines
                if line["variant"].lower() == res
                or line["variant"].lower().endswith("_" + res)
                or line["variant"].lower().startswith(res + "_")]
    if matching:
        return matching, False
    base = [line for line in lines if not line["variant"]]
    if base:
        return base, False
    return lines, True


def image_price(price: dict | None, resolution: str, count: int) -> dict | None:
    if not price:
        return None
    estimates = []
    for route in price["routes"]:
        output, output_ambiguous = _variant_lines(route["output"], resolution)
        base = min(line["usd"] for line in output)
        starting = output_ambiguous or len({line["usd"] for line in output}) > 1
        inputs, input_ambiguous = _variant_lines(route["input"], resolution) if route["input"] else ([], False)
        extra = min((line["usd"] for line in inputs), default=0)
        if count and inputs:
            starting = starting or input_ambiguous or len({line["usd"] for line in inputs}) > 1
        estimates.append((base + extra * count, route["provider"], starting))
    amount, provider, starting = min(estimates)
    return {"usd": round(amount, 6), "provider": provider,
            "starting": len(estimates) > 1 or starting}


def image_base_label(price: dict | None, resolutions: list[str] | None = None) -> str | None:
    if not price:
        return None
    values = []
    for route in price["routes"]:
        output = route["output"]
        if resolutions:
            applicable = []
            for resolution in resolutions:
                lines, _ambiguous = _variant_lines(output, resolution)
                applicable.extend(lines)
            output = applicable or output
        values.extend(line["usd"] for line in output)
    if not values:
        return None
    prefix = "from " if len(set(values)) > 1 or len(price["routes"]) > 1 else ""
    return f"{prefix}{money(min(values))}/image"


def video_base_label(rates: dict | None) -> str | None:
    """Lowest advertised per-second rate across resolutions. Exact cost is estimated separately."""
    if not isinstance(rates, dict):
        return None
    values = []
    for key, raw in rates.items():
        value = _amount(raw)
        if value is None:
            continue
        if key.startswith(("duration_seconds", "cents_per_second_output",
                           "cents_per_second_video_continuation", "video_output_seconds")) \
                and "input_video" not in key:
            if key.startswith("cents_per_second_"):
                value /= 100
            values.append(value)
        elif key.startswith("cents_per_video_output_second"):
            values.append(value / 100)
    if not values:
        return None
    low = min(values)
    if low <= 0:
        return None
    return f"from {money(low)}/s"


_FLUX_RATE = re.compile(r"^cents_per_second_(output|reference)(?:_(low|high))?_([a-z0-9]+)$")


def video_price(rates: dict, *, seconds: int, resolution: str, audio: str,
                image_count: int, video: bool, model_id: str,
                audio_reference: bool = False, task: str = "generate",
                video_seconds: float | None = None) -> dict | None:
    if not isinstance(rates, dict):
        return None
    res = resolution.lower()

    def rate(key):
        return _amount(rates.get(key)) if isinstance(rates, dict) and key in rates else None

    per_second = None
    cents = False
    starting = False
    matched = False

    if model_id == "heygen/heygen-video-1":
        refs = bool(image_count or video or audio_reference)
        key = ("reference_" if refs else "") + f"duration_seconds_{res}"
        per_second = rate(key)
        starting = bool(refs)
        matched = per_second is not None
    elif (continuation := rate(f"cents_per_second_video_continuation_{res}")) is not None \
            and video and task != "generate":
        per_second, cents, matched = continuation, True, True
    elif (value := rate(f"cents_per_video_output_second_{res}")) is not None:
        per_second, cents, matched = value, True, True
    elif (value := rate(f"cents_per_second_output_{res}")) is not None:
        per_second, cents, matched = value, True, True
    elif f"cents_per_second_output_{res}" not in rates and "cents_per_second_output" in rates \
            and not any(k.startswith("cents_per_second_output_") for k in rates):
        per_second = rate("cents_per_second_output")
        cents = per_second is not None
        matched = per_second is not None
    elif any(k.startswith(("cents_per_second_output_", "cents_per_second_reference_")) for k in rates):
        scope = "reference" if (image_count or video or audio_reference) else "output"
        candidates = []
        for key, raw in rates.items():
            match = _FLUX_RATE.match(key)
            if not match or match.group(3) != res:
                continue
            if match.group(1) != scope:
                continue
            value = _amount(raw)
            if value is not None:
                candidates.append(value)
        if not candidates and scope == "reference":
            for key, raw in rates.items():
                match = _FLUX_RATE.match(key)
                if match and match.group(1) == "output" and match.group(3) == res:
                    value = _amount(raw)
                    if value is not None:
                        candidates.append(value)
                        starting = True
        if candidates:
            per_second, cents, matched = min(candidates), True, True
            starting = starting or len(set(candidates)) > 1
    if not matched:
        has_audio_variants = any(k.startswith(("duration_seconds_with_audio",
                                                "duration_seconds_without_audio")) for k in rates)
        if has_audio_variants:
            wanted = "without_audio" if audio == "off" else "with_audio"
            key = f"duration_seconds_{wanted}_{res}"
            if key not in rates and not any(k.startswith(key) for k in rates):
                key = f"duration_seconds_{wanted}"
            per_second = rate(key)
            matched = per_second is not None
        else:
            per_second = rate(f"duration_seconds_{res}")
            if per_second is None and "duration_seconds" in rates \
                    and not any(k.startswith("duration_seconds_") for k in rates):
                per_second = rate("duration_seconds")
            matched = per_second is not None
    if not matched:
        per_second = rate(f"video_output_seconds_{res}")
        if per_second is None and "video_output_seconds" in rates:
            per_second = rate("video_output_seconds")
    if per_second is None:
        return None
    amount = per_second * seconds / (100 if cents else 1)

    image_fee = rate("reference_input_images")
    if image_fee is not None and image_count:
        amount += image_count * image_fee
    cents_fee = rate("cents_per_image_input")
    if cents_fee is not None and image_count:
        amount += image_count * cents_fee / 100
    generic_fee = rate("reference_images")
    if generic_fee is not None and image_count:
        amount += image_count * generic_fee

    if video:
        input_keys = [k for k in rates if k.startswith(("input_video_seconds", "video_input_seconds"))]
        if input_keys:
            starting = True
            # Local clip duration is known; token/credit rates still remain approximate.
            if video_seconds and isinstance(video_seconds, (int, float)) and math.isfinite(video_seconds):
                key = f"input_video_seconds_{res}"
                if key not in rates:
                    key = f"video_input_seconds_{res}"
                if key not in rates:
                    key = "input_video_seconds" if "input_video_seconds" in rates else "video_input_seconds"
                input_rate = rate(key)
                if input_rate is not None and input_rate >= 0:
                    amount += input_rate * max(0.0, float(video_seconds))

    minimum = rate("minimum_cents_per_generation")
    if minimum is not None:
        amount = max(amount, minimum / 100)
    return {"usd": round(amount, 6), "starting": bool(starting)}
