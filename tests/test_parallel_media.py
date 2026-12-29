import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from test_selection import DownloadSource, FakeEvent, MusicPlugin, SongInfo


SONG = {"id": 7, "name": "Test", "artist": "Artist"}
FLAC = "https://cdn.example/test.flac"
MP3 = "https://cdn.example/test.mp3"


def make_plugin(voice="exhigh", file="lossless"):
    plugin = MusicPlugin(None, {
        "nodejs_base_url": "https://api.example",
        "audio_quality": voice,
        "download_quality": file,
    })
    plugin._is_aiocqhttp_event = lambda event: True
    plugin._send_song_info = AsyncMock(return_value="cover")
    plugin._send_card = AsyncMock(return_value=True)
    plugin._send_voice_loading_notice = AsyncMock(return_value=10)
    plugin._send_download_loading_notice = AsyncMock(return_value=11)
    plugin._send_voice = AsyncMock(return_value=True)
    plugin._send_aiocqhttp_download_file = AsyncMock(return_value=True)
    plugin._recall_messages = AsyncMock()
    plugin._schedule_lyrics = lambda *args: None
    return plugin


def response(quality, **fields):
    lossless = quality == "lossless"
    row = {
        "id": 7, "code": 200, "level": quality,
        "url": FLAC if lossless else MP3,
        "type": "flac" if lossless else "mp3",
        "br": 950000 if lossless else 320000,
    }
    return {"code": 200, "data": [{**row, **fields}]}


@pytest.mark.parametrize("voice,file,queries", [
    ("lossless", "lossless", 1),
    ("exhigh", "exhigh", 1),
    ("exhigh", "lossless", 2),
])
def test_source_queries_shared_only_within_one_delivery(voice, file, queries):
    async def run():
        plugin = make_plugin(voice, file)

        async def fetch(url, *, params, use_auth):
            assert use_auth and url.endswith("/song/url/v1")
            return response(params["level"])

        plugin.music._get_json = AsyncMock(side_effect=fetch)
        for count in (1, 2):
            event = FakeEvent(message_id=count)
            assert await plugin._send_song(event, dict(SONG))
            assert plugin.music._get_json.await_count == count * queries
            voice_url = FLAC if voice == "lossless" else MP3
            assert plugin._send_voice.await_args.args[2] == voice_url
            assert plugin._send_card.await_args.args[2] == voice_url
            assert plugin._send_aiocqhttp_download_file.await_args.args[2] == (
                FLAC if file == "lossless" else MP3
            )
        await plugin.terminate()

    asyncio.run(run())


def test_same_quality_preview_fallback_is_shared_and_not_uploaded():
    async def run():
        plugin = make_plugin("exhigh", "exhigh")
        plugin.music._get_json = AsyncMock(side_effect=[
            response("exhigh", freeTrialInfo={"end": 30}, url="https://cdn.example/preview"),
            response("exhigh"),
        ])
        await plugin._send_song(FakeEvent(), dict(SONG))
        assert [c.args[0].split(".example/")[1] for c in plugin.music._get_json.await_args_list] == [
            "song/url/v1", "song/url",
        ]
        assert plugin._send_voice.await_args.args[2] == MP3
        assert plugin._send_aiocqhttp_download_file.await_args.args[2] == MP3
        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("same_quality", [True, False])
def test_voice_does_not_wait_for_file_and_both_sends_overlap(same_quality):
    async def run():
        plugin = make_plugin("lossless" if same_quality else "exhigh")
        del plugin._send_song_info
        plugin.music.get_song_info = AsyncMock(return_value=(SongInfo(7, "Test", "Artist"), b""))
        plugin.music.get_cover = AsyncMock(return_value="cover")
        plugin._send_aiocqhttp_message = AsyncMock()
        voice_started = asyncio.Event()
        file_started = asyncio.Event()
        finished = []

        async def probe(url):
            await voice_started.wait()
            return "flac"

        async def fetch(url, *, params, use_auth):
            level = params["level"]
            if level == "lossless" and not same_quality:
                await voice_started.wait()
            return response(level, encodeType="mp3")

        async def voice(*args):
            voice_started.set()
            await file_started.wait()
            finished.append("voice")
            return True

        async def upload(*args):
            file_started.set()
            finished.append("file")
            return True

        plugin.music._get_json = AsyncMock(side_effect=fetch)
        plugin.music._probe_format = AsyncMock(side_effect=probe)
        plugin._send_voice = voice
        plugin._send_aiocqhttp_download_file = upload
        plugin._schedule_lyrics = lambda *args: finished.append("lyrics")
        with patch("astrbot_plugin_atri_music.core.song_poster.render_poster",
                   return_value=b"test") as render:
            sent = await asyncio.wait_for(plugin._send_song(FakeEvent(), dict(SONG)), 2)
            assert sent and render.call_args.args[2] == ""
        assert finished == ["file", "voice", "lyrics"]
        assert plugin.music._get_json.await_count == (1 if same_quality else 2)
        plugin.music._probe_format.assert_awaited_once_with(FLAC)
        assert {c.args[1] for c in plugin._recall_messages.await_args_list
                if len(c.args) == 2} == {10, 11}
        await plugin.terminate()

    asyncio.run(run())


def test_cancel_during_card_preparation_cleans_up_pending_file_lookup():
    async def run():
        plugin = make_plugin()
        started, stopped = asyncio.Event(), asyncio.Event()

        async def lookup(*args):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def poster(*args):
            started.set()
            await asyncio.Event().wait()

        plugin.music.get_song_url = AsyncMock(return_value=MP3)
        plugin.music.get_download_source = lookup
        plugin._send_song_info = poster
        task = asyncio.create_task(plugin._send_song(FakeEvent(), dict(SONG)))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()
        plugin._send_aiocqhttp_download_file.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(run())


def test_card_share_voice_does_not_wait_for_file_source():
    async def run():
        plugin = make_plugin()
        voice_started = asyncio.Event()

        async def lookup(*args):
            await voice_started.wait()
            return DownloadSource(FLAC, ".flac", "lossless")

        async def record(event, message):
            assert message[0]["type"] == "record"
            voice_started.set()

        plugin.music.get_song_url = AsyncMock(return_value=MP3)
        plugin.music.get_download_source = lookup
        plugin._send_aiocqhttp_message = record
        await asyncio.wait_for(plugin._upload_card_song(FakeEvent(), dict(SONG)), 2)
        plugin._send_aiocqhttp_download_file.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["daily", "library", "broadcast"])
def test_other_group_sends_overlap(mode):
    async def run():
        plugin = make_plugin()
        event = FakeEvent()
        source = DownloadSource(FLAC, ".flac", "lossless")
        voice_started, file_started = asyncio.Event(), asyncio.Event()

        async def voice(*args):
            voice_started.set()
            await file_started.wait()
            return True

        async def upload(*args):
            file_started.set()
            await voice_started.wait()
            return True

        plugin._send_record = plugin._send_voice = voice
        plugin._send_aiocqhttp_download_file = plugin._send_download_file = upload
        plugin.music.get_song_url = AsyncMock(return_value=MP3)
        if mode == "daily":
            await plugin._send_daily_media(event, SONG, source)
        elif mode == "library":
            stored = dict(SONG, source="library", path="local.flac")
            plugin.library = SimpleNamespace(get_song=lambda _: stored)
            plugin._send_library_loading_notice = AsyncMock(return_value=None)
            assert await plugin._send_song(event, stored)
        else:
            group = SimpleNamespace(group_id=123, group_name="Test")

            async def lookup():
                await voice_started.wait()
                return source

            result = await plugin._deliver_broadcast_to_group(
                event, group, greeting="", card_json="", voice_url=MP3, song=SONG,
                file_task=asyncio.create_task(lookup()), lyrics_nodes=[], lyrics_text="",
            )
            assert result.voice_ok and result.file_ok
        assert voice_started.is_set() and file_started.is_set()
        await plugin.terminate()

    asyncio.run(asyncio.wait_for(run(), 2))
