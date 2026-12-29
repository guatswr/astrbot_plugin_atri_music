import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from test_selection import FakeEvent, MusicPlugin
from astrbot_plugin_atri_music.core.daily import BEIJING
from astrbot_plugin_atri_music.core.statistics import MusicHistory


@pytest.fixture
def plugin(tmp_path):
    instance = MusicPlugin(None, {"nodejs_base_url": "https://api.example"})
    instance.history = MusicHistory(tmp_path)
    return instance


def write(plugin, track=1, title="测试曲", artist="歌手", sender="12345678",
          kind="点歌", group="group", platform="bot", voice=True, file=True,
          source="netease"):
    plugin.history.record(platform, group, sender, kind, {
        "id": track, "name": title, "artist": artist, "source": source,
    }, voice, file, "", "")


def query(handler, *args, sender="12345678", group="group"):
    async def run():
        event = FakeEvent(sender=sender, group=group)
        return await anext(handler(event, *args))

    return asyncio.run(run())


def test_successful_requests_only_and_group_scope(plugin):
    write(plugin, title="旧名", file=False)
    write(plugin, title="新名", kind="AI", voice=False)
    write(plugin, title="曲库歌", source="library", sender="99887766")
    for kind in ("日推", "群发", "分享"):
        write(plugin, title="不计入", kind=kind)
    write(plugin, title="不计入", voice=False, file=False)
    write(plugin, title="不计入", platform="other")
    write(plugin, title="不计入", group="other")
    songs = query(plugin.on_song_ranking)
    assert "1. 《新名》— 歌手 · 2 次" in songs
    assert "2. 《曲库歌》— 歌手 · 1 次" in songs
    assert "不计入" not in songs and "旧名" not in songs
    members = query(plugin.on_member_ranking)
    assert "你 · 2 次" in members and "尾号 7766 · 1 次" in members
    assert "99887766" not in members and "12345678" not in members
    own = query(plugin.on_listening_history)
    assert "曲库歌" not in own and "不计入" not in own and "新名" in own


def test_credits_from_search_and_case_insensitive_artist_counts(plugin):
    plugin.music._get_json = AsyncMock(return_value={
        "code": 200, "result": {"songs": [
            {"id": 1, "name": "合唱", "artists": [
                {"name": "AC/DC"}, {"name": "Alice"}, {"name": "ALICE"},
                None, {"name": 1},
            ]},
        ]},
    })
    song, = asyncio.run(plugin.music.search("合唱"))
    assert song["artist"] == "AC/DC"
    asyncio.run(plugin._record_delivery(FakeEvent(), "点歌", song, True, True))
    write(plugin, artist="alice")
    write(plugin, artist="未知歌手")
    result = query(plugin.on_artist_ranking)
    assert "1. Alice · 2 次" in result and "2. AC/DC · 1 次" in result
    assert "未知歌手" not in result and len(result.splitlines()) == 3


def test_history_paging_top_ten_and_date_window(plugin):
    for n in range(12):
        write(plugin, track=n, title=f"曲目{n:02}")
    first = query(plugin.on_listening_history)
    second = query(plugin.on_listening_history, "2")
    assert "下一页 /听歌记录 2" in first and "曲目01" not in first
    assert "曲目01" in second and "曲目02" not in second and "下一页" not in second
    assert "暂无记录" in query(plugin.on_listening_history, "3")
    assert "暂无记录" in query(plugin.on_listening_history, sender="other")
    assert len(query(plugin.on_song_ranking).splitlines()) == 11
    with closing(sqlite3.connect(plugin.history.path)) as db, db:
        past = datetime.now(BEIJING) - timedelta(days=12)
        db.execute("UPDATE deliveries SET stamp=?", (past.isoformat(),))
    assert "暂无记录" in query(plugin.on_song_ranking)
    assert "曲目11" in query(plugin.on_song_ranking, "30")
    assert "曲目11" in query(plugin.on_listening_history)


def test_stats_disabled_private_and_unavailable(plugin):
    assert "目标群" in query(plugin.on_member_ranking, group="")
    plugin.cfg["record_group_music"] = False
    assert "关闭" in query(plugin.on_artist_ranking)
    assert not plugin.history.path.exists()
    plugin.cfg["record_group_music"] = True
    plugin.history.path.mkdir()
    assert "不可用" in query(plugin.on_listening_history)


@pytest.mark.parametrize("argument", ["-1", "0", "abc", "366", "7 days", "9" * 5000])
def test_invalid_period_cannot_change_query_scope(plugin, argument):
    assert "1 到 365" in query(plugin.on_song_ranking, argument)
    assert "页码" in query(plugin.on_listening_history, "0")
    assert not plugin.history.path.exists()
