import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import test_parallel_media as media
from test_selection import FakeEvent
from astrbot_plugin_atri_music.core.cloud import CLOUD, CloudCatalog
from astrbot_plugin_atri_music.core.music_api import MusicAPI
from astrbot_plugin_atri_music.core.statistics import MusicHistory


ROW = {"songId": "7", "songName": "Private", "artist": "Artist", "album": "Demo"}
PAGE = {"code": 200, "data": [ROW], "count": 1, "hasMore": False}


def event(message, admin=False, group="123"):
    e = FakeEvent(message, group=group)
    e.is_admin = lambda: admin
    return e


def configured(tmp_path):
    plugin = media.make_plugin("lossless", "lossless")
    plugin.cfg.update(cloud_enabled=True, cloud_groups="123, 456")
    plugin.history = MusicHistory(tmp_path)
    plugin.library.search = Mock(return_value=[])
    plugin.music.cookie = "dummy"
    plugin.music._get_json = AsyncMock(return_value=PAGE)
    plugin.music.search = AsyncMock(return_value=[])
    plugin.music.get_cover = AsyncMock(return_value="")
    plugin._send_aiocqhttp_message = AsyncMock(return_value=10)
    plugin._schedule_lyrics = Mock()
    return plugin


async def command(plugin, e):
    return [result async for result in plugin.on_search(e)]


def test_cloud_schema_opt_in():
    schema = json.loads((Path(__file__).parents[1] / "_conf_schema.json").read_text("utf8"))
    assert schema["cloud_enabled"]["default"] is False
    assert schema["cloud_groups"]["default"] == ""


def test_page_merge_single_refresh_and_force():
    async def run():
        api = MusicAPI("https://api.example", cookie="secret")
        api._get_json = AsyncMock(side_effect=[
            dict(PAGE, data=[ROW, None], count=3, hasMore=True, size="1073741824",
                 maxSize="2147483648"),
            dict(PAGE, data=[ROW, {"simpleSong": {"id": 8, "name": "Other",
                                                    "ar": [{"name": "Guest"}]}}]),
            dict(PAGE, data=[], count=0),
        ])
        catalog = CloudCatalog(api)
        one, two = await asyncio.gather(catalog.search("demo ARTIST"), catalog.search("guest"))
        assert [s["id"] for s in one + two] == [7, 8]
        assert "1.00/2.00" in catalog.capacity
        assert [c.kwargs["params"]["offset"] for c in api._get_json.await_args_list] == [0, 2]
        for call in api._get_json.await_args_list:
            assert call.kwargs["use_auth"] and call.args[0].endswith("/user/cloud")
            assert "secret" not in str(call)
        assert await catalog.ready() and api._get_json.await_count == 2
        assert await catalog.ready(force=True) and not catalog.tracks
        await catalog.close()

    asyncio.run(run())


@pytest.mark.parametrize("bad", [None, {"code": 301}, {"code": 200, "data": {}},
                                 dict(PAGE, data=[None, {"songId": True}]),
                                 dict(PAGE, hasMore=True)])
def test_malformed_or_repeated_page_preserves_public_search(tmp_path, bad):
    async def run():
        plugin = configured(tmp_path)
        plugin.music._get_json.return_value = bad
        plugin.music.search.return_value = [media.SONG]
        songs = await plugin._find_songs("Private", "play", event("test"))
        assert [s["source"] for s in songs] == ["netease"]
        assert plugin.music._get_json.await_count <= 2
        assert "失败" in (await command(plugin, event("/点歌 云盘")))[0]
        await plugin.terminate()

    asyncio.run(run())


def test_default_deny_and_command_scope(tmp_path):
    async def run():
        plugin = configured(tmp_path)
        plugin.cfg["cloud_enabled"] = False
        assert "未开启" in (await command(plugin, event("/点歌 云盘", True)))[0]
        plugin.cfg["cloud_enabled"] = True
        for group in ("", "12", "1234"):
            assert not await plugin._find_songs("Private", "play", event("", group=group))
        for operation in ("ai", "broadcast"):
            assert not await plugin._find_songs("test", operation, event("", True))
        assert "管理员" in (await command(plugin, event("/点歌 云盘 同步")))[0]
        plugin.music.cookie = ""
        assert "Cookie" in (await command(plugin, event("/点歌 云盘")))[0]
        plugin.music._get_json.assert_not_awaited()
        plugin.music.cookie = "new"
        assert "同步完成" in (await command(plugin, event("/点歌 云盘 同步", True, "")))[0]
        assert "1 首" in (await command(plugin, event("/点歌 云盘 状态")))[0]
        await plugin.terminate()

    asyncio.run(run())


def test_mixed_selection_and_no_link_disclosure(tmp_path):
    async def run():
        plugin = configured(tmp_path)
        plugin.music.search.return_value = [dict(media.SONG, name="Private")]
        e = event("/点歌 Private")
        assert not await command(plugin, e)
        pending = plugin._pending_selections[plugin._selection_key(e)]
        assert [song["source"] for song in pending.songs] == [CLOUD, "netease"]
        assert "[云盘]" in plugin._send_aiocqhttp_message.await_args.args[1][0]["data"]["text"]
        plugin.music._get_json.return_value = media.response("lossless")
        plugin._send_voice.return_value = False
        plugin._send_aiocqhttp_download_file.return_value = False
        reply = event("1")
        await plugin.on_selection(reply)
        assert "失败" in reply.sent[0] and "https://" not in str(reply.sent)
        assert plugin.music._get_json.await_count == 2
        assert plugin.music._get_json.await_args.kwargs["use_auth"]
        assert plugin.music._get_json.await_args.kwargs["params"]["id"] == 7
        plugin._send_card.assert_not_awaited()
        plugin._send_song_info.assert_awaited_once()
        plugin._schedule_lyrics.assert_not_called()
        await plugin.terminate()

    asyncio.run(run())


def test_cloud_only_paging_and_permission_revoked(tmp_path):
    async def run():
        plugin = configured(tmp_path)
        plugin.music._get_json.return_value = dict(
            PAGE, count=11, data=[dict(ROW, songId=i) for i in range(1, 12)]
        )
        e = event("/点歌 云盘 列表 2")
        assert not await command(plugin, e)
        assert plugin._pending_selections[plugin._selection_key(e)].songs[0]["id"] == 11
        plugin.cfg["cloud_groups"] = ""
        reply = event("1")
        await plugin.on_selection(reply)
        assert "权限" in reply.sent[0]
        plugin._send_voice.assert_not_awaited()
        plugin.music.search.assert_not_awaited()
        assert plugin.music._get_json.await_count == 1
        await plugin.terminate()

    asyncio.run(run())


def test_cloud_favorite_replay_and_hidden_history(tmp_path):
    async def run():
        plugin = configured(tmp_path)
        plugin.music.get_song_url = AsyncMock(return_value=media.MP3)
        plugin.music.get_download_source = AsyncMock(return_value=None)
        assert not await command(plugin, event("/点歌 云盘 Demo"))
        await plugin.on_selection(event("1"))
        assert plugin.music.get_song_url.await_args.kwargs["allow_preview"] is False
        await plugin.on_favorite(event("/收藏歌曲"))
        await plugin.on_replay(event("/再听一次"))
        await plugin.on_random_song(event("/随机点歌 收藏"))
        await command(plugin, event("/点歌 云盘 随机"))
        assert plugin._send_voice.await_count == 4
        assert "Private" in await anext(plugin.on_song_ranking(event("/点歌排行")))
        plugin.cfg["cloud_groups"] = ""
        listing = event("/我的收藏")
        await plugin.on_favorites(listing)
        assert "Private" not in str(listing.sent)
        for handler in (plugin.on_song_ranking, plugin.on_artist_ranking, plugin.on_listening_history):
            report = await anext(handler(event("test")))
            assert "暂无记录" in report
        await plugin.on_replay(event("/再听一次"))
        assert plugin._send_voice.await_count == 4
        plugin.music._get_json.return_value = dict(PAGE, count=0, data=[])
        await command(plugin, event("/点歌 云盘 同步", True))
        await plugin.on_replay(event("/再听一次", True))
        assert plugin._send_voice.await_count == 4
        await plugin.terminate()

    asyncio.run(run())


def test_shutdown_drains_refresh(tmp_path):
    async def run():
        plugin = configured(tmp_path)
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def load(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        plugin.music._get_json.side_effect = load
        task = asyncio.create_task(plugin.cloud.ready())
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await plugin.terminate()
        assert stopped.is_set()

    asyncio.run(run())


def test_cloud_wav_delivery_and_unverified_format_reason(tmp_path):
    async def run():
        plugin = configured(tmp_path)
        wav_url = "https://cdn.example/private.wav"
        plugin.music._get_json = AsyncMock(side_effect=[
            PAGE,
            {"code": 200, "data": [{
                "id": 7, "code": 200, "level": "exhigh", "br": 1411000,
                "type": "wav", "encodeType": "mp3", "size": 30000000,
                "freeTrialInfo": None, "url": wav_url,
            }]},
        ])
        plugin.music._probe_format = AsyncMock(return_value="wav")
        assert not await command(plugin, event("/点歌 云盘 Demo"))
        e1 = event("1")
        await plugin.on_selection(e1)
        plugin._send_aiocqhttp_download_file.assert_awaited_once_with(
            e1,
            "Private-Artist.wav",
            wav_url,
            30000000,
        )

        # When every probe fails, cloud skips upload and records a clear reason.
        plugin._send_aiocqhttp_download_file.reset_mock()
        plugin.music._probe_format = AsyncMock(return_value=None)
        plugin.music._get_json = AsyncMock(return_value={
            "code": 200, "data": [{
                "id": 7, "code": 200, "level": "lossless",
                "type": "flac", "encodeType": "mp3",
                "freeTrialInfo": None, "url": "https://cdn.example/bad.ncm",
            }],
        })
        plugin._send_voice = AsyncMock(return_value=True)
        e2 = event("1")
        assert not await command(plugin, event("/点歌 云盘 Demo"))
        await plugin.on_selection(e2)
        plugin._send_aiocqhttp_download_file.assert_not_awaited()
        assert "云盘原文件格式未通过核验" in e2.sent[0]
        rows = plugin.history._connect()
        with rows as conn:
            latest = conn.execute(
                "SELECT voice, file, reason FROM deliveries ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        assert latest == (1, 0, "云盘格式核验未通过")
        await plugin.terminate()

    asyncio.run(run())


def test_cloud_cleans_filename_metadata_extracts_cover_and_uses_query_filename(tmp_path):
    async def run():
        plugin = configured(tmp_path)
        cover_url = "https://p3.music.126.net/demo/cover.jpg"
        wav_url = "https://cdn.example/1898237323.wav"
        cloud_page = {
            "code": 200,
            "count": 1,
            "hasMore": False,
            "data": [{
                "songId": 1898237323,
                "songName": "周杰伦 - 10.反方向的钟",
                "artist": "",
                "fileName": "周杰伦 - 10.反方向的钟.wav",
                "simpleSong": {"id": 1898237323, "al": {"picUrl": cover_url}},
            }],
        }
        plugin.music._get_json = AsyncMock(side_effect=[
            cloud_page,
            {"code": 200, "data": [{
                "id": 1898237323, "code": 200, "level": "lossless", "br": 1411000,
                "type": "wav", "encodeType": "mp3", "size": 68262297,
                "freeTrialInfo": None, "url": wav_url,
            }]},
        ])
        plugin.music._probe_format = AsyncMock(return_value="wav")
        assert not await command(plugin, event("/点歌 反方向的钟"))
        track = plugin.cloud.tracks[1898237323]
        assert track["name"] == "反方向的钟"
        assert track["artist"] == "周杰伦"
        assert track["cover"] == cover_url

        pick = event("1")
        await plugin.on_selection(pick)
        plugin._send_card.assert_not_awaited()
        plugin._send_song_info.assert_awaited_once()
        poster_song = plugin._send_song_info.await_args.args[1]
        assert poster_song["name"] == "反方向的钟"
        assert poster_song["artist"] == "周杰伦"
        assert poster_song["cover"] == cover_url
        plugin._send_aiocqhttp_download_file.assert_awaited_once_with(
            pick,
            "反方向的钟.wav",
            wav_url,
            68262297,
        )
        await plugin.terminate()

    asyncio.run(run())


def test_cloud_poster_matches_public_encyclopedia_or_falls_back_to_cloud_metadata(tmp_path):
    from unittest.mock import patch
    from astrbot_plugin_atri_music.core.song_info import SongInfo

    async def run():
        plugin = configured(tmp_path)
        del plugin._send_song_info
        cover_url = "https://p3.music.126.net/demo/cover.jpg"
        cloud_song = {
            "id": 1898237323,
            "source": CLOUD,
            "name": "反方向的钟",
            "artist": "周杰伦",
            "album": "范特西",
            "cover": cover_url,
        }
        matched_info = SongInfo(
            song_id=186016,
            title="反方向的钟",
            artist="周杰伦",
            album="范特西",
            cover=cover_url,
            genre="华语流行",
        )
        plugin.music.get_song_info = AsyncMock(side_effect=[
            (None, b""),
            (matched_info, b"cover-bytes"),
        ])
        plugin.music.search = AsyncMock(return_value=[
            {"id": 999999, "name": "反方向的钟 (翻唱)", "artist": "其他"},
            {"id": 186016, "name": "反方向的钟", "artist": "周杰伦"},
        ])
        plugin.music.get_guide_art = AsyncMock(return_value=b"fallback-art")

        with patch(
            "astrbot_plugin_atri_music.core.song_poster.render_poster",
            return_value=b"png-bytes",
        ) as render:
            await plugin._send_song_info(event("1"), dict(cloud_song))
            assert render.call_args.args[0] == matched_info
            assert render.call_args.args[1] == b"cover-bytes"
        plugin.music.search.assert_awaited_once_with("反方向的钟 周杰伦", limit=5)
        sent_msg = plugin._send_aiocqhttp_message.await_args.args[1]
        assert sent_msg[0]["type"] == "image"

        # When public search finds nothing, still render a poster from cloud metadata.
        plugin.music.get_song_info = AsyncMock(return_value=(None, b""))
        plugin.music.search = AsyncMock(return_value=[])
        private_song = {
            "id": 555666,
            "source": CLOUD,
            "name": "未收录原曲",
            "artist": "未知歌手",
            "album": "自制专辑",
            "cover": cover_url,
        }
        with patch(
            "astrbot_plugin_atri_music.core.song_poster.render_poster",
            return_value=b"png-fallback",
        ) as render:
            await plugin._send_song_info(event("1"), private_song)
            rendered_info = render.call_args.args[0]
            assert rendered_info.song_id == 555666
            assert rendered_info.title == "未收录原曲"
            assert rendered_info.artist == ""
            assert rendered_info.album == "自制专辑"
            assert render.call_args.args[1] == b"fallback-art"
        await plugin.terminate()

    asyncio.run(run())
