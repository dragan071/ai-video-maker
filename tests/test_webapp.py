"""Tests for the local-network web studio (no real provider requests)."""

from __future__ import annotations

import base64
import io
import json
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from webapp.providers import Catalog, ProviderError, Providers
from webapp.images import ImageCatalog, generate_image, router_models
from webapp.pricing import image_base_label, image_price, image_prices, video_base_label, video_price
from webapp.media import validate_grok_clip
from webapp.server import create_app
from webapp.storage import Store


def video_fixture(fmt):
    options = (["-c:v", "mpeg4", "-movflags", "frag_keyframe+empty_moov"]
               if fmt == "mp4" else ["-c:v", "libvpx"])
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:d=0.2",
        *options, "-f", fmt, "pipe:1"])


MP4 = video_fixture("mp4")
WEBM = video_fixture("webm")


def catalog_payload():
    return {"data": [
        {
            "id": "x-ai/grok-imagine-video-1.5-lite", "name": "Grok Lite",
            "required_input_modalities": [], "supported_frame_images": ["first_frame"],
            "supported_tasks": None, "supported_durations": [1, 4, 8],
            "supported_resolutions": ["480p", "720p"], "supported_aspect_ratios": ["16:9", "9:16"],
            "generate_audio": True,
        },
        {
            "id": "image/only", "name": "Image Only",
            "required_input_modalities": ["text", "image"], "supported_frame_images": ["first_frame"],
            "supported_tasks": None, "supported_durations": [5],
            "supported_resolutions": ["720p"], "supported_aspect_ratios": ["16:9"],
            "generate_audio": False,
        },
        {
            "id": "video/upscale", "name": "Upscaler",
            "required_input_modalities": ["video"], "supported_frame_images": None,
            "supported_tasks": None, "supported_durations": None,
            "supported_resolutions": None, "supported_aspect_ratios": None,
            "generate_audio": False,
        },
        {
            "id": "edit/only", "name": "Editor",
            "required_input_modalities": ["text"], "supported_frame_images": ["first_frame"],
            "supported_tasks": ["edit"], "supported_durations": [8],
            "supported_resolutions": ["720p"], "supported_aspect_ratios": ["16:9"],
            "generate_audio": True,
        },
        {
            "id": "google/gemini-omni-1.2-flash", "name": "Gemini Omni",
            "required_input_modalities": ["text"],
            "supported_frame_images": ["first_frame", "last_frame"],
            "supported_tasks": ["generate", "edit", "extend"],
            "supported_durations": [3, 5, 8], "supported_resolutions": ["720p"],
            "supported_aspect_ratios": ["16:9"], "generate_audio": True,
            "input_modalities": [{"type": "text"}, {"type": "image"}, {"type": "video"}],
        },
        {
            "id": "meta/muse-video-2", "name": "Muse Video",
            "required_input_modalities": ["text"], "supported_frame_images": [],
            "supported_tasks": ["generate", "edit", "extend"],
            "supported_durations": [4, 6], "supported_resolutions": ["720p"],
            "supported_aspect_ratios": ["16:9"], "generate_audio": True,
            "input_modalities": [{"type": "text"}, {"type": "image"}, {"type": "video"}],
            "output_modalities": [{
                "type": "video",
                "supported_parameters": {"task": {"type": "enum"}, "duration": {"type": "enum"}},
            }],
        },
        {
            "id": "x-ai/grok-imagine-video", "name": "Grok Video",
            "required_input_modalities": ["text"], "supported_frame_images": ["first_frame"],
            "supported_tasks": ["generate", "edit", "extend"],
            "supported_durations": [1, 4], "supported_resolutions": ["720p"],
            "supported_aspect_ratios": ["16:9"], "generate_audio": True,
            "input_modalities": [
                {"type": "text"}, {"type": "image"},
                {"type": "video", "supported_inputs": {"role": {"values": ["reference"]}}},
            ],
            "output_modalities": [{
                "type": "video",
                "supported_parameters": {"task": {"type": "enum"},
                                         "generate_audio": {"type": "boolean"}},
            }],
        },
    ]}


class FakeProviders:
    origin = "https://openrouter.ai"

    def __init__(self):
        self.submits = 0
        self.downloads = 0
        self.fail_download = False
        self.fail_terminal = False
        self.last_submit = None
        self.poll_result = {"ready": True, "url": "https://openrouter.ai/api/v1/videos/x/content",
                            "origin": self.origin, "cost": 0.25}

    def submit(self, params, key, image, job_id, references=None, video=None):
        self.submits += 1
        self.last_submit = {"params": params, "image": image,
                            "references": list(references or []), "video": video}
        return {"id": "job-1", "polling_url": self.origin + "/api/v1/videos/job-1",
                "origin": self.origin}

    def poll(self, provider, remote, key):
        if self.fail_terminal:
            raise ProviderError("The provider marked this job as failed.", terminal=True)
        return self.poll_result

    def download(self, provider, result, key, target, stop):
        self.downloads += 1
        if self.fail_download:
            self.fail_download = False
            raise ProviderError("Download failed (HTTP 503). Use Resume to try again.")
        target.write_bytes(MP4)
        return target


def make_image(fmt="PNG"):
    buffer = io.BytesIO()
    image = Image.new("RGB", (40, 30), (40, 120, 200))
    if fmt == "JPEG":
        exif = Image.Exif()
        exif[0x010E] = "private location"
        image.save(buffer, fmt, exif=exif)
    else:
        image.save(buffer, fmt)
    return buffer.getvalue()


class WebStudioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.providers = FakeProviders()
        self.app = create_app(Path(self.temp.name), start_worker=False,
                              providers=self.providers, allowed_hosts=["testserver"])
        self.client = TestClient(self.app, base_url="http://testserver")
        self.identity = self.client.get("/api/me").json()
        self.headers = {"X-Studio-Request": "1", "X-CSRF-Token": self.identity["csrf"]}
        self.store = self.app.state.store
        with self.store.db() as db:
            self.user_id = db.execute("SELECT id FROM users WHERE username='local'").fetchone()["id"]

    def api(self, method, path, **kwargs):
        headers = {**self.headers, **kwargs.pop("headers", {})}
        return self.client.request(method, path, headers=headers, **kwargs)

    def add_key(self, provider="openrouter", key="sk-or-secret-value"):
        response = self.api("PUT", f"/api/keys/{provider}", json={"key": key})
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def create_job(self, key="sk-or-secret-value", **overrides):
        self.add_key(key=key)
        response = self.api("POST", "/api/jobs", json={
            "provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
            "mode": "text", "prompt": "A calm lake at sunrise", "duration": 8,
            "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto",
            **overrides,
        })
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def test_image_generation_download_edit_and_cleanup(self):
        self.add_key("google", "google-test")
        params = {"provider": "google", "model": "gemini-nano-banana-3", "mode": "text",
                  "prompt": "Sunrise", "resolution": "1K", "aspect_ratio": "9:16"}
        response = self.api("POST", "/api/images/jobs", json=params)
        self.assertEqual(response.status_code, 202, response.text)
        job_id = response.json()["id"]
        result = {"steps": [{"type": "model_output", "content": [
            {"type": "image", "data": base64.b64encode(make_image("JPEG")).decode()}]}]}
        with patch("webapp.images.request_json", return_value=result) as request:
            self.app.state.worker.process(self.store.claim())
        payload = request.call_args.args[4]
        self.assertEqual(payload["response_format"]["image_size"], "1K")
        self.assertEqual(payload["input"][0]["text"], "Sunrise")
        url = f"/api/jobs/{job_id}"
        done = self.client.get(url).json()
        self.assertTrue(done["has_image"])
        self.assertFalse(done["has_video"])
        self.assertEqual(self.store.job(self.user_id, job_id)["secret"], "")
        self.assertEqual(self.client.get(url + "/video").status_code, 404)
        for fmt in ("png", "jpeg", "webp"):
            response = self.client.get(url + "/image?download=true&format=" + fmt)
            self.assertEqual(response.headers["content-type"], "image/" + fmt)
            with Image.open(io.BytesIO(response.content)) as img:
                self.assertEqual(img.format, fmt.upper())
                self.assertFalse(img.getexif())
        source = self.api("POST", url + "/source").json()
        with patch("webapp.server.MAX_UPLOAD", 90):
            resized = self.api("POST", url + "/source").json()
        self.assertTrue(resized["resized"])
        self.assertLess(resized["width"], source["width"])
        edit = {**params, "mode": "image", "image_ids": [source["id"]]}
        self.assertEqual(self.api("POST", "/api/images/jobs", json=edit).status_code, 202)
        self.api("DELETE", url)
        self.assertFalse((self.store.root / "images" / (job_id + ".png")).exists())
        with patch("webapp.images.request_json", return_value=result) as request:
            self.app.state.worker.process(self.store.claim())
        self.assertEqual(request.call_args.args[4]["input"][1]["mime_type"], "image/png")
        self.store.clear_library(self.user_id)
        self.assertFalse(list((self.store.root / "images").iterdir()))

    def test_image_restart_reconciles_png_without_resubmission(self):
        self.add_key("google", "test-only")
        params = {"provider": "google", "model": "gemini-nano-banana-3", "mode": "text",
                  "prompt": "A lake", "resolution": "1K", "aspect_ratio": "1:1"}
        saved, interrupted = [self.api("POST", "/api/images/jobs", json={**params, "prompt": prompt}).json()["id"]
                              for prompt in ("A lake", "Another lake")]
        self.store.update_job(saved, state="downloading")
        self.store.update_job(interrupted, state="submitting")
        (self.store.root / "images" / (saved + ".png")).write_bytes(make_image())
        self.store.recover()
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.client.get(f"/api/jobs/{saved}").json()["has_image"])
        self.assertEqual(self.store.job(self.user_id, interrupted)["state"], "interrupted")
        self.assertEqual(self.store.job(self.user_id, interrupted)["secret"], "")

    def test_image_input_validation_and_invalid_output(self):
        self.add_key("grok", "test-only")
        data = {"provider": "grok", "model": "grok-imagine-image-2.0", "mode": "text",
                "prompt": "Test", "resolution": "1K", "aspect_ratio": "1:1"}
        for override in [{"mode": "image"}, {"model": "unknown"}, {"prompt": "  "},
                         {"image_ids": ["a"*32]}, {"mode": "image", "image_ids": ["a"*32]},
                         {"aspect_ratio": "7:8"}, {"resolution": "8K"}]:
            self.assertEqual(self.api("POST", "/api/images/jobs", json={**data, **override}).status_code, 400)
        job_id = self.api("POST", "/api/images/jobs", json=data).json()["id"]
        with patch("webapp.images.request_json", return_value={"data": [{"b64_json": "YWJj"}]}) as req:
            self.app.state.worker.process(self.store.claim())
        self.assertTrue(req.call_args.args[1].endswith("/images/generations"))
        self.assertFalse(self.store.job(self.user_id, job_id)["secret"])
        self.assertEqual(self.client.get(f"/api/jobs/{job_id}/image").status_code, 404)
        self.assertFalse(list((self.store.root / "images").iterdir()))

    def test_image_models_and_edit_payloads(self):
        model = {"id": "vendor/edit", "architecture": {"input_modalities": ["text", "image"]},
                 "supported_parameters": {"input_references": {"min": 1, "max": 7}}}
        parsed = router_models([model])[0]
        self.assertEqual(parsed["modes"], ["image"])
        self.assertEqual(parsed["max_references"], 4)
        path = self.store.root / "test.png"
        path.write_bytes(make_image())
        data = {"model": "vendor/edit", "mode": "image", "prompt": "Test",
                "aspect_ratio": "1:1", "resolution": "1K"}
        result = {"data": [{"b64_json": base64.b64encode(make_image()).decode()}]}
        for provider in ("openrouter", "grok"):
            with patch("webapp.images.request_json", return_value=result) as request:
                self.assertEqual(generate_image({**data, "provider": provider},
                                 [path, path] if provider == "openrouter" else [path],
                                 "test", self.providers.origin), make_image())
            payload = request.call_args.args[4]
            if provider == "openrouter":
                self.assertEqual(len(payload["input_references"]), 2)
                self.assertEqual(payload["response_format"], "b64_json")
            else:
                self.assertTrue(request.call_args.args[1].endswith("/images/edits"))
                self.assertTrue(payload["image"]["url"].startswith("data:image/png;base64,"))

    def test_grok_local_video_edit_and_extension(self):
        self.add_key("grok", "test-only")
        upload = self.api("POST", "/api/uploads/videos", content=MP4).json()
        params = {"provider": "grok", "model": "grok-imagine-video", "mode": "video",
                  "prompt": "Pan right", "duration": 6, "resolution": "720p",
                  "aspect_ratio": "16:9", "task": "edit", "video_id": upload["id"]}
        # Fixture uses MPEG-4 Part 2, not H.264/HEVC/AV1.
        self.assertEqual(self.api("POST", "/api/jobs", json=params).status_code, 400)
        path = self.store.root / "uploads" / (upload["id"] + ".mp4")
        for task, endpoint in (("edit", "edits"), ("extend", "extensions")):
            params["task"] = task
            with patch("webapp.media.subprocess.check_output", return_value=b'{"format":{"duration":"3"},"streams":[{"codec_name":"h264"}]}'):
                self.assertEqual(self.api("POST", "/api/jobs", json=params).status_code, 202)
            with patch("webapp.providers.request_json", return_value={"request_id": "abc"}) as request:
                self.assertEqual(Providers().submit(params, "test", None, "job", video=path), {"id": "abc"})
            self.assertTrue(request.call_args.args[1].endswith("/videos/" + endpoint))
            payload = request.call_args.args[4]
            self.assertTrue(payload["video"]["url"].startswith("data:video/mp4;base64,"))
            self.assertEqual("duration" in payload, task == "extend")
            self.assertNotIn("aspect_ratio", payload)
        with patch("webapp.media.subprocess.check_output", return_value=b'{"format":{"duration":"20"},"streams":[{"codec_name":"h264"}]}'):
            with self.assertRaises(ValueError):
                validate_grok_clip(path, "extend")

    def test_home_and_me_need_no_login(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Bring your next scene to life.", page.text)
        self.assertNotIn("login-form", page.text)
        self.assertIn("default-src 'self'", page.headers["content-security-policy"])
        self.assertEqual(page.headers["x-content-type-options"], "nosniff")
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        me = self.client.get("/api/me")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["username"], "Local workspace")
        self.assertEqual(me.json()["keys"], {"openrouter": False, "grok": False, "google": False})
        self.assertTrue(me.json()["csrf"])
        self.assertEqual(self.client.post("/api/login", json={}).status_code, 403)
        self.assertEqual(self.api("POST", "/api/login", json={}).status_code, 404)

    def test_mutations_require_studio_headers(self):
        self.assertEqual(self.client.put("/api/keys/openrouter", json={"key": "x"}).status_code, 403)
        self.assertEqual(self.client.put("/api/keys/openrouter", json={"key": "x"},
                                         headers={"X-Studio-Request": "1"}).status_code, 403)
        self.assertEqual(self.client.put("/api/keys/openrouter", json={"key": "x"},
                                         headers={**self.headers, "Origin": "http://evil.example"}).status_code, 403)
        self.assertEqual(self.api("PUT", "/api/keys/openrouter", json={"key": "ok"}).status_code, 200)
        self.assertEqual(self.api("PUT", "/api/keys/openrouter", json={"unexpected": 1}).status_code, 422)
        self.assertEqual(self.api("PUT", "/api/keys/openrouter", json={"key": "x" * 70000}).status_code, 413)

    def test_untrusted_host_is_rejected(self):
        response = self.client.get("/health", headers={"Host": "evil.example"})
        self.assertEqual(response.status_code, 400)

    def test_key_is_encrypted_and_never_returned(self):
        secret = "sk-or-very-private-123"
        response = self.add_key(key=secret)
        self.assertEqual(response.json(), {"keys": {"openrouter": True, "grok": False, "google": False}})
        self.assertNotIn(secret, response.text)
        me = self.client.get("/api/me")
        self.assertNotIn(secret, me.text)
        connection = sqlite3.connect(self.store.path)
        try:
            stored = connection.execute(
                "SELECT secret FROM credentials WHERE provider='openrouter'").fetchone()[0]
        finally:
            connection.close()
        self.assertNotEqual(stored, secret)
        self.assertNotIn(secret, stored)
        self.assertEqual(self.store.get_key(self.user_id, "openrouter"), secret)
        # The server's secret key is needed to decrypt; file permissions are private.
        self.assertEqual((self.store.root / "secret.key").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.store.path).stat().st_mode & 0o777, 0o600)
        removed = self.api("PUT", "/api/keys/openrouter", json={"key": "   "})
        self.assertFalse(removed.json()["keys"]["openrouter"])
        self.assertEqual(self.store.get_key(self.user_id, "openrouter"), "")

    def test_upload_reencodes_and_strips_metadata(self):
        response = self.api("POST", "/api/uploads", content=make_image("JPEG"),
                            headers={"Content-Type": "image/jpeg"})
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()
        self.assertEqual((data["width"], data["height"]), (40, 30))
        self.assertEqual(len(data["id"]), 32)
        image = self.client.get(data["url"])
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.headers["content-type"], "image/png")
        with Image.open(io.BytesIO(image.content)) as saved:
            self.assertEqual(saved.format, "PNG")
            self.assertNotIn("exif", saved.info)
            self.assertEqual(saved.size, (40, 30))
        self.assertEqual(self.api("POST", "/api/uploads", content=b"not an image",
                                  headers={"Content-Type": "image/png"}).status_code, 400)
        gif = io.BytesIO()
        Image.new("RGB", (5, 5)).save(gif, "GIF")
        self.assertEqual(self.api("POST", "/api/uploads", content=gif.getvalue(),
                                  headers={"Content-Type": "image/gif"}).status_code, 400)
        self.assertEqual(self.client.get("/api/uploads/" + "0" * 32).status_code, 404)

    def test_models_catalog_filtering_and_validation(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            response = self.client.get("/api/models/openrouter")
        self.assertEqual(response.status_code, 200, response.text)
        models = {model["id"]: model for model in response.json()["models"]}
        self.assertEqual(set(models), {
            "x-ai/grok-imagine-video-1.5-lite", "image/only", "google/gemini-omni-1.2-flash",
            "meta/muse-video-2", "x-ai/grok-imagine-video"})
        self.assertEqual(models["x-ai/grok-imagine-video-1.5-lite"]["modes"], ["text", "image"])
        self.assertEqual(models["image/only"]["modes"], ["image"])
        self.assertEqual(models["google/gemini-omni-1.2-flash"]["modes"],
                         ["text", "image", "references", "video"])
        self.assertTrue(models["google/gemini-omni-1.2-flash"]["video_upload"])
        self.assertTrue(models["google/gemini-omni-1.2-flash"]["audio_always"])
        self.assertEqual(models["meta/muse-video-2"]["modes"], ["text", "references", "video"])
        self.assertFalse(models["meta/muse-video-2"]["video_upload"])
        # Muse reports generate_audio but has no toggle parameter; Grok has one.
        self.assertFalse(models["meta/muse-video-2"]["audio"])
        self.assertTrue(models["x-ai/grok-imagine-video"]["audio"])
        self.assertTrue(models["x-ai/grok-imagine-video"]["automatic_aspect"])
        self.assertTrue(response.json()["stale"] is False)
        # Cached catalog is used without network access.
        with patch("webapp.providers.request_json", side_effect=AssertionError("network used")):
            cached = self.client.get("/api/models/openrouter")
        self.assertEqual(len(cached.json()["models"]), 5)
        # Static provider catalogs.
        grok = self.client.get("/api/models/grok").json()["models"]
        self.assertIn("grok-imagine-video-1.5-lite", {model["id"] for model in grok})
        google = self.client.get("/api/models/google").json()["models"]
        self.assertEqual(google[0]["id"], "gemini-omni-1.2-flash")
        self.assertFalse(google[0]["audio"])
        # Reject bad provider/model/options and missing key.
        self.assertEqual(self.client.get("/api/models/other").status_code, 422)
        base = {"provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                "mode": "text", "prompt": "Scene", "duration": 8, "resolution": "720p",
                "aspect_ratio": "16:9", "audio": "auto"}
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            self.assertEqual(self.api("POST", "/api/jobs", json=base).status_code, 400)
            self.add_key()
            for changes in (
                {"model": "missing/model"}, {"duration": 9}, {"resolution": "1080p"},
                {"aspect_ratio": "1:1"}, {"mode": "image"}, {"prompt": "   "},
                {"model": "image/only"}, {"model": "image/only", "mode": "image", "audio": "on"},
                {"provider": "google", "model": "gemini-omni-1.2-flash", "audio": "off"},
                {"provider": "openrouter", "model": "meta/muse-video-2",
                 "mode": "text", "duration": 4, "audio": "on"},
            ):
                payload = {**base, **changes}
                with self.subTest(changes=changes):
                    self.assertEqual(self.api("POST", "/api/jobs", json=payload).status_code, 400)
            self.assertEqual(self.api("POST", "/api/jobs", json=base).status_code, 202)

    def test_image_generation_requires_upload(self):
        self.add_key()
        payload = {"provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                   "mode": "image", "prompt": "Move gently", "duration": 8,
                   "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto"}
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            self.assertEqual(self.api("POST", "/api/jobs", json=payload).status_code, 400)
            upload = self.api("POST", "/api/uploads", content=make_image(),
                              headers={"Content-Type": "image/png"}).json()
            payload["image_id"] = upload["id"]
            response = self.api("POST", "/api/jobs", json=payload)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["params"]["preview_aspect"],
                             f'{upload["width"]}:{upload["height"]}')
            payload["image_id"] = "f" * 32
            self.assertEqual(self.api("POST", "/api/jobs", json=payload).status_code, 400)

    def test_job_lifecycle_download_and_delete(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            created = self.create_job()
            self.assertEqual(created["state"], "queued")
            self.assertFalse(created["has_video"])
            for forbidden in ("secret", "remote"):
                self.assertNotIn(forbidden, created)
            job = self.store.job(self.user_id, created["id"])
            self.app.state.worker.process(job)
            done = self.client.get(f"/api/jobs/{created['id']}").json()
            self.assertEqual(done["state"], "completed")
            self.assertEqual(done["progress"], 100)
            self.assertEqual(done["cost"], 0.25)
            self.assertTrue(done["has_video"])
            stored = self.store.job(self.user_id, created["id"])
            self.assertEqual(stored["secret"], "")
            self.assertEqual(self.providers.submits, 1)
            video = self.client.get(f"/api/jobs/{created['id']}/video")
            self.assertEqual(video.status_code, 200)
            self.assertEqual(video.headers["content-type"], "video/mp4")
            self.assertEqual(video.content, MP4)
            download = self.client.get(f"/api/jobs/{created['id']}/video?download=true")
            self.assertIn("attachment", download.headers["content-disposition"])
            self.assertTrue(download.headers["content-disposition"].endswith('.mp4"'))
            self.assertEqual(len(self.client.get("/api/jobs").json()["jobs"]), 1)
            self.assertEqual(self.api("DELETE", f"/api/jobs/{created['id']}").status_code, 200)
            self.assertEqual(self.client.get(f"/api/jobs/{created['id']}").status_code, 404)
            self.assertEqual(list((self.store.root / "videos").glob("*.mp4")), [])
            self.assertEqual(self.api("POST", f"/api/jobs/{created['id']}/resume").status_code, 404)

    def test_secrets_never_return_in_validation_or_job_views(self):
        token = "private-test-token"
        response = self.api("PUT", "/api/keys/grok", json={"key": token * 300})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(token, response.text)
        self.add_key("grok")
        url = "https://example.com/clip.mp4?signature=" + token
        payload = dict(provider="grok", model="grok-imagine-video", mode="video", prompt="Test",
                       task="edit", video_url=url, duration=4, resolution="720p", aspect_ratio="16:9")
        response = self.api("POST", "/api/jobs", json=payload)
        self.assertEqual(response.status_code, 202)
        self.assertNotIn(token, response.text)
        job_id = response.json()["id"]
        for endpoint in ("/api/jobs", "/api/library", "/api/jobs/" + job_id):
            self.assertNotIn(token, self.client.get(endpoint).text)
        with self.store.db() as db:
            self.assertNotIn(token, db.execute("SELECT params FROM jobs").fetchone()[0])
        self.app.state.worker.process(self.store.claim())
        self.assertEqual(self.providers.last_submit["params"]["video_url"], url)
        self.store.update_job(job_id, message=f"Invalid URL: {url.upper()}")
        self.assertNotIn(token, self.client.get("/api/library").text.lower())

    def test_simultaneous_retries_and_deliberate_repeats(self):
        self.add_key("google")
        params = dict(provider="google", model="gemini-nano-banana-3", mode="text", prompt="Lake",
                      resolution="1K", aspect_ratio="1:1", request_id="a" * 32)
        def send(**changes):
            return self.api("POST", "/api/images/jobs", json={**params, **changes})
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: send(), range(2)))
        self.assertEqual([r.status_code for r in results], [202, 202])
        self.assertEqual(results[0].json()["id"], results[1].json()["id"])
        self.assertEqual(send(prompt="Changed").status_code, 400)
        self.assertEqual(send(request_id="b" * 32).status_code, 409)
        self.assertEqual(send(request_id="b" * 32, allow_repeat=True).status_code, 202)
        self.assertEqual(len(self.store.list_jobs(self.user_id)), 2)

    def test_all_library_pages_and_unicode_search(self):
        with self.store.db() as db:
            db.executemany("""INSERT INTO jobs(id,user_id,provider,params,secret,state,created,updated)
                VALUES(?,?,'google',?,'','completed',?,?)""", [
                (f"{i:032x}", self.user_id, json.dumps({"model":"sample","prompt": "Čamac" if not i else "Test",
                 "output":"image" if not i else "video"}), i, i) for i in range(110)])
        page = self.client.get("/api/library?page=5").json()
        self.assertEqual((page["total"], page["pages"], len(page["jobs"])), (110, 5, 14))
        matches = self.client.get("/api/library?q=čamac&media=image&status=completed").json()
        self.assertEqual(matches["total"], 1)
        selected = self.client.get("/api/jobs?selected=" + "0"*32).json()
        self.assertIn("0"*32, [job["id"] for job in selected["jobs"]])

    def test_image_bounds_and_combined_size(self):
        self.add_key()
        model = {"id": "limit/edit", "architecture": {"input_modalities": ["image", "text"]},
                 "supported_parameters": {"input_references": {"min": 1, "max": 4, "min_edge": 256}}}
        image = self.api("POST", "/api/uploads", content=make_image()).json()
        params = dict(provider="openrouter", model="limit/edit", mode="image", prompt="Lake",
                      resolution="default", aspect_ratio="default", image_ids=[image["id"]])
        with patch("webapp.images.request_json", return_value={"data": [model]}):
            response = self.api("POST", "/api/images/jobs", json=params)
        self.assertEqual(response.status_code, 400)
        self.assertIn("256", response.text)
        self.add_key("google")
        params.update(provider="google", model="gemini-nano-banana-3", resolution="1K",
                      aspect_ratio="1:1", image_ids=[image["id"]]*2)
        path = self.store.root / "uploads" / (image["id"]+".png")
        with path.open("ab") as f:
            f.truncate(17 * 1024 * 1024)
        self.assertIn("32 MB", self.api("POST", "/api/images/jobs", json=params).text)

    def test_storage_cleanup_preserves_linked_and_recent_uploads(self):
        linked, unused, recent = [self.api("POST", "/api/uploads", content=make_image()).json() for _ in range(3)]
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            self.create_job(mode="image", image_id=linked["id"])
        with self.store.db() as db:
            db.execute("UPDATE uploads SET created=0 WHERE id!=?", (recent["id"],))
        self.assertEqual(self.client.get("/api/storage").json()["unused"], 1)
        self.assertEqual(self.api("POST", "/api/storage/cleanup").json()["removed"], 1)
        for image in (linked, recent):
            self.assertEqual(self.client.get(image["url"]).status_code, 200)
        self.assertEqual(self.client.get(unused["url"]).status_code, 404)

    def test_trim_creates_new_mp4_and_keeps_source(self):
        source = self.api("POST", "/api/uploads/videos", content=WEBM).json()
        endpoint = source["url"] + "/trim"
        self.assertEqual(self.api("POST", endpoint, json={"start":2,"end":1}).status_code, 400)
        response = self.api("POST", endpoint, json={"start":0,"end":0.16})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertNotEqual(response.json()["id"], source["id"])
        self.assertEqual(response.json()["mime"], "video/mp4")
        self.assertEqual(self.client.get(source["url"]).content, WEBM)

    def test_active_job_limit(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            for i in range(4):
                self.create_job(prompt=f"Active {i}")
            self.add_key()
            response = self.api("POST", "/api/jobs", json={
                "provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                "mode": "text", "prompt": "Another scene", "duration": 8,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto"})
            self.assertEqual(response.status_code, 400)
            self.assertIn("four active jobs", response.json()["detail"])
            active_id = self.client.get("/api/jobs").json()["jobs"][0]["id"]
            self.assertEqual(self.api("DELETE", f"/api/jobs/{active_id}").status_code, 400)

    def test_resume_after_download_failure_does_not_resubmit(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            created = self.create_job()
            self.providers.fail_download = True
            self.app.state.worker.process(self.store.job(self.user_id, created["id"]))
            failed = self.store.job(self.user_id, created["id"])
            self.assertEqual(failed["state"], "failed")
            self.assertEqual(self.store.decrypt(failed["secret"]), "sk-or-secret-value")
            job_view = self.client.get(f"/api/jobs/{created['id']}").json()
            self.assertTrue(job_view["can_resume"])
            self.assertEqual(self.api("POST", f"/api/jobs/{created['id']}/resume").status_code, 200)
            resumed = self.store.job(self.user_id, created["id"])
            self.assertEqual(resumed["state"], "queued")
            self.app.state.worker.process(resumed)
            done = self.store.job(self.user_id, created["id"])
            self.assertEqual(done["state"], "completed")
            self.assertEqual(self.providers.submits, 1)
            self.assertEqual(self.providers.downloads, 2)

    def test_terminal_provider_failure_cannot_resume(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            created = self.create_job()
            self.providers.fail_terminal = True
            self.app.state.worker.process(self.store.job(self.user_id, created["id"]))
            job_view = self.client.get(f"/api/jobs/{created['id']}").json()
            self.assertEqual(job_view["state"], "failed")
            self.assertFalse(job_view["can_resume"])
            self.assertEqual(self.store.job(self.user_id, created["id"])["secret"], "")
            self.assertEqual(self.api("POST", f"/api/jobs/{created['id']}/resume").status_code, 400)

    def test_deleting_job_removes_unused_upload(self):
        self.add_key()
        payload = {"provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                   "mode": "image", "prompt": "Move gently", "duration": 8,
                   "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto"}
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            upload = self.api("POST", "/api/uploads", content=make_image(),
                              headers={"Content-Type": "image/png"}).json()
            payload["image_id"] = upload["id"]
            first = self.api("POST", "/api/jobs", json=payload).json()
            second = self.api("POST", "/api/jobs", json={**payload, "prompt": "Second"}).json()
        self.store.update_job(first["id"], state="failed", remote={"id": "job-1", "terminal": True})
        self.store.update_job(second["id"], state="failed", remote={"id": "job-1", "terminal": True})
        self.assertEqual(self.api("DELETE", f"/api/jobs/{first['id']}").json()["removed_uploads"], [])
        self.assertEqual(self.client.get(upload["url"]).status_code, 200)
        self.assertEqual(self.api("DELETE", f"/api/jobs/{second['id']}").json()["removed_uploads"], [upload["id"]])
        self.assertEqual(self.client.get(upload["url"]).status_code, 404)
        self.assertEqual(list((self.store.root / "uploads").glob("*.png")), [])

    def test_provider_error_redacts_key(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            created = self.create_job(key="sk-or-super-secret")
            def fail(*args, **kwargs):
                raise ProviderError("Denied for key sk-or-super-secret")
            self.providers.submit = fail
            self.app.state.worker.process(self.store.job(self.user_id, created["id"]))
            message = self.client.get(f"/api/jobs/{created['id']}").json()["message"]
            self.assertNotIn("sk-or-super-secret", message)
            self.assertIn("[redacted]", message)

    def test_clear_during_upload_does_not_remove_inflight_file(self):
        ready, release = threading.Event(), threading.Event()
        original = self.store.add_upload

        def delayed(*args):
            ready.set()
            self.assertTrue(release.wait(5))
            original(*args)

        with patch.object(self.store, "add_upload", delayed), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.api, "POST", "/api/uploads", content=make_image())
            try:
                self.assertTrue(ready.wait(5))
                self.assertEqual(self.api("POST", "/api/library/clear", json={"keys": False}).status_code, 200)
            finally:
                release.set()
            upload = pending.result().json()
        self.assertEqual(self.client.get(upload["url"]).status_code, 200)

    def test_cleanup_between_validation_and_insert(self):
        for clear in (False, True):
            with self.subTest(clear=clear), patch("webapp.providers.request_json", return_value=catalog_payload()):
                upload = self.api("POST", "/api/uploads", content=make_image()).json()
                job = self.create_job(mode="image", image_id=upload["id"])
                self.store.update_job(job["id"], state="failed")
                ready, release = threading.Event(), threading.Event()
                original = self.store.create_job

                def delayed(*args):
                    ready.set()
                    self.assertTrue(release.wait(5))
                    return original(*args)

                with patch.object(self.store, "create_job", delayed), ThreadPoolExecutor(1) as pool:
                    payload = {k: v for k, v in job["params"].items() if k != "preview_aspect"}
                    pending = pool.submit(self.api, "POST", "/api/jobs", json=payload)
                    try:
                        self.assertTrue(ready.wait(5))
                        if clear:
                            self.store.clear_library(self.user_id)
                        else:
                            self.store.delete_job(self.user_id, job["id"])
                    finally:
                        release.set()
                    self.assertEqual(pending.result().status_code, 400)
                self.assertEqual(self.store.list_jobs(self.user_id), [])

    def test_cleanup_retries_failed_unlink_after_restart(self):
        image = self.api("POST", "/api/uploads", content=make_image()).json()
        path = self.store.root / "uploads" / (image["id"] + ".png")
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.store.clear_library(self.user_id)
        self.assertTrue(path.exists())
        restarted = Store(self.store.root)
        restarted.recover()
        self.assertFalse(path.exists())
        with restarted.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending_deletions").fetchone()[0], 0)

    def test_recovery_rejects_corrupt_legacy_download(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            job_id = self.create_job()["id"]
        self.store.update_job(job_id, state="downloading", remote={"id": "saved"})
        (self.store.root / "videos" / f"{job_id}.mp4").write_bytes(MP4[:64])
        self.store.recover()
        self.assertEqual(self.store.job(self.user_id, job_id)["state"], "queued")

    def test_recover_published_file_and_delete_unrecorded_output(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            job_id = self.create_job()["id"]
        self.store.update_job(job_id, state="downloading", remote={"id": "expired"})
        path = self.store.root / "videos" / f"{job_id}.mp4"
        path.write_bytes(MP4)
        self.store.recover()
        job = self.store.job(self.user_id, job_id)
        self.assertEqual((job["state"], job["secret"], job["filename"]), ("completed", "", path.name))
        self.assertIsNone(self.store.claim())
        self.store.update_job(job_id, state="failed", filename=None)
        self.store.delete_job(self.user_id, job_id)
        self.assertFalse(path.exists())

    def test_resume_and_recovery_obey_capacity(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            job_id = self.create_job()["id"]
            self.store.update_job(job_id, state="interrupted", remote={"id": "saved"})
            for i in range(4):
                self.create_job(prompt=f"Queued {i}")
        self.store.recover()
        self.assertEqual(self.store.job(self.user_id, job_id)["state"], "interrupted")
        response = self.api("POST", f"/api/jobs/{job_id}/resume")
        self.assertEqual(response.status_code, 400)
        self.assertIn("four active", response.json()["detail"])
        self.store.update_job(self.store.claim()["id"], state="completed")
        self.assertEqual(self.store.claim()["id"], job_id)

    def test_no_remote_clears_snapshot_and_key_status_syncs(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            job_id = self.create_job()["id"]
        with patch.object(self.providers, "submit", side_effect=ProviderError("Unavailable")):
            self.app.state.worker.process(self.store.claim())
        self.assertEqual(self.store.job(self.user_id, job_id)["secret"], "")
        self.assertTrue(self.client.get("/api/jobs").json()["keys"]["openrouter"])
        self.add_key(key="")
        self.assertFalse(self.client.get("/api/jobs").json()["keys"]["openrouter"])

    def test_explicit_reference_limit(self):
        catalog = catalog_payload()
        model = catalog["data"][0]
        model["input_modalities"] = [{"type": "image", "max_items": 1,
                                      "supported_inputs": {"role": {"values": ["reference"]}}}]
        with patch("webapp.providers.request_json", return_value=catalog):
            self.add_key()
            ids = [self.api("POST", "/api/uploads", content=make_image()).json()["id"] for _ in range(2)]
            data = dict(provider="openrouter", model=model["id"], mode="references", prompt="Lake",
                        duration=4, resolution="720p", aspect_ratio="16:9", audio="auto")
            self.assertEqual(self.api("POST", "/api/jobs", json={**data, "image_ids": ids}).status_code, 400)
            self.assertEqual(self.api("POST", "/api/jobs", json={**data, "image_ids": ids[:1]}).status_code, 202)

    def test_reject_damaged_and_audio_only_uploads(self):
        audio = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "anullsrc=d=0.2", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"])
        for invalid in (MP4[:64], WEBM[:32], audio, video_fixture("matroska")):
            self.assertEqual(self.api("POST", "/api/uploads/videos", content=invalid).status_code, 400)
        self.assertEqual(list((self.store.root / "uploads").iterdir()), [])

    def test_restart_recovery(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            first = self.create_job(prompt="Saved remote")
            second = self.create_job(prompt="Unknown remote")
            third = self.create_job(prompt="Still running")
            fourth = self.create_job(prompt="Paused cleanly")
        self.store.update_job(first["id"], state="running",
                              remote={"id": "job-1", "polling_url": self.providers.origin + "/api/v1/videos/job-1",
                                      "origin": self.providers.origin})
        self.store.update_job(second["id"], state="submitting")
        self.store.update_job(third["id"], state="downloading",
                              remote={"id": "job-1", "polling_url": self.providers.origin + "/api/v1/videos/job-1",
                                      "origin": self.providers.origin})
        self.store.update_job(fourth["id"], state="interrupted",
                              remote={"id": "job-1", "polling_url": self.providers.origin + "/api/v1/videos/job-1",
                                      "origin": self.providers.origin})
        self.store.recover()
        self.assertEqual(self.store.job(self.user_id, first["id"])["state"], "queued")
        self.assertEqual(self.store.job(self.user_id, second["id"])["state"], "interrupted")
        self.assertEqual(self.store.job(self.user_id, second["id"])["secret"], "")
        self.assertIn("Server stopped during submission", self.store.job(self.user_id, second["id"])["message"])
        self.assertEqual(self.store.job(self.user_id, third["id"])["state"], "queued")
        self.assertEqual(self.store.job(self.user_id, fourth["id"])["state"], "queued")
        self.assertFalse(self.client.get(f"/api/jobs/{second['id']}").json()["can_resume"])
        self.assertEqual(self.client.get(f"/api/jobs/{first['id']}").json()["state"], "queued")

    def test_reference_images_and_video_jobs(self):
        self.add_key()
        base = {"provider": "openrouter", "model": "meta/muse-video-2",
                "mode": "references", "prompt": "Use both references", "duration": 4,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto"}
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            first = self.api("POST", "/api/uploads", content=make_image(),
                             headers={"Content-Type": "image/png"}).json()
            second = self.api("POST", "/api/uploads", content=make_image("JPEG"),
                              headers={"Content-Type": "image/jpeg"}).json()
            payload = {**base, "image_ids": [first["id"], second["id"]]}
            response = self.api("POST", "/api/jobs", json=payload)
            self.assertEqual(response.status_code, 202, response.text)
            self.store.update_job(response.json()["id"], state="completed")
            self.assertEqual(self.api("POST", "/api/jobs", json={**payload, "image_ids": []}).status_code, 400)
            self.assertEqual(self.api("POST", "/api/jobs", json={
                **payload, "image_ids": ["f" * 32]}).status_code, 400)
            self.assertEqual(self.api("POST", "/api/jobs", json={
                **payload, "image_ids": [f"{index:032x}" for index in range(1, 6)]}).status_code, 422)
            video_upload = self.api("POST", "/api/uploads/videos", content=MP4,
                                    headers={"Content-Type": "video/mp4"})
            self.assertEqual(video_upload.status_code, 201, video_upload.text)
            video = video_upload.json()
            self.assertEqual(video["kind"], "video")
            self.assertEqual(video["mime"], "video/mp4")
            self.assertEqual(self.client.get(video["url"]).content, MP4)
            self.assertEqual(self.api("POST", "/api/uploads/videos", content=b"not a video",
                                      headers={"Content-Type": "video/mp4"}).status_code, 400)
            webm = self.api("POST", "/api/uploads/videos", content=WEBM,
                            headers={"Content-Type": "video/webm"})
            self.assertEqual(webm.status_code, 201, webm.text)
            self.assertEqual(webm.json()["mime"], "video/webm")
            video_payload = {
                "provider": "openrouter", "model": "google/gemini-omni-1.2-flash",
                "mode": "video", "prompt": "Make it winter", "duration": 5,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto",
                "task": "edit", "video_id": video["id"],
            }
            created = self.api("POST", "/api/jobs", json=video_payload)
            self.assertEqual(created.status_code, 202, created.text)
            self.assertEqual(created.json()["params"]["task"], "edit")
            self.store.update_job(created.json()["id"], state="completed")
            self.assertEqual(self.api("POST", "/api/jobs", json={
                **video_payload, "model": "meta/muse-video-2"}).status_code, 400)
            url_payload = {**video_payload, "model": "meta/muse-video-2", "video_id": None,
                           "duration": 4, "video_url": "https://example.com/source.mp4"}
            self.complete_job(self.api("POST", "/api/jobs", json=url_payload))
            self.assertEqual(self.api("POST", "/api/jobs", json={
                **video_payload, "video_url": "https://example.com/source.mp4"}).status_code, 400)
            for bad in ("http://example.com/v.mp4", "https://user:pass@example.com/v.mp4",
                        "https://127.0.0.1/v.mp4", "https://localhost/v.mp4",
                        "https://example.com/has space.mp4", "not-a-url",
                        "https://[broken/v.mp4"):
                with self.subTest(url=bad):
                    self.assertEqual(self.api("POST", "/api/jobs", json={
                        **url_payload, "video_url": bad}).status_code, 400)
            self.assertEqual(self.api("POST", "/api/jobs", json={
                **video_payload, "video_id": None}).status_code, 400)
            for bad_audio in ("off", "on"):
                self.assertEqual(self.api("POST", "/api/jobs", json={
                    **video_payload, "audio": bad_audio}).status_code, 400)
            xai_payload = {**url_payload, "model": "x-ai/grok-imagine-video",
                           "audio": "on", "task": "edit"}
            self.assertEqual(self.api("POST", "/api/jobs", json=xai_payload).status_code, 400)
            self.complete_job(self.api("POST", "/api/jobs", json={**xai_payload, "audio": "auto"}))
            self.complete_job(self.api("POST", "/api/jobs", json={
                **xai_payload, "audio": "auto", "task": "extend"}))

    def complete_job(self, response):
        self.assertEqual(response.status_code, 202, response.text)
        self.store.update_job(response.json()["id"], state="completed")
        return response.json()

    def test_heygen_mixed_inputs_survive_queue_and_cleanup(self):
        self.add_key()
        models = catalog_payload()
        models["data"].append({
            **models["data"][-1], "id": "heygen/heygen-video-1", "seed": True,
            "supported_tasks": None, "allowed_passthrough_parameters": ["prompt_enhancement"],
            "input_modalities": [{"type": kind} for kind in ("text", "image", "video", "audio")],
            "output_modalities": [], "supported_durations": [5]})
        with patch("webapp.providers.request_json", return_value=models):
            self.client.get("/api/models/openrouter")
        image = self.api("POST", "/api/uploads", content=make_image()).json()
        audio = io.BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setparams((1, 2, 44100, 0, "NONE", ""))
            wav.writeframes(bytes(44100))
        track = self.api("POST", "/api/uploads/audio", content=audio.getvalue())
        self.assertEqual(track.status_code, 201, track.text)
        track = track.json()
        self.assertEqual(self.client.get(track["url"]).headers["content-type"], "audio/mpeg")
        self.assertEqual(self.api("POST", "/api/uploads/audio", content=b"bad").status_code, 400)
        params = dict(provider="openrouter", model="heygen/heygen-video-1", prompt="Motion", mode="video",
                      duration=5, resolution="720p", aspect_ratio="16:9", image_ids=[image["id"]],
                      video_url="https://example.com/clip.mp4?sig=private", audio_id=track["id"],
                      seed=0, prompt_enhancement="ultraquality")
        for override in ({"audio_id": image["id"]}, {"audio_url": "https://example.com/a.mp3"},
                         {"last_image_id": image["id"]}, {"task": "edit"}, {"audio": "off"}):
            self.assertEqual(self.api("POST", "/api/jobs", json={**params, **override}).status_code, 400)
        result = self.api("POST", "/api/jobs", json=params)
        self.assertEqual(result.status_code, 202, result.text)
        self.assertNotIn("sig=private", result.text)
        worker = self.app.state.worker
        with patch.object(worker.providers, "submit", Providers().submit), patch(
                "webapp.providers.request_json", return_value={"id":"abc","polling_url":"https://openrouter.ai/api/v1/videos/abc"}) as req:
            worker.process(self.store.claim())
        payload = req.call_args.args[4]
        self.assertEqual(payload["seed"], 0)
        self.assertEqual(payload["provider"]["options"]["heygen"]["prompt_enhancement"], "ultraquality")
        refs = payload["input_references"]
        self.assertEqual([r["type"] for r in refs], ["image_url", "video_url", "audio_url"])
        self.assertEqual(refs[1]["video_url"]["url"], params["video_url"])
        self.assertTrue(refs[2]["audio_url"]["url"].startswith("data:audio/mpeg;base64,"))
        self.assertNotIn("frame_images", payload)
        self.store.delete_job(self.user_id, result.json()["id"])
        self.assertEqual(self.client.get(track["url"]).status_code, 404)
        self.assertEqual(self.client.get(image["url"]).status_code, 404)

    def test_direct_gemini_combo_and_grok_rejection(self):
        self.add_key("google")
        self.add_key("grok")
        image = self.api("POST", "/api/uploads", content=make_image()).json()
        video = self.api("POST", "/api/uploads/videos", content=MP4).json()
        data = dict(provider="google", model="gemini-omni-1.2-flash", mode="video", prompt="Motion",
                    image_ids=[image["id"]], video_id=video["id"], resolution="720p", aspect_ratio="16:9", duration=5)
        for change in ({"provider":"grok","model":"grok-imagine-video","task":"edit"},
                       {"video_id":None,"video_url":"https://example.com/v.mp4"},
                       {"audio_url":"https://example.com/a.wav"}, {"task":"extend","duration":12}):
            self.assertEqual(self.api("POST","/api/jobs",json={**data,**change}).status_code,400)
        with patch("webapp.server.clip_seconds", return_value=4):
            self.assertEqual(self.api("POST","/api/jobs",json=data).status_code,400)
        response = {"status":"completed","steps":[{"type":"model_output","content":[
            {"type":"video","uri":"https://generativelanguage.googleapis.com/v1beta/files/sample"}]}]}
        for task in ("generate", "edit", "extend"):
            result = self.api("POST", "/api/jobs", json={**data, "task":task})
            self.assertEqual(result.status_code,202,result.text)
            with patch.object(self.providers,"submit",Providers().submit), patch(
                    "webapp.providers.request_json",return_value=response) as req:
                self.app.state.worker.process(self.store.claim())
            payload = req.call_args.args[4]
            self.assertEqual([p["type"] for p in payload["input"]], ["video","image","text"])
            self.assertEqual(payload["generation_config"]["video_config"]["task"],
                             "reference_to_video" if task=="generate" else task)

    def test_openrouter_frames_grok_references_and_audio_privacy(self):
        self.add_key()
        self.add_key("grok")
        models = catalog_payload()
        models["data"].append({**models["data"][-1], "id":"bytedance/seedance-2.0",
                               "input_modalities":[{"type": k} for k in ("text","image","video","audio")]})
        with patch("webapp.providers.request_json", return_value=models):
            self.client.get("/api/models/openrouter")
        first, last = [self.api("POST", "/api/uploads",content=make_image()).json()["id"] for _ in range(2)]
        params = dict(provider="openrouter",model="google/gemini-omni-1.2-flash",prompt="Test",mode="image",
                      duration=5,resolution="720p",aspect_ratio="16:9",image_id=first,last_image_id=last)
        def process(data):
            result = self.api("POST","/api/jobs",json=data)
            self.assertEqual(result.status_code,202,result.text)
            with patch.object(self.providers,"submit",Providers().submit), patch("webapp.providers.request_json",
                    return_value={"request_id":"a","id":"a","polling_url":"https://openrouter.ai/api/v1/videos/a"}) as req:
                self.app.state.worker.process(self.store.claim())
            return req.call_args.args[4]
        frames = process(params)["frame_images"]
        self.assertEqual([f["frame_type"] for f in frames], ["first_frame","last_frame"])
        grok = {**params,"provider":"grok","model":"grok-imagine-video-1.5"}
        self.assertIn("last_frame",process(grok))
        refs = {**grok,"mode":"references","image_id":None,"last_image_id":None,"image_ids":[first,last]}
        self.assertEqual(len(process(refs)["reference_images"]),2)
        audio = "https://example.com/voice.wav?secret=private-signature"
        mixed = process({**refs,"provider":"openrouter","model":"bytedance/seedance-2.0","duration":4,"audio_url":audio})
        self.assertEqual(mixed["input_references"][-1]["audio_url"]["url"],audio)
        self.assertNotIn("private-signature",self.client.get("/api/library").text)
        with self.store.db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE params LIKE '%private-signature%'").fetchone())

    def test_worker_passes_reference_and_video_uploads(self):
        self.add_key()
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            first = self.api("POST", "/api/uploads", content=make_image(),
                             headers={"Content-Type": "image/png"}).json()
            second = self.api("POST", "/api/uploads", content=make_image(),
                              headers={"Content-Type": "image/png"}).json()
            video = self.api("POST", "/api/uploads/videos", content=MP4,
                             headers={"Content-Type": "video/mp4"}).json()
            reference_job = self.api("POST", "/api/jobs", json={
                "provider": "openrouter", "model": "meta/muse-video-2",
                "mode": "references", "prompt": "References", "duration": 4,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto",
                "image_ids": [first["id"], second["id"]]}).json()
            video_job = self.api("POST", "/api/jobs", json={
                "provider": "openrouter", "model": "google/gemini-omni-1.2-flash",
                "mode": "video", "prompt": "Edit video", "duration": 5,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto",
                "task": "edit", "video_id": video["id"]}).json()
        self.app.state.worker.process(self.store.job(self.user_id, reference_job["id"]))
        self.assertEqual(len(self.providers.last_submit["references"]), 2)
        self.assertTrue(all(path.is_file() for path in self.providers.last_submit["references"]))
        self.assertIsNone(self.providers.last_submit["video"])
        self.assertEqual(self.store.job(self.user_id, reference_job["id"])["state"], "completed")
        self.app.state.worker.process(self.store.job(self.user_id, video_job["id"]))
        self.assertTrue(self.providers.last_submit["video"].is_file())
        self.assertEqual(self.providers.last_submit["video"].suffix, ".mp4")
        self.assertEqual(self.store.job(self.user_id, video_job["id"])["state"], "completed")

    def test_deleting_images_and_videos_cleans_shared_uploads(self):
        self.add_key()
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            first = self.api("POST", "/api/uploads", content=make_image(),
                             headers={"Content-Type": "image/png"}).json()
            second = self.api("POST", "/api/uploads", content=make_image(),
                              headers={"Content-Type": "image/png"}).json()
            video = self.api("POST", "/api/uploads/videos", content=MP4,
                             headers={"Content-Type": "video/mp4"}).json()
            payload = {"provider": "openrouter", "model": "meta/muse-video-2",
                       "mode": "references", "prompt": "Shared references", "duration": 4,
                       "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto",
                       "image_ids": [first["id"], second["id"]]}
            job_one = self.api("POST", "/api/jobs", json=payload).json()
            job_two = self.api("POST", "/api/jobs", json={**payload, "prompt": "Second"}).json()
            video_job = self.api("POST", "/api/jobs", json={
                "provider": "openrouter", "model": "google/gemini-omni-1.2-flash",
                "mode": "video", "prompt": "Video", "duration": 5,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto",
                "task": "generate", "video_id": video["id"]}).json()
        for job in (job_one, job_two, video_job):
            self.store.update_job(job["id"], state="failed", remote={"id": "job-1", "terminal": True})
        self.assertEqual(self.api("DELETE", f"/api/jobs/{job_one['id']}").status_code, 200)
        self.assertEqual(self.client.get(first["url"]).status_code, 200)
        self.assertEqual(self.api("DELETE", f"/api/jobs/{job_two['id']}").status_code, 200)
        self.assertEqual(self.client.get(first["url"]).status_code, 404)
        self.assertEqual(self.client.get(second["url"]).status_code, 404)
        self.assertEqual(self.api("DELETE", f"/api/jobs/{video_job['id']}").status_code, 200)
        self.assertEqual(self.client.get(video["url"]).status_code, 404)
        self.assertEqual(list((self.store.root / "uploads").iterdir()), [])

    def test_clear_library_keeps_or_removes_keys(self):
        self.add_key("openrouter", "sk-or-secret")
        self.add_key("grok", "grok-secret")
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            image = self.api("POST", "/api/uploads", content=make_image(),
                             headers={"Content-Type": "image/png"}).json()
            video = self.api("POST", "/api/uploads/videos", content=MP4,
                             headers={"Content-Type": "video/mp4"}).json()
            job = self.api("POST", "/api/jobs", json={
                "provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                "mode": "image", "prompt": "Animate", "duration": 8,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto",
                "image_id": image["id"]}).json()
        self.app.state.worker.process(self.store.job(self.user_id, job["id"]))
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            active = self.api("POST", "/api/jobs", json={
                "provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                "mode": "text", "prompt": "Active", "duration": 8,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto"}).json()
        blocked = self.api("POST", "/api/library/clear", json={"keys": False})
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("active jobs", blocked.json()["detail"])
        self.store.update_job(active["id"], state="completed")
        cleared = self.api("POST", "/api/library/clear", json={"keys": False})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertTrue(cleared.json()["keys"]["openrouter"])
        self.assertTrue(cleared.json()["keys"]["grok"])
        self.assertEqual(self.client.get("/api/jobs").json()["jobs"], [])
        self.assertEqual(list((self.store.root / "uploads").iterdir()), [])
        self.assertEqual(list((self.store.root / "videos").iterdir()), [])
        self.assertEqual(self.client.get(image["url"]).status_code, 404)
        self.assertEqual(self.client.get(video["url"]).status_code, 404)
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            self.api("POST", "/api/uploads/videos", content=MP4,
                     headers={"Content-Type": "video/mp4"})
        cleared_keys = self.api("POST", "/api/library/clear", json={"keys": True})
        self.assertEqual(cleared_keys.status_code, 200, cleared_keys.text)
        self.assertEqual(cleared_keys.json()["keys"],
                         {"openrouter": False, "grok": False, "google": False})
        self.assertEqual(list((self.store.root / "uploads").iterdir()), [])
        self.assertEqual(self.store.get_key(self.user_id, "openrouter"), "")

    def test_google_and_grok_validation_endpoints(self):
        self.add_key("google", "google-secret")
        self.add_key("grok", "grok-secret")
        # A forged audio option for Google is rejected by catalog validation.
        forced_audio = self.api("POST", "/api/jobs", json={
            "provider": "google", "model": "gemini-omni-1.2-flash", "mode": "text",
            "prompt": "Scene", "duration": 8, "resolution": "720p",
            "aspect_ratio": "16:9", "audio": "on"})
        self.assertEqual(forced_audio.status_code, 400)
        google = self.api("POST", "/api/jobs", json={
            "provider": "google", "model": "gemini-omni-1.2-flash", "mode": "text",
            "prompt": "Scene", "duration": 8, "resolution": "720p",
            "aspect_ratio": "16:9", "audio": "auto"})
        self.assertEqual(google.status_code, 202, google.text)
        grok = self.api("POST", "/api/jobs", json={
            "provider": "grok", "model": "grok-imagine-video-1.5", "mode": "text",
            "prompt": "Scene", "duration": 6, "resolution": "720p",
            "aspect_ratio": "16:9", "audio": "on"})
        self.assertEqual(grok.status_code, 202, grok.text)
        jobs = self.client.get("/api/jobs").json()["jobs"]
        self.assertEqual({job["provider"] for job in jobs}, {"google", "grok"})
        self.assertTrue(all("secret" not in json.dumps(job) for job in jobs))


    def test_estimate_endpoint_and_image_price_refresh(self):
        payload = catalog_payload()
        for item in payload["data"]:
            if item["id"] == "x-ai/grok-imagine-video-1.5-lite":
                item["pricing_skus"] = {"cents_per_video_output_second_720p": "3",
                                        "cents_per_image_input": "1"}
        with patch("webapp.providers.request_json", return_value=payload):
            result = self.api("POST", "/api/estimate", json={
                "output": "video", "provider": "openrouter",
                "model": "x-ai/grok-imagine-video-1.5-lite", "resolution": "720p",
                "duration": 8, "image_count": 2,
            }).json()
        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["usd"], 0.26)
        self.assertEqual(result["source"], "OpenRouter list rates")
        self.assertIsInstance(result["checked"], float)
        models = {m["id"]: m for m in self.client.get("/api/models/openrouter").json()["models"]}
        self.assertEqual(models["x-ai/grok-imagine-video-1.5-lite"]["price_label"], "from $0.03/s")
        direct = self.api("POST", "/api/estimate", json={
            "output": "video", "provider": "grok", "model": "grok-imagine-video-1.5-lite",
            "resolution": "720p", "duration": 8,
        }).json()
        self.assertFalse(direct["available"])
        self.assertIn("unavailable", direct["reason"].lower())
        self.assertEqual(self.api("POST", "/api/estimate", json={
            "output": "video", "provider": "openrouter", "model": "missing/model", "resolution": "720p",
        }).status_code, 400)

        image_data = {"data": [{
            "id": "vendor/image", "name": "Vendor Image",
            "architecture": {"input_modalities": ["text", "image"]},
            "supported_parameters": {
                "input_references": {"min": 0, "max": 4},
                "resolution": {"values": ["1K", "2K"]},
                "aspect_ratio": {"values": ["1:1"]},
            }}]}
        endpoint = {"endpoints": [{"provider_name": "Vendor", "pricing": [
            {"billable": "output_image", "unit": "image", "cost_usd": 0.04, "variant": "low_1k"},
            {"billable": "output_image", "unit": "image", "cost_usd": 0.06, "variant": "medium_1k"},
            {"billable": "output_image", "unit": "image", "cost_usd": 0.08, "variant": "low_2k"},
            {"billable": "input_image", "unit": "image", "cost_usd": 0.01},
        ]}]}

        def fake_request(method, url, *args, **kwargs):
            return image_data if url.endswith("/api/v1/images/models") else endpoint

        with patch("webapp.images.request_json", side_effect=fake_request):
            refreshed = self.client.get("/api/images/models/openrouter?refresh=true").json()
        self.assertEqual(refreshed["prices_available"], 1)
        self.assertEqual(refreshed["models"][0]["price_label"], "from $0.04/image")
        image_estimate = self.api("POST", "/api/estimate", json={
            "output": "image", "provider": "openrouter", "model": "vendor/image",
            "resolution": "1K", "image_count": 2,
        }).json()
        self.assertTrue(image_estimate["available"])
        self.assertAlmostEqual(image_estimate["usd"], 0.06)
        self.assertTrue(image_estimate["starting"])
        # Saved prices survive a server restart with the same origin.
        reloaded = ImageCatalog("https://openrouter.ai", self.store.root)
        self.assertIn("vendor/image", reloaded.prices)
        # A failed price refresh keeps the old checked timestamp instead of marking it fresh.
        old_checked = reloaded.prices["vendor/image"]["checked"]

        def failed_prices(method, url, *args, **kwargs):
            if url.endswith("/api/v1/images/models"):
                return image_data
            raise ProviderError("offline")

        with patch("webapp.images.request_json", side_effect=failed_prices):
            stale = self.client.get("/api/images/models/openrouter?refresh=true").json()
        self.assertEqual(stale["models"][0]["price_checked"], old_checked)
        self.assertEqual(stale["prices_available"], 1)

    def test_image_provider_cost_is_optional(self):
        from webapp.images import _provider_cost
        self.assertEqual(_provider_cost({"usage": {"cost": 0.125}}), 0.125)
        self.assertIsNone(_provider_cost({"usage": {"cost": "unknown"}}))
        self.assertIsNone(_provider_cost({"usage": {"cost": -1}}))
        self.assertIsNone(_provider_cost({}))

class ProvidersTests(unittest.TestCase):
    def test_malformed_catalog_falls_back_to_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("webapp.providers.request_json", return_value=catalog_payload()):
                catalog = Catalog(root, "https://openrouter.ai")
                self.assertEqual(len(catalog.get("openrouter")["models"]), 5)
            catalog.fetched = 0
            malformed = {"data": [None, {"id": 5}, {"id": "x", "supported_durations": "8"}]}
            with patch("webapp.providers.request_json", return_value=malformed):
                stale = catalog.get("openrouter", refresh=True)
            self.assertTrue(stale["stale"])
            self.assertEqual(len(stale["models"]), 5)

    def test_malformed_provider_responses_raise_provider_error(self):
        providers = Providers()
        params = {"provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                  "prompt": "Scene", "duration": 8, "resolution": "720p",
                  "aspect_ratio": "16:9", "audio": "auto"}
        for response in ({"id": "job-1", "polling_url": None},
                         {"id": 7, "polling_url": "https://openrouter.ai/api/v1/videos/job-1"}):
            with self.subTest(response=response), \
                    patch("webapp.providers.request_json", return_value=response):
                with self.assertRaises(ProviderError):
                    providers.submit(params, "key", None, "local-job")
        remote = {"id": "job-1", "polling_url": "https://openrouter.ai/api/v1/videos/job-1",
                  "origin": "https://openrouter.ai"}
        for response in ({"status": "completed", "unsigned_urls": [None]},
                         {"status": "completed", "unsigned_urls": "https://openrouter.ai/x"}):
            with self.subTest(response=response), \
                    patch("webapp.providers.request_json", return_value=response):
                with self.assertRaises(ProviderError):
                    providers.poll("openrouter", remote, "key")
        google = {**params, "provider": "google", "model": "gemini-omni-1.2-flash", "audio": "auto"}
        for response in ({"status": "completed", "steps": None},
                         {"status": "completed", "steps": [None]},
                         {"status": "completed", "steps": [{"type": "model_output", "content": [
                             {"type": "video", "uri": None}]}]}):
            with self.subTest(response=response), \
                    patch("webapp.providers.request_json", return_value=response):
                with self.assertRaises(ProviderError):
                    providers.submit(google, "key", None, "local-job")

    def test_catalog_stale_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("webapp.providers.request_json", return_value=catalog_payload()):
                catalog = Catalog(root, "https://openrouter.ai")
                fresh = catalog.get("openrouter")
            self.assertEqual(len(fresh["models"]), 5)
            # Expire the cache and fail the refresh; saved models are returned.
            catalog.fetched = 0
            with patch("webapp.providers.request_json", side_effect=ProviderError("offline")):
                stale = catalog.get("openrouter", refresh=True)
            self.assertTrue(stale["stale"])
            self.assertEqual(stale["models"], fresh["models"])

    def test_openrouter_submit_poll_and_download(self):
        providers = Providers("https://openrouter.ai")
        params = {"provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                  "prompt": "Scene", "duration": 8, "resolution": "720p",
                  "aspect_ratio": "16:9", "audio": "on"}
        submitted = {"id": "job-1", "polling_url": "https://openrouter.ai/api/v1/videos/job-1"}
        with patch("webapp.providers.request_json", return_value=submitted) as request:
            remote = providers.submit(params, "key", None, "local-job")
        self.assertEqual(request.call_args.kwargs["headers"], {"Idempotency-Key": "local-job"})
        self.assertEqual(request.call_args.args[4]["generate_audio"], True)
        self.assertEqual(remote, {"id": "job-1",
                                  "polling_url": "https://openrouter.ai/api/v1/videos/job-1",
                                  "origin": "https://openrouter.ai"})
        completed = {"status": "completed", "usage": {"cost": 0.5},
                     "unsigned_urls": ["https://openrouter.ai/api/v1/videos/job-1/content?index=0"]}
        with patch("webapp.providers.request_json", return_value=completed):
            result = providers.poll("openrouter", remote, "key")
        self.assertTrue(result["ready"])
        self.assertEqual(result["cost"], 0.5)
        self.assertEqual(result["url"], completed["unsigned_urls"][0])
        with patch("webapp.providers.request_json", return_value={"status": "in_progress", "progress": 42}):
            progress = providers.poll("openrouter", remote, "key")
        self.assertEqual(progress, {"ready": False, "progress": 42})
        # Image input uses first_frame data URL and drops aspect ratio for Grok models.
        image_bytes = make_image()
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "source.png"
            image.write_bytes(image_bytes)
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**params, "mode": "image"}, "key", image, "local-job")
            payload = request.call_args.args[4]
        self.assertNotIn("aspect_ratio", payload)
        self.assertEqual(payload["frame_images"][0]["frame_type"], "first_frame")
        self.assertTrue(payload["frame_images"][0]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_openrouter_reference_and_video_payloads(self):
        providers = Providers("https://openrouter.ai")
        submitted = {"id": "job-1", "polling_url": "https://openrouter.ai/api/v1/videos/job-1"}
        base = {"provider": "openrouter", "prompt": "Scene", "duration": 8,
                "resolution": "720p", "aspect_ratio": "16:9", "audio": "auto"}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            image_one, image_two = folder / "one.png", folder / "two.png"
            image_one.write_bytes(make_image())
            image_two.write_bytes(make_image())
            video_file = folder / "source.mp4"
            video_file.write_bytes(MP4)
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**base, "model": "meta/muse-video-2", "mode": "references"},
                                 "key", None, "local-job", references=[image_one, image_two])
            payload = request.call_args.args[4]
            self.assertNotIn("frame_images", payload)
            self.assertNotIn("task", payload)
            self.assertEqual(len(payload["input_references"]), 2)
            self.assertEqual(payload["input_references"][0]["type"], "image_url")
            self.assertTrue(payload["input_references"][0]["image_url"]["url"].startswith(
                "data:image/png;base64,"))
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**base, "model": "google/gemini-omni-1.2-flash",
                                  "mode": "video", "task": "edit", "audio": "on"},
                                 "key", None, "local-job", video=video_file)
            payload = request.call_args.args[4]
            self.assertEqual(payload["task"], "edit")
            self.assertEqual(payload["duration"], 8)
            self.assertNotIn("generate_audio", payload)
            self.assertEqual(payload["input_references"][0]["type"], "video_url")
            self.assertTrue(payload["input_references"][0]["video_url"]["url"].startswith(
                "data:video/mp4;base64,"))
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**base, "model": "google/gemini-omni-1.2-flash",
                                  "mode": "video", "task": "generate"},
                                 "key", None, "local-job", video=video_file)
            payload = request.call_args.args[4]
            self.assertEqual(payload["task"], "generate")
            self.assertNotIn("generate_audio", payload)
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**base, "model": "meta/muse-video-2", "mode": "video",
                                  "task": "generate", "video_url": "https://example.com/source.mp4"},
                                 "key", None, "local-job")
            payload = request.call_args.args[4]
            self.assertNotIn("task", payload)
            self.assertEqual(payload["input_references"][0]["video_url"]["url"],
                             "https://example.com/source.mp4")
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**base, "model": "x-ai/grok-imagine-video", "mode": "video",
                                  "task": "generate", "aspect_ratio": "9:16",
                                  "video_url": "https://example.com/source.mp4"},
                                 "key", None, "local-job")
            self.assertEqual(request.call_args.args[4]["aspect_ratio"], "9:16")
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**base, "model": "x-ai/grok-imagine-video", "mode": "video",
                                  "task": "edit", "audio": "on",
                                  "video_url": "https://example.com/source.mp4"},
                                 "key", None, "local-job")
            payload = request.call_args.args[4]
            self.assertEqual(payload["task"], "edit")
            for key in ("duration", "resolution", "aspect_ratio", "generate_audio"):
                self.assertNotIn(key, payload)
            with patch("webapp.providers.request_json", return_value=submitted) as request:
                providers.submit({**base, "model": "x-ai/grok-imagine-video", "mode": "video",
                                  "task": "extend", "audio": "off",
                                  "video_url": "https://example.com/source.mp4"},
                                 "key", None, "local-job")
            payload = request.call_args.args[4]
            self.assertEqual(payload["task"], "extend")
            self.assertEqual(payload["duration"], 8)
            for key in ("resolution", "aspect_ratio", "generate_audio"):
                self.assertNotIn(key, payload)
            with self.assertRaises(ProviderError):
                providers.submit({**base, "model": "meta/muse-video-2", "mode": "video",
                                  "video_url": "http://example.com/source.mp4"},
                                 "key", None, "local-job")

    def test_openrouter_rejects_unexpected_hosts(self):
        providers = Providers("https://openrouter.ai")
        params = {"provider": "openrouter", "model": "x-ai/grok-imagine-video-1.5-lite",
                  "prompt": "Scene", "duration": 8, "resolution": "720p",
                  "aspect_ratio": "16:9", "audio": "auto"}
        evil = {"id": "job-1", "polling_url": "https://evil.example/api/v1/videos/job-1"}
        with patch("webapp.providers.request_json", return_value=evil):
            with self.assertRaises(ProviderError):
                providers.submit(params, "key", None, "local-job")
        remote = {"id": "job-1", "polling_url": "https://openrouter.ai/api/v1/videos/job-1",
                  "origin": "https://openrouter.ai"}
        completed = {"status": "completed", "unsigned_urls": ["https://evil.example/video.mp4"]}
        with patch("webapp.providers.request_json", return_value=completed):
            with self.assertRaises(ProviderError):
                providers.poll("openrouter", remote, "key")

    def test_google_submit_and_poll_files_api(self):
        providers = Providers()
        params = {"provider": "google", "model": "gemini-omni-1.2-flash",
                  "prompt": "Scene", "duration": 8, "resolution": "720p",
                  "aspect_ratio": "16:9", "audio": "auto"}
        response = {"id": "v1_1", "status": "completed", "steps": [{
            "type": "model_output", "content": [{
                "type": "video", "mime_type": "video/mp4",
                "uri": "https://generativelanguage.googleapis.com/v1beta/files/abc-123:download?alt=media"
            }]}]}
        with patch("webapp.providers.request_json", return_value=response) as request:
            remote = providers.submit(params, "google-key", None, "local-job")
        self.assertEqual(remote, {"id": "v1_1", "file_id": "abc-123"})
        payload = request.call_args.args[4]
        self.assertEqual(payload["response_format"]["delivery"], "uri")
        self.assertTrue(payload["store"])
        with patch("webapp.providers.request_json", return_value={"state": "PROCESSING"}) as poll:
            self.assertEqual(providers.poll("google", remote, "google-key"),
                             {"ready": False, "progress": None})
        self.assertTrue(poll.call_args.args[1].endswith("/v1beta/files/abc-123"))
        active = {"state": "ACTIVE"}
        with patch("webapp.providers.request_json", return_value=active):
            result = providers.poll("google", remote, "google-key")
        self.assertTrue(result["ready"])
        self.assertEqual(result["url"],
                         "https://generativelanguage.googleapis.com/download/v1beta/files/abc-123:download?alt=media")
        with patch("webapp.providers.request_json", return_value={"state": "FAILED"}):
            with self.assertRaises(ProviderError) as error:
                providers.poll("google", remote, "google-key")
        self.assertTrue(error.exception.terminal)

    def test_google_rejects_unexpected_uri(self):
        providers = Providers()
        params = {"provider": "google", "model": "gemini-omni-1.2-flash",
                  "prompt": "Scene", "duration": 8, "resolution": "720p",
                  "aspect_ratio": "16:9", "audio": "auto"}
        for uri in ("https://evil.example/files/abc:download?alt=media",
                    "https://generativelanguage.googleapis.com/v1beta/other/abc",
                    "https://user:pass@generativelanguage.googleapis.com/v1beta/files/abc:download"):
            response = {"status": "completed", "steps": [{
                "type": "model_output", "content": [{"type": "video", "uri": uri}]}]}
            with self.subTest(uri=uri), patch("webapp.providers.request_json", return_value=response):
                with self.assertRaises(ProviderError):
                    providers.submit(params, "key", None, "local-job")

    def test_pricing_estimates_from_rates(self):
        image_catalog = image_prices({"endpoints": [{"provider_name": "Vendor", "pricing": [
            {"billable": "output_image", "unit": "image", "cost_usd": 0.04, "variant": "low_1k"},
            {"billable": "output_image", "unit": "image", "cost_usd": 0.06, "variant": "low_2k"},
            {"billable": "output_image", "unit": "image", "cost_usd": 0.06, "variant": "medium_1k"},
            {"billable": "output_image", "unit": "image", "cost_usd": 0.08, "variant": "medium_2k"},
            {"billable": "input_image", "unit": "image", "cost_usd": 0.01},
            {"billable": "output_image", "unit": "token", "cost_usd": 0.00003},
        ]}]})
        self.assertEqual(image_base_label(image_catalog), "from $0.04/image")
        self.assertEqual(image_price(image_catalog, "1K", 2),
                         {"usd": 0.06, "provider": "Vendor", "starting": True})
        self.assertEqual(image_price(image_catalog, "2K", 0),
                         {"usd": 0.06, "provider": "Vendor", "starting": True})
        self.assertIsNone(image_prices({"endpoints": [{"provider_name": "Vendor", "pricing": [
            {"billable": "output_image", "unit": "token", "cost_usd": 0.00003}]}]}))

        heygen = {
            "duration_seconds_720p": "0.035", "reference_duration_seconds_720p": "0.05",
            "reference_input_images": "0.04",
        }
        self.assertEqual(video_price(heygen, seconds=8, resolution="720p", audio="auto",
                                     image_count=0, video=False, model_id="heygen/heygen-video-1"),
                         {"usd": 0.28, "starting": False})
        self.assertEqual(video_price(heygen, seconds=8, resolution="720p", audio="auto",
                                     image_count=1, video=False, model_id="heygen/heygen-video-1"),
                         {"usd": 0.44, "starting": True})
        self.assertEqual(video_base_label(heygen), "from $0.035/s")

        gemini = {"duration_seconds_with_audio_720p": "0.069504",
                  "duration_seconds_with_audio": "0.104256"}
        self.assertEqual(video_price(gemini, seconds=8, resolution="720p", audio="auto",
                                     image_count=0, video=False, model_id="google/gemini-omni-1.2-flash"),
                         {"usd": 0.556032, "starting": False})
        self.assertEqual(video_price(gemini, seconds=8, resolution="1080p", audio="auto",
                                     image_count=0, video=False, model_id="google/gemini-omni-1.2-flash"),
                         {"usd": 0.834048, "starting": False})

        grok = {"cents_per_video_output_second_720p": "3", "cents_per_image_input": "1"}
        self.assertEqual(video_price(grok, seconds=8, resolution="720p", audio="auto",
                                     image_count=2, video=False, model_id="x-ai/grok-imagine-video-1.5-lite"),
                         {"usd": 0.26, "starting": False})
        tokens = {"video_tokens": "0.0000047", "video_tokens_without_audio": "0.0000047"}
        self.assertIsNone(video_price(tokens, seconds=8, resolution="720p", audio="auto",
                                      image_count=0, video=False, model_id="bytedance/seedance-2.6"))
        self.assertIsNone(video_base_label(tokens))

    def fake_download_client(self, responses):
        calls = []
        def handler(request):
            calls.append(request)
            return responses.pop(0)
        transport = httpx.MockTransport(handler)
        original = httpx.Client
        def factory(*args, **kwargs):
            return original(*args, transport=transport, **kwargs)
        return factory, calls

    def test_download_accepts_valid_mp4_and_google_redirect(self):
        target_dir = tempfile.TemporaryDirectory()
        self.addCleanup(target_dir.cleanup)
        target = Path(target_dir.name) / "video.mp4"
        factory, calls = self.fake_download_client([
            httpx.Response(302, headers={"Location": "https://storage.googleapis.com/bucket/video.mp4?sig=1"}),
            httpx.Response(200, content=MP4),
        ])
        providers = Providers()
        with patch("webapp.providers.httpx.Client", factory):
            providers.download("google", {
                "url": "https://generativelanguage.googleapis.com/download/v1beta/files/abc:download?alt=media",
                "file_id": "abc"}, "google-key", target, __import__("threading").Event())
        self.assertEqual(target.read_bytes(), MP4)
        self.assertEqual(calls[0].headers["x-goog-api-key"], "google-key")
        # The API key is not sent to the signed storage host.
        self.assertNotIn("x-goog-api-key", calls[1].headers)
        self.assertEqual(calls[1].url.host, "storage.googleapis.com")

    def test_download_rejects_invalid_mp4_and_untrusted_host(self):
        target_dir = tempfile.TemporaryDirectory()
        self.addCleanup(target_dir.cleanup)
        target = Path(target_dir.name) / "video.mp4"
        event = __import__("threading").Event()
        providers = Providers()
        for provider, result in (
            ("openrouter", {"url": "https://openrouter.ai/api/v1/videos/x/content",
                            "origin": "https://openrouter.ai"}),
            ("grok", {"url": "https://vidgen.x.ai/video.mp4"}),
        ):
            with self.subTest(provider=provider):
                factory, _calls = self.fake_download_client([httpx.Response(200, content=MP4[:64])])
                with patch("webapp.providers.httpx.Client", factory):
                    with self.assertRaises(ProviderError):
                        providers.download(provider, result, "key", target, event)
                self.assertFalse(target.exists())
                self.assertFalse(target.with_suffix(".mp4.part").exists())
        factory, _calls = self.fake_download_client([])
        with patch("webapp.providers.httpx.Client", factory):
            with self.assertRaises(ProviderError):
                providers.download("grok", {"url": "https://evil.example/video.mp4"}, "key", target, event)
        self.assertFalse(target.exists())

    def test_grok_submit_poll(self):
        providers = Providers()
        params = {"provider": "grok", "model": "grok-imagine-video-1.5",
                  "prompt": "Scene", "duration": 6, "resolution": "720p",
                  "aspect_ratio": "16:9", "audio": "off"}
        with patch("webapp.providers.GrokVideoClient.create_video", return_value="req-1") as create:
            remote = providers.submit(params, "grok-key", None, "local-job")
        self.assertEqual(remote, {"id": "req-1"})
        self.assertFalse(create.call_args.kwargs["generate_audio"])
        with patch("webapp.providers.request_json",
                   return_value={"status": "done", "video": {"url": "https://vidgen.x.ai/a.mp4"}}):
            result = providers.poll("grok", remote, "grok-key")
        self.assertEqual(result, {"ready": True, "url": "https://vidgen.x.ai/a.mp4"})
        with patch("webapp.providers.request_json", return_value={"status": "failed", "error": "nope"}):
            with self.assertRaises(ProviderError) as error:
                providers.poll("grok", remote, "grok-key")
        self.assertTrue(error.exception.terminal)


if __name__ == "__main__":
    unittest.main()
