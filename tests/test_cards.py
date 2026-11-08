import base64
import hashlib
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


@pytest.mark.parametrize("bad", [
    {"route": {"name": "item\n", "args": {}}}, {"plugin": {"repo": "a/b\n", "name": "P"}},
    {"plugin": {"repo": "a/./b", "name": "P"}}, {"plugin": {"repo": "a/b/..", "name": "P"}},
    {"plugin": {"repo": "a/..", "name": "P"}},
    {"title": "a\ud800b"}, {"title": "a\x00b"}, {"description": "a\x00b"}, {"description": "\udc00"},
    {"query": "a\x00b"}, {"query": "\ud800"}, {"plugin": {"repo": None, "name": "a\x00b"}},
    {"plugin": {"repo": None, "name": "\ud800"}},
    {"route": {"name": "item", "args": {"k": "\ud800"}}}, {"route": {"name": "item", "args": {"k": "a\x00b"}}},
    {"route": {"name": "item", "args": {"k": float("nan")}}}, {"route": {"name": "item", "args": {"k": float("inf")}}},
    {"route": {"name": "item", "args": {"a\x00": "v"}}},
])
def test_clean_card_refuses_more(bad):
    with pytest.raises(HTTPException) as e:
        cards.clean_card({**GOOD, **bad})
    assert e.value.status_code == 400 and e.value.detail == "bad_card"


def test_clean_card_refuses_data_image_with_trailing_newline():
    with pytest.raises(HTTPException):
        cards.clean_card({**GOOD, "image": data_uri("image/png", png(10, 10)) + "\n"})


def test_image_size_refuses_png_with_wrong_ihdr_length():
    bad = bytearray(png(10, 10))
    bad[8:12] = struct.pack(">I", 12)
    assert cards.image_size(bytes(bad)) is None


def test_store_image_dedupes_and_keeps_the_bytes(database):
    data = png(50, 60)
    first = cards.store_image(database, "image/png", data)
    second = cards.store_image(database, "image/png", data)
    assert first == second and len(first) == 64
    rows = database.execute("SELECT content_type, bytes FROM media WHERE id = ?", (first,)).fetchall()
    assert len(rows) == 1 and rows[0]["content_type"] == "image/png" and bytes(rows[0]["bytes"]) == data
    database.execute("DELETE FROM media WHERE id = ?", (first,))


def _row(**kw):
    base = {"card_title": "T", "card_plugin_repo": "a/b", "card_plugin_name": "P", "card_desc": None,
            "card_image": None, "card_route": None, "card_route_args": None, "card_query": None}
    return {**base, **kw}


def test_card_json_none_without_a_card():
    assert cards.card_json(_row(card_title=None)) is None


def test_card_json_omits_optional_fields():
    assert cards.card_json(_row(card_plugin_repo=None)) == {"plugin": {"repo": None, "name": "P"}, "title": "T"}


def test_card_json_full_round_trip():
    c = cards.clean_card(GOOD)
    out = cards.card_json(_row(card_desc=c["desc"], card_image=c["image_url"], card_route=c["route_name"],
                               card_route_args=c["route_args"], card_query=c["query"]))
    assert out["route"] == {"name": "item", "args": {"id": "42"}}
    assert out["description"] == "Una maga elfa" and out["image"] == GOOD["image"] and out["query"] == "Frieren"


# ---- the API: posts carry a card ----------------------------------------------------------------------------------

GOOD = {"plugin": {"repo": "kinotvapp/kino-plugin-share-test/opener", "name": "Prueba"}, "title": "Frieren",
        "description": "Una maga elfa", "image": "https://image.tmdb.org/t/p/w200/frieren.jpg",
        "route": {"name": "item", "args": {"id": "42"}}, "query": "Frieren"}


def data_uri(mime, data):
    return f"data:{mime};base64," + base64.b64encode(data).decode()


def post(client, headers, text, **extra):
    r = client.post("/posts", json={"text": text, **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_card_post_round_trips_with_its_thumbnail(client, login):
    a = login(1)
    img = png(92, 138)
    out = post(client, a, "Mírala", card={**GOOD, "image": data_uri("image/png", img)})
    card = out["card"]
    assert card["plugin"] == {"repo": "kinotvapp/kino-plugin-share-test/opener", "name": "Prueba"}
    assert (card["title"], card["description"], card["route"], card["query"]) == ("Frieren", "Una maga elfa", {"name": "item", "args": {"id": "42"}}, "Frieren")
    assert card["image"] == "/media/" + hashlib.sha256(img).hexdigest()
    got = client.get(card["image"])
    assert got.status_code == 200 and got.headers["content-type"] == "image/png" and got.content == img
    assert "link" not in out


def test_an_https_image_stays_a_url_and_optional_fields_are_absent(client, login):
    card = post(client, login(1), "", card={"plugin": {"repo": None, "name": "Local"}, "title": "Solo", "image": GOOD["image"]})["card"]
    assert card == {"plugin": {"repo": None, "name": "Local"}, "title": "Solo", "image": GOOD["image"]}


def test_a_card_wins_over_a_title_and_a_link(client, login):
    out = post(client, login(1), "Mira https://letterboxd.com/film/dune/", card=GOOD,
               title={"kind": "movie", "tmdbId": 693134, "title": "Dune"}, link={"url": "https://letterboxd.com/film/dune/", "title": "Dune"})
    assert "card" in out and "link" not in out


def test_a_bad_card_is_refused(client, login):
    r = client.post("/posts", json={"text": "x", "card": {**GOOD, "title": ""}}, headers=login(1))
    assert r.status_code == 400 and r.json()["error"] == "bad_card"


def test_card_posts_show_in_the_feed_and_old_posts_have_none(client, login):
    a = login(1)
    post(client, a, "sin tarjeta")
    post(client, a, "con tarjeta", card=GOOD)
    items = [i for i in client.get("/feed", headers=a).json()["items"] if i["type"] == "post"]
    assert [("card" in i) for i in items] == [True, False]


def test_only_the_persons_text_strikes(client, login):
    a = login(1)
    assert "moderation" not in post(client, a, "Mírala", card={**GOOD, "description": "una mierda de serie"})
    assert "moderation" in post(client, a, "qué mierda", card=GOOD)


def test_a_muted_person_cannot_post_a_card(client, login):
    a = login(1)
    for _ in range(3):
        post(client, a, "mierda")
    r = client.post("/posts", json={"text": "", "card": GOOD}, headers=a)
    assert r.status_code == 403 and r.json()["error"] == "muted"


def test_deeply_nested_route_args_are_a_bad_card_not_a_crash(client, login):
    args = {}
    for _ in range(900):
        args = {"a": args}
    with pytest.raises(HTTPException) as e:
        cards.clean_card({**GOOD, "route": {"name": "item", "args": args}})
    assert e.value.detail == "bad_card"
    r = client.post("/posts", json={"text": "x", "card": {**GOOD, "route": {"name": "item", "args": args}}}, headers=login(1))
    assert r.status_code == 400 and r.json()["error"] == "bad_card"
