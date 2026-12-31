# AI Video Maker

Create videos with the **OpenRouter**, **xAI / Grok Imagine** or **Google Gemini Omni Flash** API. Type a prompt, pick your own images, or use a reference video, and the app waits for the result and saves the MP4.

This repository contains one interface: a responsive **local web studio** for your computer and phone on the same local network.

## Features

- English interface with **Create**, **Library** and **Settings** views
- responsive layout for desktop and phone browsers
- **OpenRouter**, **xAI / Grok** (direct) and **Google / Gemini** (direct)
- **text → video** and **image → video**
- **reference images** (up to four images as visual guidance) through OpenRouter
- **video → video** through OpenRouter: generate from a reference clip, edit a clip, or extend a clip
- provider API keys saved from Settings and encrypted at rest
- uploads, jobs, previews and downloads stored on the server
- jobs continue while the server runs; closing the browser tab does not stop generation
- up to four active jobs in the shared workspace
- restart recovery resumes requests that already have a saved provider ID
- **Clear library** in Settings removes jobs, videos and uploads, optionally including saved keys
- MP4 validation before a video is offered for playback or download

> **No-login shared workspace:** this edition has no accounts. Anyone who can open the studio on your LAN shares the same API keys, credit and video library. Use it only on a trusted network. Add a firewall rule only for the network you trust.

## Install and run

You need Python 3.10 or newer with SQLite 3.35+ and JSON support, and `ffmpeg` on the server's PATH. FFmpeg decodes video tracks locally to check uploads and downloads before use. The web stack uses FastAPI, Uvicorn, httpx, cryptography and Pillow in a project virtual environment.

```bash
cd ai-video-maker
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-web.txt
.venv/bin/python web_app.py
```

By default the server listens on `0.0.0.0:8000` and prints the addresses to open:

```text
AI Video Maker · http://localhost:8000
LAN: http://192.168.0.15:8000
Shared LAN workspace — no login. Use only on a trusted network.
```

Open the `localhost` address on the server computer or the `LAN` address on a phone connected to the same Wi-Fi. Keep the terminal running while you use the studio. Press `Ctrl+C` to stop the server.

**Enter API keys at `http://localhost:8000` on the server computer.** The default LAN URL uses plain HTTP. Encryption in SQLite protects stored keys only; a key entered over LAN HTTP travels unencrypted. For local-only access, run `.venv/bin/python web_app.py --host 127.0.0.1`. Use trusted HTTPS if you need to enter secrets remotely.

Useful options:

```bash
.venv/bin/python web_app.py --port 8080
.venv/bin/python web_app.py --host 127.0.0.1      # local computer only
.venv/bin/python web_app.py --data-dir /path/to/data
```

`OPENROUTER_API_ORIGIN` can be set to `https://eu.openrouter.ai` or `https://us.openrouter.ai` for regional routing; the default is `https://openrouter.ai`.

### Fedora firewall and phone access

Fedora Workstation usually blocks incoming connections on port `8000`. To allow devices on your local network:

```bash
sudo firewall-cmd --permanent --zone=FedoraWorkstation --add-port=8000/tcp
sudo firewall-cmd --reload
```

Then open the printed `LAN: http://<your-ip>:8000` address in your phone browser. To remove the rule later:

```bash
sudo firewall-cmd --permanent --zone=FedoraWorkstation --remove-port=8000/tcp
sudo firewall-cmd --reload
```

## Using the studio

1. Open **Settings** and paste an API key for at least one provider:
   - **OpenRouter:** [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys)
   - **xAI / Grok:** [console.x.ai](https://console.x.ai/)
   - **Google / Gemini:** [Google AI Studio](https://aistudio.google.com/apikey)
2. Go to **Create** and choose a mode:
   - **Text → video**: write a prompt.
   - **Images → video**: choose or drop one image for the first frame. On supported OpenRouter models, you can use it as a reference instead. Adding more images (up to four total) automatically uses all of them as references for character, style or composition. Dropping images on the text form also opens this tab. PNG, JPEG and WebP files up to 20 MB each are accepted; uploads are re-encoded to PNG and metadata such as EXIF/GPS is removed.
   - **Video → video**: upload a clip or paste a public HTTPS video URL, then choose **Generate / reference**, **Edit video** or **Extend video** depending on the model. Local uploads accept MP4 or WebM up to 50 MB. Because OpenRouter accepts base64 video data URLs only for Gemini Omni models, local video upload is offered for those models; other video-capable OpenRouter models need a publicly accessible HTTPS video URL.
3. Choose the provider, model, duration, resolution, aspect ratio and audio option. Choices follow the selected model's capabilities. **Reference images** and **Video → video** are currently OpenRouter only; direct xAI/Grok and Google/Gemini remain text and single-image modes. OpenRouter model capabilities are loaded from OpenRouter and cached; **Refresh OpenRouter models** in Settings updates the catalog.
4. Press **Generate video**. You can close the tab or lock your phone; the server keeps working while it is running.
5. Watch or download the result in **Create** or **Library**. Use **Resume** when a failed request still has a recoverable provider job.
6. Use **Clear library** in Settings to delete all jobs, generated videos and uploads. Tick **Also remove saved API keys** if you also want to disconnect every provider; this cannot be undone.

Google URI delivery keeps the generated file on Google until it expires; the studio downloads and saves a local copy as soon as it is ready. OpenRouter and xAI download URLs are temporary, which is why the studio saves a local MP4 promptly. The background worker processes one job at a time, so a long direct Google submission can delay the next queued job; up to four jobs can still be queued.

## Data, keys and privacy

Runtime data lives in `data/` inside the project by default and is ignored by Git:

```text
data/
  studio.sqlite3      local workspace, encrypted provider keys, uploads and job history
  secret.key          encryption key for saved provider keys
  model-catalog.json  cached OpenRouter model capabilities
  uploads/            re-encoded source images and uploaded reference videos
  videos/             completed MP4 files
```

- Provider API keys are encrypted in SQLite with Fernet using `data/secret.key`. Keys are never returned to the browser after saving; Settings only reports whether each provider is connected.
- The shared workspace means any LAN visitor can generate videos with the saved keys and spend provider credit. Remove a key in **Settings** when you no longer want it available.
- Prompts, source images and reference videos (uploaded or linked by URL) are sent to the chosen provider. Generated videos are stored on the computer running the studio. A source image or video is removed from `data/uploads/` when the last job using it is deleted; uploads never used in a job remain until you use **Clear library** in Settings or delete them from `data/uploads/`. If you paste a public video URL, the chosen provider fetches that video from its host.
- A job's key is kept only while it is needed and is cleared from the job row when generation completes or fails permanently. Resumable failed requests keep it so **Resume** can poll or download the existing provider job without resubmitting.
- Back up `data/` together with `secret.key` if you want to keep saved keys. If `secret.key` is lost, saved provider keys cannot be decrypted and must be entered again. Do not commit or share the `data/` folder.
- The server sets private permissions on its data directory and database files. Do not expose port `8000` to the public internet; use it only on your trusted LAN.

On restart, the studio checks for finished downloads and validates them before contacting the provider. Interrupted jobs with a saved provider ID resume as queue slots open. If submission stopped before an ID was saved, check the provider dashboard before starting another job. If the filesystem blocks a deletion, the studio retries it on the next cleanup or restart. Files outside the database's records are left alone.

## Tests

The tests use mocked API responses and do not spend any credit. They need the `.venv` dependencies and FFmpeg with the MPEG-4, AAC and libvpx encoders for short local test fixtures:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Documentation

- [xAI Video Generation](https://docs.x.ai/developers/model-capabilities/video/generation)
- [xAI Image-to-Video](https://docs.x.ai/developers/model-capabilities/video/image-to-video)
- [Google Gemini Omni Flash](https://ai.google.dev/gemini-api/docs/omni)
- [OpenRouter Video Generation](https://openrouter.ai/docs/api_reference/videos)
- [OpenRouter reference images and video editing](https://openrouter.ai/docs/guides/overview/multimodal/video-generation)

## Disclaimer

This is an unofficial personal project. It is not affiliated with xAI, Google, OpenRouter, the GNOME project or Fedora, and it is not an official product of any of them. "Grok", "Gemini" and other names are the property of their respective owners.

## License

[MIT](LICENSE)
