import asyncio
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest

from test_selection import FakeEvent, MusicPlugin
from astrbot_plugin_atri_music.core.local_library import LocalMusicLibrary
from astrbot_plugin_atri_music.core.statistics import MusicHistory


SCOPE = ("bot", "group", "user")
SONG = {"id": 7, "name": "First", "artist": "Artist"}


@pytest.fixture
def plugin(tmp_path):
    instance = MusicPlugin(None, {"nodejs_base_url": "https://music.example"})
    instance.history = MusicHistory(tmp_path)
    instance.library = LocalMusicLibrary(tmp_path)
    instance.music._get_json = AsyncMock(return_value=None)
    instance._send_song = AsyncMock(return_value=True)
    instance._is_aiocqhttp_event = lambda event: False
    return instance


def record(plugin, song=SONG, scope=SCOPE, kind="点歌", ok=True):
    plugin.history.record(*scope, kind, song, ok, False, "", "")


def test_favorites_persist_and_are_scoped(plugin, tmp_path):
    h = plugin.history
    song = dict(SONG, url="secret", path="secret", credits="Artist / Guest")
    assert h.add_favorite(SCOPE, song)
    assert not h.add_favorite(SCOPE, song)
    h = MusicHistory(tmp_path)
    row, = h.favorites(SCOPE)
    assert row["artist"] == "Artist / Guest" and row["id"] == 7
    for other in (("bot2", "group", "user"), ("bot", "other", "user"),
                  ("bot", "group", "other")):
        assert not h.favorites(other)
        assert not h.remove_favorite(other, row["favorite_id"])
    with closing(sqlite3.connect(h.path)) as db:
        assert "secret" not in str(db.execute("SELECT * FROM favorites").fetchall())
    assert h.remove_favorite(SCOPE, row["favorite_id"])
    assert not h.favorites(SCOPE)


def test_last_personal_request_and_replay(plugin):
    async def run():
        record(plugin, kind="AI")
        other = dict(SONG, id=99)
        record(plugin, other, ok=False)
        record(plugin, other, kind="分享")
        record(plugin, other, scope=("bot", "group", "other"))
        record(plugin, other, scope=("bot", "other", "user"))
        event = FakeEvent("/收藏歌曲")
        await plugin.on_favorite(event)
        await plugin.on_favorite(event)
        assert "已收藏" in event.sent[0] and "已经" in event.sent[1]
        await plugin.on_replay(FakeEvent("/再听一次"))
        assert plugin._send_song.await_args.args[1]["id"] == 7
        assert plugin.history.favorites(SCOPE)[0]["id"] == 7
        await plugin.terminate()

    asyncio.run(run())


def test_search_favorite_does_not_play_and_list_selects(plugin):
    async def run():
        plugin.cfg["record_group_music"] = False
        plugin.music.search = AsyncMock(return_value=[dict(SONG)])
        event = FakeEvent("/收藏歌曲 First Artist")
        await plugin.on_favorite(event)
        plugin.music.search.assert_awaited_once_with("First Artist")
        assert "收藏" in event.sent[0]
        await plugin.on_selection(FakeEvent("1", sender="other"))
        assert not plugin.history.favorites(SCOPE)
        await plugin.on_selection(FakeEvent("1"))
        plugin._send_song.assert_not_awaited()
        listing = FakeEvent("/我的收藏")
        await plugin.on_favorites(listing)
        assert "First" in listing.sent[0] and "#1" in listing.sent[0]
        await plugin.on_selection(FakeEvent("1"))
        assert plugin._send_song.await_args.args[1]["id"] == 7
        await plugin.on_favorites(listing)
        await plugin.on_unfavorite(FakeEvent("/取消收藏 1"))
        assert not plugin.history.favorites(SCOPE)
        assert not plugin._pending_selections
        await plugin.terminate()

    asyncio.run(run())


def test_paging_and_random_sources(plugin):
    async def run():
        for i in range(1, 12):
            plugin.history.add_favorite(SCOPE, dict(SONG, id=i, name=f"Song{i}"))
        event = FakeEvent("/我的收藏 2")
        await plugin.on_favorites(event)
        assert "Song1 " in event.sent[0] and "Song2 " not in event.sent[0]
        await plugin.on_random_song(FakeEvent("/随机点歌 收藏"))
        assert plugin._send_song.await_args.args[1]["id"] in range(1, 12)
        assert not plugin._pending_selections
        record(plugin, dict(SONG, id=49), scope=("bot", "group", "other"))
        record(plugin, kind="日推")
        await plugin.on_random_song(FakeEvent("/随机点歌"))
        assert plugin._send_song.await_args.args[1]["id"] == 49
        plugin.music.search = AsyncMock(return_value=[dict(SONG)])
        await plugin.on_random_song(FakeEvent("/随机点歌 Artist"))
        assert plugin._send_song.await_args.args[1]["id"] == 7
        await plugin.terminate()

    asyncio.run(run())


def test_local_fallback_and_same_artist_never_query_remote(plugin):
    async def run():
        for title in ("One", "Two"):
            path = plugin.library.create_staging_path(".mp3")
            path.write_bytes(title.encode())
            song = plugin.library.add_song(title, "Artist", "demo.mp3", path, ".mp3", path.stat().st_size)
        await plugin.on_random_song(FakeEvent("/随机点歌"))
        assert plugin._send_song.await_args.args[1]["source"] == "library"
        record(plugin, song)
        await plugin.on_favorite(FakeEvent("/收藏歌曲"))
        restored, = plugin.history.favorites(SCOPE)
        assert restored["id"] == song["id"] and "path" not in restored
        event = FakeEvent("/相似歌曲")
        await plugin.on_similar(event)
        assert "同歌手推荐" in event.sent[0] and "One" in event.sent[0]
        pending = plugin._pending_selections[plugin._selection_key(event)]
        assert [s["name"] for s in pending.songs] == ["One"]
        plugin.music._get_json.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(run())


def test_similar_filters_seed_duplicates_and_bad_rows(plugin):
    async def run():
        record(plugin)
        plugin.music._get_json.return_value = {"code": 200, "songs": [
            None, SONG, {"id": -1}, {"id": True}, {"id": 10, "name": []},
            {"id": "8", "name": "Second", "ar": [{"name": "Guest"}]},
            {"id": 8, "name": "again"},
        ]}
        event = FakeEvent("/相似歌曲")
        await plugin.on_similar(event)
        assert plugin.music._get_json.await_args.args[0].endswith("/simi/song")
        assert "Second - Guest" in event.sent[0] and "again" not in event.sent[0]
        plugin._send_song.assert_not_awaited()
        await plugin.on_selection(FakeEvent("1"))
        assert plugin._send_song.await_args.args[1]["id"] == 8
        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("response", [None, [], {"code": 500}, {"code": 200, "songs": {}}])
def test_similar_falls_back_to_matching_artist(plugin, response):
    async def run():
        plugin.music._get_json.return_value = response
        plugin.music.search = AsyncMock(return_value=[
            SONG, dict(SONG, id=8, artist="Other"), dict(SONG, id=9, artist="artist"),
        ])
        songs, label = await plugin._recommend(SONG)
        assert label == "同歌手推荐" and [s["id"] for s in songs] == [9]

    asyncio.run(run())


def test_private_disabled_and_missing_records(plugin):
    async def run():
        private = FakeEvent("/收藏歌曲", group="")
        await plugin.on_favorite(private)
        assert "群聊" in private.sent[0] and not plugin.history.path.exists()
        event = FakeEvent("/再听一次")
        await plugin.on_replay(event)
        assert "先用" in event.sent[0]
        plugin.cfg["record_group_music"] = False
        plugin.history.requested_song = Mock(side_effect=AssertionError)
        await plugin.on_replay(event)
        assert "关闭" in event.sent[-1]
        await plugin.on_random_song(FakeEvent("/随机点歌"))
        plugin._send_song.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(run())


def test_upgrade_keeps_history_and_cleanup_keeps_favorites(plugin):
    from datetime import datetime

    from astrbot_plugin_atri_music.core.daily import BEIJING

    with closing(sqlite3.connect(plugin.history.path)) as db, db:
        db.execute("""CREATE TABLE deliveries (
            stamp TEXT, platform TEXT, chat TEXT, sender TEXT, kind TEXT,
            provider TEXT, track TEXT, title TEXT, artist TEXT,
            voice INTEGER, file INTEGER, quality TEXT, reason TEXT
        )""")
        db.execute("""INSERT INTO deliveries VALUES (
            ?, 'bot','group','user','点歌','网易云','7','First','Artist',1,0,'',''
        )""", (datetime.now(BEIJING).isoformat(),))
    old = plugin.history.requested_song(SCOPE)
    assert old["id"] == 7
    assert plugin.history.add_favorite(SCOPE, old)
    with closing(sqlite3.connect(plugin.history.path)) as db, db:
        db.execute("UPDATE deliveries SET stamp='2000-01-01'")
    record(plugin, dict(SONG, id=8))
    assert plugin.history.requested_song(SCOPE)["id"] == 8
    assert plugin.history.favorites(SCOPE)[0]["id"] == 7
    with closing(sqlite3.connect(plugin.history.path)) as db:
        assert db.execute("SELECT count(*) FROM deliveries").fetchone() == (1,)


def test_replay_resolves_fresh_media_and_counts_once(tmp_path):
    import test_parallel_media as media

    async def run():
        plugin = media.make_plugin("lossless", "lossless")
        plugin.history = MusicHistory(tmp_path)
        record(plugin)
        plugin.music._get_json = AsyncMock(return_value=media.response("lossless"))
        await plugin.on_replay(FakeEvent("/再听一次"))
        plugin.music._get_json.assert_awaited_once()
        plugin._send_voice.assert_awaited_once()
        plugin._send_aiocqhttp_download_file.assert_awaited_once()
        assert "点歌 2/2" in plugin.history.report("bot", "group")
        await plugin.terminate()

    asyncio.run(run())
