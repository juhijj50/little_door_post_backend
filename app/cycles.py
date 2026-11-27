"""Months: which month's envelope a sign-up buys into, and when one is counted.

A *month* (the database calls it a cycle, written 'YYYY-MM') is one batch of
envelopes. Which one is on sale follows the calendar and nothing else:

    the 1st to the 5th     this month's batch, which has not gone out yet
    the 6th onwards        next month's

There is no button for it any more. The admin panel used to set the month by
hand, and moving it forward was also what counted the envelopes; with that tab
gone, the calendar does both. The first request after the month turns closes
the one before it — every active reader has an envelope counted against them,
so a one-month reader is finished and a three-month one has two to go — and
opens the new one.

Counting is safe to repeat and safe under load. `deliveries` holds one row per
reader per month and its primary key is the guard, and the hand-off itself is a
single UPDATE with `where cycle < the new month`, so of two requests arriving at
the same moment exactly one does the closing.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from .db import fetch_all, fetch_one

log = logging.getLogger("littledoorpost.cycles")

# Indian time, which is what decides the month on sale. India has no daylight
# saving, so a fixed offset is exact.
IST = timezone(timedelta(hours=5, minutes=30))

CYCLE_RE = re.compile(r"^(20\d\d)-(0[1-9]|1[0-2])$")

MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def valid_cycle(cycle: str) -> bool:
    return bool(CYCLE_RE.match(cycle or ""))


def shift(cycle: str, by: int) -> str:
    """'2026-12', +1 -> '2027-01'."""
    year, month = (int(p) for p in cycle.split("-"))
    index = year * 12 + (month - 1) + by
    return f"{index // 12}-{index % 12 + 1:02d}"


def month_name(cycle: str) -> str:
    """'2026-10' -> 'October 2026'. The key is how the database files a month,
    not how anybody reads one."""
    try:
        year, month = (int(part) for part in str(cycle).split("-")[:2])
        return f"{MONTH_NAMES[month - 1]} {year}"
    except (ValueError, IndexError):
        return str(cycle)


def describe(row: dict) -> dict:
    """The month on sale, as the site and the panel read it."""
    cycle = row["cycle"]
    return {
        "cycle": cycle,
        "name": month_name(cycle),
        "next": {"cycle": shift(cycle, 1), "name": month_name(shift(cycle, 1))},
    }


def selling_now(now: datetime | None = None) -> str:
    """The month a sign-up made right now buys into: this month until the 5th,
    next month from the 6th — the 5th being the last day an address can still
    make this month's batch."""
    now = (now or datetime.now(IST)).astimezone(IST)
    cycle = f"{now.year}-{now.month:02d}"
    return cycle if now.day <= 5 else shift(cycle, 1)


async def get(cycle: str) -> dict | None:
    return await fetch_one("select * from cycles where cycle = %s", (cycle,))


async def _ensure(cycle: str) -> dict:
    """The row for a month, made if this is the first time we have seen it."""
    return await fetch_one(
        "insert into cycles (cycle) values (%s) "
        "on conflict (cycle) do update set updated_at = now() returning *",
        (cycle,),
    )


async def current() -> dict:
    """The month on sale, catching the calendar up if it has moved on.

    The catch-up is one statement — `where cycle < %(wanted)s` — so two
    requests arriving in the same instant cannot both close the old month: the
    second finds the row already moved and its UPDATE returns nothing.

    A month set further ahead by hand is left where it is; this only ever moves
    forward.
    """
    wanted = selling_now()
    row = await fetch_one(
        "select c.* from current_edition e join cycles c on c.cycle = e.cycle"
    )
    if row is not None and row["cycle"] >= wanted:
        return row

    await _ensure(wanted)

    if row is None:
        log.warning("no month on record - starting at %s", wanted)
        await fetch_one(
            "insert into current_edition (singleton, cycle) values (true, %s) "
            "on conflict (singleton) do update set cycle = excluded.cycle, "
            "updated_at = now() returning cycle",
            (wanted,),
        )
        return await get(wanted)

    moved = await fetch_one(
        "update current_edition set cycle = %s, updated_at = now() "
        "where cycle < %s returning cycle",
        (wanted, wanted),
    )
    if moved:
        log.info("month moved from %s to %s", row["cycle"], wanted)
        await close_edition(row["cycle"])
    return await get(wanted)


async def roll_over(cycle: str) -> int:
    """Count one delivery against every active subscriber, and retire the spent.

    One statement, so it either applies to everyone or to no one — a connection
    dropped halfway cannot leave half the list decremented.

    It is also idempotent: each reader counted gets a row in `deliveries`, and
    a reader who already has one for this month is skipped — so running it
    twice is a no-op the second time. (`last_counted_cycle < cycle` stays as a
    second guard: never count a month older than one already counted.)

    Returns how many subscriptions it touched.
    """
    rows = await fetch_all(
        """
        with counted as (
            update subscribers s set
                deliveries_remaining = greatest(deliveries_remaining - 1, 0),
                last_counted_cycle   = %(cycle)s,
                status = case when deliveries_remaining - 1 <= 0 then 'expired' else 'active' end,
                updated_at = now()
            where s.status = 'active'
              and s.cycle <= %(cycle)s
              and (s.last_counted_cycle is null or s.last_counted_cycle < %(cycle)s)
              and not exists (select 1 from deliveries d
                              where d.subscriber_id = s.id and d.cycle = %(cycle)s)
            returning s.id, s.reference, s.status, s.deliveries_remaining
        ),
        logged as (
            insert into deliveries (subscriber_id, cycle)
            select id, %(cycle)s from counted
            on conflict do nothing
            returning subscriber_id
        )
        select c.reference, c.status, c.deliveries_remaining,
               (select count(*) from logged) as logged
        from counted c
        """,
        {"cycle": cycle},
    )

    if rows:
        done = sum(1 for r in rows if r["status"] == "expired")
        log.info("%s: counted %d subscriptions, %d finished", cycle, len(rows), done)
    return len(rows)


async def close_edition(cycle: str) -> int:
    """Count the envelopes of the month that has just ended. Returns how many
    readers were counted.

    Only that one month. It is the only one anybody could have bought into, so
    it is the only one with readers not yet counted. A payment that clears
    late, after this has run, joins the month now on sale instead (see
    _promote in routers/subscriptions.py).

    Safe to repeat: roll_over() skips anyone already counted for the month.
    """
    counted = await roll_over(cycle)
    await fetch_one(
        "update cycles set rolled_over_at = coalesce(rolled_over_at, now()), "
        "updated_at = now() where cycle = %s returning cycle",
        (cycle,),
    )
    return counted


# The posting list for one month: who that month's envelope goes to.
#
# No forecasting. A list exists only for a month that is on sale or has been
# posted:
#
#   Counted for it already — a row in `deliveries`. That keeps a past month's
#   list complete for good, longer plans included.
#
#   The month on sale now — also everyone with envelopes still owed. Opening a
#   month counts the one before it, so at that moment "still owed" is exactly
#   who this month's envelope goes to: a one-month October reader is at 0 by
#   the time November opens; a six-month one still has five.
#
# A month that has not come round yet has no list until it does.
COUNTED_SQL = """
    exists (select 1 from deliveries d
            where d.subscriber_id = s.id and d.cycle = %(cycle)s)
    and s.status not in ('cancelled', 'failed')
"""

OWED_SQL = """
    s.status = 'active' and s.deliveries_remaining > 0
    and s.cycle <= %(cycle)s
    and (s.last_counted_cycle is null or s.last_counted_cycle < %(cycle)s)
    and not exists (select 1 from deliveries d
                    where d.subscriber_id = s.id and d.cycle = %(cycle)s)
"""


async def posting_list(cycle: str) -> list[dict]:
    on_sale = (await current())["cycle"] == cycle
    where = f"({COUNTED_SQL}) or ({OWED_SQL})" if on_sale else COUNTED_SQL
    return await fetch_all(
        f"select * from subscribers s where {where} order by s.full_name", {"cycle": cycle}
    )


# How long a half-finished sign-up is kept. Long enough that someone who pays
# and then loses their connection can still be reconciled; short enough that
# abandoned attempts never become clutter.
ABANDONED_AFTER = "24 hours"


async def discard_abandoned() -> dict:
    """Clear out sign-ups that were started and never paid for.

    An attempt has to exist while checkout is in flight — Razorpay wants the
    order created before the customer pays, and if the address lived only in
    their browser, a tab that died mid-payment would leave money taken and
    nowhere to post to. So it is written first and cleaned up after.

    An attempt with a *paid* payment against it is left alone: that is a
    promotion caught mid-flight, not an abandonment.

    An attempt whose payment opened a Razorpay order but is still `pending` is
    also left alone here, even past the deadline: that money may in fact have
    been taken, so it belongs to reconcile_pending_payments(), which checks the
    gateway before anything is deleted. Only once that has credited it (paid) or
    cleared it (never paid) does it fall to this sweep. That is what stops a lost
    callback *and* a lost webhook from costing a reader their subscription — and
    us a payment we have no record of.
    """
    gone = await fetch_all(
        f"""
        delete from signup_attempts a
        where a.updated_at < now() - interval '{ABANDONED_AFTER}'
          and not exists (select 1 from payments p
                          where p.attempt_id = a.id and p.status = 'paid')
          and not exists (select 1 from payments p
                          where p.attempt_id = a.id
                            and p.status = 'pending'
                            and p.razorpay_order_id is not null)
        returning a.reference
        """
    )

    dropped = await fetch_all(
        f"""
        delete from payments
        where status = 'pending'
          and razorpay_order_id is null
          and updated_at < now() - interval '{ABANDONED_AFTER}'
        returning id
        """
    )

    if gone:
        log.info("discarded %d abandoned sign-ups", len(gone))
    return {
        "deleted": [r["reference"] for r in gone],
        "attempts_dropped": len(dropped),
    }


async def sweep() -> None:
    """Housekeeping that rides along on ordinary requests — Render's free plan
    has no cron, and a sleeping service would miss one anyway: abandoned
    sign-ups, and admin sessions that have run out. Moving the month on is
    current()'s job and happens on the first request of the new month.

    Reconcile runs *before* the discard: it asks Razorpay about any payment
    still `pending` past the deadline and credits the ones that were really
    paid, so the discard that follows only ever sweeps sign-ups the gateway
    agrees were never paid for.
    """
    # Imported here, not at module load: subscriptions imports cycles, so a
    # top-level import the other way round would be circular.
    from .routers import subscriptions

    try:
        await subscriptions.reconcile_pending_payments()
    except Exception:  # noqa: BLE001 — a reconcile hiccup must not break the page
        log.exception("reconcile pass failed; will retry on the next sweep")

    await discard_abandoned()
    await fetch_all("delete from admin_sessions where expires_at < now() returning token_hash")
