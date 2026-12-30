# AI Video Maker

Create videos with the **OpenRouter**, **xAI / Grok Imagine** or **Google Gemini Omni Flash** API. Type a prompt or pick your own image, and the app waits for the result and saves the MP4.

This repository contains two interfaces:

- **Desktop app** — a native Linux GTK4 / libadwaita application.
- **Local web studio** — a responsive browser interface for your computer and phone on the same local network.

## Web studio (local network)

The web studio is a small Python server with a browser interface. It supports **OpenRouter**, **xAI / Grok** (direct) and **Google / Gemini** (direct), in **text → video** and **image → video** modes.

- English interface with **Create**, **Library** and **Settings** views
- responsive layout for desktop and phone browsers
- provider API keys saved from Settings and encrypted at rest
- uploads, jobs, previews and downloads stored on the server
- jobs continue while the server runs; closing the browser tab does not stop generation
- up to four active jobs in the shared workspace
- restart recovery resumes requests that already have a saved provider ID
- MP4 validation before a video is offered for playback or download

> **No-login shared workspace:** this edition has no accounts. Anyone who can open the studio on your LAN shares the same API keys, credit and video library. Use it only on a trusted network. Add a firewall rule only for the network you trust.

### Install and run

You need Python 3.10 or newer. The web stack uses FastAPI, Uvicorn, httpx, cryptography and Pillow in a project virtual environment.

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

### Using the web studio

1. Open **Settings** and paste an API key for at least one provider:
   - **OpenRouter:** [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys)
   - **xAI / Grok:** [console.x.ai](https://console.x.ai/)
   - **Google / Gemini:** [Google AI Studio](https://aistudio.google.com/apikey)
2. Go to **Create**, choose **Text → video** or **Image → video**, and write a prompt. For an image, PNG, JPEG and WebP files up to 20 MB are accepted; uploaded images are re-encoded to PNG and metadata such as EXIF/GPS is removed.
3. Choose the provider, model, duration, resolution, aspect ratio and audio option. Choices follow the selected model's capabilities. OpenRouter model capabilities are loaded from OpenRouter and cached; **Refresh OpenRouter models** in Settings updates the catalog.
4. Press **Generate video**. You can close the tab or lock your phone; the server keeps working while it is running.
5. Watch or download the result in **Create** or **Library**. Use **Resume** when a failed request still has a recoverable provider job.

Google URI delivery keeps the generated file on Google until it expires; the studio downloads and saves a local copy as soon as it is ready. OpenRouter and xAI download URLs are temporary, which is why the studio saves a local MP4 promptly. The background worker processes one job at a time, so a long direct Google submission can delay the next queued job; up to four jobs can still be queued.

### Data, keys and privacy

Runtime data lives in `data/` inside the project by default and is ignored by Git:

```text
data/
  studio.sqlite3      accounts table, encrypted provider keys, uploads and job history
  secret.key          encryption key for saved provider keys
  model-catalog.json  cached OpenRouter model capabilities
  uploads/            re-encoded source images
  videos/             completed MP4 files
```

- Provider API keys are encrypted in SQLite with Fernet using `data/secret.key`. Keys are never returned to the browser after saving; Settings only reports whether each provider is connected.
- The shared workspace means any LAN visitor can generate videos with the saved keys and spend provider credit. Remove a key in **Settings** when you no longer want it available.
- Prompts and source images are sent to the chosen provider. Generated videos are stored on the computer running the studio. A source image is removed from `data/uploads/` when the last job using it is deleted; images uploaded but never used in a job remain until you clear `data/uploads/`.
- A job's key is kept only while it is needed and is cleared from the job row when generation completes. Failed requests keep it so **Resume** can poll or download the existing provider job without resubmitting.
- Back up `data/` together with `secret.key` if you want to keep saved keys. If `secret.key` is lost, saved provider keys cannot be decrypted and must be entered again. Do not commit or share the `data/` folder.
- The server sets private permissions on its data directory and database files. Do not expose port `8000` to the public internet; use it only on your trusted LAN.

If you stop the server while a request has already been submitted, the studio does not blindly resubmit an unknown request after restart. Jobs with a saved provider ID resume automatically; jobs stopped during submission are marked as needing attention so you can check the provider dashboard first.

## Desktop app

A native GTK4 / libadwaita app for creating videos with **xAI / Grok Imagine** or **Google Gemini Omni Flash**.

### Features

- provider choice: **xAI / Grok** or **Google / Gemini**
- mode: **text → video** or **image → video**
- PNG, JPEG and WebP source images from disk
- separate xAI and Google API key storage
- each provider remembers its own model, duration, aspect ratio and resolution
- libadwaita interface with the same white header bar as other Fedora/GNOME apps
- automatic MP4 saving and folder opening
- no extra `pip` packages; uses the official REST APIs

### Supported options

| Option | xAI / Grok | Google / Gemini |
|---|---|---|
| Models | `grok-imagine-video-1.5`, `grok-imagine-video-1.5-lite`, `grok-imagine-video` | `gemini-omni-1.2-flash` |
| Text → video | Yes | Yes |
| Image → video | Yes | Yes |
| Duration | 1–15 seconds | 3–15 seconds |
| Aspect ratio | 16:9, 9:16, 1:1, 4:3, 3:4, 3:2, 2:3, 21:9, 5:2 | 16:9 and 9:16 |
| Aspect ratio with a source image | Automatic, follows the image | You choose 16:9 or 9:16 |
| Resolution | 480p, 720p, 1080p; the legacy model up to 720p | 360p, 720p, 1080p and 4K |
| Audio | Can be turned on or off | Always on |

According to the official documentation, Google's 1080p and 4K output is upscaled from a lower resolution.

### Platform

The desktop app runs on **Linux** with GTK4 and libadwaita. Windows and macOS are not supported directly:

- **Windows:** run the app inside **WSL2**. On Windows 11, WSLg displays the window like a native app.
- **macOS:** not tested. PyGObject, GTK4 and libadwaita can be installed with Homebrew, but only Linux is supported.

If PyGObject, GTK4 or libadwaita is missing, the app prints a short message with install commands instead of a traceback.

### Running the desktop app

You need Python 3.10 or newer, GTK4, **libadwaita** and PyGObject.

```bash
git clone https://github.com/dragan071/ai-video-maker.git
cd ai-video-maker
python3 app.py
```

Install the GUI libraries if they are missing:

```bash
# Fedora
sudo dnf install python3-gobject gtk4 libadwaita python3-libadwaita

# Ubuntu / Debian
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
```

No `pip` packages are required for the desktop app.

#### Windows (WSL2)

1. Install WSL2 with Ubuntu (PowerShell as Administrator):

   ```powershell
   wsl --install -d Ubuntu
   ```

2. Inside Ubuntu, install the GUI libraries:

   ```bash
   sudo apt update
   sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
   ```

3. Clone the project into your Linux home directory (working under `/mnt/c` is much slower) and run it:

   ```bash
   cd ~
   git clone https://github.com/dragan071/ai-video-maker.git
   cd ai-video-maker
   python3 app.py
   ```

WSLg is included in Windows 11. Windows 10 needs a separate X server to display the window.

### API keys (desktop)

You do not need both keys — enter only the one for the service you want to use.

- **xAI:** create a key in the [xAI Console](https://console.x.ai/).
- **Google:** create a key in [Google AI Studio](https://aistudio.google.com/apikey). Gemini Omni Flash requires billing enabled on the Google Cloud project; the model is not available on the free API tier.

Keys are shown as a password; the icon next to the field reveals them.

### Text → video (desktop)

1. Choose a provider and the **Text → video** mode.
2. Paste the matching API key.
3. Write a prompt. It helps to describe the scene, motion, camera, lighting and the sound you want.
4. Pick the model, duration, aspect ratio and resolution.
5. Press **Generate video** and keep the app open until the MP4 is saved.

### Image → video (desktop)

1. Choose the **Image → video** mode.
2. Press **Choose…** next to **Source image** and pick a PNG, JPEG or WebP file.
3. In the prompt, describe how the image should be animated, e.g. "Slowly zoom in, leaves sway in the wind, the person blinks and smiles".
4. Pick the remaining options and press **Generate video**.

With Grok, the output video automatically follows the source image's aspect ratio. With Google, you can choose 16:9 or 9:16.

### Saving and files (desktop)

Settings and keys are saved when you press **Save settings**, when generation starts, and when the window closes. The default video folder is `videos` inside the project.

Example file names:

```text
videos/grok_20261125_183000_a1b2c3d4.mp4
videos/google_20261125_184500_v1_abc123.mp4
```

### Privacy and cost (desktop)

- Both keys are stored as **plain text** in the local `grok_video_settings.json` file next to the app. On Linux the app sets its permission to `600`; do not share or send that file to anyone.
- That file is listed in `.gitignore` and must never end up in the repository. If a key leaks anyway, revoke it immediately in the xAI Console or Google AI Studio.
- The prompt and the selected image are sent to the chosen provider for generation.
- Generation is billed according to the provider's pricing; model, duration and resolution all affect the cost.
- If you close the app while a request is running, local waiting and saving stop, but an already submitted API request may still be billed.
- The app currently does not support editing an existing video, extending a video, multiple reference images, or Genie interactive worlds.

Documentation:

- [xAI Video Generation](https://docs.x.ai/developers/model-capabilities/video/generation)
- [xAI Image-to-Video](https://docs.x.ai/developers/model-capabilities/video/image-to-video)
- [Google Gemini Omni Flash](https://ai.google.dev/gemini-api/docs/omni)
- [OpenRouter Video Generation](https://openrouter.ai/docs/api_reference/videos)

## Tests

The tests use mocked API responses and do not spend any credit. The web tests need the `.venv` dependencies:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Disclaimer

This is an unofficial personal project. It is not affiliated with xAI, Google, OpenRouter, the GNOME project or Fedora, and it is not an official product of any of them. "Grok", "Gemini" and other names are the property of their respective owners.

## License

[MIT](LICENSE)
