"""Spaced repetition (SM-2) study service layered on top of generated flashcards.

`quiz_service.generate_quiz()` produces one-shot flashcards. This module turns those
flashcards into a persistent study deck with real scheduling: each card carries an
ease factor, an interval, a repetition count and a due date, updated after every
review using the classic SuperMemo-2 algorithm.

Schema ownership
----------------
This feature owns its own SQLite table (`srs_cards`) and creates it lazily via
`_ensure_schema()`, which is called at the top of every public function. It never
mutates `database.py` or any table owned by it — it only *reads* `jobs` (LEFT JOIN)
to resolve a display title.

Blocking / async
----------------
All SQLite work here is sub-millisecond. `seed_from_flashcards()` is `async` and
offloads its writes with `loop.run_in_executor` (it can insert many rows at once).
`get_due_cards()`, `review_card()`, `get_stats()` and `delete_job_cards()` are plain
sync functions — FastAPI already runs `def` endpoints in its threadpool, so the
integrator can call them directly from a `def` handler, or wrap them in
`run_in_executor` when calling from an `async def` handler.
"""
import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import database as db

logger = logging.getLogger(__name__)

# ─── SM-2 tuning constants ────────────────────────────────────────

DEFAULT_EASE = 2.5      # SM-2 starting E-Factor
MIN_EASE = 1.3          # classic SM-2 floor — below this cards recur too often
MAX_EASE = 2.9          # NOT part of classic SM-2 (which has no upper bound);
                        # capped here for sanity so a run of perfect 5s cannot
                        # inflate the ease into absurd multi-decade intervals.
FIRST_INTERVAL = 1      # I(1) = 1 day
SECOND_INTERVAL = 6     # I(2) = 6 days
MATURE_INTERVAL = 21    # standard SM-2 "mature"/learned threshold, in days
MAX_INTERVAL = 3650     # sanity cap (10 years) on I(n)
MAX_FIELD_LEN = 2000    # truncate pathological LLM output before it hits sqlite
MAX_PAGE = 500          # hard ceiling on get_due_cards(limit=...)

# ─── Schema (owned by this module) ────────────────────────────────

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS srs_cards (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        TEXT NOT NULL,
    front         TEXT NOT NULL,
    back          TEXT NOT NULL DEFAULT '',
    ease          REAL NOT NULL DEFAULT 2.5,
    interval      INTEGER NOT NULL DEFAULT 0,
    reps          INTEGER NOT NULL DEFAULT 0,
    lapses        INTEGER NOT NULL DEFAULT 0,
    due_at        TEXT,
    created_at    TEXT,
    last_reviewed TEXT,
    UNIQUE(job_id, front)
);

CREATE INDEX IF NOT EXISTS idx_srs_cards_due_at ON srs_cards(due_at);
CREATE INDEX IF NOT EXISTS idx_srs_cards_job_id ON srs_cards(job_id);
"""


def _ensure_schema() -> bool:
    """Create this feature's tables if they do not exist yet.

    Cheap (a couple of no-op DDL statements once the table exists) and idempotent,
    so it is called at the top of every public function rather than requiring the
    integrator to wire an init hook. Returns False if the store is unusable.
    """
    try:
        with db.get_db() as conn:
            conn.executescript(_SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(srs_cards)").fetchall()}
            if "user_id" not in cols:
                # Owner column added once accounts existed; NULL = pre-auth card.
                conn.execute("ALTER TABLE srs_cards ADD COLUMN user_id INTEGER")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_srs_cards_user ON srs_cards(user_id)")
        return True
    except Exception as e:  # pragma: no cover - only on a broken/locked DB file
        logger.error(f"SRS: could not ensure schema: {e}")
        return False


# ─── Time helpers (ISO-8601 UTC, lexicographically sortable) ──────

def _utc_now() -> datetime:
    """Current UTC time, truncated to whole seconds.

    Truncating keeps every stored timestamp exactly 25 characters wide
    ("2026-08-25T12:34:56+00:00"), which is what makes the plain string
    comparisons used by the "due" queries reliable.
    """
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    """Render a datetime as a fixed-width ISO-8601 UTC string."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


# ─── Coercion / validation helpers ────────────────────────────────

def _as_float(value: Any, fallback: float) -> float:
    try:
        if value is None:
            return fallback
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _as_int(value: Any, fallback: int) -> int:
    try:
        if value is None:
            return fallback
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _validate_quality(quality: Any) -> int:
    """Coerce and validate an SM-2 quality grade.

    Raises:
        ValueError: if quality is not an integer in 0..5 (integrator -> HTTP 400).
    """
    if isinstance(quality, bool):
        raise ValueError("quality must be an integer between 0 and 5")
    if isinstance(quality, int):
        q = quality
    elif isinstance(quality, float) and float(quality).is_integer():
        q = int(quality)
    elif isinstance(quality, str) and quality.strip().lstrip("+-").isdigit():
        q = int(quality.strip())
    else:
        raise ValueError("quality must be an integer between 0 and 5")
    if q < 0 or q > 5:
        raise ValueError(f"quality must be between 0 and 5 (got {q})")
    return q


def _validate_card_id(card_id: Any) -> int:
    if isinstance(card_id, bool):
        raise ValueError("card_id must be a positive integer")
    try:
        cid = int(card_id)
    except (TypeError, ValueError):
        raise ValueError("card_id must be a positive integer")
    if cid <= 0:
        raise ValueError("card_id must be a positive integer")
    return cid


# ─── SM-2 core ────────────────────────────────────────────────────

def _next_ease(ease: float, quality: int) -> float:
    """Apply the SM-2 E-Factor update.

    EF' = EF + (0.1 - (5 - q) * (0.08 + (5 - q) * 0.02))

    This runs on BOTH the success and the failure path — in the original SM-2 a
    lapse does not reset the E-Factor, it is only ever pushed down by this
    formula. Clamped to [MIN_EASE, MAX_EASE].
    """
    updated = ease + (0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02))
    return round(min(MAX_EASE, max(MIN_EASE, updated)), 3)


def _sm2(ease: float, interval: int, reps: int, lapses: int, quality: int) -> dict:
    """Pure SM-2 state transition — no I/O, easy to reason about and test.

    quality < 3  -> the card lapsed: reps resets to 0, interval back to 1 day,
                    lapses += 1. Ease is NOT reset (only the EF formula moves it).
    quality >= 3 -> reps += 1, then I(1)=1, I(2)=6, I(n)=round(I(n-1) * EF).

    The interval for I(n) uses the ease *as it stood going into this review*
    (SM-2 step 3), and the E-Factor update (step 5) is applied afterwards.
    """
    if quality < 3:
        new_reps = 0
        new_lapses = lapses + 1
        new_interval = FIRST_INTERVAL
    else:
        new_reps = reps + 1
        new_lapses = lapses
        if new_reps == 1:
            new_interval = FIRST_INTERVAL
        elif new_reps == 2:
            new_interval = SECOND_INTERVAL
        else:
            new_interval = int(round(max(FIRST_INTERVAL, interval) * ease))
        new_interval = max(FIRST_INTERVAL, min(new_interval, MAX_INTERVAL))

    return {
        "ease": _next_ease(ease, quality),
        "interval": new_interval,
        "reps": new_reps,
        "lapses": new_lapses,
    }


def _owner(user_id: Optional[int], alias: str = "c") -> tuple:
    """WHERE fragment limiting cards to one owner; None = auth disabled."""
    if user_id is None:
        return "1=1", ()
    return f"{alias}.user_id = ?", (user_id,)


# ─── Public API ───────────────────────────────────────────────────

async def seed_from_flashcards(job_id: str, title: str, flashcards: list[dict],
                               user_id: Optional[int] = None) -> dict:
    """Add a video's flashcards to the spaced-repetition deck.

    Async: the inserts are offloaded to the default executor so a large deck never
    blocks the event loop.

    Re-seeding the same video is safe — UNIQUE(job_id, front) means existing cards
    keep their scheduling state instead of being duplicated or reset, so only
    genuinely new flashcards are added.

    Args:
        job_id: the video/job this deck belongs to.
        title: video title, used for logging only. Display titles are resolved at
            read time from the `jobs` table, so this is never stored.
        flashcards: `[{"front": str, "back": str}, ...]` as produced by
            `quiz_service.generate_quiz()`.

    Returns:
        {"added": int, "skipped": int, "total": int}
        where `total` is the deck size for this job_id after seeding.
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _seed_sync, job_id, title, flashcards, user_id)


def _seed_sync(job_id: str, title: str, flashcards: list[dict],
               user_id: Optional[int] = None) -> dict:
    """Blocking half of seed_from_flashcards()."""
    if not _ensure_schema():
        return {"added": 0, "skipped": 0, "total": 0}

    now_iso = _iso(_utc_now())
    added = 0
    skipped = 0

    try:
        with db.get_db() as conn:
            for card in (flashcards or []):
                if not isinstance(card, dict):
                    skipped += 1
                    continue
                front = str(card.get("front") or "").strip()[:MAX_FIELD_LEN]
                back = str(card.get("back") or "").strip()[:MAX_FIELD_LEN]
                if not front or not back:
                    skipped += 1
                    continue

                # New cards are due immediately so they show up in the first session.
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO srs_cards
                        (job_id, front, back, ease, interval, reps, lapses,
                         due_at, created_at, last_reviewed, user_id)
                    VALUES (?, ?, ?, ?, 0, 0, 0, ?, ?, NULL, ?)
                    """,
                    (job_id, front, back, DEFAULT_EASE, now_iso, now_iso, user_id),
                )
                if cur.rowcount == 1:
                    added += 1
                else:
                    skipped += 1  # duplicate front for this job — already scheduled

            row = conn.execute(
                "SELECT COUNT(*) AS c FROM srs_cards WHERE job_id = ?", (job_id,)
            ).fetchone()
            total = row["c"] if row else 0
    except Exception as e:
        logger.error(f"SRS: failed to seed cards for {job_id} ({title!r}): {e}")
        return {"added": 0, "skipped": 0, "total": 0}

    logger.info(
        f"SRS: seeded {added} card(s) for {job_id} ({title!r}); "
        f"{skipped} skipped, {total} in deck"
    )
    return {"added": added, "skipped": skipped, "total": total}


def get_due_cards(limit: int = 20, user_id: Optional[int] = None) -> dict:
    """Return the cards that are due for review right now, oldest-due first.

    Sync (fast). Cards whose job row has been deleted are still returned, with a
    title of "Unknown" — study progress outlives the video record.

    Returns:
        {"cards": [{"card_id", "job_id", "title", "front", "back",
                    "due_at", "interval", "reps"}], "count": int}
    """
    if not _ensure_schema():
        return {"cards": [], "count": 0}

    n = max(1, min(_as_int(limit, 20), MAX_PAGE))
    now_iso = _iso(_utc_now())
    owner, owner_params = _owner(user_id)

    joined = """
        SELECT c.id, c.job_id, c.front, c.back, c.due_at, c.interval, c.reps,
               COALESCE(NULLIF(j.title, ''), 'Unknown') AS title
        FROM srs_cards c
        LEFT JOIN jobs j ON j.id = c.job_id
        WHERE (c.due_at IS NULL OR c.due_at <= ?) AND {owner}
        ORDER BY c.due_at ASC, c.id ASC
        LIMIT ?
    """.format(owner=owner)
    unjoined = """
        SELECT c.id, c.job_id, c.front, c.back, c.due_at, c.interval, c.reps,
               'Unknown' AS title
        FROM srs_cards c
        WHERE (c.due_at IS NULL OR c.due_at <= ?) AND {owner}
        ORDER BY c.due_at ASC, c.id ASC
        LIMIT ?
    """.format(owner=owner)

    try:
        with db.get_db() as conn:
            try:
                rows = conn.execute(joined, (now_iso, *owner_params, n)).fetchall()
            except sqlite3.OperationalError:
                # `jobs` not initialised yet — degrade to untitled cards.
                rows = conn.execute(unjoined, (now_iso, *owner_params, n)).fetchall()
    except Exception as e:
        logger.error(f"SRS: failed to load due cards: {e}")
        return {"cards": [], "count": 0}

    cards = [
        {
            "card_id": r["id"],
            "job_id": r["job_id"],
            "title": r["title"] or "Unknown",
            "front": r["front"],
            "back": r["back"],
            "due_at": r["due_at"] or now_iso,
            "interval": _as_int(r["interval"], 0),
            "reps": _as_int(r["reps"], 0),
        }
        for r in rows
    ]
    return {"cards": cards, "count": len(cards)}


def review_card(card_id: int, quality: int, user_id: Optional[int] = None) -> dict:
    """Grade a card 0..5 and reschedule it with SM-2.

    Sync (fast). Read + update happen in one transaction.

    Args:
        card_id: `srs_cards.id`.
        quality: 0..5 — 0-2 means the card lapsed, 3-5 means recalled.

    Returns:
        {"card_id": int, "interval": int, "ease": float, "reps": int, "due_at": str}

    Raises:
        ValueError: invalid quality or card_id (integrator -> HTTP 400).
        LookupError: no card with that id (integrator -> HTTP 404).
        RuntimeError: the SRS store itself is unavailable (-> HTTP 500).
    """
    q = _validate_quality(quality)
    cid = _validate_card_id(card_id)

    if not _ensure_schema():
        raise RuntimeError("SRS store is unavailable")

    now = _utc_now()
    try:
        with db.get_db() as conn:
            owner, owner_params = _owner(user_id, "srs_cards")
            row = conn.execute(
                f"SELECT ease, interval, reps, lapses FROM srs_cards WHERE id = ? AND {owner}",
                (cid, *owner_params),
            ).fetchone()
            if row is None:
                # Someone else's card is reported exactly like a missing one,
                # so card ids cannot be probed across accounts.
                # LookupError (not ValueError) so the caller can map "no such
                # card" to 404 while a bad grade/id stays a 400.
                raise LookupError(f"SRS card {cid} not found")

            state = _sm2(
                _as_float(row["ease"], DEFAULT_EASE),
                _as_int(row["interval"], 0),
                _as_int(row["reps"], 0),
                _as_int(row["lapses"], 0),
                q,
            )
            due_at = _iso(now + timedelta(days=state["interval"]))

            conn.execute(
                """
                UPDATE srs_cards
                   SET ease = ?, interval = ?, reps = ?, lapses = ?,
                       due_at = ?, last_reviewed = ?
                 WHERE id = ?
                """,
                (
                    state["ease"], state["interval"], state["reps"],
                    state["lapses"], due_at, _iso(now), cid,
                ),
            )
    except (ValueError, LookupError):
        raise
    except Exception as e:
        logger.error(f"SRS: failed to review card {cid}: {e}")
        raise RuntimeError("SRS store is unavailable")

    logger.info(
        f"SRS: card {cid} graded {q} -> interval {state['interval']}d, "
        f"ease {state['ease']}, reps {state['reps']}"
    )
    return {
        "card_id": cid,
        "interval": state["interval"],
        "ease": state["ease"],
        "reps": state["reps"],
        "due_at": due_at,
    }


def get_stats(user_id: Optional[int] = None) -> dict:
    """Deck-wide study statistics.

    Sync (fast). `due_today` counts everything due at or before *now* — the same
    set `get_due_cards()` hands back, so a badge built from it can never disagree
    with the study queue. `learned` uses the standard SM-2 mature threshold
    (interval >= 21 days).

    Returns:
        {"total": int, "due_today": int, "learned": int, "avg_ease": float,
         "by_job": [{"job_id", "title", "count", "due"}]}
    """
    empty = {"total": 0, "due_today": 0, "learned": 0, "avg_ease": 0.0, "by_job": []}
    if not _ensure_schema():
        return empty

    now_iso = _iso(_utc_now())
    owner, owner_params = _owner(user_id)

    totals_sql = """
        SELECT COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN due_at IS NULL OR due_at <= ? THEN 1 ELSE 0 END), 0) AS due_today,
               COALESCE(SUM(CASE WHEN interval >= ? THEN 1 ELSE 0 END), 0) AS learned,
               AVG(ease) AS avg_ease
        FROM srs_cards c
        WHERE {owner}
    """.format(owner=owner)
    by_job_joined = """
        SELECT c.job_id AS job_id,
               COALESCE(NULLIF(j.title, ''), 'Unknown') AS title,
               COUNT(*) AS count,
               COALESCE(SUM(CASE WHEN c.due_at IS NULL OR c.due_at <= ? THEN 1 ELSE 0 END), 0) AS due
        FROM srs_cards c
        LEFT JOIN jobs j ON j.id = c.job_id
        WHERE {owner}
        GROUP BY c.job_id
        ORDER BY due DESC, count DESC
    """.format(owner=owner)
    by_job_unjoined = """
        SELECT c.job_id AS job_id,
               'Unknown' AS title,
               COUNT(*) AS count,
               COALESCE(SUM(CASE WHEN c.due_at IS NULL OR c.due_at <= ? THEN 1 ELSE 0 END), 0) AS due
        FROM srs_cards c
        WHERE {owner}
        GROUP BY c.job_id
        ORDER BY due DESC, count DESC
    """.format(owner=owner)

    try:
        with db.get_db() as conn:
            totals = conn.execute(totals_sql, (now_iso, MATURE_INTERVAL, *owner_params)).fetchone()
            try:
                rows = conn.execute(by_job_joined, (now_iso, *owner_params)).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(by_job_unjoined, (now_iso, *owner_params)).fetchall()
    except Exception as e:
        logger.error(f"SRS: failed to compute stats: {e}")
        return empty

    return {
        "total": _as_int(totals["total"], 0) if totals else 0,
        "due_today": _as_int(totals["due_today"], 0) if totals else 0,
        "learned": _as_int(totals["learned"], 0) if totals else 0,
        "avg_ease": round(_as_float(totals["avg_ease"], 0.0), 2) if totals else 0.0,
        "by_job": [
            {
                "job_id": r["job_id"],
                "title": r["title"] or "Unknown",
                "count": _as_int(r["count"], 0),
                "due": _as_int(r["due"], 0),
            }
            for r in rows
        ],
    }


def delete_job_cards(job_id: str) -> int:
    """Drop every SRS card belonging to a job. Returns the number deleted.

    Sync (fast). Safe to call for a job that has no cards (returns 0). Intended
    for the integrator to call alongside `db.delete_job()`.
    """
    if not _ensure_schema():
        return 0
    try:
        with db.get_db() as conn:
            cur = conn.execute("DELETE FROM srs_cards WHERE job_id = ?", (job_id,))
            deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    except Exception as e:
        logger.error(f"SRS: failed to delete cards for {job_id}: {e}")
        return 0
    if deleted:
        logger.info(f"SRS: deleted {deleted} card(s) for job {job_id}")
    return deleted


def count_user_cards(user_id: Optional[int]) -> int:
    """How many cards one owner has (all cards when auth is disabled)."""
    if not _ensure_schema():
        return 0
    owner, params = _owner(user_id)
    with db.get_db() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM srs_cards c WHERE {owner}", params).fetchone()[0]


def delete_user_cards(user_id: Optional[int]) -> int:
    """Drop every card one owner has, including any whose video is gone."""
    if not _ensure_schema():
        return 0
    owner, params = _owner(user_id, "srs_cards")
    with db.get_db() as conn:
        cur = conn.execute(f"DELETE FROM srs_cards WHERE {owner}", params)
        return max(cur.rowcount or 0, 0)
