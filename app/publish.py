"""Publishing the site's content to the frontend repository on GitHub.

Why this exists. The landing page used to ask this API for its photographs, its
prices and what is in the envelope every time it loaded. On Render's and Neon's
free tiers that means waking a sleeping server and a sleeping database before a
single picture can appear. Now the page carries all of it itself: the admin
panel writes it into the frontend's own files (react-app/src/content/*.js and
react-app/public/media/*) through the GitHub API, and the host rebuilds the site
from that commit. Nothing on the page waits for this server any more — only the
sign-up form does, and it is warmed up while the reader browses.

The database stays the place the panel edits and the place the charge is worked
out from. This module copies what the site shows out of it:

    src/content/prices.js    the rate card
    src/content/inside.js    the "What's Inside ?" photograph
    public/media/<id>.<ext>  that photograph

One publish is ONE commit (the Git Data API: blobs, a tree, a commit, a ref
update), however many files changed. Photographs are named by their id and
never change, so one already in the repository is left alone.

Nothing in public/media is ever deleted by a publish. A replaced photograph
leaves its file behind, unreferenced and a few hundred kilobytes; that is a
cheaper mistake than a publish that deletes a picture something still points
at. Tidy the folder by hand if it ever matters.

The repository is where a photograph LIVES. The database holds its bytes only
on the way there: once a photograph has been in the repository for a while its
`media.data` is emptied (the row stays — id, type, caption), and the panel is
sent to the site's copy instead (see media.serve).

Saves in the panel call schedule(), which waits a few seconds for more changes
and then publishes once. publish() does it right now. The outcome is kept in
`status` for the panel to show.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

from starlette.concurrency import run_in_threadpool

from . import media, plans
from .config import get_settings
from .db import fetch_all

log = logging.getLogger("littledoorpost.publish")

API = "https://api.github.com"
CONTENT_DIR = "src/content"
MEDIA_DIR = "public/media"
EXT = {"image/webp": "webp", "image/jpeg": "jpg", "image/png": "png"}

# How long to wait for further changes before publishing. Four prices saved
# one after another are one publish, not four.
DEBOUNCE_SECONDS = 10

# How long a photograph's bytes stay in the database after it was uploaded,
# even once it is in the repository: the site takes a minute or so to rebuild,
# and until it has, the database is the only place the panel can show it from.
KEEP_BYTES = "30 minutes"

HEADER = (
    "/* Written by the admin panel's publish step - do not edit by hand; the next\n"
    " * publish would overwrite it. Change this in the panel instead. */\n"
)


class PublishError(Exception):
    """Something the panel can show as a sentence."""


# The latest outcome, for the panel. In memory: it answers "is the site up to
# date right now", and a restart simply resets it to idle.
status: dict = {
    "state": "idle",      # idle | publishing | ok | error
    "pending": False,     # a change is waiting for its publish
    "at": None,
    "message": None,
    "error": None,
    "commit": None,
    "url": None,
    "files": 0,
}

_lock = asyncio.Lock()
_timer: asyncio.Task | None = None


def repo_path(media_id, content_type: str) -> str:
    return f"{MEDIA_DIR}/{media_id}.{EXT[content_type]}"


def site_url(media_id, content_type: str) -> str:
    """Where a published photograph is, for a browser that is not on the site
    itself (the panel, asking this API): the live site if we know its address,
    otherwise GitHub's copy of the file."""
    s = get_settings()
    path = repo_path(media_id, content_type)
    live = [o for o in s.origins if "localhost" not in o and "127.0.0.1" not in o]
    if live:
        return f"{live[0]}/{path.removeprefix('public/')}"
    return f"https://raw.githubusercontent.com/{s.github_repo}/{s.github_branch}/{path}"


def configured() -> bool:
    s = get_settings()
    return bool(s.github_token and s.github_repo)


def describe() -> dict:
    s = get_settings()
    return {
        "configured": configured(),
        "repo": s.github_repo if configured() else None,
        "branch": s.github_branch,
        **status,
    }


# ── GitHub, over HTTPS (the standard library, like mail.py) ─────────────────

def _gh(method: str, path: str, body: dict | None = None) -> dict:
    s = get_settings()
    request = urllib.request.Request(
        f"{API}/repos/{s.github_repo}{path}",
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {s.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "little-door-post-admin",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("message", detail)
        except ValueError:
            pass
        hint = ""
        if exc.code == 401:
            hint = " - GITHUB_TOKEN is wrong or has expired"
        elif exc.code in (403, 404):
            hint = (f" - the token needs Contents: read and write on {s.github_repo}, "
                    f"and the branch '{s.github_branch}' has to exist")
        raise PublishError(f"GitHub answered {exc.code}: {detail[:200]}{hint}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PublishError(f"GitHub could not be reached: {exc}") from None


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _inspect() -> dict:
    """Where the branch is now, and every file in it (path -> blob sha)."""
    s = get_settings()
    ref = _gh("GET", f"/git/ref/heads/{s.github_branch}")
    commit_sha = ref["object"]["sha"]
    tree_sha = _gh("GET", f"/git/commits/{commit_sha}")["tree"]["sha"]
    tree = _gh("GET", f"/git/trees/{tree_sha}?recursive=1")
    if tree.get("truncated"):
        raise PublishError("The repository is too large to list through the GitHub API.")
    files = {e["path"]: e["sha"] for e in tree["tree"] if e["type"] == "blob"}
    return {"commit": commit_sha, "tree": tree_sha, "files": files}


def _commit(repo: dict, texts: dict[str, str], photos: dict[str, bytes]) -> dict | None:
    """One commit with every change, or None if nothing differs."""
    s = get_settings()
    existing = repo["files"]
    entries: list[dict] = []
    changed: list[str] = []

    for path, text in texts.items():
        if existing.get(path) != _blob_sha(text.encode("utf-8")):
            entries.append({"path": path, "mode": "100644", "type": "blob", "content": text})
            changed.append(path)

    for path, data in photos.items():
        blob = _gh("POST", "/git/blobs", {"content": base64.b64encode(data).decode("ascii"),
                                          "encoding": "base64"})
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        changed.append(path)

    if not entries:
        return None

    tree = _gh("POST", "/git/trees", {"base_tree": repo["tree"], "tree": entries})
    added = sum(1 for p in changed if p.startswith(MEDIA_DIR) and p in photos)
    message = "Site content: published from the admin panel"
    if added:
        message += f" ({added} new photo{'s' if added != 1 else ''})"
    commit = _gh("POST", "/git/commits", {
        "message": message, "tree": tree["sha"], "parents": [repo["commit"]],
    })
    _gh("PATCH", f"/git/refs/heads/{s.github_branch}", {"sha": commit["sha"]})
    return {"sha": commit["sha"], "files": len(changed)}


# ── what the site shows, out of the database ────────────────────────────────

async def _snapshot(in_repo: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    """The two content files as text, and the photograph's id -> repo path.

    `in_repo` is every file the repository holds. The photograph counts only
    if it can actually be put on the site: it is there already, or the
    database still has its bytes to send.
    """
    catalogue = await plans.catalogue()
    inside_id = await media.inside_id()

    paths: dict[str, str] = {}
    if inside_id:
        row = await fetch_all(
            "select id, content_type, data is not null as has_bytes "
            "from media where id = %s",
            (inside_id,),
        )
        for r in row:
            path = repo_path(r["id"], r["content_type"])
            if r["has_bytes"] or path in in_repo:
                paths[str(r["id"])] = path

    def src(media_id) -> str | None:
        # Public path, as the browser asks for it: public/ is the site's root.
        key = str(media_id) if media_id else None
        return "/" + paths[key].removeprefix("public/") if key in paths else None

    def js(data: dict) -> str:
        return HEADER + "export default " + json.dumps(data, indent=2, ensure_ascii=False) + ";\n"

    texts = {
        f"{CONTENT_DIR}/prices.js": js({"published": True, "plans": catalogue}),
        f"{CONTENT_DIR}/inside.js": js({"published": True, "image": src(inside_id)}),
    }
    return texts, paths


async def _publish() -> dict:
    repo = await run_in_threadpool(_inspect)

    texts, paths = await _snapshot(set(repo["files"]))

    # Only photographs the repository does not hold yet are read out of the
    # database — their bytes are the heavy part.
    missing = {i: p for i, p in paths.items() if p not in repo["files"]}
    photos: dict[str, bytes] = {}
    if missing:
        rows = await fetch_all(
            "select id, data from media where id = any(%s)",
            ([uuid.UUID(i) for i in missing],),
        )
        photos = {missing[str(r["id"])]: bytes(r["data"]) for r in rows}

    result = await run_in_threadpool(_commit, repo, texts, photos) or {}

    # Photographs that were in the repository before this publish began, and
    # were uploaded long enough ago for the site to have rebuilt: the database
    # no longer needs their bytes.
    settled = [uuid.UUID(i) for i, p in paths.items() if p in repo["files"]]
    if settled:
        freed = await fetch_all(
            f"update media set data = null where id = any(%s) and data is not null "
            f"and created_at < now() - interval '{KEEP_BYTES}' returning id",
            (settled,),
        )
        if freed:
            log.info("emptied %d photographs from the database; the repository has them", len(freed))
    return result


# ── when ────────────────────────────────────────────────────────────────────

def _record(**fields) -> None:
    status.update(at=datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields)


async def publish() -> dict:
    """Publish now. Returns the new status; raises PublishError on failure
    (which is also recorded, so the panel shows it on its next look)."""
    global _timer
    if not configured():
        raise PublishError(
            "GitHub is not set up: add GITHUB_TOKEN to the backend's environment "
            "and the site will update from the panel."
        )
    if _timer is not None:  # publishing now supersedes waiting
        _timer.cancel()
        _timer = None

    async with _lock:
        status.update(state="publishing", pending=False, error=None)
        try:
            result = await _publish()
        except PublishError as exc:
            log.error("publish failed: %s", exc)
            _record(state="error", error=str(exc), message=None)
            raise
        except Exception as exc:  # noqa: BLE001 - whatever it was, the panel should say so
            log.exception("publish failed")
            _record(state="error", error=f"{type(exc).__name__}: {exc}", message=None)
            raise PublishError(f"{type(exc).__name__}: {exc}") from None

    if result:
        s = get_settings()
        log.info("published %d files to %s", result["files"], s.github_repo)
        _record(state="ok", commit=result["sha"][:7], files=result["files"],
                url=f"https://github.com/{s.github_repo}/commit/{result['sha']}",
                message="Sent to GitHub. The site rebuilds from it - live in about a minute.")
    else:
        _record(state="ok", message="The site already has all of this - nothing to send.", files=0)
    return describe()


async def _after_delay() -> None:
    global _timer
    try:
        await asyncio.sleep(DEBOUNCE_SECONDS)
    except asyncio.CancelledError:
        return
    _timer = None
    try:
        await publish()
    except PublishError:
        pass  # recorded in `status` for the panel


def schedule() -> None:
    """A change was saved: publish once things go quiet. Quietly does nothing
    when GitHub is not set up — saving in the panel must never fail for that."""
    global _timer
    if not configured():
        return
    status["pending"] = True
    if _timer is not None:
        _timer.cancel()
    _timer = asyncio.get_running_loop().create_task(_after_delay())
