# AI Video Maker

Generate and edit images and videos with **OpenRouter**, **xAI / Grok Imagine** or **Google Gemini**. The studio saves results locally as PNG or MP4.

This repository contains one interface: a responsive **local web studio** for your computer and phone on the same local network.

## Features

- English interface with **Create**, **Library** and **Settings** views
- responsive layout for desktop and phone browsers
- **OpenRouter**, **xAI / Grok** (direct) and **Google / Gemini** (direct)
- **text → video** and **image → video**
- **Generate** and **Edit image** with image upload, drag-and-drop, clipboard paste, and PNG/JPEG/WebP downloads
- **Video Playground** with up to four images, a video and an audio reference, depending on the provider and model
- **video → video** through OpenRouter, plus direct Grok editing and extension of local MP4 clips
- provider API keys saved from Settings and encrypted at rest
- uploads, jobs, previews and downloads stored on the server
- jobs continue while the server runs; closing the browser tab does not stop generation
- up to four active jobs in the shared workspace
- restart recovery resumes requests that already have a saved provider ID
- **Clear library** in Settings removes jobs, generated images and videos, and uploads, optionally including saved keys
- **OpenRouter price estimates** refreshed from the public catalog, shown with models and before generation, plus the provider-reported cost in Library and preview
- MP4 validation before a video is offered for playback or download

> **No-login shared workspace:** this edition has no accounts. Anyone who can open the studio on your LAN shares the same API keys, credit and video library. Use it only on a trusted network. Add a firewall rule only for the network you trust.

## Install and run

You need Python 3.10 or newer with SQLite 3.35+ and JSON support, and `ffmpeg` and `ffprobe` on the server's PATH. FFmpeg decodes video tracks locally to check uploads and downloads before use. The web stack uses FastAPI, Uvicorn, httpx, cryptography and Pillow in a project virtual environment.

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
2. Open **Create**. It starts with an empty preview. Completed work is available in **Library**, with separate image and video filters. Choose **Image** or **Video**:
   - **Image → Generate**: describe one image. Pick an image model, aspect ratio and resolution. The OpenRouter catalog is loaded from `/api/v1/images/models`. The direct options are Gemini and Grok Imagine Image 2.0.
   - **Image → Edit image**: choose, drop or paste images and describe the change. Use up to four inputs on compatible OpenRouter and Google models, or one with direct Grok. You can also choose **Edit image** on an image in Library. Edits create a separate result. If a saved PNG exceeds the 20 MB input limit, the studio resizes only the edit copy and reports its dimensions. There is no brush or mask editor.
   - **Clipboard**: copy an image and use Ctrl+V or Cmd+V in Create. Image mode opens editing; Video mode opens image animation. Pasting plain text still works. The **Copy image** button requires a browser with clipboard support on localhost or HTTPS. On LAN HTTP, use the browser's image context menu or download the PNG.
   - **Video**: start with a prompt or toggle **Images**, **Video** and **Audio** independently. Dropping files also enables the corresponding inputs. Switching off an input keeps it in this tab and excludes it from generation. **From library** copies a saved result into the draft. **Reuse settings** restores the prompt, local inputs and available options. Enter private links again.
   - **Images**: choose, paste or drop PNG, JPEG or WebP images (20 MB each). The studio re-encodes them as PNG and removes metadata. Auto uses one image as a first frame when supported, or uses references for multiple images and mixed inputs. **First / last frame** uses the first and optional second image in order. **Move earlier** changes the order. Frames and mixed references are separate workflows.
   - **Video**: choose a local clip up to 50 MB or paste a public HTTPS URL. Use **Generate / reference**, **Edit** or **Extend**. For example, combine a character image and a 2-second MP4, then choose **Find compatible models** and Gemini Omni 1.2. Describe what to preserve from the image and what to follow from the video. Reference guidance does not guarantee exact motion or identity transfer.
   - **Audio**: use a public HTTPS URL or upload up to 20 MB of audio for HeyGen Video. FFmpeg with `libmp3lame` converts uploads to MP3 for preview and submission. The audio reference is separate from the generated audio toggle. Combined uploaded media is capped at 70 MB per job.
   - **Trim video**: preview a selection and choose **Apply trim** to make a new H.264 MP4 on the server using FFmpeg with libx264 and AAC. The excerpt must be 0.1–300 seconds and at most 50 MB. **Restore original** restores the initial upload. **Use current frame as an image** and **Extract frame** capture a decoded frame from the player.
3. Search by model name or ID and select a compatible model. Model menus show an OpenRouter base rate when a public per-image or per-second price is available. Before submission, the studio requests an estimate for the selected model and settings; reference images, audio, duration and resolution are included where the catalog prices them. Models with token-based pricing or direct Grok/Gemini connections show **Price unavailable** instead of a guessed amount. Final provider charges can differ. **Refresh models & prices** in Settings reloads both OpenRouter catalogs and public price endpoints without starting a generation or spending credit. Failed refreshes keep the last saved catalog and per-model checked time. Image inputs are limited to 20 MB each and 32 MB combined after conversion to PNG. Image edits also check any dimension limits advertised by the model.
4. Submit the job. You can close the tab or lock your phone; the server keeps working while it is running. All operations share the four-active-job limit. The studio asks for confirmation before submitting the same settings, prompt and source IDs again within 30 seconds. A retry using the same request ID returns the existing job while it is in the library.
5. View or download the result in **Create** or **Library**. Images are saved as PNG (up to 25 megapixels), with JPEG and WebP export. Use **Resume** when a failed video request has a recoverable provider job. Image requests return inline results without resumable IDs. If the server stops mid-request, check provider billing before trying again.
6. Search and page through all jobs in **Library**. Use **Fullscreen** in the preview, or choose **Animate image** to prepare a new image-to-video job from a completed image. It only uses provider credit when submitted.
7. Settings shows media storage and lets you remove uploads older than 24 hours that no saved job references. Unsaved drafts on other devices may use these files. **Clear library** deletes all jobs, generated images and videos, and uploads. Tick **Also remove saved API keys** if you also want to disconnect every provider; this cannot be undone.

### Model compatibility

**Find compatible models** checks all three catalogs. Filter by favorites (saved in the browser), connected keys, capabilities or output settings. Choose a result explicitly before spending credit. Unsupported combinations block submission and keep the draft. Provider limits and availability can change.

| Route | Supported video inputs in this studio |
| --- | --- |
| OpenRouter · HeyGen Video | Up to four reference images, a public HTTPS video and a local or linked audio track. First frame separately. Optional seed and prompt enhancement. Estimated USD cost uses catalog rates and is indicative only. |
| OpenRouter · pricing | Base rates come from `pricing_skus` for video and per-model `/endpoints` pricing for images. Token-based video/image prices are not converted into fixed totals. Actual OpenRouter video cost from `usage.cost` and image `usage.cost` is stored when returned. |
| OpenRouter · Gemini Omni | Local MP4/WebM or public video link. Omni 1.2 also supports image references with a video for generation. |
| OpenRouter · other models | Model-specific frames, images and public URLs. Mixed inputs are enabled selectively, including compatible Seedance models. Local clips are never published automatically. |
| Google direct · Gemini Omni 1.2 | Local MP4 with optional reference images. Reference clip up to 3 seconds, edit/extend source up to 15 seconds. Two-frame output and extensions up to 10 seconds. Regional restrictions may apply. No audio references. |
| xAI direct · Grok | 1.5 and legacy support image references up to 720p. 1.5 supports first and last frames. Legacy separately edits MP4 up to 8.7 seconds or extends 2–15 second MP4 by 2–10 seconds. No combined image/video request. |

Google URI delivery keeps the generated file on Google until it expires; the studio downloads and saves a local copy as soon as it is ready. OpenRouter and xAI download URLs are temporary, which is why the studio saves a local MP4 promptly. The background worker processes one job at a time, so a long direct Google submission can delay the next queued job; up to four jobs can still be queued.

## Data, keys and privacy

Runtime data lives in `data/` inside the project by default and is ignored by Git:

```text
data/
  studio.sqlite3      local workspace, encrypted provider keys, uploads and job history
  secret.key          encryption key for saved provider keys
  model-catalog.json  cached OpenRouter model capabilities and video rates
  image-prices.json   cached OpenRouter per-model image price routes and checked times
  uploads/            re-encoded source images and uploaded reference videos
  images/             completed PNG files
  videos/             completed MP4 files
```

- Provider API keys are encrypted in SQLite with Fernet using `data/secret.key`. Keys are never returned to the browser after saving; Settings only reports whether each provider is connected.
- The shared workspace means any LAN visitor can generate videos with the saved keys and spend provider credit. Remove a key in **Settings** when you no longer want it available.
- Prompts and included reference media are sent to the chosen provider. Shared job responses omit source video and audio URLs; the studio encrypts these URLs in SQLite. The provider still receives the full URL to fetch the media. Avoid pasting signed links into prompts, which are shared. A source upload is removed when the last job using it is deleted. Unused uploads can be removed in Settings.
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

- [OpenRouter image generation and reference editing](https://openrouter.ai/docs/guides/overview/multimodal/image-generation)
- [Google image generation](https://ai.google.dev/gemini-api/docs/image-generation)
- [Grok image editing](https://docs.grok.com/developers/model-capabilities/images/editing)
- [Grok video editing](https://docs.grok.com/developers/model-capabilities/video/editing) and [extension](https://docs.grok.com/developers/model-capabilities/video/extension)
- [xAI Video Generation](https://docs.x.ai/developers/model-capabilities/video/generation)
- [xAI Image-to-Video](https://docs.x.ai/developers/model-capabilities/video/image-to-video)
- [Google Gemini Omni Flash](https://ai.google.dev/gemini-api/docs/omni)
- [OpenRouter Video Generation](https://openrouter.ai/docs/api_reference/videos)
- [OpenRouter reference images and video editing](https://openrouter.ai/docs/guides/overview/multimodal/video-generation)

## Disclaimer

This is an unofficial personal project. It is not affiliated with xAI, Google, OpenRouter, the GNOME project or Fedora, and it is not an official product of any of them. "Grok", "Gemini" and other names are the property of their respective owners.

## License

[MIT](LICENSE)
