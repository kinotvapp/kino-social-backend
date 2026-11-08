"""Share cards: a plugin proposes a card (its own name and address, a title, a picture, a route to reopen it) and a post
carries it. The server only checks what came and stores a small thumbnail; it never fetches anything. Strict on purpose:
a legitimate client (the Kino Social plugin) never sends a field out of rule, so any such field is 400 bad_card.
The thumbnail's size is read from the image's own header (PNG IHDR, JPEG SOFn): no imaging library on the small VM."""
import base64
import hashlib
import json
import re
import struct

from fastapi import HTTPException

from . import preview, profanity

MAX_IMAGE_BYTES = 16384
MAX_IMAGE_WIDTH = 200
MAX_ARGS_BYTES = 1024

TITLE_MAX, DESC_MAX, QUERY_MAX, NAME_MAX, URL_MAX, REPO_MAX = 120, 200, 100, 60, 500, 200
KEYS = {"plugin", "title", "description", "image", "route", "query"}
REPO = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}(/[A-Za-z0-9._-]{1,100})*")
ROUTE = re.compile(r"[A-Za-z0-9._~-]{1,64}")
DATA_IMAGE = re.compile(r"data:image/(jpeg|png);base64,([A-Za-z0-9+/]+={0,2})")
# base64 of MAX_IMAGE_BYTES is 21848 characters; anything longer is refused before decoding.
MAX_B64 = (MAX_IMAGE_BYTES + 2) // 3 * 4


def _bad() -> HTTPException:
    return HTTPException(400, "bad_card")


def _storable(text: str) -> bool:
    """Whether Postgres will take the text: no NUL and no lone surrogate."""
    if "\x00" in text:
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _args_storable(value) -> bool:
    if isinstance(value, str):
        return _storable(value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _storable(k) and _args_storable(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_args_storable(v) for v in value)
    return True


def image_size(data: bytes) -> tuple[str, int, int] | None:
    """(mime, width, height) of a PNG or JPEG read from its own header; None for anything else or a truncated header."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 24 or data[8:12] != b"\0\0\0\r" or data[12:16] != b"IHDR":
            return None
        w, h = struct.unpack(">II", data[16:24])
        return ("image/png", w, h) if w and h else None
    if data[:2] == b"\xff\xd8":
        i, n = 2, len(data)
        while i + 4 <= n:
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            if marker == 0xFF:  # fill byte
                i += 1
                continue
            if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:  # no length
                i += 2
                continue
            if marker in (0xD9, 0xDA):  # end or scan before any frame header
                return None
            length = struct.unpack(">H", data[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if i + 9 > n:
                    return None
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return ("image/jpeg", w, h) if w and h else None
            if length < 2:
                return None
            i += 2 + length
    return None


def _text(value, limit: int, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise _bad()
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        if required:
            raise _bad()
        return None
    if len(value) > limit or not _storable(value) or profanity.looks_adult(value):
        raise _bad()
    return profanity.mask(value)


def _image(value) -> tuple[str | None, str | None, bytes | None]:
    """(url, mime, bytes): an https address, or a checked thumbnail."""
    if value is None:
        return None, None, None
    if not isinstance(value, str):
        raise _bad()
    if value.startswith("data:"):
        m = DATA_IMAGE.fullmatch(value) if len(value) <= MAX_B64 + 40 else None
        if not m or len(m.group(2)) > MAX_B64:
            raise _bad()
        try:
            data = base64.b64decode(m.group(2), validate=True)
        except ValueError:
            raise _bad()
        size = image_size(data)
        mime = "image/" + m.group(1)
        if not size or size[0] != mime or len(data) > MAX_IMAGE_BYTES or size[1] > MAX_IMAGE_WIDTH:
            raise _bad()
        return None, mime, data
    if len(value) > URL_MAX or not preview._image(value):
        raise _bad()
    return value, None, None


def clean_card(raw) -> dict:
    if not isinstance(raw, dict) or set(raw) - KEYS:
        raise _bad()
    plugin = raw.get("plugin")
    if not isinstance(plugin, dict) or set(plugin) - {"repo", "name"}:
        raise _bad()
    repo = plugin.get("repo")
    if repo is not None and (not isinstance(repo, str) or len(repo) > REPO_MAX or not REPO.fullmatch(repo)
                             or any(seg in (".", "..") for seg in repo.split("/"))):
        raise _bad()
    name = _text(plugin.get("name"), NAME_MAX, required=True)
    title = _text(raw.get("title"), TITLE_MAX, required=True)
    desc = _text(raw.get("description"), DESC_MAX)
    query = _text(raw.get("query"), QUERY_MAX)
    url, mime, data = _image(raw.get("image"))
    route_name = route_args = None
    route = raw.get("route")
    if route is not None:
        if not isinstance(route, dict) or set(route) - {"name", "args"}:
            raise _bad()
        route_name, args = route.get("name"), route.get("args", {})
        if not isinstance(route_name, str) or not ROUTE.fullmatch(route_name) or not isinstance(args, dict):
            raise _bad()
        try:  # size first, so a deeply nested value is refused before anything recurses into it
            route_args = json.dumps(args, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            too_big = len(route_args.encode("utf-8", "surrogatepass")) > MAX_ARGS_BYTES
            if not too_big and not _args_storable(args):
                raise _bad()
        except (ValueError, TypeError, RecursionError):
            raise _bad()
        if too_big:
            raise _bad()
    return {"plugin_repo": repo, "plugin_name": name, "title": title, "desc": desc, "image_url": url,
            "image_mime": mime, "image_bytes": data, "route_name": route_name, "route_args": route_args, "query": query}


def store_image(conn, mime: str, data: bytes) -> str:
    """Keeps a thumbnail in the media table under its own sha256 (a repeat is the same row); returns that id."""
    media_id = hashlib.sha256(data).hexdigest()
    conn.execute("INSERT INTO media (id, content_type, bytes) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                 (media_id, mime, data))
    return media_id


def card_json(row) -> dict | None:
    """The API shape of a post's card, from the post row's card_* columns; None when the post has none."""
    if row["card_title"] is None:
        return None
    out = {"plugin": {"repo": row["card_plugin_repo"], "name": row["card_plugin_name"]}, "title": row["card_title"]}
    if row["card_desc"]:
        out["description"] = row["card_desc"]
    if row["card_image"]:
        out["image"] = row["card_image"]
    if row["card_route"]:
        out["route"] = {"name": row["card_route"], "args": json.loads(row["card_route_args"] or "{}")}
    if row["card_query"]:
        out["query"] = row["card_query"]
    return out
