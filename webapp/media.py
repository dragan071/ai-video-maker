"""Validate local video files before accepting uploads or publishing downloads."""

import subprocess
import threading
from pathlib import Path


_slots = threading.BoundedSemaphore(2)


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
