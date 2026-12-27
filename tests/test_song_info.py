import asyncio
from io import BytesIO
from unittest.mock import AsyncMock

from PIL import Image

from core.music_api import MusicAPI
from core.song_info import SongInfo, lyric_types, parse_program_info, parse_song_info, parse_style
from core.song_poster import render_poster


def _block(title, values):
    return {"blockInfo": {
        "title": title,
        "wikiSubElementVos": [{"title": k, "content": v} for k, v in values.items()],
    }}


def _track():
    return {
        "id": 33367332, "name": "もうじき夏が終わるから",
        "al": {"name": "花と水飴、最終電車", "picUrl": "https://p1.music.126.net/a.jpg"},
        "ar": [{"name": "n-buna"}, {"name": "初音未来"}],
        "dt": 312293, "pop": 95, "mv": 0,
    }


def test_parse_track_scoped_facts_and_render():
    basic = _block("歌曲基本信息", {
        "BPM": "120", "语种": "日语", "发行时间": "2015-07-22",
    })
    summary = {
        "code": "SONG_PLAY_ABOUT_SONG_BASIC",
        "creatives": [{
            "uiElement": {"mainTitle": {"title": "曲风"}},
            "resources": [{"uiElement": {"mainTitle": {"title": "二次元-歌声合成"}}}],
        }],
    }
    info = parse_song_info(33367332, {
        "song/detail": {"songs": [{"id": 1}, _track()]},
        "song/wiki/summary": {"data": {"blocks": [{}, summary]}},
        "song/wiki/info": {"data": {"blocks": [{"rnData": {"blocks": [
            _block("推荐歌曲", {"BPM": 60}), basic,
        ]}}]}},
        "song/creators": {"data": {"songCreatorsRoleVos": [
            {"roleName": role, "creatorMetaVOS": [{"artistName": "n-buna"}]}
            for role in ("作词", "作曲", "编曲", "制作人")
        ]}},
        "comment/music": {"total": 10584},
        "song/chorus": {"data": [{"startTime": 137847, "endTime": 167764}]},
        "lyric/new": {"lrc": {"lyric": "[00:01.00]text"}},
    })
    assert info.bpm == 120 and info.genre == "二次元-歌声合成"
    assert info.artist == "n-buna / 初音未来" and info.language == "日语"
    assert info.released == "2015-07-22" and info.duration == 312
    assert info.credits == (("作词、作曲、编曲、制作人", "n-buna"),)
    assert info.chorus == (137, 167) and info.comments == 10584
    assert info.popularity == 95 and info.lyrics == ("原文",)
    assert "text" not in repr(info)
    png = render_poster(info, b"malformed", "无损音质")
    with Image.open(BytesIO(png)) as image:
        assert image.width == 1000 and image.height > 1200
        image.verify()


def test_invalid_or_missing_fields():
    assert parse_song_info(2, {"song/detail": {"songs": [_track()]}}) is None
    track = _track()
    track["al"]["picUrl"] = "https://p1.music.126.net.evil.example/test.png"
    info = parse_song_info(33367332, {
        "song/detail": {"songs": [track]},
        "song/wiki/info": {"data": {"blocks": [{"rnData": {"blocks": [
            _block("歌曲基本信息", {"BPM": "NaN"}),
        ]}}]}},
        "song/wiki/summary": {"data": {"blocks": [None, {"creatives": 1}]}},
        "song/chorus": {"data": [{"startTime": -1, "endTime": 1000000}]},
    })
    assert not info.bpm and not info.cover and not info.chorus and not info.genre
    assert not lyric_types({"lrc": {"lyric": "[00:00]纯音乐，请欣赏"}})
    assert lyric_types({
        "tlyric": {"lyric": "[00:01.00]翻译"},
        "yrc": {"lyric": "[1000,500](1000,500,0)字"},
        "romalrc": {"lyric": "[00:01]"},
    }) == ("翻译", "逐字")


def test_parallel_fetch_partial_failure_lyric_fallback_and_cache():
    async def scenario():
        api = MusicAPI("https://local.example", cookie="private")
        track = _track()

        async def fetch(url, *, params):
            if url.endswith("/song/detail"):
                assert params == {"ids": 33367332}
                return {"songs": [track]}
            if url.endswith("/song/wiki/info"):
                raise asyncio.TimeoutError
            if url.endswith("/lyric"):
                return {"lrc": {"lyric": "[00:02]sample"}}
            return {"code": 404}

        api._get_json = AsyncMock(side_effect=fetch)
        api.get_guide_art = AsyncMock(return_value=b"")
        info, _ = await api.get_song_info(33367332)
        assert info.lyrics == ("原文",) and info.bpm == 0
        assert (await api.get_song_info(33367332))[0] == info
        api.get_guide_art.assert_awaited_once()
        await api.close()
        assert not api._info_cache

    asyncio.run(scenario())


def test_long_titles_with_art_and_optional_fields():
    cover = BytesIO()
    Image.new("RGB", (240, 200), "red").save(cover, "JPEG")
    info = SongInfo(123, "Long title" * 30, "歌手" * 50)
    with Image.open(BytesIO(render_poster(info, cover.getvalue()))) as image:
        assert image.getpixel((231, 276))[0] > 240  # Cover center
        assert image.getpixel((119, 164))[0] < 100  # Outside the circular mask
        assert image.getpixel((390, 276))[0] < 100  # Grooves
        assert image.getpixel((53, 109)) == (221, 232, 231)  # Hero background
        assert image.getpixel((20, 20)) == (207, 222, 222)  # Masthead
        assert image.getpixel((20, 83)) == (186, 204, 204)  # Masthead divider
        assert image.height < 1000


def _wiki_response(*blocks):
    return {"data": {"blocks": [{"rnData": {"blocks": [
        {"blockInfo": {"blockName": name, "wikiSubElementVos": rows}}
        for name, rows in blocks
    ]}}]}}


def _basic_rows():
    return [
        {"title": "曲风", "wikiSubMetaVos": [{"id": "1118", "text": "摇滚-独立摇滚"}]},
        {"title": "乐器", "content": "含电吉他、钢琴、钢琴"},
        {"title": "推荐标签", "wikiSubMetaVos": [None, {"text": "放松"}, {"text": "放松"}]},
    ]


def test_track_and_album_awards_have_distinct_scopes_and_aliases():
    track = dict(_track(), tns=["中文译名"], alia=["中文译名", "原曲：示例", "其他名称"])
    award = {"title": "第35届金曲奖", "subTitle": "年度歌曲奖", "content": "提名"}
    album = dict(award, subTitle="年度专辑奖")
    wiki = _wiki_response(
        ("基本信息", _basic_rows()), ("获奖记录", [award]),
        ("专辑荣誉", [album, dict(album, content="获")]),
        ("其他作品", [dict(award, content="获")]),
    )
    info = parse_song_info(track["id"], {
        "song/detail": {"songs": [track]}, "song/wiki/info": wiki,
    })
    assert info.awards == (
        ("单曲提名", "第35届金曲奖 · 年度歌曲奖"),
        ("专辑获奖", "第35届金曲奖 · 年度专辑奖"),
    )
    assert info.aliases == (("译名", "中文译名"), ("原曲", "示例"), ("别名", "其他名称"))
    assert info.genre == "摇滚-独立摇滚" and info.style_id == 1118
    assert info.instruments == ("电吉他", "钢琴") and info.tags == ("放松",)


def test_similar_songs_skip_current_id_invalid_and_duplicate_entries():
    def resource(key, name):
        return {"resourceId": key, "resourceType": "SONG", "uiElement": {
            "mainTitle": {"title": name}, "subTitles": [{"title": "歌手"}],
        }}

    resources = [
        None, resource("33367332", "当前歌曲"), resource("bad", "无效"),
        resource(2, "甲"), resource("2", "重复"), resource(3, "甲"),
        resource(4, "乙"), resource(5, "丙"),
    ]
    info = parse_song_info(33367332, {
        "song/detail": {"songs": [_track()]},
        "song/wiki/summary": {"data": {"blocks": [
            {"code": "SONG_PLAY_ABOUT_SIMILAR_SONG", "creatives": [{"resources": resources}]},
            {"code": "SONG_PLAY_ABOUT_SONG_BASIC", "creatives": [{
                "uiElement": {"mainTitle": {"title": "推荐标签"}},
                "resources": [resource(6, "温暖")],
            }]},
        ]}},
    })
    assert info.similar == (("甲", "歌手"), ("乙", "歌手"))
    assert info.tags == ("温暖",)


def test_style_lookup_cached_across_songs_and_optional_on_timeout():
    async def run():
        api = MusicAPI("https://api.example", cookie="test-only")
        lookups = []

        async def fetch(url, *, params):
            if url.endswith("/song/detail"):
                return {"songs": [dict(_track(), id=params["ids"])]}
            if url.endswith("/song/wiki/info"):
                return _wiki_response(("基本信息", _basic_rows()))
            if url.endswith("/style/detail"):
                lookups.append(params)
                if len(lookups) > 1:
                    raise asyncio.TimeoutError
                return {"data": {"tagId": 1118, "enName": "Indie Rock", "desc": "独⽴摇滚"}}
            return {}

        api._get_json = fetch
        api.get_guide_art = AsyncMock(return_value=b"")
        for i in (11, 12):
            info, _ = await api.get_song_info(i)
            assert info.style_desc == "独立摇滚" and info.style_en == "Indie Rock"
        assert lookups == [{"tagId": 1118}]
        api._style_cache.clear()
        info, _ = await api.get_song_info(13)
        assert info and not info.style_desc and info.instruments
        assert len(lookups) == 2
        await api.close()
        assert not api._style_cache

    asyncio.run(run())
    assert parse_style(1, {"data": {"tagId": 2, "desc": "wrong"}}) == ("", "")
    assert parse_style(1, {"code": 500, "data": {"tagId": 1, "desc": "bad"}}) == ("", "")


def test_program_metadata_fallback_and_bounds():
    info = parse_program_info(2499993683, {
        "name": "长标题" * 150, "serialNum": 1, "duration": 62464,
        "coverUrl": "https://p1.music.126.net.bad.example/pic.jpg",
        "radio": {"name": "电台", "category": "翻唱", "secondCategory": "乐器演奏",
                  "picUrl": "https://p1.music.126.net/valid.jpg"},
        "dj": {"nickname": "主播"}, "listenerCount": 1234, "likedCount": 0,
        "shareCount": -1, "commentCount": True, "createTime": 1647788310571,
    })
    assert info.episode == 1 and info.duration == 62
    assert info.station == "电台" and info.category == "翻唱 / 乐器演奏"
    assert info.published == "2022-03-20" and info.artist == "主播"
    assert info.stats == (("收听", 1234), ("点赞", 0))
    assert info.cover == "https://p1.music.126.net/valid.jpg"
    sparse = parse_program_info(2, {"radio": [], "dj": None, "duration": "invalid"})
    assert not sparse.stats and not sparse.cover
    with Image.open(BytesIO(render_poster(info, b"invalid"))) as rich:
        with Image.open(BytesIO(render_poster(sparse))) as basic:
            assert rich.width == basic.width == 1000
            assert basic.height < rich.height < 1200


def test_enriched_poster_caps_long_text_and_preserves_comment():
    info = SongInfo(
        1, "标题", "歌手", genre="摇滚-独立摇滚", style_desc="曲风介绍" * 100,
        instruments=("电吉他",), tags=("放松",), hot_comment="评论",
        similar=(("推荐曲目" * 100, "长名字" * 100), ("第二首", "另一位")),
    )
    with Image.open(BytesIO(render_poster(info))) as image:
        assert image.width == 1000
        assert 1300 < image.height < 1500
        image.verify()
