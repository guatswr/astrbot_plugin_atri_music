import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.music_api import DownloadSource, DownloadTooLargeError, MusicAPI
from core.music_card import parse_music_card


@pytest.mark.parametrize("status", [200, 206])
def test_real_flac_with_mp3_encode_type_keeps_lossless(status):
    client = MusicAPI("https://music.example", cookie="test-only")
    url = "https://cdn.example/33367332.flac"
    song = {
        "id": 33367332, "code": 200, "level": "lossless", "br": 907116,
        "type": "flac", "encodeType": "mp3", "size": 35410798,
        "freeTrialInfo": None, "url": url,
    }
    client._get_json = AsyncMock(return_value={"code": 200, "data": [song]})
    read = AsyncMock(return_value=b"fLaC" + bytes(8))
    response = SimpleNamespace(status=status, content=SimpleNamespace(readexactly=read))
    context = AsyncMock()
    context.__aenter__.return_value = response
    session = Mock()
    session.get.return_value = context
    client._get_session = AsyncMock(return_value=session)

    source = asyncio.run(client.get_download_source(33367332, "lossless"))

    assert source == DownloadSource(url, ".flac", "lossless", 35410798)
    client._get_json.assert_awaited_once()
    assert client._get_json.await_args.kwargs["use_auth"]
    read.assert_awaited_once_with(12)
    headers = session.get.call_args.kwargs["headers"]
    assert headers["Range"] == "bytes=0-11"
    assert "Cookie" not in headers
    context.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("result", ["mp3", None])
def test_conflict_cannot_mislabel_mp3_or_block_fallback(result):
    client = MusicAPI("https://music.example")
    bad = {
        "id": 1, "url": "https://cdn.example/song.flac", "level": "lossless",
        "type": "flac", "encodeType": "mp3", "br": 907116,
    }
    good = {"id": 1, "url": "https://cdn.example/song.mp3", "br": 320000}
    client._probe_format = AsyncMock(return_value=result)
    client._get_json = AsyncMock(side_effect=[
        {"code": 200, "data": [song]} for song in (bad, bad, good, good)
    ])
    assert asyncio.run(client.get_download_source(1)) == DownloadSource(
        good["url"], ".mp3", "exhigh"
    )
    client._probe_format.assert_awaited_once_with(bad["url"])


def test_manual_download_starts_at_configured_quality():
    client = MusicAPI("https://music.example")
    song = {"id": 2, "level": "higher", "type": "mp3", "url": "https://cdn.example/2"}
    client._get_json = AsyncMock(return_value={"code": 200, "data": [song]})
    assert asyncio.run(client.get_download_source(2, "higher")) == DownloadSource(
        song["url"], ".mp3", "higher"
    )
    assert client._get_json.await_args_list[0].kwargs["params"]["level"] == "higher"


@pytest.mark.parametrize("changes", [
    {"level": "exhigh"}, {"freeTrialInfo": {"end": 30}},
    {"url": "https://cdn.example/song.mp3"}, {"id": 2}, {"level": []},
    {"encodeType": "mp3"},
])
def test_card_skips_wrong_or_incomplete_audio(changes):
    client = MusicAPI("https://music.example")
    song = {"id": 1, "level": "lossless", "type": "flac", "url": "https://cdn.example/1"}
    client._probe_format = AsyncMock(return_value=None)
    bad = {"code": 200, "data": [dict(song, **changes)]}
    client._get_json = AsyncMock(return_value=bad)
    assert not asyncio.run(client.get_download_source(1))
    client._get_json = AsyncMock(side_effect=[bad, {"code": 200, "data": [song]}])
    assert asyncio.run(client.get_download_source(1)) == DownloadSource(song["url"], ".flac", "lossless")


@pytest.mark.parametrize("rate", [128000, 192000, 320000])
def test_card_keeps_best_complete_source_after_downgrade(rate):
    client = MusicAPI("https://music.example")

    def response(name, br, trial=None):
        return {"code": 200, "data": [{
            "id": 1, "type": "mp3", "br": br, "freeTrialInfo": trial,
            "url": f"https://cdn.example/{name}",
        }]}

    client._get_json = AsyncMock(side_effect=[
        response("low", 96000), response("trial", 320000, {"end": 30}),
        None, response("best", rate), None, None, response("standard", 128000), None,
    ])
    quality = {128000: "standard", 192000: "higher", 320000: "exhigh"}[rate]
    assert asyncio.run(client.get_download_source(1)) == DownloadSource("https://cdn.example/best", ".mp3", quality)


def test_card_checks_legacy_lossless_before_accepting_mp3():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(side_effect=[
        {"code": 200, "data": [{"id": 1, "url": "https://cdn.example/a.mp3", "br": 320000}]},
        {"code": 200, "data": [{"id": 1, "url": "https://cdn.example/a.flac"}]},
    ])
    assert asyncio.run(client.get_download_source(1)) == DownloadSource("https://cdn.example/a.flac", ".flac", "lossless")


def test_card_requires_netease_song_link():
    def parse(url):
        return parse_music_card("json", {"meta": {"music": {"jumpUrl": url}}})

    assert parse("https://music.163.com/#/song?id=52")["id"] == 52
    assert not parse("https://music.163.com.example/song?id=52")
    assert not parse("https://music.163.com/playlist?id=52")
    assert not parse("https://music.163.com/song?id=oops")
    assert not parse_music_card("json", "{")
    assert not parse_music_card("music", {"type": "qq", "id": "52"})


def test_api_url_accepts_http_and_https():
    assert MusicAPI("")._api_url("search") == ""
    assert (
        MusicAPI("http://example.com")._api_url("search")
        == "http://example.com/search"
    )
    assert (
        MusicAPI("http://localhost:3000/")._api_url("search")
        == "http://localhost:3000/search"
    )
    assert (
        MusicAPI("https://music.example/")._api_url("song/url")
        == "https://music.example/song/url"
    )


def test_search_skips_malformed_songs():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "result": {
            "songs": [
                {"id": 1, "name": "Song", "artists": [{}]},
                {"name": "missing id", "artists": []},
                "malformed",
            ]
        },
    })

    result = asyncio.run(client.search("Song"))

    assert result == [{
        "id": 1,
        "name": "Song",
        "artist": "未知歌手",
        "cover": "",
    }]


def test_song_url_rejects_non_http_values():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "data": [{"url": "file:///etc/passwd"}],
    })

    assert asyncio.run(client.get_song_url(1)) == ""


def test_song_url_falls_back_when_new_api_returns_preview():
    client = MusicAPI("https://music.example", audio_quality="standard")
    client._get_json = AsyncMock(side_effect=[
        {
            "code": 200,
            "data": [{
                "url": "https://music.example/preview.mp3",
                "freeTrialInfo": {"start": 0, "end": 30},
            }],
        },
        {
            "code": 200,
            "data": [{
                "url": "https://music.example/full.mp3",
                "freeTrialInfo": None,
            }],
        },
    ])

    result = asyncio.run(client.get_song_url(1))

    assert result == "https://music.example/full.mp3"
    assert client._get_json.await_count == 2
    calls = client._get_json.await_args_list
    assert calls[0].kwargs == {
        "params": {"id": 1, "level": "standard"},
        "use_auth": True,
    }
    assert calls[1].kwargs == {
        "params": {"id": 1, "br": 128000},
        "use_auth": True,
    }


def test_song_url_accepts_independent_download_quality():
    client = MusicAPI(
        "https://music.example",
        audio_quality="standard",
        download_quality="hires",
    )
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "data": [{
            "url": "https://music.example/full.flac",
            "freeTrialInfo": None,
        }],
    })

    result = asyncio.run(client.get_song_url(1, quality=client.download_quality))

    assert result == "https://music.example/full.flac"
    assert client._get_json.await_args.kwargs == {
        "params": {"id": 1, "level": "hires"},
        "use_auth": True,
    }


def test_song_download_rejects_preview_only_source():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "data": [{
            "url": "https://music.example/preview.mp3",
            "freeTrialInfo": {"start": 0, "end": 30},
        }],
    })

    result = asyncio.run(client.get_song_url(1, allow_preview=False))

    assert result == ""
    assert client._get_json.await_count == 2


def test_authenticated_api_request_sends_cookie_header():
    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return {"code": 200}

    async def scenario():
        client = MusicAPI(
            "https://music.example",
            cookie="MUSIC_U=member-token; __csrf=csrf-token",
        )
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)

        result = await client._get_json(
            "https://music.example/song/url/v1",
            params={"id": 1},
            use_auth=True,
        )

        assert result == {"code": 200}
        assert session.get.call_args.kwargs["headers"] == {
            "Cookie": "MUSIC_U=member-token; __csrf=csrf-token",
        }

    asyncio.run(scenario())


def test_external_request_does_not_receive_login_cookie():
    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return []

    async def scenario():
        client = MusicAPI(
            "https://music.example",
            cookie="MUSIC_U=member-token",
        )
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)

        await client._get_json("https://covers.example/song/1")

        assert session.get.call_args.kwargs["headers"] is None

    asyncio.run(scenario())


def test_invalid_audio_quality_falls_back_to_exhigh():
    client = MusicAPI(
        "https://music.example",
        audio_quality="unknown",
        download_quality="unknown",
    )

    assert client.audio_quality == "exhigh"
    assert client.download_quality == "lossless"


def test_cookie_rejects_header_injection():
    client = MusicAPI(
        "https://music.example",
        cookie="MUSIC_U=token\r\nX-Injected: value",
    )

    assert client.configuration_error == "nodejs_cookie 不能包含换行符"


def test_search_result_uses_atri_voice():
    result = MusicAPI.format_search_result([
        {"name": "Song", "artist": "Artist"},
    ])

    assert "高性能的亚托莉" in result
    assert "亚托莉马上为你播放" in result


def test_broadcast_search_result_uses_broadcast_action():
    result = MusicAPI.format_search_result(
        [{"name": "Song", "artist": "Artist"}],
        operation="broadcast",
    )

    assert "亚托莉马上为你准备群发" in result


def test_search_result_marks_local_library_song():
    result = MusicAPI.format_search_result([{
        "name": "Song",
        "artist": "Artist",
        "source": "library",
    }])

    assert "[曲库] Song - Artist" in result


def test_download_audio_streams_response_to_file(tmp_path):
    class Content:
        async def iter_chunked(self, size):
            yield b"first-"
            yield b"second"

    class Response:
        status = 200
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    async def scenario():
        client = MusicAPI("https://music.example")
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)
        target = tmp_path / "Song-Artist.mp3"

        result = await client.download_audio(
            "https://music.example/full.mp3",
            target,
        )

        assert result is True
        assert target.read_bytes() == b"first-second"
        assert session.get.call_args.kwargs["timeout"].total == 300

    asyncio.run(scenario())


def test_download_audio_rejects_declared_oversized_file(tmp_path):
    class Response:
        status = 200
        headers = {"Content-Length": str(51 * 1024 * 1024)}
        content = SimpleNamespace()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    async def scenario():
        client = MusicAPI("https://music.example")
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)
        target = tmp_path / "too-large.flac"

        with pytest.raises(DownloadTooLargeError):
            await client.download_audio(
                "https://music.example/full.flac",
                target,
                max_bytes=50 * 1024 * 1024,
            )

        assert not target.exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("header,expected", [
    (b"RIFF\x24\x00\x00\x00WAVE", "wav"),
    (b"MAC \x90\x0f\x00\x00\x00\x00\x00\x00", "ape"),
    (b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa", "wma"),
    (b"\xff\xfa\x90\x00" + bytes(8), "mp3"),
])
def test_probe_format_detects_additional_audio_headers(header, expected):
    client = MusicAPI("https://music.example", cookie="secret")
    response = SimpleNamespace(
        status=206,
        content=SimpleNamespace(readexactly=AsyncMock(return_value=header)),
    )
    context = AsyncMock()
    context.__aenter__.return_value = response
    session = Mock()
    session.get.return_value = context
    client._get_session = AsyncMock(return_value=session)

    assert asyncio.run(client._probe_format("https://cdn.example/track")) == expected
    assert "Cookie" not in session.get.call_args.kwargs["headers"]


def test_probe_format_follows_safe_redirect_and_rejects_bad_targets():
    async def run():
        client = MusicAPI("https://music.example", cookie="secret")
        redirect = SimpleNamespace(
            status=302,
            headers={"Location": "/real/track.wav"},
            content=SimpleNamespace(readexactly=AsyncMock()),
        )
        ok = SimpleNamespace(
            status=206,
            headers={},
            content=SimpleNamespace(
                readexactly=AsyncMock(return_value=b"RIFF\x00\x00\x00\x00WAVE")
            ),
        )
        contexts = []
        for resp in (redirect, ok):
            ctx = AsyncMock()
            ctx.__aenter__.return_value = resp
            contexts.append(ctx)
        session = Mock()
        session.get.side_effect = contexts
        client._get_session = AsyncMock(return_value=session)

        assert await client._probe_format("https://cdn.example/jump?token=abc") == "wav"
        assert session.get.call_args_list[1].args[0] == "https://cdn.example/real/track.wav"
        for call in session.get.call_args_list:
            assert call.kwargs["allow_redirects"] is False
            assert "Cookie" not in call.kwargs["headers"]

        bad_redirect = SimpleNamespace(
            status=302,
            headers={"Location": "file:///etc/passwd"},
            content=SimpleNamespace(readexactly=AsyncMock()),
        )
        bad_ctx = AsyncMock()
        bad_ctx.__aenter__.return_value = bad_redirect
        session.get.side_effect = None
        session.get.return_value = bad_ctx
        assert await client._probe_format("https://cdn.example/bad") is None

        loop_redirect = SimpleNamespace(
            status=302,
            headers={"Location": "https://cdn.example/loop"},
            content=SimpleNamespace(readexactly=AsyncMock()),
        )
        loop_ctx = AsyncMock()
        loop_ctx.__aenter__.return_value = loop_redirect
        session.get.return_value = loop_ctx
        assert await client._probe_format("https://cdn.example/loop") is None

    asyncio.run(run())


def test_probe_format_logs_sanitized_reason_for_ncm_and_http_error(monkeypatch):
    async def run():
        client = MusicAPI("https://music.example", cookie="secret")
        logs = []
        monkeypatch.setattr("core.music_api.logger.info", logs.append)

        ncm = SimpleNamespace(
            status=206,
            content=SimpleNamespace(readexactly=AsyncMock(return_value=b"CTENFDAM1234")),
        )
        http_err = SimpleNamespace(
            status=403,
            content=SimpleNamespace(readexactly=AsyncMock()),
        )
        contexts = []
        for resp in (ncm, http_err):
            ctx = AsyncMock()
            ctx.__aenter__.return_value = resp
            contexts.append(ctx)
        session = Mock()
        session.get.side_effect = contexts
        client._get_session = AsyncMock(return_value=session)

        assert await client._probe_format("https://cdn.example/private?token=secret") is None
        assert await client._probe_format("https://cdn.example/denied?token=secret") is None
        assert any("ncm" in entry for entry in logs)
        assert any("HTTP 403" in entry for entry in logs)
        assert all("secret" not in entry for entry in logs)

    asyncio.run(run())


def test_cloud_download_source_accepts_wav_and_mismatched_lossless_level():
    client = MusicAPI("https://music.example", cookie="test-only")
    wav_url = "https://cdn.example/cloud_track.wav"
    song = {
        "id": 1898237323, "code": 200, "level": "exhigh", "br": 1411000,
        "type": "wav", "encodeType": "mp3", "size": 42000000,
        "freeTrialInfo": None, "url": wav_url,
    }
    client._get_json = AsyncMock(return_value={"code": 200, "data": [song]})
    client._probe_format = AsyncMock(return_value="wav")

    assert asyncio.run(client.get_download_source(1898237323, "lossless", cloud=False)) is None
    assert asyncio.run(client.get_download_source(1898237323, "lossless", cloud=True)) == (
        DownloadSource(wav_url, ".wav", "exhigh", 42000000)
    )
