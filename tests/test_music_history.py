import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import test_daily
import test_parallel_media as media
from test_selection import FakeEvent

from astrbot_plugin_atri_music.core.diagnostics import describe_login, diagnose, login_status
from astrbot_plugin_atri_music.core.statistics import MusicHistory


@pytest.mark.parametrize("payload,label", [
    (None, "请求失败"),
    ([], "响应异常"),
    ({"data": "secret"}, "响应异常"),
    ({"data": {"code": 200, "profile": None, "account": None}}, "未登录"),
    ({"code": 200, "profile": {"userId": True}}, "状态未知"),
    ({"code": 200, "profile": {"userId": 1, "vipType": 0}}, "无会员标记"),
    ({"code": 200, "profile": {"userId": 1, "vipType": "secret"}}, "会员状态未知"),
    ({"data": {"code": 200, "profile": {"userId": 1, "vipType": 11}}}, "会员标记有效"),
])
def test_login_payload(payload, label):
    result = describe_login(payload)
    assert label in result and "secret" not in result


def test_diagnostic_probes_are_read_only():
    async def run():
        plugin = media.make_plugin()
        plugin.music.cookie = "secret"
        plugin.music._get_json = AsyncMock(side_effect=TimeoutError("secret"))
        assert "失败" in await login_status(plugin.music)
        assert plugin.music._get_json.await_args.kwargs["use_auth"]
        event = FakeEvent(group="123")
        call = AsyncMock(side_effect=[
            {"status": "ok", "data": {"yes": True}}, {"free_space": 2097152},
        ])
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=call))
        plugin.signer.sign = AsyncMock(return_value={"view": "music"})
        result = await anext(plugin.on_music_diagnosis(event))
        assert "签名 正常" in result and "能力 支持" in result and "2 MiB" in result
        assert "secret" not in result and "secret" not in str(plugin.signer.sign.await_args)
        assert [c.args[0] for c in call.await_args_list] == [
            "can_send_record", "get_group_file_system_info",
        ]
        call.side_effect = [TimeoutError(), {"retcode": 1, "free_space": 9}]
        plugin.signer.sign.side_effect = ValueError("secret")
        result = await diagnose(plugin.signer, event, True)
        assert "测试失败" in result and "未知" in result and "secret" not in result
        await plugin.terminate()

    asyncio.run(run())


def test_group_history_isolated_and_persistent(tmp_path):
    async def run():
        plugin = media.make_plugin("lossless", "lossless")
        plugin.history = MusicHistory(tmp_path)
        plugin.music._get_json = AsyncMock(return_value=media.response("lossless"))
        event = FakeEvent()
        assert await plugin._send_song(event, dict(media.SONG, url="secret"))
        plugin._send_voice.return_value = False
        assert await plugin._send_song(event, dict(media.SONG))
        await plugin._record_delivery(FakeEvent(group=""), "AI", media.SONG, True)
        await plugin._record_delivery(event, "群发", media.SONG, True, group_id=888)
        plugin.history = MusicHistory(tmp_path)
        report = await anext(plugin.on_music_stats(event))
        assert "点歌 2/2 次，语音 1，文件 2" in report and "lossless 2" in report
        last = plugin.history.last_delivery("bot", "group")
        assert "语音未送达" in last and "文件成功" in last and "lossless" in last
        assert "群发" not in report
        assert "群发 1/1" in plugin.history.report("bot", "888")
        assert "暂无记录" in plugin.history.report("other", "group")
        with closing(sqlite3.connect(plugin.history.path)) as db:
            rows = db.execute("SELECT * FROM deliveries").fetchall()
            assert len(rows) == 3 and "secret" not in str(rows) and "https://" not in str(rows)
        await plugin.terminate()

    asyncio.run(run())


def test_disabled_and_failed_database_do_not_break_delivery(tmp_path):
    async def run():
        plugin = media.make_plugin()
        plugin.history = MusicHistory(tmp_path)
        plugin.cfg["record_group_music"] = False
        await plugin._record_delivery(FakeEvent(), "点歌", media.SONG, True)
        assert not plugin.history.path.exists()
        plugin.cfg["record_group_music"] = True
        plugin.history.path.mkdir()
        plugin.music._get_json = AsyncMock(return_value=media.response("lossless"))
        assert await plugin._send_song(FakeEvent(), dict(media.SONG))
        assert "不可用" in await anext(plugin.on_music_stats(FakeEvent()))
        await plugin.terminate()

    asyncio.run(run())


def test_daily_manual_race_and_failure_history(tmp_path):
    async def run():
        plugin, _ = test_daily.make_plugin(tmp_path)
        plugin.history = MusicHistory(tmp_path)
        event = FakeEvent(group="123")
        plugin.music.playlist_ids.return_value = []
        assert "歌单读取失败" in await anext(plugin.on_daily_now(event))
        plugin.music.playlist_ids.return_value = [7]
        plugin._send_daily_media = AsyncMock(return_value=(True, False))
        results = await asyncio.gather(*(anext(plugin.on_daily_now(event)) for _ in range(2)))
        assert any("语音成功" in item for item in results)
        assert "不重复" in await anext(plugin.on_daily_now(event))
        plugin._send_daily_media.assert_awaited_once()
        assert "已发问候" in await anext(plugin.on_daily_list(event))
        report = await anext(plugin.on_daily_history(event))
        assert "歌单读取失败" in report and "歌名 语音" in report
        assert "暂无记录" in await anext(plugin.on_daily_history(FakeEvent(group="888")))
        assert "目标群" in await anext(plugin.on_daily_now(FakeEvent(group="")))
        await plugin.terminate()

    asyncio.run(run())


def test_retention_and_seven_day_window(tmp_path):
    history = MusicHistory(tmp_path)

    def write():
        history.record("bot", "group", "user", "点歌", media.SONG, False, False, "", "无音源")

    write()
    with closing(sqlite3.connect(history.path)) as db, db:
        db.execute("UPDATE deliveries SET stamp='2000-01-01'")
    write()
    with closing(sqlite3.connect(history.path)) as db, db:
        assert db.execute("SELECT count(*) FROM deliveries").fetchone() == (1,)
        db.execute("UPDATE deliveries SET stamp=datetime('now','-10 days')")
    assert "暂无记录" in history.report("bot", "group")


def test_ai_and_share_are_separate_from_requests(tmp_path):
    async def run():
        plugin = media.make_plugin()
        plugin.history = MusicHistory(tmp_path)
        plugin.music.search = AsyncMock(return_value=[media.SONG])
        plugin.library.search = lambda *args, **kwargs: []
        plugin.music.get_song_url = AsyncMock(return_value=media.MP3)
        plugin.music.get_download_source = AsyncMock(
            return_value=media.DownloadSource(media.FLAC, ".flac", "lossless")
        )
        plugin._send_record = AsyncMock(return_value=True)
        event = FakeEvent()
        await plugin.play_song(event, "Test")
        await plugin._upload_card_song(event, dict(media.SONG))
        plugin.music.resolve_music_link = AsyncMock(return_value=None)
        await plugin._upload_card_song(event, {"source": "link"})
        result = plugin.history.report("bot", "group")
        assert "AI 1/1" in result and "分享 1/2" in result and "点歌" not in result
        await plugin.terminate()

    asyncio.run(run())


def test_manual_mixed_push_survives_failed_playlist(tmp_path):
    async def run():
        plugin, action = test_daily.make_plugin(tmp_path)
        plugin.history = MusicHistory(tmp_path)
        plugin.cfg["daily_music"] = [dict(
            test_daily.ROW, playlist_id="456,789", greeting="推荐 {song}，来自 {playlist_id}",
        )]
        event = FakeEvent(group="123")
        assert "456、789" in await anext(plugin.on_daily_list(event))
        plugin.music.playlist_ids.side_effect = [TimeoutError(), [7]]
        plugin._send_daily_media = AsyncMock(return_value=(True, True))
        assert "日推完成" in await anext(plugin.on_daily_now(event))
        assert action.await_args.kwargs["message"][0]["data"]["text"] == "推荐 歌名，来自 789"
        assert "歌名" in await anext(plugin.on_daily_history(event))
        assert "不重复" in await anext(plugin.on_daily_now(event))
        action.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())
