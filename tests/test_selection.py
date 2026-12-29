import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot.api.message_components import File
from astrbot_plugin_atri_music.main import (
    MAX_LIBRARY_FILE_SIZE,
    LibraryUploadSession,
    MusicPlugin,
    PendingSelection,
)
from astrbot_plugin_atri_music.core.music_api import DownloadSource
from astrbot_plugin_atri_music.core.song_info import SongInfo
from astrbot_plugin_atri_music.core.local_library import LocalMusicLibrary


class FakeEvent:
    def __init__(
        self,
        message="1",
        sender="user",
        group="group",
        message_id=202,
        messages=None,
        raw_message=None,
    ):
        self.message_str = message
        self.sender = sender
        self.group = group
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            message=messages or [],
            raw_message=raw_message,
        )
        self.sent = []
        self.stopped = False

    def get_platform_id(self):
        return "bot"

    def get_sender_id(self):
        return self.sender

    def get_self_id(self):
        return "bot"

    def get_group_id(self):
        return self.group

    def plain_result(self, text):
        return text

    def chain_result(self, chain):
        return chain

    def is_private_chat(self):
        return not self.group

    def get_messages(self):
        return self.message_obj.message

    async def send(self, result):
        self.sent.append(result)

    def stop_event(self):
        self.stopped = True


def make_plugin():
    plugin = object.__new__(MusicPlugin)
    plugin._pending_selections = {}
    plugin._selection_timeouts = {}
    plugin._send_song = AsyncMock()
    return plugin


def test_card_upload_once_and_ignore_private_self_and_disabled():
    async def run():
        plugin = MusicPlugin(None, {"download_quality": "standard"})
        plugin._is_aiocqhttp_event = lambda event: True
        url = "https://cdn.example/track"
        plugin._send_song_info = AsyncMock(return_value="")
        plugin.music.get_download_source = AsyncMock(return_value=DownloadSource(url, ".mp3", "exhigh"))
        music = {
            "jumpUrl": "https://y.music.163.com/m/song?id=123&userid=456",
            "title": "A/B", "desc": "Singer", "musicUrl": "https://ignored.example/",
        }
        card = json.dumps({"meta": {"music": music}})
        raw = {"message": [{"type": "json", "data": {"data": card}}]}
        event = FakeEvent(raw_message=raw)
        action = AsyncMock(return_value={"retcode": 0, "message_id": 99})
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=action))
        await plugin.on_music_card(FakeEvent(group="", raw_message=raw))
        await plugin.on_music_card(FakeEvent(sender="bot", raw_message=raw))
        plugin.cfg["auto_download_music_card"] = False
        await plugin.on_music_card(event)
        assert not plugin._background_tasks
        plugin.cfg["auto_download_music_card"] = True
        await plugin.on_music_card(event)
        await plugin.on_music_card(event)
        while plugin._background_tasks:
            await asyncio.gather(*plugin._background_tasks)
        plugin._send_song_info.assert_awaited_once()
        plugin.music.get_download_source.assert_awaited_once_with(123, "lossless")
        assert [call.args[0] for call in action.await_args_list] == [
            "send_group_msg", "send_group_msg", "upload_group_file", "delete_msg"
        ]
        voice_msg = action.await_args_list[0].kwargs["message"][0]
        assert voice_msg == {"type": "record", "data": {"file": url}}
        notice = action.await_args_list[1].kwargs["message"][0]["data"]["text"]
        assert "暂时没拿到无损音质" in notice
        assert "《A/B》的极高音质版本，稍等哦～" in notice
        action.assert_awaited_with("delete_msg", message_id=99)
        action.assert_any_await(
            "upload_group_file", group_id="group", file=url, name="A_B-Singer.mp3"
        )
        assert not event.sent
        await plugin.terminate()

    asyncio.run(run())


def test_native_card_without_full_audio_does_not_upload():
    async def run():
        plugin = MusicPlugin(None, {})
        plugin._is_aiocqhttp_event = lambda event: True
        plugin.music.get_download_source = AsyncMock(return_value=None)
        plugin._send_aiocqhttp_download_file = AsyncMock()
        event = FakeEvent(raw_message={"message": [
            {"type": "music", "data": {"type": "163", "id": "44"}}
        ]})
        await plugin.on_music_card(event)
        await asyncio.gather(*plugin._background_tasks)
        assert "完整音源" in event.sent[0]
        plugin._send_aiocqhttp_download_file.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(run())


def test_plugin_injects_configured_audio_quality():
    plugin = MusicPlugin(None, {
        "nodejs_base_url": "https://music.example",
        "audio_quality": "lossless",
        "download_quality": "hires",
        "nodejs_cookie": "MUSIC_U=member-token; __csrf=csrf-token",
    })

    assert plugin.music.audio_quality == "lossless"
    assert plugin.music.download_quality == "hires"
    assert plugin.music.cookie == "MUSIC_U=member-token; __csrf=csrf-token"


def test_selection_key_is_scoped_to_group_and_sender():
    first = FakeEvent(sender="user-a", group="group-a")
    second = FakeEvent(sender="user-b", group="group-a")

    assert MusicPlugin._selection_key(first) != MusicPlugin._selection_key(second)


def test_numeric_reply_sends_selected_song_and_clears_pending():
    async def scenario():
        plugin = make_plugin()
        event = FakeEvent(message="2")
        songs = [{"id": 1}, {"id": 2}]
        key = plugin._selection_key(event)
        plugin._pending_selections[key] = PendingSelection(
            songs=songs,
            prompt_message_id=101,
        )
        timeout_task = asyncio.create_task(asyncio.sleep(60))
        plugin._selection_timeouts[key] = timeout_task

        await plugin.on_selection(event)
        await asyncio.gather(timeout_task, return_exceptions=True)

        plugin._send_song.assert_awaited_once_with(
            event,
            songs[1],
            cleanup_message_ids=(101, 202),
        )
        assert key not in plugin._pending_selections
        assert event.stopped

    asyncio.run(scenario())


def test_local_selection_returns_while_song_sends_in_background():
    async def scenario():
        plugin = make_plugin()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_send(*args, **kwargs):
            started.set()
            await release.wait()

        plugin._send_song = AsyncMock(side_effect=slow_send)
        event = FakeEvent(message="1")
        song = {
            "id": "local:1",
            "name": "Song",
            "artist": "Artist",
            "source": "library",
        }
        key = plugin._selection_key(event)
        plugin._pending_selections[key] = PendingSelection(
            songs=[song],
            prompt_message_id=101,
        )

        await asyncio.wait_for(plugin.on_selection(event), timeout=0.1)
        await asyncio.wait_for(started.wait(), timeout=0.1)

        tasks = list(plugin._background_tasks)
        assert len(tasks) == 1
        assert not tasks[0].done()
        assert key not in plugin._pending_selections
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(scenario())


def test_out_of_range_reply_keeps_pending_selection():
    async def scenario():
        plugin = make_plugin()
        event = FakeEvent(message="3")
        key = plugin._selection_key(event)
        plugin._pending_selections[key] = PendingSelection(songs=[{"id": 1}])

        await plugin.on_selection(event)

        plugin._send_song.assert_not_awaited()
        assert key in plugin._pending_selections
        assert event.sent == ["这个序号不对哦，请回复 1 到 1 之间的数字"]
        assert event.stopped

    asyncio.run(scenario())


def test_private_song_delivery_sends_card_and_voice_only():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._send_song_info = AsyncMock(return_value="")
        plugin.music = SimpleNamespace(
            audio_quality="exhigh",
            get_song_url=AsyncMock(return_value="https://music.example/song.mp3"),
            get_cover=AsyncMock(return_value="https://music.example/cover.jpg"),
        )
        plugin._send_card = AsyncMock(return_value=True)
        plugin._send_voice_loading_notice = AsyncMock(return_value=303)
        plugin._send_voice = AsyncMock(return_value=True)
        plugin._recall_messages = AsyncMock()
        event = FakeEvent(group="")
        song = {"id": 1, "name": "Song", "artist": "Artist"}

        await plugin._send_song(
            event,
            song,
            cleanup_message_ids=(101, 202),
        )

        plugin._send_card.assert_awaited_once_with(
            event,
            song,
            "https://music.example/song.mp3",
            "https://music.example/cover.jpg",
        )
        plugin._send_voice.assert_awaited_once_with(
            event,
            song,
            "https://music.example/song.mp3",
        )
        plugin._send_voice_loading_notice.assert_awaited_once_with(event)
        assert plugin._recall_messages.await_args_list == [
            ((event, 101, 202), {}),
            ((event, 303), {}),
        ]
        assert event.stopped

    asyncio.run(scenario())


def test_aiocqhttp_voice_uses_direct_url():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._is_aiocqhttp_event = lambda event: True
        event = FakeEvent()
        call_action = AsyncMock()
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action))
        song = {"name": "Song", "artist": "Artist"}

        result = await plugin._send_voice(
            event,
            song,
            "https://music.example/song.mp3",
        )

        assert result is True
        payload = call_action.await_args.kwargs
        assert payload["message"][1] == {
            "type": "record",
            "data": {"file": "https://music.example/song.mp3"},
        }
        assert event.sent == []

    asyncio.run(scenario())


def test_local_voice_uses_compact_base64_without_astrbot_wav_conversion(tmp_path):
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._send_aiocqhttp_message = AsyncMock(return_value=303)
        audio = tmp_path / "song.mp3"
        audio.write_bytes(b"compact-audio")
        song = {
            "id": "local:1",
            "name": "Song",
            "artist": "Artist",
        }

        await plugin._send_local_voice_aiocqhttp(event, song, str(audio))

        message = plugin._send_aiocqhttp_message.await_args.args[1]
        assert message[1]["data"]["file"] == "base64://Y29tcGFjdC1hdWRpbw=="

    event = FakeEvent()
    asyncio.run(scenario())


def test_library_voice_cache_is_generated_once(tmp_path):
    class FakeProcess:
        returncode = 0

        def __init__(self, output_path):
            self.output_path = Path(output_path)

        async def communicate(self):
            self.output_path.write_bytes(b"cached-mp3")
            return b"", b""

    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin.library = LocalMusicLibrary(tmp_path)
        plugin._library_voice_locks = {}
        source = tmp_path / "song.flac"
        source.write_bytes(b"lossless-audio")
        song = {"id": "local:1", "name": "Song", "artist": "Artist"}

        async def create_process(*args, **kwargs):
            return FakeProcess(args[-1])

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=create_process,
        ) as create_subprocess:
            first = await plugin._prepare_library_voice(song, str(source))
            second = await plugin._prepare_library_voice(song, str(source))

        assert first == second
        assert Path(first).read_bytes() == b"cached-mp3"
        assert create_subprocess.call_count == 1

    asyncio.run(scenario())


def test_direct_voice_failure_falls_back_to_transcoded_base64():
    class FakeProcess:
        returncode = 0

        def __init__(self, output_path):
            self.output_path = Path(output_path)

        async def communicate(self):
            self.output_path.write_bytes(b"compact-mp3")
            return b"", b""

    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._is_aiocqhttp_event = lambda event: True

        async def download(url, target, max_bytes=None):
            assert max_bytes == 200 * 1024 * 1024
            Path(target).write_bytes(b"RIFF\x00\x00\x00\x00WAVEraw-audio")
            return True

        plugin.music = SimpleNamespace(download_audio=AsyncMock(side_effect=download))
        event = FakeEvent()
        call_action = AsyncMock(side_effect=[
            RuntimeError("No decodable audio stream: Decoder not found"),
            {"status": "ok", "retcode": 0},
        ])
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action))
        song = {"name": "Song", "artist": "Artist"}

        async def create_process(*args, **kwargs):
            return FakeProcess(args[-1])

        with patch("asyncio.create_subprocess_exec", side_effect=create_process):
            result = await plugin._send_voice(
                event,
                song,
                "https://music.example/song.wav",
            )

        assert result is True
        assert event.sent == []
        assert call_action.await_count == 2
        fallback_payload = call_action.await_args_list[1].kwargs["message"]
        assert fallback_payload[1] == {
            "type": "record",
            "data": {"file": "base64://Y29tcGFjdC1tcDM="},
        }

    asyncio.run(scenario())


def test_direct_voice_failure_aborts_without_unbounded_record_from_url():
    from astrbot_plugin_atri_music.core.music_api import DownloadTooLargeError

    class FailedProcess:
        returncode = 1

        async def communicate(self):
            return b"", b"Invalid data found when processing input"

    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._is_aiocqhttp_event = lambda event: True
        song = {"name": "Song", "artist": "Artist"}

        # 1. Oversized remote audio aborts cleanly without sending base64.
        event = FakeEvent()
        call_action = AsyncMock(side_effect=RuntimeError("ActionFailed"))
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action))
        plugin.music = SimpleNamespace(
            download_audio=AsyncMock(side_effect=DownloadTooLargeError())
        )
        assert await plugin._send_voice(event, song, "https://music.example/huge.flac") is False
        assert event.sent == []
        assert call_action.await_count == 1

        # 2. Encrypted .ncm payload is rejected before invoking ffmpeg.
        async def download_ncm(url, target, max_bytes=None):
            Path(target).write_bytes(b"CTENFDAMencrypted")
            return True

        plugin.music = SimpleNamespace(download_audio=AsyncMock(side_effect=download_ncm))
        with patch("asyncio.create_subprocess_exec") as create_proc:
            assert await plugin._send_voice(event, song, "https://music.example/a.ncm") is False
            create_proc.assert_not_called()
        assert event.sent == []

        # 3. ffmpeg decode failure aborts cleanly without Record.fromURL fallback.
        async def download_bad(url, target, max_bytes=None):
            Path(target).write_bytes(b"\x00\x01\x02\x03not-audio-bytes")
            return True

        plugin.music = SimpleNamespace(download_audio=AsyncMock(side_effect=download_bad))
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=FailedProcess())):
            assert await plugin._send_voice(event, song, "https://music.example/bad.bin") is False
        assert event.sent == []

        # 4. Missing ffmpeg allows small MP3 only and rejects non-MP3 audio.
        async def download_mp3(url, target, max_bytes=None):
            Path(target).write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00\x00\x00mp3")
            return True

        event2 = FakeEvent()
        call_action2 = AsyncMock(side_effect=[
            RuntimeError("ActionFailed"),
            {"status": "ok", "retcode": 0},
        ])
        event2.bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action2))
        plugin.music = SimpleNamespace(download_audio=AsyncMock(side_effect=download_mp3))
        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError()):
            assert await plugin._send_voice(event2, song, "https://music.example/small.mp3") is True
        assert call_action2.await_count == 2
        assert event2.sent == []

        plugin.music = SimpleNamespace(download_audio=AsyncMock(side_effect=download_bad))
        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError()):
            assert await plugin._send_voice(event, song, "https://music.example/raw.flac") is False
        assert event.sent == []

    asyncio.run(scenario())


def test_local_voice_rejects_oversized_base64_payload(tmp_path):
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._is_aiocqhttp_event = lambda event: True
        plugin._send_aiocqhttp_message = AsyncMock()
        oversized = tmp_path / "huge.flac"
        oversized.write_bytes(b"x" * 16)
        plugin._prepare_library_voice = AsyncMock(return_value=str(oversized))
        event = FakeEvent()
        song = {"id": "local:1", "name": "Song", "artist": "Artist"}

        with patch("astrbot_plugin_atri_music.core.transport.MAX_BASE64_VOICE_SIZE", 8):
            result = await plugin._send_voice(event, song, str(oversized))

        assert result is False
        plugin._send_aiocqhttp_message.assert_not_awaited()
        assert event.sent == []

    asyncio.run(scenario())


def test_non_aiocqhttp_remote_voice_uses_compatible_record():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._is_aiocqhttp_event = lambda event: False
        event = FakeEvent()
        song = {"name": "Song", "artist": "Artist"}

        result = await plugin._send_voice(
            event,
            song,
            "https://music.example/song.mp3",
        )

        assert result is True
        assert len(event.sent) == 1

    asyncio.run(scenario())


def test_loading_notice_uses_quality_estimate():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin.music = SimpleNamespace(audio_quality="lossless")
        event = FakeEvent()

        await plugin._send_voice_loading_notice(event)

        assert "无损音质" in event.sent[0]
        assert "20～60 秒" in event.sent[0]

    asyncio.run(scenario())


def test_loading_notice_returns_trackable_message_id():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin.music = SimpleNamespace(audio_quality="exhigh")
        plugin._is_aiocqhttp_event = lambda event: True
        plugin._send_aiocqhttp_message = AsyncMock(return_value=303)
        event = FakeEvent()

        message_id = await plugin._send_voice_loading_notice(event)

        assert message_id == 303

    asyncio.run(scenario())


def test_search_list_message_id_is_stored_for_recall():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        songs = [{"id": 1, "name": "Song", "artist": "Artist"}]
        plugin.music = SimpleNamespace(
            configuration_error="",
            search=AsyncMock(return_value=songs),
            format_search_result=lambda value, operation: "search results",
        )
        plugin.library = SimpleNamespace(search=lambda keyword, limit: [])
        plugin._is_aiocqhttp_event = lambda event: True
        plugin._send_aiocqhttp_message = AsyncMock(return_value=101)
        plugin._set_pending_selection = AsyncMock()
        event = FakeEvent(message="/点歌 Song")

        yielded = [result async for result in plugin.on_search(event)]

        assert yielded == []
        assert "source" not in songs[0]
        plugin._set_pending_selection.assert_awaited_once_with(
            event,
            [dict(songs[0], source="netease")],
            101,
            operation="play",
            query="Song",
        )
        assert event.stopped

    asyncio.run(scenario())


def test_download_filename_uses_song_artist_and_audio_extension():
    filename = MusicPlugin._download_filename(
        {"id": 1, "name": "Song/A", "artist": "Artist:*"},
        "https://music.example/audio/track.flac?token=secret",
    )

    assert filename == "Song_A-Artist__.flac"


def test_download_filename_matches_requested_song_name_and_omits_unknown_artist():
    assert MusicPlugin._download_filename(
        {"id": 1, "name": "周杰伦 - 10.反方向的钟", "artist": "未知歌手", "query": "反方向的钟"},
        "https://music.example/audio/1.wav",
        extension=".wav",
    ) == "反方向的钟.wav"
    assert MusicPlugin._download_filename(
        {"id": 1, "name": "反方向的钟", "artist": "周杰伦", "query": "周杰伦"},
        "https://music.example/audio/1.wav",
        extension=".wav",
    ) == "反方向的钟-周杰伦.wav"
    assert MusicPlugin._download_filename(
        {"id": 1, "name": "反方向的钟", "artist": "未知歌手"},
        "https://music.example/audio/1.wav",
        extension=".wav",
    ) == "反方向的钟.wav"


def test_play_sends_card_voice_file_and_recalls_messages():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._send_song_info = AsyncMock(return_value="")
        audio_url = "https://music.example/audio/track.flac?token=secret"
        plugin.music = SimpleNamespace(
            download_quality="lossless", audio_quality="exhigh",
            get_song_url=AsyncMock(return_value="https://music.example/voice.mp3"),
            get_download_source=AsyncMock(
                return_value=DownloadSource(audio_url, ".flac", "lossless", 35410798)
            ),
            get_cover=AsyncMock(return_value="https://music.example/cover.jpg"),
            download_audio=AsyncMock(return_value=True),
        )
        plugin._send_card = AsyncMock(return_value=True)
        plugin._recall_messages = AsyncMock()
        plugin._send_voice_loading_notice = AsyncMock(return_value=302)
        plugin._send_voice = AsyncMock(return_value=True)
        plugin._send_download_loading_notice = AsyncMock(return_value=303)
        plugin._send_download_file = AsyncMock(return_value=True)
        event = FakeEvent()
        song = {"id": 1, "name": "Song", "artist": "Artist"}

        await plugin._send_song(
            event,
            song,
            cleanup_message_ids=(101, 202),
        )

        plugin._send_song_info.assert_awaited_once()
        assert plugin._send_song_info.await_args.args[:2] == (event, song)
        source_task = plugin._send_song_info.await_args.args[2]
        assert source_task.result() == plugin.music.get_download_source.return_value
        plugin.music.get_download_source.assert_awaited_once_with(1, "lossless")
        plugin._send_card.assert_awaited_once_with(
            event,
            song,
            "https://music.example/voice.mp3",
            "https://music.example/cover.jpg",
        )
        plugin._send_voice.assert_awaited_once_with(event, song, "https://music.example/voice.mp3")
        assert plugin._recall_messages.await_args_list == [
            ((event, 101, 202), {}),
            ((event, 302), {}),
            ((event, 303), {}),
        ]
        download_path = plugin.music.download_audio.await_args.args[1]
        assert download_path.name == "Song-Artist.flac"
        plugin._send_download_file.assert_awaited_once_with(
            event,
            download_path,
            "Song-Artist.flac",
            audio_url,
        )
        assert event.stopped

    asyncio.run(scenario())


def test_aiocq_play_delegates_remote_url_to_napcat():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._send_song_info = AsyncMock(return_value="")
        audio_url = "https://music.example/audio/track.flac?token=secret"
        plugin.music = SimpleNamespace(
            download_quality="lossless", audio_quality="exhigh",
            get_song_url=AsyncMock(return_value="https://music.example/voice.mp3"),
            get_download_source=AsyncMock(
                return_value=DownloadSource(audio_url, ".flac", "lossless", 35410798)
            ),
            get_cover=AsyncMock(return_value="https://music.example/cover.jpg"),
            download_audio=AsyncMock(return_value=True),
        )
        plugin._is_aiocqhttp_event = lambda event: True
        plugin._send_card = AsyncMock(return_value=True)
        plugin._recall_messages = AsyncMock()
        plugin._send_voice_loading_notice = AsyncMock(return_value=302)
        plugin._send_voice = AsyncMock(return_value=True)
        plugin._send_download_loading_notice = AsyncMock(return_value=303)
        plugin._send_aiocqhttp_download_file = AsyncMock(return_value=True)
        event = FakeEvent()
        song = {"id": 1, "name": "Song", "artist": "Artist"}

        await plugin._send_song(event, song)

        plugin._send_aiocqhttp_download_file.assert_awaited_once_with(
            event,
            "Song-Artist.flac",
            audio_url,
            35410798,
        )
        plugin.music.download_audio.assert_not_awaited()
        plugin._recall_messages.assert_awaited_with(event, 303)
        assert event.stopped

    asyncio.run(scenario())


def test_upload_error_checks_group_files_before_retry_and_redacts_log():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        event = FakeEvent()
        url = "https://cdn.example/song?token=secret"
        failed = {"status": "failed", "retcode": 1200, "message": url}
        item = {
            "file_name": "Song.flac", "file_size": 35410798,
            "upload_time": 100, "uploader": "bot",
        }
        for entry, retry in [
            (item, False), (dict(item, upload_time=80), True),
            (dict(item, file_size=6778880), True), (dict(item, uploader="other"), True),
        ]:
            action = AsyncMock(side_effect=[failed, {"files": [entry]}, {"retcode": 0}])
            event.bot = SimpleNamespace(api=SimpleNamespace(call_action=action))
            with patch("astrbot_plugin_atri_music.core.transport.time.time", return_value=100), patch(
                "astrbot_plugin_atri_music.core.transport.logger"
            ) as log:
                assert await plugin._send_aiocqhttp_download_file(
                    event, "Song.flac", url, 35410798
                )
                warning = log.warning.call_args.args[0]
                assert "upload_group_file" in warning and "1200" in warning
                assert "secret" not in warning
            actions = ["upload_group_file", "get_group_root_files"]
            if retry:
                actions.append("send_group_msg")
            assert [call.args[0] for call in action.await_args_list] == actions

    asyncio.run(scenario())


def test_napcat_group_upload_uses_url_instead_of_astrbot_path():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        event = FakeEvent()
        call_action = AsyncMock(return_value={"status": "ok", "retcode": 0})
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action))
        audio_url = "https://music.example/audio/track.flac?token=secret"

        result = await plugin._send_aiocqhttp_download_file(
            event,
            "Song-Artist.flac",
            audio_url,
        )

        assert result is True
        call_action.assert_awaited_once_with(
            "upload_group_file",
            group_id="group",
            file=audio_url,
            name="Song-Artist.flac",
        )

    asyncio.run(scenario())


def test_only_play_command_starts_normal_selection():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        assert not hasattr(plugin, "on_download_search")
        plugin._begin_selection = AsyncMock(return_value=None)
        event = FakeEvent(message="/点歌 Grand Blue")
        assert [result async for result in plugin.on_search(event)] == []
        plugin._begin_selection.assert_awaited_once_with(event, "Grand Blue", operation="play")

    asyncio.run(scenario())


def test_library_upload_metadata_advances_to_file_stage():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._library_uploads = {}
        event = FakeEvent(message="Grand Blue-湘南乃風")
        key = plugin._selection_key(event)
        plugin._library_uploads[key] = LibraryUploadSession()

        await plugin.on_library_upload_input(event)

        session = plugin._library_uploads[key]
        assert session.stage == "file"
        assert session.name == "Grand Blue"
        assert session.artist == "湘南乃風"
        assert "现在请上传一个音频文件" in event.sent[0]
        assert event.stopped
        plugin._clear_library_upload(key)

    asyncio.run(scenario())


def test_library_upload_metadata_recalls_previous_step_messages():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._library_uploads = {}
        plugin._recall_messages = AsyncMock()
        plugin._send_trackable_text = AsyncMock(return_value=303)
        event = FakeEvent(
            message="Grand Blue-湘南乃風",
            message_id=202,
        )
        key = plugin._selection_key(event)
        plugin._library_uploads[key] = LibraryUploadSession(
            message_ids=[101],
        )

        await plugin.on_library_upload_input(event)

        session = plugin._library_uploads[key]
        plugin._recall_messages.assert_awaited_once_with(event, 101, 202)
        assert session.message_ids == [303]
        plugin._send_trackable_text.assert_awaited_once()
        plugin._clear_library_upload(key)

    asyncio.run(scenario())


def test_repeated_library_notice_keeps_existing_prompt():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._recall_messages = AsyncMock()
        plugin._send_trackable_text = AsyncMock(return_value=303)
        event = FakeEvent()
        session = LibraryUploadSession(
            stage="file",
            message_ids=[101],
            notice_text="请上传音频文件",
        )

        await plugin._replace_library_upload_notice(
            event,
            session,
            "请上传音频文件",
            202,
        )

        plugin._recall_messages.assert_awaited_once_with(event, 202)
        plugin._send_trackable_text.assert_not_awaited()
        assert session.message_ids == [101]

    asyncio.run(scenario())


def test_library_upload_ignores_duplicate_message_id():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._library_uploads = {}
        plugin._store_library_file = AsyncMock()
        plugin._replace_library_upload_notice = AsyncMock()
        component = File(name="song.flac", file="song.flac")
        event = FakeEvent(message="", message_id=202, messages=[component])
        key = plugin._selection_key(event)
        plugin._library_uploads[key] = LibraryUploadSession(
            stage="file",
            name="Song",
            artist="Artist",
            processed_message_ids={"202"},
        )

        await plugin.on_library_upload_input(event)

        plugin._store_library_file.assert_not_awaited()
        plugin._replace_library_upload_notice.assert_not_awaited()
        assert event.sent == []
        assert event.stopped

    asyncio.run(scenario())


def test_library_upload_ignores_empty_file_stage_event():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._library_uploads = {}
        plugin._replace_library_upload_notice = AsyncMock()
        event = FakeEvent(message="", message_id=202, messages=[])
        key = plugin._selection_key(event)
        plugin._library_uploads[key] = LibraryUploadSession(
            stage="file",
            name="Song",
            artist="Artist",
            message_ids=[101],
            notice_text="现在请上传一个音频文件，大小不能超过 50 MB",
        )

        await plugin.on_library_upload_input(event)

        plugin._replace_library_upload_notice.assert_not_awaited()
        assert plugin._library_uploads[key].message_ids == [101]
        assert event.sent == []
        assert event.stopped
        plugin._clear_library_upload(key)

    asyncio.run(scenario())


def test_library_upload_rejects_declared_file_over_50_mb():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._library_uploads = {}
        plugin._store_library_file = AsyncMock()
        component = File(name="large.flac", file="large.flac")
        component.size = MAX_LIBRARY_FILE_SIZE + 1
        event = FakeEvent(message="", messages=[component])
        key = plugin._selection_key(event)
        plugin._library_uploads[key] = LibraryUploadSession(
            stage="file",
            name="Song",
            artist="Artist",
        )

        await plugin.on_library_upload_input(event)

        plugin._store_library_file.assert_not_awaited()
        assert "超过 50 MB" in event.sent[0]
        assert key in plugin._library_uploads
        plugin._clear_library_upload(key)

    asyncio.run(scenario())


def test_library_upload_success_recalls_file_prompt_and_upload():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._library_uploads = {}
        plugin._recall_messages = AsyncMock()
        plugin._send_trackable_text = AsyncMock(return_value=303)
        plugin._store_library_file = AsyncMock(return_value={
            "name": "Song",
            "artist": "Artist",
            "size_bytes": 1024,
        })
        component = File(name="song.flac", file="song.flac")
        event = FakeEvent(
            message="",
            message_id=202,
            messages=[component],
        )
        key = plugin._selection_key(event)
        plugin._library_uploads[key] = LibraryUploadSession(
            stage="file",
            name="Song",
            artist="Artist",
            message_ids=[101],
        )

        await plugin.on_library_upload_input(event)

        assert key not in plugin._library_uploads
        plugin._recall_messages.assert_awaited_once_with(event, 101, 202)
        assert "曲库上传完成" in plugin._send_trackable_text.await_args.args[1]

    asyncio.run(scenario())


def test_store_library_file_persists_local_audio(tmp_path):
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin.library = LocalMusicLibrary(tmp_path)
        plugin.music = SimpleNamespace()
        source = tmp_path / "upload.flac"
        source.write_bytes(b"fLaC-audio-data")
        component = File(name="Original.flac", file=str(source))

        song = await plugin._store_library_file(
            component,
            "Song",
            "Artist",
        )

        assert song["source"] == "library"
        assert Path(song["path"]).read_bytes() == b"fLaC-audio-data"
        assert plugin.library.search("Song Artist")[0]["id"] == song["id"]

    asyncio.run(scenario())


def test_play_search_merges_library_before_netease_results():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        local_song = {
            "id": "local:1",
            "name": "Song",
            "artist": "Artist",
            "source": "library",
            "path": "library.flac",
        }
        plugin.library = SimpleNamespace(search=lambda keyword, limit: [local_song])
        plugin.music = SimpleNamespace(
            configuration_error="",
            search=AsyncMock(return_value=[
                {"id": 1, "name": "Song", "artist": "Artist"},
                {"id": 2, "name": "Song 2", "artist": "Artist 2"},
            ]),
            format_search_result=lambda songs, operation: "search results",
        )
        plugin._is_aiocqhttp_event = lambda event: True
        plugin._send_aiocqhttp_message = AsyncMock(return_value=101)
        plugin._set_pending_selection = AsyncMock()
        event = FakeEvent(message="/点歌 Song")

        error = await plugin._begin_selection(event, "Song", operation="play")

        assert error is None
        pending_songs = plugin._set_pending_selection.await_args.args[1]
        assert pending_songs == [
            local_song,
            {
                "id": 2,
                "name": "Song 2",
                "artist": "Artist 2",
                "source": "netease",
            },
        ]

    asyncio.run(scenario())


def test_group_selection_sends_library_original_without_online_requests(tmp_path):
    async def scenario():
        plugin = MusicPlugin(None, {})
        plugin.library = LocalMusicLibrary(tmp_path)
        staged = plugin.library.create_staging_path(".opus")
        staged.write_bytes(b"mock")
        song = plugin.library.add_song("Song", "Artist", "test.opus", staged, ".opus", 4)
        plugin._send_voice = AsyncMock(return_value=True)
        plugin._send_library_loading_notice = AsyncMock(return_value=None)
        plugin.music.get_download_source = AsyncMock()
        event = FakeEvent()
        await plugin._set_pending_selection(event, [song], 103)
        await plugin.on_selection(event)
        await asyncio.gather(*plugin._background_tasks)
        assert len(event.sent) == 1
        file = event.sent[0][0]
        assert isinstance(file, File) and file.name == "Song-Artist.opus"
        assert Path(file.file).read_bytes() == b"mock"
        private = FakeEvent(group="")
        await plugin._send_song(private, song)
        assert not private.sent
        assert plugin._send_voice.await_count == 2
        plugin.music.get_download_source.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(scenario())


def test_library_song_uses_stored_file_and_cleans_messages():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        stored_song = {
            "id": "local:1",
            "name": "Song",
            "artist": "Artist",
            "source": "library",
            "path": "library.flac",
        }
        plugin.library = SimpleNamespace(get_song=lambda song_id: stored_song)
        plugin._recall_messages = AsyncMock()
        plugin._send_library_loading_notice = AsyncMock(return_value=303)
        plugin._send_voice = AsyncMock(return_value=True)
        event = FakeEvent()

        result = await plugin._send_library_song(
            event,
            stored_song,
            cleanup_message_ids=(101, 202),
        )

        assert result is True
        plugin._send_voice.assert_awaited_once_with(
            event,
            stored_song,
            "library.flac",
        )
        assert plugin._recall_messages.await_args_list == [
            ((event, 101, 202), {}),
            ((event, 303), {}),
        ]
        assert event.stopped

    asyncio.run(scenario())

def test_poster_precedes_music_and_failures_do_not_block_voice():
    async def run():
        plugin = MusicPlugin(None, {})
        plugin._is_aiocqhttp_event = lambda event: True
        song = {"id": 1, "name": "Song", "artist": "Artist"}
        info = SongInfo(1, "Song", "Artist", cover="https://p1.music.126.net/a.jpg")
        plugin.music.get_song_url = AsyncMock(return_value="https://cdn.example/1")
        plugin.music.get_download_source = AsyncMock(return_value=None)
        plugin.music.get_cover = AsyncMock(return_value="")
        plugin.music.get_song_info = AsyncMock(return_value=(info, b""))
        plugin._send_card = AsyncMock(return_value=False)
        plugin._send_voice = AsyncMock(return_value=True)
        event = FakeEvent()
        plugin._send_aiocqhttp_message = AsyncMock(side_effect=RuntimeError())
        await plugin._send_song(event, song)
        segment = plugin._send_aiocqhttp_message.await_args.args[1][0]
        assert segment["type"] == "image"
        assert segment["data"]["file"].startswith("base64://iVBOR")
        plugin._send_card.assert_awaited_once_with(event, song, "https://cdn.example/1", info.cover)
        plugin.music.get_cover.assert_not_awaited()
        plugin._send_voice.assert_awaited_once()
        plugin.cfg["song_info_poster"] = False
        await plugin._send_song(FakeEvent(), song)
        plugin.music.get_song_info.assert_awaited_once()
        assert plugin._send_voice.await_count == 2
        await plugin.terminate()

    asyncio.run(run())


def test_play_poster_shows_selected_quality_and_precedes_voice_and_file():
    async def run():
        plugin = MusicPlugin(None, {})
        plugin._is_aiocqhttp_event = lambda event: True
        source = DownloadSource("https://cdn.example/song", ".mp3", "exhigh", 1048576)
        info = SongInfo(1, "Song", "Artist", cover="https://p1.music.126.net/a.jpg")
        plugin.music.get_download_source = AsyncMock(return_value=source)
        plugin.music.get_song_url = AsyncMock(return_value="https://cdn.example/voice")
        plugin.music.get_lyrics = AsyncMock(return_value=None)
        plugin.music.get_song_info = AsyncMock(return_value=(info, b""))
        stages = []

        async def send(event, chain):
            stages.append(chain[0]["type"])

        async def card(*args):
            stages.append("card")

        async def voice(*args):
            stages.append("voice")
            return True

        plugin._send_voice = voice

        async def upload(*args):
            stages.append("file")
            return True

        plugin._send_aiocqhttp_message = send
        plugin._send_card = card
        plugin._send_aiocqhttp_download_file = upload
        with patch(
            "astrbot_plugin_atri_music.core.song_poster.render_poster",
            return_value=b"image"
        ) as render:
            await plugin._send_song(
                FakeEvent(), {"id": 1, "name": "Song", "artist": "Artist"}
            )
            render.assert_called_once_with(info, b"", "极高音质   ·   MP3   ·   1.0 MiB")
        assert stages == ["image", "card", "voice", "text", "file"]
        await plugin.terminate()

    asyncio.run(run())
