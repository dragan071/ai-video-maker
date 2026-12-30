"""Tests for the local-network web studio (no real provider requests)."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from webapp.providers import Catalog, ProviderError, Providers
from webapp.server import create_app
from webapp.storage import Store


MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 32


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
    ]}


class FakeProviders:
    origin = "https://openrouter.ai"

    def __init__(self):
        self.submits = 0
        self.downloads = 0
        self.fail_download = False
        self.fail_terminal = False
        self.poll_result = {"ready": True, "url": "https://openrouter.ai/api/v1/videos/x/content",
                            "origin": self.origin, "cost": 0.25}

    def submit(self, params, key, image, job_id):
        self.submits += 1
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
        self.assertEqual(set(models), {"x-ai/grok-imagine-video-1.5-lite", "image/only"})
        self.assertEqual(models["x-ai/grok-imagine-video-1.5-lite"]["modes"], ["text", "image"])
        self.assertEqual(models["image/only"]["modes"], ["image"])
        self.assertTrue(response.json()["stale"] is False)
        # Cached catalog is used without network access.
        with patch("webapp.providers.request_json", side_effect=AssertionError("network used")):
            cached = self.client.get("/api/models/openrouter")
        self.assertEqual(len(cached.json()["models"]), 2)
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
            self.assertEqual(self.api("POST", "/api/jobs", json=payload).status_code, 202)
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

    def test_active_job_limit(self):
        with patch("webapp.providers.request_json", return_value=catalog_payload()):
            for _ in range(4):
                self.create_job()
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
        self.assertEqual(self.api("DELETE", f"/api/jobs/{first['id']}").status_code, 200)
        self.assertEqual(self.client.get(upload["url"]).status_code, 200)
        self.assertEqual(self.api("DELETE", f"/api/jobs/{second['id']}").status_code, 200)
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
        self.assertIn("Server stopped during submission", self.store.job(self.user_id, second["id"])["message"])
        self.assertEqual(self.store.job(self.user_id, third["id"])["state"], "queued")
        self.assertEqual(self.store.job(self.user_id, fourth["id"])["state"], "queued")
        self.assertFalse(self.client.get(f"/api/jobs/{second['id']}").json()["can_resume"])
        self.assertEqual(self.client.get(f"/api/jobs/{first['id']}").json()["state"], "queued")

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


class ProvidersTests(unittest.TestCase):
    def test_malformed_catalog_falls_back_to_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("webapp.providers.request_json", return_value=catalog_payload()):
                catalog = Catalog(root, "https://openrouter.ai")
                self.assertEqual(len(catalog.get("openrouter")["models"]), 2)
            catalog.fetched = 0
            malformed = {"data": [None, {"id": 5}, {"id": "x", "supported_durations": "8"}]}
            with patch("webapp.providers.request_json", return_value=malformed):
                stale = catalog.get("openrouter", refresh=True)
            self.assertTrue(stale["stale"])
            self.assertEqual(len(stale["models"]), 2)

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
            self.assertEqual(len(fresh["models"]), 2)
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
                factory, _calls = self.fake_download_client([httpx.Response(200, content=b"not an mp4")])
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
