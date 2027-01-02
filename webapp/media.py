"""Validate local video files before accepting uploads or publishing downloads."""

import json
import subprocess
import threading
import tempfile
from pathlib import Path


_slots = threading.BoundedSemaphore(2)


def normalize_audio(content: bytes, output: Path):
    """Accept audio containers only; decode to a bounded, metadata-free MP3."""
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        source = Path(folder) / "source"
        source.write_bytes(content)
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output",
               "-protocol_whitelist", "file", "-format_whitelist", "mp3,wav,flac,ogg,aac,mov,matroska",
               "-i", str(source), "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1",
               "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "160k",
               "-fs", "10000000", str(output)]
        try:
            with _slots:
                subprocess.run(cmd, check=True, timeout=45, stderr=subprocess.DEVNULL)
            if output.stat().st_size >= 9_990_000:
                raise ValueError("Choose a shorter audio track.")
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Cannot decode this audio. Try MP3, WAV or FLAC.") from None


def clip_seconds(path: Path):
    try:
        raw = subprocess.check_output(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
            "-f", "mov" if path.suffix == ".mp4" else "matroska", "-show_entries", "format=duration",
            "-of", "csv=p=0", str(path)], timeout=12, stderr=subprocess.DEVNULL)
        duration = float(raw)
        return duration if 0 < duration < 1e6 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def trim_video(path: Path, start: float, end: float, limit: int):
    """Create a bounded MP4 excerpt without replacing the uploaded source."""
    if not 0.1 <= end - start <= 300:
        raise ValueError("Choose a clip between 0.1 and 300 seconds long.")
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        output = Path(folder) / "clip.mp4"
        demuxer = "matroska" if path.suffix == ".webm" else "mov"
        command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                   "-threads", "2", "-ss", str(start), "-f", demuxer, "-i", str(path),
                   "-t", str(end - start), "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1",
                   "-map_chapters", "-1", "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                   "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                   "-c:a", "aac", "-movflags", "+faststart", "-fs", str(limit + 1), str(output)]
        try:
            with _slots:
                subprocess.run(command, check=True, timeout=120, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            if output.stat().st_size > limit:
                raise ValueError("The trimmed video exceeds 50 MB. Choose a shorter section.")
            return output.read_bytes()
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Could not trim this clip. Check the range and FFmpeg H.264 support.") from None


def validate_grok_clip(path: Path, task: str):
    if path.suffix != ".mp4":
        raise ValueError("Direct Grok video editing requires an MP4 file.")
    try:
        result = subprocess.check_output([
            "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
            "-select_streams", "V:0", "-show_entries", "format=duration:stream=codec_name",
            "-of", "json", str(path)], stderr=subprocess.DEVNULL, timeout=15)
        info = json.loads(result)
        duration = float(info["format"]["duration"])
        codec = info["streams"][0]["codec_name"]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError("Cannot check this MP4. Verify the file and ffprobe installation.") from None
    if codec not in ("h264", "hevc", "av1"):
        raise ValueError("Use an MP4 encoded with H.264, H.265 or AV1.")
    if task == "edit" and not 0 < duration <= 8.7:
        raise ValueError("Grok Edit accepts a source clip up to 8.7 seconds.")
    if task == "extend" and not 2 <= duration <= 15:
        raise ValueError("Grok Extend accepts a source clip between 2 and 15 seconds.")


def is_webm(data: bytes) -> bool:
    """Read the DocType element in the EBML header, shared by MKV and WebM."""
    def read_number(offset, end, *, identifier=False):
        if offset >= end or not data[offset]:
            raise ValueError("Invalid EBML header.")
        length = 9 - data[offset].bit_length()
        if offset + length > end:
            raise ValueError("Incomplete EBML header.")
        number = int.from_bytes(data[offset:offset + length], "big")
        if not identifier:
            number &= (1 << (7 * length)) - 1
        return number, offset + length

    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return False
    size, pos = read_number(4, len(data))
    end = pos + size
    if end > min(len(data), 65536):
        return False
    while pos < end:
        tag, pos = read_number(pos, end, identifier=True)
        size, pos = read_number(pos, end)
        if pos + size > end:
            return False
        if tag == 0x4282:
            return data[pos:pos + size].rstrip(b"\0") == b"webm"
        pos += size
    return False


def validate_video(path: Path, *, webm: bool = False):
    # Force the expected demuxer, prohibit network inputs and skip attached cover art.
    # Decode to the null sink so a header or an empty track alone cannot pass.
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output",
        "-protocol_whitelist", "file", "-threads", "2", "-f", "matroska" if webm else "mov",
        "-i", str(path), "-map", "0:V:0", "-f", "null", "-",
    ]
    try:
        with _slots:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=120)
    except OSError:
        raise ValueError("The server needs FFmpeg to validate videos.") from None
    except subprocess.TimeoutExpired:
        raise ValueError("Video validation timed out.") from None
    if result.returncode:
        raise ValueError("The file is damaged or has no decodable video track.")
