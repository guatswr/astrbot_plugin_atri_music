"""Offline contracts for source routing, delivery, and shutdown."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

import test_parallel_media as media
from test_selection import FakeEvent
from astrbot_plugin_atri_music.core.delivery import send_channels
from astrbot_plugin_atri_music.core.sources import DownloadSource, Media, SourceRegistry, Track
from astrbot_plugin_atri_music.core.statistics import MusicHistory


def provider():
    return Mock(
        search=AsyncMock(return_value=[Track("album:7", "Sample", "Test")]),
        resolve=AsyncMock(return_value=Media(
            media.MP3, DownloadSource(media.FLAC, ".flac", "lossless")
        )),
        close=AsyncMock(),
    )


def configured(tmp_path):
    plugin = media.make_plugin()
    plugin.history = MusicHistory(tmp_path)
    plugin.library.search = Mock(return_value=[])
    plugin.music.search = AsyncMock(return_value=[])
    plugin.music._get_json = AsyncMock(side_effect=AssertionError("unexpected built-in lookup"))
    plugin._schedule_lyrics = Mock()
    plugin._send_aiocqhttp_message = AsyncMock(return_value=1)
    source = provider()
    plugin.register_source("demo", source)
    return plugin, source


def test_extension_selection_favorite_replay_and_reload(tmp_path):
    async def run():
        plugin, source = configured(tmp_path)
        event = FakeEvent("/点歌 Sample")
        assert not [reply async for reply in plugin.on_search(event)]
        assert "[demo]" in plugin._send_aiocqhttp_message.await_args.args[1][0]["data"]["text"]
        await plugin.on_selection(FakeEvent("1"))
        plugin._send_card.assert_not_awaited()
        plugin._send_song_info.assert_not_awaited()
        plugin._schedule_lyrics.assert_not_called()
        assert plugin._send_voice.await_args.args[2] == media.MP3
        assert plugin._send_aiocqhttp_download_file.await_args.args[2] == media.FLAC
        source.resolve.assert_awaited_once_with("album:7", "lossless")
        await plugin.on_favorite(FakeEvent("/收藏歌曲"))
        await plugin.terminate()
        source.close.assert_awaited_once()

        other, other_source = configured(tmp_path)
        saved, = other.history.favorites(("bot", "group", "user"))
        assert saved["source"] == "demo" and saved["id"] == "album:7"
        await other.on_replay(FakeEvent("/再听一次"))
        await other.on_random_song(FakeEvent("/随机点歌 收藏"))
        assert other_source.resolve.await_count == 2
        assert "点歌 3/3" in other.history.report("bot", "group")
        assert await other._recommend(saved) == ([], "")
        other.music._get_json.assert_not_awaited()
        await other.terminate()

    asyncio.run(run())


def test_extension_ai_private_and_broadcast_boundaries(tmp_path):
    async def run():
        plugin, source = configured(tmp_path)
        assert "Sample" in await plugin.play_song(FakeEvent(), "Sample")
        song, = await plugin._find_songs("Sample", "play")
        await plugin._send_song(FakeEvent(group=""), song)
        assert [c.args for c in source.resolve.await_args_list] == [("album:7", None)] * 2
        plugin._send_aiocqhttp_download_file.assert_not_awaited()
        source.search.reset_mock()
        assert not await plugin._find_songs("Sample", "broadcast")
        source.search.assert_not_awaited()
        plugin.music._get_json.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(run())


def test_missing_provider_never_uses_builtin_id(tmp_path):
    async def run():
        plugin, _ = configured(tmp_path)
        song = dict(media.SONG, source="removed", id="7")
        assert not await plugin._send_song(FakeEvent(), song)
        plugin._send_voice.assert_not_awaited()
        plugin.music._get_json.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("key", ["netease", "link", "library", "bad key", "", "demo"])
def test_reserved_or_duplicate_source_key(key):
    registry = SourceRegistry()
    registry.register("demo", provider())
    with pytest.raises(ValueError):
        registry.register(key, provider())


def test_bad_provider_does_not_break_other_sources_or_close(tmp_path):
    async def run():
        plugin, source = configured(tmp_path)
        broken = provider()
        broken.search.side_effect = TimeoutError()
        broken.close.side_effect = RuntimeError()
        plugin.register_source("broken", broken)
        source.search.return_value += [None, {}, Track("../bad", "invalid", "artist")]
        plugin.music.search.return_value = [media.SONG]
        songs = await plugin._find_songs("test", "play")
        assert [s["source"] for s in songs] == ["netease", "demo"]
        source.resolve.side_effect = TimeoutError()
        assert not await plugin._send_song(FakeEvent(), songs[1])
        await plugin.terminate()
        source.close.assert_awaited_once()
        broken.close.assert_awaited_once()

    asyncio.run(run())


def test_extension_validates_urls_and_uses_file_fallback(tmp_path):
    async def run():
        plugin, source = configured(tmp_path)
        song, = await plugin._find_songs("test", "play")
        for value in [None, {}, Media("file:///test"), Media("https://abc:def@example.test/a"),
                      Media("", DownloadSource(media.FLAC, ".exe", "lossless"))]:
            source.resolve.return_value = value
            assert not await plugin._send_song(FakeEvent(), song)
        plugin._send_voice.assert_not_awaited()
        source.resolve.return_value = Media("", DownloadSource(media.FLAC, ".flac", "lossless"))
        assert await plugin._send_song(FakeEvent(), song)
        assert plugin._send_voice.await_args.args[2] == media.FLAC
        await plugin.terminate()

    asyncio.run(run())


def test_media_channel_isolation_and_cancellation():
    async def run():
        good = AsyncMock(return_value=True)
        bad = AsyncMock(side_effect=RuntimeError("failed"))
        assert await send_channels(good(), bad()) == (True, False)
        assert await send_channels(bad(), good()) == (False, True)
        assert not (await send_channels(bad())).delivered
        started = asyncio.Event()
        running = set()

        async def wait(label):
            running.add(label)
            if len(running) == 2:
                started.set()
            try:
                await asyncio.Event().wait()
            finally:
                running.remove(label)

        task = asyncio.create_task(send_channels(wait("voice"), wait("file")))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not running

    asyncio.run(run())


def test_builtin_and_extension_ids_do_not_collide(tmp_path):
    history = MusicHistory(tmp_path)
    scope = ("bot", "group", "user")
    for source in ("netease", "demo"):
        assert history.add_favorite(scope, dict(media.SONG, source=source))
    saved = history.favorites(scope)
    assert [(s["source"], s["id"]) for s in saved] == [("demo", "7"), ("netease", 7)]


def test_extension_without_netease_configuration(tmp_path):
    async def run():
        plugin, source = configured(tmp_path)
        plugin.music.base_url = ""
        song, = await plugin._find_songs("test", "play")
        plugin.music.search.assert_not_awaited()
        plugin._send_voice.side_effect = RuntimeError("voice")
        assert await plugin._send_song(FakeEvent(), song)
        plugin._send_aiocqhttp_download_file.assert_awaited_once()
        source.resolve.assert_awaited_once()
        assert "点歌 1/1 次，语音 0，文件 1" in plugin.history.report("bot", "group")
        await plugin.terminate()

    asyncio.run(run())
