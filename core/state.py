"""Session data and shared delivery limits."""
import asyncio
from dataclasses import dataclass, field
from typing import Any


VOICE_LOADING_ESTIMATES = {
    "standard": (5, 15),
    "higher": (5, 20),
    "exhigh": (10, 30),
    "lossless": (20, 60),
    "hires": (30, 90),
}
QUALITY_DISPLAY_NAMES = {
    "standard": "标准音质",
    "higher": "较高音质",
    "exhigh": "极高音质",
    "lossless": "无损音质",
    "hires": "Hi-Res 音质",
}
MAX_LIBRARY_FILE_SIZE = 50 * 1024 * 1024
REMOTE_VOICE_DOWNLOAD_LIMIT = 200 * 1024 * 1024
MAX_BASE64_VOICE_SIZE = 8 * 1024 * 1024
LIBRARY_METADATA_TIMEOUT = 120
LIBRARY_FILE_TIMEOUT = 300
LIBRARY_VOICE_TRANSCODE_TIMEOUT = 180
DIRECT_MP3_SIZE_LIMIT = MAX_BASE64_VOICE_SIZE
LIBRARY_SEND_CONCURRENCY = 2
LYRICS_TIMEOUT = 15
LYRICS_MAX_PENDING = 8


@dataclass
class PendingSelection:
    songs: list[dict]
    prompt_message_id: Any = None
    operation: str = "play"
    query: str = ""


@dataclass
class LibraryUploadSession:
    stage: str = "metadata"
    name: str = ""
    artist: str = ""
    timeout_task: asyncio.Task | None = None
    message_ids: list[Any] = field(default_factory=list)
    notice_text: str = ""
    processed_message_ids: set[str] = field(default_factory=set)
