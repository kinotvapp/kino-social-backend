import base64
import json
import struct
import zlib

import pytest
from fastapi import HTTPException

from app import cards


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(w, h):
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\0" * 4)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def jpeg(w, h, app_bytes=0):
    out = b"\xff\xd8"
    if app_bytes:
        out += b"\xff\xe1" + struct.pack(">H", app_bytes + 2) + b"\0" * app_bytes
    sof = struct.pack(">BHHB", 8, h, w, 1) + b"\x01\x11\x00"
    out += b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof
    return out + b"\xff\xd9"


def test_image_size_png():
    assert cards.image_size(png(120, 180)) == ("image/png", 120, 180)


def test_image_size_jpeg_skips_app_segments():
    assert cards.image_size(jpeg(200, 300, app_bytes=9000)) == ("image/jpeg", 200, 300)


def test_image_size_refuses_other_and_truncated():
    assert cards.image_size(b"GIF89a" + b"\0" * 40) is None
    assert cards.image_size(png(10, 10)[:20]) is None
    assert cards.image_size(jpeg(10, 10)[:6]) is None


def data_uri(mime, data):
    return f"data:{mime};base64," + base64.b64encode(data).decode()


GOOD = {"plugin": {"repo": "kinotvapp/kino-plugin-share-test/opener", "name": "Prueba"}, "title": "Frieren",
        "description": "Una maga elfa", "image": "https://image.tmdb.org/t/p/w92/f.jpg",
        "route": {"name": "item", "args": {"id": "42"}}, "query": "Frieren"}


def test_clean_card_keeps_a_good_card():
    c = cards.clean_card(GOOD)
    assert (c["plugin_repo"], c["plugin_name"], c["title"], c["desc"]) == ("kinotvapp/kino-plugin-share-test/opener", "Prueba", "Frieren", "Una maga elfa")
    assert c["image_url"] == GOOD["image"] and c["image_bytes"] is None
    assert (c["route_name"], json.loads(c["route_args"]), c["query"]) == ("item", {"id": "42"}, "Frieren")


def test_clean_card_minimal():
    c = cards.clean_card({"plugin": {"repo": None, "name": "Local"}, "title": "Solo título"})
    assert c["plugin_repo"] is None and c["desc"] is None and c["image_url"] is None and c["route_name"] is None and c["query"] is None


def test_clean_card_data_image():
    c = cards.clean_card({**GOOD, "image": data_uri("image/png", png(200, 300))})
    assert c["image_mime"] == "image/png" and c["image_bytes"].startswith(b"\x89PNG") and c["image_url"] is None


@pytest.mark.parametrize("bad", [
    {"title": ""}, {"title": "x" * 121}, {"description": "x" * 201}, {"query": "x" * 101},
    {"plugin": {"repo": "a/b@v2", "name": "P"}}, {"plugin": {"repo": "https://github.com/a/b", "name": "P"}},
    {"plugin": {"repo": "a/b", "name": ""}}, {"plugin": {"repo": "a/b", "name": "x" * 61}},
    {"image": "http://x.com/a.jpg"}, {"image": "https://x.com/" + "a" * 500},
    {"image": "data:image/png;base64,!!!"}, {"image": "data:image/gif;base64,R0lGODlh"},
    {"route": {"name": "bad route", "args": {}}}, {"route": {"name": "item", "args": [1]}},
    {"route": {"name": "item", "args": {"k": "x" * 1100}}}, {"extra": 1},
])
def test_clean_card_refuses(bad):
    with pytest.raises(HTTPException) as e:
        cards.clean_card({**GOOD, **bad})
    assert e.value.status_code == 400 and e.value.detail == "bad_card"


def test_clean_card_refuses_images_that_lie_or_are_too_big():
    for img in (data_uri("image/png", jpeg(100, 100)), data_uri("image/png", png(201, 100)),
                data_uri("image/jpeg", jpeg(100, 100, app_bytes=17000))):
        with pytest.raises(HTTPException):
            cards.clean_card({**GOOD, "image": img})


def test_clean_card_masks_and_refuses_adult():
    assert cards.clean_card({**GOOD, "title": "Qué mierda de final"})["title"] == "Qué xxxx de final"
    with pytest.raises(HTTPException):
        cards.clean_card({**GOOD, "title": "Videos porno gratis xxx"})
