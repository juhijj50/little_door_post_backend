"""The admin panel's API — everything Iris needs to run the club, and no more.

Every route here except /login sits behind a signed-in session (see app/auth.py):
`Authorization: Bearer <token>`, from POST /api/admin/login.

    POST   /login                       sign in
    POST   /logout                      sign out
    POST   /password                    change your password
    GET    /overview                    everything the dashboard shows
    PUT    /edition                     which edition is on sale; open or sold out
    POST   /editions/{cycle}/undo       undo a mistaken "Open next month"
    GET    /months/{cycle}/export       that month's readers, as Excel
    GET    /subscriptions               look a reader up
    POST   /subscriptions/{id}/status   cancel or reinstate a reader
    PUT    /plans/{region}/{months}     change a price
    PUT    /inside-image                the "What's Inside ?" photograph
    POST   /media                       upload a photo
    DELETE /media/{id}                  delete a photo
    GET    /publish                     is the site up to date with the panel?
    POST   /publish                     send everything to the site now

The envelope-contents, gallery, site-image and theme routes were retired in
Nov 2026 with the panel tabs that used them: the landing page is now three
fixed sections and the only picture on it is set by PUT /inside-image.

Saving a price or the photograph also schedules a publish: the site's own
files are rewritten through the GitHub API a few seconds later — see
app/publish.py.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from .. import auth, cycles, mail, media, plans, publish, ratelimit
from ..db import fetch_all, fetch_one
from ..export import edition_workbook
from ..models import (
    AdminStatusIn,
    EditionIn,
    InsideImageIn,
    LoginIn,
    PasswordIn,
    PlanIn,
)

STATUSES = ("pending", "active", "expired", "failed", "cancelled")


# ── signing in ──────────────────────────────────────────────────────────────
# Its own router, because it is the one admin route that cannot require a
# session. Ten tries in fifteen minutes from one address, which is plenty for
# somebody mistyping and nothing for somebody guessing.

public = APIRouter(prefix="/api/admin", tags=["admin"])


@public.post(
    "/login",
    dependencies=[
        Depends(ratelimit.limit(
            "admin-login", times=10, seconds=900,
            message="Too many sign-in attempts. Wait fifteen minutes and try again.",
        ))
    ],
)
async def login(request: Request, body: LoginIn) -> dict:
    return await auth.sign_in(request, body.username, body.password)


router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(auth.require_admin)])


@router.post("/logout")
async def logout(request: Request) -> dict:
    await auth.sign_out(request)
    return {"ok": True}


@router.post("/password")
async def change_password(request: Request, body: PasswordIn) -> dict:
    await auth.change_password(request.state.admin, body.current_password, body.new_password)
    return {"ok": True}


# ── the dashboard ───────────────────────────────────────────────────────────

@router.get("/overview")
async def overview(request: Request) -> dict:
    await cycles.sweep()
    current = await cycles.current()
    cycle = current["cycle"]

    counts = await fetch_one(
        """
        select
            count(*) filter (where status = 'active' and deliveries_remaining > 0)::int as active,
            count(*)::int as all_time,
            (select count(*)::int from signup_attempts) as unpaid_attempts
        from subscribers
        """
    )

    # What each edition took, and from how many people. Grouped by currency as
    # well as by edition: rupees and dollars are both real money and adding
    # them together would be a lie, so they are shown side by side.
    edition_stats = await fetch_all(
        """
        select cycle, count(*)::int as signups, currency,
               coalesce(sum(amount_minor), 0)::bigint as revenue_minor
        from payments where status = 'paid'
        group by cycle, currency
        """
    )
    by_cycle: dict[str, dict] = {}
    for stat in edition_stats:
        entry = by_cycle.setdefault(stat["cycle"], {"signups": 0, "revenue": []})
        entry["signups"] += stat["signups"]
        entry["revenue"].append(plans.display(stat["revenue_minor"], stat["currency"]))

    editions = await fetch_all("select * from cycles order by cycle desc limit 24")
    posted = {
        r["cycle"]: r["n"]
        for r in await fetch_all("select cycle, count(*)::int as n from deliveries group by cycle")
    }
    latest = await cycles.last_counted()
    edition_list = []
    for row in editions:
        stats = by_cycle.get(row["cycle"], {"signups": 0, "revenue": []})
        edition_list.append({
            **cycles.describe(row), **stats,
            "is_current": row["cycle"] == cycle,
            # How many readers were counted for it — that edition's envelopes.
            "posted_to": posted.get(row["cycle"], 0),
            "counted": row.get("rolled_over_at") is not None,
            "can_undo": row["cycle"] == latest and row["cycle"] < cycle,
        })

    return {
        "user": {"username": request.state.admin["username"]},
        "edition": cycles.describe(current),
        "editions": edition_list,
        "stats": {
            **counts,
            "signups_this_edition": by_cycle.get(cycle, {}).get("signups", 0),
            "to_post_this_edition": len(await cycles.posting_list(cycle)),
        },
        "plans": [
            {**p, **plans.as_dict(p), "updated_at": p["updated_at"].isoformat()}
            for p in await fetch_all("select * from plans order by region, months")
        ],
        "inside": await media.inside(),
        "email": {"transport": mail.transport(), "last": mail.last_result},
        "publish": publish.describe(),
    }


# ── editions ────────────────────────────────────────────────────────────────

@router.put("/edition")
async def set_edition(body: EditionIn) -> dict:
    """Put an edition on sale, mark it sold out, or move on to another month.

    Moving forward counts the envelopes of the edition that was on sale — a
    one-month October reader is finished once November is on sale, a
    three-month one has two to go. Safe to repeat: nobody is counted twice for
    one month.
    """
    before = await cycles.current()
    row = await cycles.set_current(body.cycle, body.status)
    counted = {}
    if body.cycle > before["cycle"]:
        counted[before["cycle"]] = await cycles.close_edition(before["cycle"])
    return {"edition": cycles.describe(row), "counted": counted}


@router.post("/editions/{cycle}/undo")
async def undo_count(cycle: str) -> dict:
    """Undo a mistaken "Open next month": give every reader counted for this
    edition their envelope back, and put this edition back on the site.

    Only the most recent counted edition, and only once the site has moved
    past it — undoing an older month would leave the newer counts on top of
    a history that no longer matches them.
    """
    if not cycles.valid_cycle(cycle):
        raise HTTPException(status_code=422, detail="An edition is written YYYY-MM.")
    current = await cycles.current()
    latest = await cycles.last_counted()
    if latest != cycle or cycle >= current["cycle"]:
        raise HTTPException(
            status_code=409,
            detail="Only the most recently counted edition can be undone, "
            "and only while a later edition is on the site.",
        )
    given_back = await cycles.undo_edition(cycle)
    row = await cycles.get(cycle)
    return {"edition": cycles.describe(row), "given_back": given_back}


# ── readers ─────────────────────────────────────────────────────────────────

@router.get("/months/{cycle}/export")
async def export_month(cycle: str) -> Response:
    if not cycles.valid_cycle(cycle):
        raise HTTPException(status_code=422, detail="A month is written YYYY-MM.")
    data = await edition_workbook(cycle)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="little-door-post-{cycle}.xlsx"',
        },
    )


@router.get("/subscriptions")
async def list_subscriptions(
    status: str | None = None,
    cycle: str | None = None,
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    status = status if status in STATUSES else None
    cycle = cycle if cycle and cycles.valid_cycle(cycle) else None
    search = f"%{q.strip()}%" if q and q.strip() else None

    rows = await fetch_all(
        """
        select id, reference, full_name, email, phone, instagram, city, country,
               cycle, plan_months, deliveries_remaining, status, paid_at, admin_note
        from subscribers
        where (%(status)s::text is null or status = %(status)s)
          and (%(cycle)s::text is null or cycle = %(cycle)s)
          and (%(q)s::text is null
               or full_name ilike %(q)s or email ilike %(q)s
               or reference ilike %(q)s or phone ilike %(q)s or instagram ilike %(q)s)
        order by created_at desc
        limit %(limit)s
        """,
        {"status": status, "cycle": cycle, "q": search, "limit": limit},
    )
    return {"subscriptions": rows}


@router.post("/subscriptions/{subscription_id}/status")
async def set_status(subscription_id: str, body: AdminStatusIn) -> dict:
    row = await fetch_one(
        """
        update subscribers set
            status = %s,
            admin_note = %s,
            paid_at = case when %s = 'active' then coalesce(paid_at, now()) else paid_at end,
            -- Reactivating by hand restores at least one envelope; anything
            -- else that is not 'active' owes nothing.
            deliveries_remaining = case
                when %s = 'active' then greatest(deliveries_remaining, 1)
                else 0 end,
            updated_at = now()
        where id = %s
        returning id, reference, full_name, status, deliveries_remaining, admin_note
        """,
        (body.status, body.note, body.status, body.status,
         media.parse_id(subscription_id, "No such reader.")),
    )
    if not row:
        raise HTTPException(status_code=404, detail="No such reader.")
    return {"subscription": row}


# ── prices ──────────────────────────────────────────────────────────────────

@router.put("/plans/{region}/{months}")
async def set_plan(region: str, months: int, body: PlanIn) -> dict:
    """Change a price. Takes minor units: 54900 is ₹549, 1300 is $13 — and it
    is the price of ONE month; a longer plan charges it once a month.

    Only new sign-ups see it. Existing rows keep the amount they were charged,
    because a price change must not rewrite what somebody already paid.

    `active` is also the off switch: with no active plan for a region, the
    order form will not take an order from it.
    """
    if region not in ("india", "international"):
        raise HTTPException(status_code=422, detail="Region must be india or international.")
    if months not in plans.ALLOWED_MONTHS:
        raise HTTPException(status_code=422, detail="Months must be 1, 3, 6 or 12.")

    currency = body.currency or ("INR" if region == "india" else "USD")
    row = await fetch_one(
        """
        insert into plans (region, months, currency, amount_minor, active)
        values (%s, %s, %s, %s, %s)
        on conflict (region, months) do update set
            currency = excluded.currency,
            amount_minor = excluded.amount_minor,
            active = excluded.active,
            updated_at = now()
        returning *
        """,
        (region, months, currency, body.amount_minor, body.active),
    )
    publish.schedule()
    return {"plan": {**row, **plans.as_dict(row)}}


# ── the photograph ──────────────────────────────────────────────────────────

@router.put("/inside-image")
async def set_inside_image(body: InsideImageIn) -> dict:
    """The photograph under "What's Inside ?" on the landing page. A null id
    takes it off, and the section shows its placeholder instead."""
    image_id = None
    if body.media_id:
        image_id = media.parse_id(body.media_id)
        found = await fetch_one(
            "select id from media where id = %s and kind = 'inside'", (image_id,)
        )
        if not found:
            raise HTTPException(status_code=422, detail="That photo does not exist.")

    previous = await media.inside_id()
    await media.set_inside(image_id)

    # The picture it replaced is nobody's any more — clear it out rather than
    # leave it taking up room in the database.
    if previous and previous != image_id:
        await fetch_one(
            "delete from media where id = %s and kind = 'inside' returning id", (previous,)
        )
    publish.schedule()
    return await media.inside()


@router.post("/media")
async def upload(
    request: Request,
    kind: str = Query(default="inside"),
    caption: str | None = Query(default=None, max_length=200),
) -> dict:
    """The photo is the request body itself — raw bytes, not a form — with
    `kind` and an optional `caption` in the query. It does not reach the site
    until PUT /inside-image points at it."""
    if kind not in media.KINDS:
        raise HTTPException(status_code=422, detail="kind must be inside.")
    data = await media.read_upload(request)
    row = await media.save(kind, data, (caption or "").strip() or None)
    return {
        "id": str(row["id"]),
        "url": media.url(row["id"]),
        "kind": row["kind"],
        "caption": row["caption"] or "",
        "byte_size": row["byte_size"],
    }


@router.delete("/media/{media_id}")
async def delete_media(media_id: str) -> dict:
    media_uuid = media.parse_id(media_id)
    if await media.inside_id() == media_uuid:
        raise HTTPException(
            status_code=409,
            detail="That is the photograph the site is showing. Take it off the site first.",
        )
    row = await fetch_one("delete from media where id = %s returning id", (media_uuid,))
    if not row:
        raise HTTPException(status_code=404, detail="No such photo.")
    publish.schedule()
    return {"deleted": str(row["id"])}


# ── the site's own files ────────────────────────────────────────────────────

@router.get("/publish")
async def publish_status() -> dict:
    """Where the last publish got to. The panel polls this while one is due."""
    return publish.describe()


@router.post("/publish")
async def publish_now() -> dict:
    """Send everything the site shows to GitHub right now, rather than waiting
    for the few seconds after the last save. Also the way to put the site right
    if an earlier publish failed, or to fill it for the first time."""
    try:
        return await publish.publish()
    except publish.PublishError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
