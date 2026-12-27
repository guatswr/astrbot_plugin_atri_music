from io import BytesIO
from unittest.mock import patch

import pytest
from PIL import Image

from core.id_barcode import barcode_widths
from core.song_info import SongInfo, parse_program_info
from core.song_poster import MAST_H, _masthead, render_poster


@pytest.mark.parametrize("number,expected", [
    ("7", "211214 312131 311222 2331112"),
    ("12", "211232 112232 122231 2331112"),
    ("123", "211232 112232 114131 221132 121124 2331112"),
])
def test_code128_digit_pairs_switch_and_checksum(number, expected):
    assert barcode_widths(number) == tuple(map(int, expected.replace(" ", "")))


@pytest.mark.parametrize("number", ["", "-1", "a1", "1" * 19])
def test_invalid_ids_do_not_produce_misleading_barcodes(number):
    assert not barcode_widths(number)


def test_masthead_uses_program_id_instead_of_track_id():
    program = parse_program_info(2499993683, {
        "name": "节目", "mainSong": {"id": 1930053444},
    })
    with patch("core.song_poster._masthead", wraps=_masthead) as draw:
        render_poster(program)
        assert draw.call_args.args[-2:] == ("声音档案", "2499993683")
        render_poster(SongInfo(1409311773, "Song", "Artist"))
        assert draw.call_args.args[-2:] == ("唱片档案", "1409311773")


def test_long_id_fits_header_without_changing_body():
    def render(song_id):
        return Image.open(BytesIO(render_poster(SongInfo(song_id, "Song", "Artist"))))

    with render(7) as short, render(123456789012345678) as long:
        assert MAST_H == 84 and short.size == long.size
        for box in [(0, 0, 340, MAST_H), (0, MAST_H, *short.size)]:
            assert short.crop(box).tobytes() == long.crop(box).tobytes()
        bars = (340, 0, 700, MAST_H)
        assert short.crop(bars).tobytes() != long.crop(bars).tobytes()
