"""The one photograph the site shows: what is in the envelope.

Uploaded from the admin panel into Postgres, published from there into the
site's own repository (publish.py), and then emptied from the database — the
row stays, its bytes go. /api/media/{id} serves the bytes while they are here,
and afterwards sends the browser to the site's copy.

Which photograph it is, is one row in `site_settings` under `inside_media_id`.
There was a gallery and a set of section backgrounds here until Nov 2026; the
landing page now has three fixed sections and one editable picture, and the
rest went with the panel tabs that fed them.

An upload is trusted for nothing. Its type is read from the file's own first
bytes — the browser's Content-Type is ignored — and only JPEG, PNG and WebP
get through. No SVG, which can carry script; nothing else at all.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from .db import fetch_one

# The panel shrinks photos before sending them, so a real upload is a few
# hundred kilobytes. This is the ceiling for one that somehow was not.
MAX_BYTES = 5 * 1024 * 1024

KINDS = ("inside",)

# Where the chosen photograph's id is kept, in `site_settings`.
INSIDE_KEY = "inside_media_id"


def sniff(data: bytes) -> str | None:
    """The image type from the file's first bytes, or None."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def url(media_id) -> str | None:
    """Where the site loads a photo from. A path, not a full URL: the site puts
    the API's origin in front of it."""
    return f"/api/media/{media_id}" if media_id else None


def parse_id(value: str, missing: str = "No such photo.") -> uuid.UUID:
    """An id from a URL, as a UUID — anything else is simply not found, rather
    than reaching the database and coming back as a 500."""
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise HTTPException(status_code=404, detail=missing) from None


async def read_upload(request: Request) -> bytes:
    """The request body, refused as soon as it passes MAX_BYTES rather than
    after it has all been held in memory."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="That photo is over 5 MB.")

    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BYTES:
            raise HTTPException(status_code=413, detail="That photo is over 5 MB.")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=422, detail="No photo was sent.")
    return data


async def save(kind: str, data: bytes, caption: str | None) -> dict:
    content_type = sniff(data)
    if content_type is None:
        raise HTTPException(
            status_code=415, detail="Only JPEG, PNG and WebP photos can be uploaded."
        )
    return await fetch_one(
        """
        insert into media (kind, content_type, data, byte_size, caption)
        values (%s, %s, %s, %s, %s)
        returning id, kind, content_type, byte_size, caption, created_at
        """,
        (kind, content_type, data, len(data), caption),
    )


async def inside_id() -> uuid.UUID | None:
    """The id of the photograph under "What's Inside ?", or None."""
    row = await fetch_one(
        "select value from site_settings where key = %s", (INSIDE_KEY,)
    )
    if not row or not row["value"]:
        return None
    try:
        return uuid.UUID(row["value"])
    except ValueError:
        # Somebody put something else in the row by hand. Treat it as unset
        # rather than failing every page load over it.
        return None


async def inside() -> dict:
    """The photograph the landing page's middle section shows: its id and the
    path to load it from, or nulls if none has been uploaded."""
    media_id = await inside_id()
    return {"id": str(media_id) if media_id else None, "url": url(media_id)}


async def set_inside(media_id: uuid.UUID | None) -> None:
    if media_id is None:
        await fetch_one(
            "delete from site_settings where key = %s returning key", (INSIDE_KEY,)
        )
        return
    await fetch_one(
        """
        insert into site_settings (key, value) values (%s, %s)
        on conflict (key) do update set value = excluded.value, updated_at = now()
        returning key
        """,
        (INSIDE_KEY, str(media_id)),
    )


router = APIRouter(prefix="/api", tags=["media"])


@router.get("/media/{media_id}", include_in_schema=False)
async def serve(media_id: str) -> Response:
    row = await fetch_one(
        "select data, content_type from media where id = %s", (parse_id(media_id),)
    )
    if not row:
        raise HTTPException(status_code=404, detail="No such photo.")
    if row["data"] is None:
        # Published and emptied from the database: the site has it now.
        from . import publish  # here, not at the top: publish imports this module
        return RedirectResponse(publish.site_url(media_id, row["content_type"]), status_code=302)
    return Response(
        content=bytes(row["data"]),
        media_type=row["content_type"],
        headers={
            # A photo never changes under its id — a new upload is a new id —
            # so browsers and Vercel's edge can keep it for good, and a
            # sleeping API is only woken for photos nobody has seen yet.
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag": f'"{media_id}"',
        },
    )
