"""FastAPI endpoints for the local-network video studio."""

from __future__ import annotations

import io
import os
import secrets
import socket
import time
import uuid
import warnings
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from webapp.jobs import Worker
from webapp.images import ImageCatalog
from webapp.media import clip_seconds, is_webm, normalize_audio, trim_video, validate_grok_clip, validate_video
from webapp.pricing import image_price, video_price
from webapp.providers import Catalog, ProviderError, Providers
from webapp.storage import DuplicateJob, Store


STATIC = Path(__file__).parent / "static"
MAX_UPLOAD = 20 * 1024 * 1024
MAX_VIDEO = 50 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = 25_000_000
Provider = Literal["openrouter", "grok", "google"]
UploadId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


def local_addresses() -> list[str]:
    addresses = {"localhost", "127.0.0.1", socket.gethostname()}
    try:
        addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            addresses.add(sock.getsockname()[0])
    except OSError:
        pass
    return sorted(addresses)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KeyChange(Body):
    key: str = Field(max_length=4096)


class Submission(Body):
    request_id: UploadId | None = None
    allow_repeat: bool = Field(default=False, strict=True)


class Trim(Body):
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)


class Generation(Submission):
    provider: Provider
    model: str = Field(min_length=1, max_length=150)
    mode: Literal["text", "image", "references", "video"]
    prompt: str = Field(min_length=1, max_length=10000)
    duration: int = Field(ge=1, le=300, strict=True)
    resolution: str = Field(min_length=1, max_length=20)
    aspect_ratio: str = Field(min_length=1, max_length=20)
    audio: Literal["auto", "on", "off"] = "auto"
    image_id: UploadId | None = None
    last_image_id: UploadId | None = None
    audio_id: UploadId | None = None
    audio_url: str | None = Field(default=None, max_length=2000)
    seed: int | None = Field(default=None, ge=0, le=2147483647, strict=True)
    prompt_enhancement: Literal["turbo", "quality", "ultraquality", "disabled"] | None = None
    image_ids: list[UploadId] = Field(default_factory=list, max_length=4)
    video_id: UploadId | None = None
    video_url: str | None = Field(default=None, max_length=2000)
    task: Literal["generate", "edit", "extend"] = "generate"


class ClearLibrary(Body):
    keys: bool = False


class ImageGeneration(Submission):
    provider: Provider
    model: str = Field(min_length=1, max_length=150)
    mode: Literal["text", "image"]
    prompt: str = Field(min_length=1, max_length=10000)
    resolution: str = Field(min_length=1, max_length=20)
    aspect_ratio: str = Field(min_length=1, max_length=20)
    image_ids: list[UploadId] = Field(default_factory=list, max_length=4)


class PriceQuery(Body):
    output: Literal["image", "video"]
    provider: Provider
    model: str = Field(min_length=1, max_length=150)
    resolution: str = Field(min_length=1, max_length=20)
    duration: int = Field(default=8, ge=1, le=300, strict=True)
    audio: Literal["auto", "on", "off"] = "auto"
    task: Literal["generate", "edit", "extend"] = "generate"
    image_count: int = Field(default=0, ge=0, le=4, strict=True)
    video: bool = False
    audio_reference: bool = False
    video_seconds: float | None = Field(default=None, ge=0, le=3600, allow_inf_nan=False)


def save_image(store: Store, user_id: str, content: bytes, *, library_copy=False):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as source:
                if source.format not in ("PNG", "JPEG", "WEBP"):
                    raise ValueError("Choose a PNG, JPEG or WebP image.")
                if source.width * source.height > Image.MAX_IMAGE_PIXELS:
                    raise ValueError("Choose an image smaller than 25 megapixels.")
                source.load()
                image = ImageOps.exif_transpose(source)
                image_id = uuid.uuid4().hex
                filename = image_id + ".png"
                destination = store.root / "uploads" / filename
                # Re-encoding strips EXIF/GPS and guarantees a decodable image.
                image = image.convert("RGBA" if image.has_transparency_data else "RGB")
                image.info.clear()
                original_size = image.size
                image.save(destination, "PNG")
                if library_copy and destination.stat().st_size > MAX_UPLOAD:
                    # Keep the original result intact. Bound the edit copy even for noisy RGBA.
                    scale = (MAX_UPLOAD / (5 * image.width * image.height)) ** 0.5
                    image.thumbnail((max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                                    Image.Resampling.LANCZOS)
                    image.save(destination, "PNG")
                if destination.stat().st_size > MAX_UPLOAD:
                    destination.unlink()
                    raise ValueError("The decoded image is too large. Resize it and try again.")
        store.add_upload(user_id, image_id, filename, "image/png")
        return {"id": image_id, "url": f"/api/uploads/{image_id}",
                "width": image.width, "height": image.height, "resized": image.size != original_size}
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("The image is unreadable or too large. Choose a smaller PNG, JPEG or WebP.") from None


def validate_video_url(value: str):
    if any(char.isspace() for char in value):
        raise ValueError("Enter a public HTTPS video URL without spaces.")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
    except ValueError:
        raise ValueError("Enter a public HTTPS video URL.") from None
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise ValueError("Enter a public HTTPS video URL.")
    host = host.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("Enter a public HTTPS video URL, not a local address.")
    try:
        address = ip_address(host)
    except ValueError:
        return
    if not address.is_global:
        raise ValueError("Enter a public HTTPS video URL, not a private address.")


def save_video(store: Store, user_id: str, content: bytes):
    if len(content) < 12:
        raise ValueError("Choose an MP4 or WebM video.")
    if b"ftyp" in content[:32]:
        extension, mime = ".mp4", "video/mp4"
    elif is_webm(content):
        extension, mime = ".webm", "video/webm"
    else:
        raise ValueError("Choose an MP4 or WebM video.")
    video_id = uuid.uuid4().hex
    filename = video_id + extension
    destination = store.root / "uploads" / filename
    if len(content) > MAX_VIDEO:
        raise ValueError("Choose a video smaller than 50 MB.")
    try:
        destination.write_bytes(content)
        validate_video(destination, webm=extension == ".webm")
        store.add_upload(user_id, video_id, filename, mime)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return {"id": video_id, "url": f"/api/uploads/{video_id}", "kind": "video",
            "mime": mime, "bytes": len(content), "seconds": clip_seconds(destination)}


def save_audio(store, user_id, content):
    audio_id = uuid.uuid4().hex
    destination = store.root / "uploads" / (audio_id + ".mp3")
    try:
        normalize_audio(content, destination)
        store.add_upload(user_id, audio_id, destination.name, "audio/mpeg")
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return {"id": audio_id, "url": f"/api/uploads/{audio_id}", "kind": "audio"}


def create_app(data_dir: Path | None = None, *, start_worker: bool = True,
               providers=None, allowed_hosts: list[str] | None = None) -> FastAPI:
    root = data_dir or Path(os.environ.get(
        "VIDEO_MAKER_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
    store = Store(root)
    # This LAN edition intentionally has one shared workspace and no login.
    with store.db() as db:
        account = db.execute("SELECT id FROM users WHERE username='local'").fetchone()
    local_id = account["id"] if account else store.create_user("local", secrets.token_urlsafe(32))
    csrf = secrets.token_urlsafe(32)
    workspace = {"id": local_id, "username": "Local workspace", "csrf": csrf}
    providers = providers or Providers(os.environ.get("OPENROUTER_API_ORIGIN", "https://openrouter.ai"))
    catalog = Catalog(store.root, providers.origin)
    image_catalog = ImageCatalog(providers.origin, store.root)
    worker = Worker(store, providers)

    @asynccontextmanager
    async def lifespan(_app):
        if start_worker:
            worker.start()
        yield
        if start_worker:
            worker.close()

    app = FastAPI(title="AI Video Maker", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.store = store
    app.state.worker = worker
    app.state.catalog = catalog
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or
                       local_addresses() + os.environ.get("VIDEO_MAKER_HOSTS", "").split(","))

    def secure_headers(response, path: str):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def reject(detail: str, status: int, path: str):
        return secure_headers(JSONResponse({"detail": detail}, status_code=status), path)

    @app.middleware("http")
    async def browser_boundary(request: Request, call_next):
        path = request.url.path
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if ((origin and urlsplit(origin).netloc != request.headers.get("host"))
                    or request.headers.get("x-studio-request") != "1"):
                return reject("Use the studio page to perform this action.", 403, path)
            if not secrets.compare_digest(request.headers.get("x-csrf-token", ""), csrf):
                return reject("Server restarted. Reload the page.", 403, path)
            length = request.headers.get("content-length")
            if path == "/api/uploads/videos":
                limit = MAX_VIDEO
            elif path in ("/api/uploads", "/api/uploads/audio"):
                limit = MAX_UPLOAD
            else:
                limit = 64 * 1024
            if length and (not length.isdigit() or int(length) > limit):
                return reject("The upload or request is too large.", 413, path)
            # JSON requests are bounded even when sent with chunked transfer.
            if path not in ("/api/uploads", "/api/uploads/videos", "/api/uploads/audio"):
                chunks = bytearray()
                async for chunk in request.stream():
                    chunks.extend(chunk)
                    if len(chunks) > limit:
                        return reject("Request is too large.", 413, path)
                request._body = bytes(chunks)
        return secure_headers(await call_next(request), path)

    @app.exception_handler(RequestValidationError)
    async def invalid_body(_request, exc):
        # Pydantic's default error includes the original input, including credentials.
        return JSONResponse({"detail": "Invalid request. Check the fields and limits."}, status_code=422)

    @app.exception_handler(DuplicateJob)
    async def duplicate(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(ProviderError)
    async def provider_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    def current_user(request: Request):
        return workspace

    def owned_job(user, job_id):
        job = store.job(user["id"], job_id)
        if not job:
            raise HTTPException(404, "Video not found.")
        return job

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/me")
    def me(user=Depends(current_user)):
        return {"username": user["username"], "csrf": user["csrf"],
                "keys": store.key_status(user["id"])}

    @app.put("/api/keys/{provider}")
    def key(provider: Provider, body: KeyChange, user=Depends(current_user)):
        store.set_key(user["id"], provider, body.key)
        return {"keys": store.key_status(user["id"])}

    @app.get("/api/models/{provider}")
    def models(provider: Provider, refresh: bool = False, user=Depends(current_user)):
        return catalog.get(provider, refresh)

    @app.get("/api/images/models/{provider}")
    def image_models(provider: Provider, refresh: bool = False, user=Depends(current_user)):
        return image_catalog.get(provider, refresh)

    def price_stale(checked) -> bool:
        return bool(checked) and time.time() - checked > 3600

    @app.post("/api/estimate")
    def estimate(body: PriceQuery, user=Depends(current_user)):
        if body.provider != "openrouter":
            return {"available": False, "checked": None,
                    "reason": "Price unavailable for this provider. Check the provider's dashboard."}
        if body.output == "image":
            catalog_result = image_catalog.get("openrouter")
            model = next((m for m in catalog_result["models"] if m["id"] == body.model), None)
            if not model:
                raise ValueError("Choose a supported image model.")
            checked = model.get("price_checked")
            price = image_price(model.get("price"), body.resolution, body.image_count)
            if not price:
                return {"available": False, "checked": checked,
                        "reason": "Price unavailable for these settings."}
            return {"available": True, **price, "checked": checked,
                    "stale": price_stale(checked), "source": "OpenRouter list rates"}
        catalog_result = catalog.get("openrouter")
        model = next((m for m in catalog_result["models"] if m["id"] == body.model), None)
        if not model:
            raise ValueError("Choose a supported video model.")
        rates = model.get("rates") or {}
        checked = catalog_result.get("checked")
        price = video_price(
            rates, seconds=body.duration, resolution=body.resolution, audio=body.audio,
            image_count=body.image_count, video=body.video, model_id=model["id"],
            audio_reference=body.audio_reference, task=body.task,
            video_seconds=body.video_seconds)
        if not price:
            reason = ("This model uses token-based pricing, so a fixed estimate is not available."
                      if any(str(key).startswith("video_tokens") for key in rates)
                      else "Price unavailable for these settings.")
            return {"available": False, "checked": checked, "reason": reason}
        return {"available": True, **price, "checked": checked,
                "stale": price_stale(checked), "source": "OpenRouter list rates"}

    def check_images(user_id, ids, model):
        total = 0
        limits = model.get("input_limits", {})
        for index, image_id in enumerate(ids, 1):
            upload = store.upload(user_id, image_id)
            if not upload or upload["mime"] != "image/png":
                raise ValueError("Upload the source images again.")
            path = store.root / "uploads" / upload["filename"]
            try:
                total += path.stat().st_size
                with Image.open(path) as image:
                    width, height = image.size
            except OSError:
                raise ValueError("Upload the source images again.") from None
            if min(width, height) < limits.get("min_edge", 0):
                raise ValueError(f"Image {index}: both sides must be at least {limits['min_edge']} pixels.")
            if "max_edge" in limits and max(width, height) > limits["max_edge"]:
                raise ValueError(f"Image {index}: neither side can exceed {limits['max_edge']} pixels.")
            if "max_pixels" in limits and width * height > limits["max_pixels"]:
                raise ValueError(f"Image {index}: maximum {limits['max_pixels']:,} pixels.")
        if total > 32 * 1024 * 1024:
            raise ValueError("Combined image inputs exceed 32 MB after conversion. Resize or remove an image.")

    @app.post("/api/images/jobs", status_code=202)
    def create_image(body: ImageGeneration, user=Depends(current_user)):
        params = body.model_dump()
        params["output"] = "image"
        params["prompt"] = body.prompt.strip()
        if not params["prompt"]:
            raise ValueError("Describe the image or edit.")
        model = image_catalog.validate(params)
        check_images(user["id"], params["image_ids"], model)
        job_id = store.create_job(user["id"], params)
        worker.wakeup.set()
        return store.public_job(store.job(user["id"], job_id))

    @app.post("/api/uploads", status_code=201)
    async def upload(request: Request, user=Depends(current_user)):
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > MAX_UPLOAD:
                raise HTTPException(413, "Choose an image smaller than 20 MB.")
        return await run_in_threadpool(save_image, store, user["id"], bytes(content))

    @app.post("/api/uploads/audio", status_code=201)
    async def upload_audio(request: Request, user=Depends(current_user)):
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > MAX_UPLOAD:
                raise HTTPException(413, "Choose audio up to 20 MB.")
        return await run_in_threadpool(save_audio, store, user["id"], bytes(content))

    @app.post("/api/uploads/videos", status_code=201)
    async def upload_video(request: Request, user=Depends(current_user)):
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > MAX_VIDEO:
                raise HTTPException(413, "Choose a video smaller than 50 MB.")
        return await run_in_threadpool(save_video, store, user["id"], bytes(content))

    @app.get("/api/uploads/{image_id}")
    def image(image_id: str, user=Depends(current_user)):
        upload = store.upload(user["id"], image_id)
        if not upload:
            raise HTTPException(404, "Image not found.")
        return FileResponse(store.root / "uploads" / upload["filename"], media_type=upload["mime"])

    @app.post("/api/uploads/{video_id}/trim", status_code=201)
    def trim(video_id: UploadId, body: Trim, user=Depends(current_user)):
        upload = store.upload(user["id"], video_id)
        if not upload or not upload["mime"].startswith("video/"):
            raise ValueError("Upload a video first.")
        clip = trim_video(store.root / "uploads" / upload["filename"], body.start, body.end, MAX_VIDEO)
        return save_video(store, user["id"], clip)

    @app.post("/api/jobs", status_code=202)
    def generate(body: Generation, user=Depends(current_user)):
        params = body.model_dump()
        params["prompt"] = params["prompt"].strip()
        if not params["prompt"]:
            raise ValueError("Describe the video you want to create.")
        params["image_ids"] = list(dict.fromkeys(params["image_ids"]))
        params["video_url"] = (params.get("video_url") or "").strip() or None
        mode = params["mode"]
        if mode != "image" and body.image_id:
            raise ValueError("Use reference images to combine a picture with video.")
        params["audio_url"] = (body.audio_url or "").strip() or None
        if params["audio_url"]:
            try:
                validate_video_url(params["audio_url"])
            except ValueError:
                raise ValueError("Enter a public HTTPS audio URL.") from None
        if body.audio_id and body.audio_id == body.video_id:
            raise ValueError("Choose separate audio and video files.")
        if mode != "video" and (body.video_id or params["video_url"] or body.task != "generate"):
            raise ValueError("Choose video mode for a video source or editing task.")
        model = catalog.validate(params)
        if mode == "image":
            upload = store.upload(user["id"], params["image_id"]) if params["image_id"] else None
            if not upload or not upload["mime"].startswith("image/"):
                raise ValueError("Upload a source image first.")
            if body.last_image_id:
                check_images(user["id"], [body.image_id, body.last_image_id], model)
            if model.get("automatic_aspect"):
                try:
                    with Image.open(store.root / "uploads" / upload["filename"]) as source:
                        params["preview_aspect"] = f"{source.width}:{source.height}"
                except OSError:
                    raise ValueError("Upload the source image again.") from None
        elif mode == "references":
            if not params["image_ids"]:
                raise ValueError("Upload between 1 and 4 reference images.")
            check_images(user["id"], params["image_ids"], model)
        elif mode == "video":
            check_images(user["id"], params["image_ids"], model)
            if params["video_id"] and params["video_url"]:
                raise ValueError("Choose either an uploaded video or a public video URL.")
            if params["video_url"]:
                validate_video_url(params["video_url"])
            if params["video_id"]:
                upload = store.upload(user["id"], params["video_id"])
                if not upload or not upload["mime"].startswith("video/"):
                    raise ValueError("Upload a reference video first.")
                params["clip_mime"] = upload["mime"]
                params["clip_seconds"] = clip_seconds(store.root / "uploads" / upload["filename"])
                if body.provider == "grok":
                    validate_grok_clip(store.root / "uploads" / upload["filename"], body.task)
                if body.provider == "google":
                    path = store.root / "uploads" / upload["filename"]
                    seconds = params["clip_seconds"]
                    maximum = 3 if body.task == "generate" else 15
                    if path.suffix != ".mp4" or not seconds or seconds > maximum:
                        raise ValueError(f"Use an MP4 up to {maximum} seconds for this Gemini task.")
            elif not params["video_url"]:
                raise ValueError("Upload a video or paste a public HTTPS video URL first.")
        ids = store._upload_ids(params)
        if len(ids) > 1:
            total = 0
            for identifier in ids:
                source = store.upload(user["id"], identifier)
                if not source:
                    raise ValueError("Upload missing media again.")
                try:
                    total += (store.root / "uploads" / source["filename"]).stat().st_size
                except OSError:
                    raise ValueError("A source is missing.") from None
            if total > 70 * 1024 * 1024:
                raise ValueError("Use less than 70 MB of combined media or trim the video.")
        job_id = store.create_job(user["id"], params)
        worker.wakeup.set()
        return store.public_job(store.job(user["id"], job_id))

    @app.post("/api/library/clear")
    def clear_library(body: ClearLibrary, user=Depends(current_user)):
        keys = store.clear_library(user["id"], clear_keys=body.keys)
        return {"ok": True, "keys": keys}

    @app.get("/api/storage")
    def usage(user=Depends(current_user)):
        return store.storage_usage(user["id"])

    @app.post("/api/storage/cleanup")
    def cleanup(user=Depends(current_user)):
        return store.storage_usage(user["id"], cleanup=True)

    @app.get("/api/library")
    def library(page: int = Query(1, ge=1), q: str = Query("", max_length=500),
                media: Literal["all", "video", "image"] = "all",
                status: Literal["all", "completed", "active", "failed"] = "all", user=Depends(current_user)):
        return store.library_page(user["id"], page, q.strip(), media, status)

    @app.get("/api/jobs")
    def jobs(selected: UploadId | None = None, user=Depends(current_user)):
        items = store.list_jobs(user["id"])
        if selected and not any(job["id"] == selected for job in items):
            job = store.job(user["id"], selected)
            if job:
                items.append(job)
        with store.db() as db:
            total = db.execute("SELECT count(*) FROM jobs WHERE user_id=?", (user["id"],)).fetchone()[0]
        return {"jobs": [store.public_job(j) for j in items], "total": total,
                "keys": store.key_status(user["id"])}

    @app.get("/api/jobs/{job_id}")
    def job(job_id: str, user=Depends(current_user)):
        return store.public_job(owned_job(user, job_id))

    @app.post("/api/jobs/{job_id}/resume")
    def resume(job_id: str, user=Depends(current_user)):
        owned_job(user, job_id)
        store.retry(user["id"], job_id)
        worker.wakeup.set()
        return {"ok": True}

    @app.delete("/api/jobs/{job_id}")
    def delete(job_id: str, user=Depends(current_user)):
        owned_job(user, job_id)
        removed = store.delete_job(user["id"], job_id)
        return {"ok": True, "removed_uploads": removed}

    @app.get("/api/jobs/{job_id}/video")
    def video(job_id: str, download: bool = False, user=Depends(current_user)):
        job = owned_job(user, job_id)
        if job["params"].get("output") == "image" or not job["filename"] or job["state"] != "completed":
            raise HTTPException(404, "The video is not ready.")
        path = store.root / "videos" / job["filename"]
        if not path.is_file():
            raise HTTPException(404, "The saved video file is no longer available.")
        return FileResponse(path, media_type="video/mp4",
                            filename=f'{job["provider"]}_{job_id[:8]}.mp4' if download else None)

    def saved_image(user, job_id):
        job = owned_job(user, job_id)
        if job["params"].get("output") != "image" or job["state"] != "completed" or not job["filename"]:
            raise HTTPException(404, "Image not ready.")
        path = store.root / "images" / job["filename"]
        if not path.is_file():
            raise HTTPException(404, "Image no longer available.")
        return path

    @app.get("/api/jobs/{job_id}/image")
    def image_result(job_id: str, download: bool = False, format: Literal["png", "jpeg", "webp"] = "png",
                     user=Depends(current_user)):
        path = saved_image(user, job_id)
        filename = f"image_{job_id[:8]}.{format}"
        if format == "png":
            return FileResponse(path, media_type="image/png", filename=filename if download else None)
        buffer = io.BytesIO()
        with Image.open(path) as image:
            if format == "jpeg":
                rgb = Image.new("RGB", image.size, "white")
                rgb.paste(image, mask=image.getchannel("A") if "A" in image.getbands() else None)
                image = rgb
            image.save(buffer, format.upper(), quality=95)
        return Response(buffer.getvalue(), media_type="image/" + format,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.post("/api/jobs/{job_id}/source", status_code=201)
    def reuse_image(job_id: str, user=Depends(current_user)):
        job = owned_job(user, job_id)
        if job["params"].get("output") != "image":
            if job["state"] != "completed" or not job["filename"]:
                raise HTTPException(404, "Video not ready.")
            path = store.root / "videos" / job["filename"]
            if not path.is_file() or path.stat().st_size > MAX_VIDEO:
                raise ValueError("Choose a saved clip up to 50 MB.")
            return save_video(store, user["id"], path.read_bytes())
        return save_image(store, user["id"], saved_image(user, job_id).read_bytes(), library_copy=True)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
