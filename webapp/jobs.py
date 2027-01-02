"""Single background worker with durable job records and safe restart recovery."""

from __future__ import annotations

import re
import threading
import time

from grok_api import GrokAPIError
from image_input import ImageInputError
from webapp.providers import ProviderError
from webapp.images import generate_image_result, publish_image


class Worker:
    def __init__(self, store, providers, poll_interval: float = 10):
        self.store = store
        self.providers = providers
        self.poll_interval = poll_interval
        self.stop = threading.Event()
        self.wakeup = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="video-worker")

    def start(self):
        self.store.recover()
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wakeup.set()
        self.thread.join(timeout=3)

    def run(self):
        while not self.stop.is_set():
            try:
                job = self.store.claim()
            except Exception:
                # A transient database error must not kill the worker thread.
                self.stop.wait(2)
                continue
            if job:
                try:
                    self.process(job)
                except Exception:
                    # Last-resort guard: logging/updating can itself fail.
                    try:
                        self.store.update_job(
                            job["id"], state="interrupted",
                            message="An unexpected error occurred. Check the saved request before generating again.")
                    except Exception:
                        pass
                    self.stop.wait(1)
            else:
                self.wakeup.wait(2)
                self.wakeup.clear()

    def process(self, job):
        job_id = job["id"]
        remote = job["remote"]
        key = ""
        try:
            key = self.store.decrypt(job["secret"])
            params = job["params"].copy()
            if not remote and params.get("encrypted_url"):
                params["video_url"] = self.store.decrypt(params.pop("encrypted_url"))
            if not remote and params.get("encrypted_audio"):
                params["audio_url"] = self.store.decrypt(params.pop("encrypted_audio"))
            if params.get("output") == "image":
                paths = []
                for upload_id in params["image_ids"]:
                    upload = self.store.upload(job["user_id"], upload_id)
                    if not upload or upload["mime"] != "image/png":
                        raise ProviderError("A source image is no longer available.")
                    paths.append(self.store.root / "uploads" / upload["filename"])
                self.store.update_job(job_id, state="submitting", message="Creating your image")
                raw, cost = generate_image_result(params, paths, key, self.providers.origin)
                self.store.update_job(job_id, state="downloading", message="Saving your image",
                                      cost=cost)
                filename = job_id + ".png"
                publish_image(raw, self.store.root / "images" / filename)
                self.store.update_job(job_id, state="completed", message="Image ready",
                                      filename=filename, progress=100, secret="")
                return
            if not remote:
                image = None
                references = []
                video = None
                mode = params.get("mode", "text")
                if mode == "image" and params.get("image_id"):
                    upload = self.store.upload(job["user_id"], params["image_id"])
                    if not upload:
                        raise ProviderError("The source image is no longer available.")
                    image = self.store.root / "uploads" / upload["filename"]
                if mode in ("references", "video"):
                    for upload_id in params.get("image_ids") or []:
                        upload = self.store.upload(job["user_id"], upload_id)
                        if not upload:
                            raise ProviderError("A reference image is no longer available.")
                        references.append(self.store.root / "uploads" / upload["filename"])
                if mode == "video" and params.get("video_id"):
                    upload = self.store.upload(job["user_id"], params["video_id"])
                    if not upload or not upload["mime"].startswith("video/"):
                        raise ProviderError("The reference video is no longer available.")
                    video = self.store.root / "uploads" / upload["filename"]
                extra = {}
                for field, argument in (("last_image_id", "last_image"), ("audio_id", "audio_file")):
                    if params.get(field):
                        upload = self.store.upload(job["user_id"], params[field])
                        if not upload:
                            raise ProviderError("An input is no longer available.")
                        extra[argument] = self.store.root / "uploads" / upload["filename"]
                self.store.update_job(job_id, message="Submitting to provider")
                remote = self.providers.submit(params, key, image, job_id,
                                               references=references, video=video, **extra)
                self.store.update_job(job_id, remote=remote)
            self.store.update_job(job_id, state="running", message="Generating your video")
            deadline = time.monotonic() + 30 * 60
            while not self.stop.is_set():
                result = self.providers.poll(job["provider"], remote, key)
                if result["ready"]:
                    self.store.update_job(job_id, state="downloading", message="Saving your video",
                                          cost=result.get("cost"))
                    filename = f"{job_id}.mp4"
                    self.providers.download(job["provider"], result, key,
                                            self.store.root / "videos" / filename, self.stop)
                    self.store.update_job(job_id, state="completed", message="Ready to watch",
                                          filename=filename, progress=100, secret="")
                    return
                self.store.update_job(job_id, progress=result.get("progress"))
                if time.monotonic() > deadline:
                    raise ProviderError("Still waiting after 30 minutes. Use Resume to check this request again.")
                self.stop.wait(self.poll_interval)
            raise InterruptedError
        except InterruptedError:
            self.store.update_job(job_id, state="interrupted", message="Paused when the server stopped")
        except (ProviderError, GrokAPIError, ImageInputError, OSError) as exc:
            message = str(exc).replace(key, "[redacted]") if key else str(exc)
            message = re.sub(r"https?://\S+", "[provider URL]", message, flags=re.I)
            if not remote:
                message += " No request ID was saved; check your provider before generating again."
                self.store.update_job(job_id, state="interrupted", message=message[:600])
            elif isinstance(exc, ProviderError) and exc.terminal:
                # Terminal jobs cannot be resumed, so the key is no longer needed.
                remote["terminal"] = True
                self.store.update_job(job_id, state="failed", message=message[:600],
                                      remote=remote, secret="")
            else:
                self.store.update_job(job_id, state="failed", message=message[:600])
        except Exception:
            self.store.update_job(job_id, state="interrupted",
                                  message="An unexpected error occurred. Check the saved request before generating again.")
