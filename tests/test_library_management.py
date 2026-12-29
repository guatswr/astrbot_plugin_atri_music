import asyncio
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from test_selection import FakeEvent, File, MusicPlugin
from astrbot_plugin_atri_music.core.audio_metadata import read_metadata
from astrbot_plugin_atri_music.core.local_library import DuplicateSongError, LocalMusicLibrary


@pytest.fixture
def library(tmp_path):
    return LocalMusicLibrary(tmp_path)


def upload(library, content=b"test", title="Name"):
    stage = library.create_staging_path(".mp3")
    stage.write_bytes(content)
    try:
        return library.add_song(title, "Artist", "audio.mp3", stage, ".mp3", len(content))
    finally:
        stage.unlink(missing_ok=True)


def test_concurrent_duplicate_and_distinct_versions(library):
    def attempt(name):
        try:
            upload(library, title=name)
            return True
        except DuplicateSongError:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(attempt, ["A", "B"])) == 1
    first, = library.browse(1)
    upload(library, b"next", first["name"])
    library.manage(first["code"], "下架")
    with pytest.raises(DuplicateSongError):
        upload(library)
    assert len(list(library.audio_dir.iterdir())) == 2
    assert not list(library.staging_dir.iterdir())


def test_legacy_upgrade_and_duplicate_report(tmp_path):
    root = tmp_path / "music_library"
    (root / "audio").mkdir(parents=True)
    with closing(sqlite3.connect(root / "library.db")) as db, db:
        db.execute("""CREATE TABLE songs (
            id TEXT PRIMARY KEY, name TEXT, artist TEXT, filename TEXT UNIQUE,
            original_name TEXT, size_bytes INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        for sid in ("abcdefff" * 4, "deadbeef" * 4):
            filename = sid + ".mp3"
            (root / "audio" / filename).write_bytes(b"test")
            db.execute("INSERT INTO songs VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP)",
                       (sid, "Name", "Artist", filename, filename, 4))
    lib = LocalMusicLibrary(tmp_path)
    assert len(lib.search("Name")) == 2
    assert "重复文件 1 组" in lib.duplicates()
    with pytest.raises(DuplicateSongError):
        upload(lib)
    lib.manage("abcdefff", "标签", "Jazz")
    assert LocalMusicLibrary(tmp_path).get_song("local:" + "abcdefff" * 4)["tags"] == ["Jazz"]


def test_tag_filter_manage_and_restore(library):
    song = upload(library)
    code = song["code"]
    library.manage(code, "编辑", "新歌名|新歌手")
    library.manage(code, "标签", "OST，ost 东方、钢琴")
    assert library.categories() == [("OST", 1), ("东方", 1), ("钢琴", 1)]
    assert library.search("新歌手 ost")[0]["name"] == "新歌名"
    assert library.browse(1, "ost")[0]["id"] == song["id"]
    assert not library.browse(1, "os")
    library.manage(code, "下架")
    assert not library.search("东方") and not library.categories()
    assert not library.get_song(song["id"]) and not library.random_song()
    assert library.browse(1, hidden=True)[0]["id"] == song["id"]
    with pytest.raises(ValueError):
        library.details(code)
    library.manage(code, "恢复")
    assert library.get_song(song["id"])["name"] == "新歌名"
    library.manage(code, "标签", "-")
    assert not library.categories()
    assert Path(song["path"]).read_bytes() == b"test"


@pytest.mark.parametrize("action,value", [
    ("编辑", "invalid"), ("标签", "a" * 25), ("标签", "，"),
    ("标签", " ".join(map(str, range(11)))), ("下架", "extra"),
])
def test_invalid_changes_do_not_mutate(library, action, value):
    song = upload(library)
    with pytest.raises(ValueError):
        library.manage(song["code"], action, value)
    assert library.get_song(song["id"]) == song


def test_menu_pagination_selection_and_hidden_playback(library):
    async def run():
        instance = MusicPlugin(None, {})
        instance.library = library
        for i in range(11):
            song = upload(library, bytes([i]))
            await anext(instance.on_library_manage(
                FakeEvent(f"/曲库管理 标签 {song['code']} OST")
            ))
        assert "11 首" in await anext(instance.on_library_categories(FakeEvent("/曲库分类")))
        event = FakeEvent("/曲库列表 #ost")
        assert [msg async for msg in instance.on_library_list(event)] == []
        assert "下一页" in event.sent[0]
        await anext(instance.on_library_manage(FakeEvent(f"/曲库管理 下架 {song['code']}")))
        instance._send_voice = AsyncMock()
        reply = FakeEvent("1")
        await instance.on_selection(reply)
        await asyncio.gather(*instance._background_tasks)
        instance._send_voice.assert_not_awaited()
        assert "下架" in reply.sent[0]
        await instance.terminate()

    asyncio.run(run())


def test_auto_upload_fallback_and_duplicate_cleanup(library, tmp_path):
    async def run():
        instance = MusicPlugin(None, {})
        instance.library = library
        start = FakeEvent("/曲库上传", message_id=1)
        await instance.on_library_upload(start)
        await instance.on_library_upload_input(FakeEvent("自动", message_id=2))
        path = tmp_path / "音频.mp3"
        path.write_bytes(b"fake")
        component = File(name="测试-歌手.mp3", file=str(path))
        event = FakeEvent("", messages=[component], message_id=3)
        with patch("subprocess.run", side_effect=FileNotFoundError()):
            await instance.on_library_upload_input(event)
        assert "测试" in event.sent[0]
        assert library.search("测试")[0]["artist"] == "歌手"
        with pytest.raises(DuplicateSongError):
            await instance._store_library_file(component, "Another", "Other")
        assert not list(library.staging_dir.iterdir())
        await instance.terminate()

    asyncio.run(run())


def test_probe_handles_timeout_and_invalid_json(tmp_path):
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 8)):
        assert not read_metadata(tmp_path / "file")
    with patch("subprocess.run") as call:
        for invalid in (b"bad", b"null", b'{"streams":[false]}', b'{"streams":[]}'):
            call.return_value.stdout = invalid
            assert not read_metadata(tmp_path / "file")


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg")
@pytest.mark.parametrize("extension", [".flac", ".mp3", ".m4a", ".ogg"])
def test_real_silent_audio_tags(library, tmp_path, extension):
    audio = tmp_path / ("silence" + extension)
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
        "-t", "1", "-metadata", "title=静音样本", "-metadata", "artist=Tester",
        "-metadata", "album=Demo", "-metadata", "genre=Ambient", str(audio),
    ], check=True, timeout=15)
    stage = library.create_staging_path(extension)
    audio.replace(stage)
    song = library.add_song("", "", audio.name, stage, extension, stage.stat().st_size)
    assert (song["name"], song["artist"], song["tags"]) == ("静音样本", "Tester", ["Ambient"])
    details = library.details(song["code"])
    assert "Demo" in details and "0:01" in details
