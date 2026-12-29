"""Read embedded audio tags from local files without modifying them."""
import json
import math
import subprocess
from pathlib import Path


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", "").split())[:100]


def read_metadata(path: Path) -> dict:
    """Prefer container tags, then the first audio stream. Probe failure is optional."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-format_whitelist", "aac,ape,asf,flac,mov,mp3,ogg,wav",
                "-select_streams", "a:0", "-show_entries",
                "format=duration:format_tags=title,artist,album,genre:"
                "stream=codec_name,duration:stream_tags=title,artist,album,genre",
                "-of", "json", "-i", str(path),
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, check=True,
        )
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        container = data.get("format", {})
        if not isinstance(stream, dict) or not isinstance(container, dict):
            return {}
        metadata = {}
        for section in (container, stream):
            tags = section.get("tags")
            if not isinstance(tags, dict):
                continue
            for key, value in tags.items():
                key = key.lower()
                if key in {"title", "artist", "album", "genre"} and _text(value):
                    metadata.setdefault(key, _text(value))
        metadata["codec"] = _text(stream.get("codec_name"))
        for section in (container, stream):
            try:
                seconds = float(section.get("duration"))
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(seconds) and 0 < seconds < 10**8:
                metadata["seconds"] = round(seconds)
                break
        return metadata
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError):
        return {}


def automatic_names(metadata: dict, filename: str) -> tuple[str, str]:
    stem = Path(filename.replace("\\", "/")).stem
    title, _, artist = stem.rpartition("-")
    return (
        metadata.get("title") or _text(title) or _text(stem) or "未知歌曲",
        metadata.get("artist") or _text(artist if title else "") or "未知歌手",
    )
