"""SQLite database layer for persistent job storage, search, and analytics.

Uses SQLite with FTS5 for full-text search across all processed video transcripts.
"""
import json
import logging
import sqlite3
import time
from pathlib import Path
from contextlib import contextmanager
from typing import Optional
from config import settings

logger = logging.getLogger(__name__)

DB_PATH = settings.data_dir / "videonotes.db"


@contextmanager
def get_db():
    """Get a database connection with WAL mode for concurrent reads."""
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Initialize the database schema."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT 'Untitled',
                url TEXT,
                language TEXT DEFAULT 'en',
                duration TEXT,
                word_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                created_at REAL NOT NULL,
                completed_at REAL,
                folder TEXT DEFAULT 'default',
                result_json TEXT,
                analytics_json TEXT,
                content_json TEXT,
                transcript TEXT
            );

            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                tag TEXT NOT NULL,
                UNIQUE(job_id, tag)
            );

            CREATE TABLE IF NOT EXISTS folders (
                name TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                color TEXT DEFAULT '#8b5cf6'
            );

            INSERT OR IGNORE INTO folders (name, created_at) VALUES ('default', strftime('%s', 'now'));

            -- Full-text search index (stores its text so job_id can be read
            -- back for the JOIN and rows can be deleted)
            CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
                job_id UNINDEXED,
                title,
                transcript,
                notes,
                tokenize='porter'
            );

            CREATE TABLE IF NOT EXISTS share_links (
                token TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                user_id INTEGER,
                created_at REAL NOT NULL
            );

            -- Personal notes pinned to a moment in the video
            CREATE TABLE IF NOT EXISTS annotations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                user_id INTEGER,
                seconds REAL NOT NULL DEFAULT 0,
                text TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_annotations_job ON annotations(job_id, seconds);
        """)
        _add_column_if_missing(conn, "jobs", "user_id", "INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id)")
        _rebuild_contentless_fts(conn)
    logger.info(f"Database initialized at {DB_PATH}")


def _rebuild_contentless_fts(conn):
    """Replace the old contentless index (content='') with one that keeps text.

    A contentless FTS5 table returns NULL for every column, so search's JOIN on
    job_id never matched (search always came back empty) and DELETE ... WHERE
    job_id = ? silently removed nothing. Rebuilt once from the jobs table.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'jobs_fts'").fetchone()
    if not row or "content=''" not in (row["sql"] or "").replace(" ", ""):
        return
    logger.info("Rebuilding full-text index (old contentless table could not be searched)")
    conn.execute("DROP TABLE jobs_fts")
    conn.execute("""
        CREATE VIRTUAL TABLE jobs_fts USING fts5(
            job_id UNINDEXED, title, transcript, notes, tokenize='porter'
        )
    """)
    for job in conn.execute("SELECT id, title, transcript, result_json FROM jobs").fetchall():
        try:
            notes = (json.loads(job["result_json"] or "{}") or {}).get("notes", "") or ""
        except ValueError:
            notes = ""
        conn.execute(
            "INSERT INTO jobs_fts (job_id, title, transcript, notes) VALUES (?, ?, ?, ?)",
            (job["id"], job["title"], (job["transcript"] or "")[:50000], notes[:20000]),
        )


def _add_column_if_missing(conn, table: str, column: str, decl: str):
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _owner_sql(user_id: Optional[int], alias: str = "jobs") -> tuple:
    """SQL fragment + params that limit rows to one owner.

    ``user_id=None`` means auth is disabled (single-user local mode): no filter.
    """
    if user_id is None:
        return "1=1", ()
    return f"{alias}.user_id = ?", (user_id,)


def save_job(job_id: str, title: str, url: str, language: str,
             duration: str, word_count: int, result: dict,
             analytics: dict, content: dict, transcript: str,
             user_id: Optional[int] = None):
    """Save a completed job to the database."""
    now = time.time()
    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO jobs
            (id, title, url, language, duration, word_count, status, created_at, completed_at,
             result_json, analytics_json, content_json, transcript, user_id)
            VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?, ?)
        """, (
            job_id, title, url or '', language, duration, word_count,
            now, now,
            json.dumps(result, ensure_ascii=False),
            json.dumps(analytics, ensure_ascii=False),
            json.dumps(content, ensure_ascii=False),
            transcript,
            user_id,
        ))

        # Index for FTS (delete first: FTS rows have no key to REPLACE on)
        notes = result.get("notes", "")
        conn.execute("DELETE FROM jobs_fts WHERE job_id = ?", (job_id,))
        conn.execute("""
            INSERT INTO jobs_fts (job_id, title, transcript, notes)
            VALUES (?, ?, ?, ?)
        """, (job_id, title, transcript[:50000], notes[:20000]))

        # Auto tags
        auto_tags = content.get("auto_tags", [])
        for tag in auto_tags:
            conn.execute(
                "INSERT OR IGNORE INTO tags (job_id, tag) VALUES (?, ?)",
                (job_id, tag)
            )

    logger.info(f"Job {job_id} saved to database")


def get_all_jobs(folder: str = None, limit: int = 50, offset: int = 0,
                 user_id: Optional[int] = None) -> list[dict]:
    """Get all jobs with optional folder filter, limited to one owner."""
    owner, owner_params = _owner_sql(user_id)
    with get_db() as conn:
        if folder and folder != 'all':
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE folder = ? AND {owner} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (folder, *owner_params, limit, offset)
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE {owner} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*owner_params, limit, offset)
            ).fetchall()

    jobs = []
    for row in rows:
        job = dict(row)
        # Don't send full JSON in list view
        job.pop("result_json", None)
        job.pop("analytics_json", None)
        job.pop("content_json", None)
        job.pop("transcript", None)
        # Get tags
        job["tags"] = get_job_tags(job["id"])
        jobs.append(job)
    return jobs


def get_job(job_id: str) -> Optional[dict]:
    """Get a single job with full data."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        return None
    job = dict(row)
    for key in ("result_json", "analytics_json", "content_json"):
        if job.get(key):
            job[key] = json.loads(job[key])
    job["tags"] = get_job_tags(job_id)
    return job


def get_job_owner(job_id: str) -> tuple:
    """(exists, user_id) for a stored job, without loading its JSON blobs."""
    with get_db() as conn:
        row = conn.execute("SELECT user_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        return False, None
    return True, row["user_id"]


def get_user_job_ids(user_id: Optional[int]) -> list[str]:
    owner, params = _owner_sql(user_id)
    with get_db() as conn:
        rows = conn.execute(f"SELECT id FROM jobs WHERE {owner}", params).fetchall()
    return [r["id"] for r in rows]


def get_job_tags(job_id: str) -> list[str]:
    with get_db() as conn:
        rows = conn.execute("SELECT tag FROM tags WHERE job_id = ?", (job_id,)).fetchall()
    return [r["tag"] for r in rows]


def add_tag(job_id: str, tag: str):
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO tags (job_id, tag) VALUES (?, ?)", (job_id, tag))


def remove_tag(job_id: str, tag: str):
    with get_db() as conn:
        conn.execute("DELETE FROM tags WHERE job_id = ? AND tag = ?", (job_id, tag))


def move_to_folder(job_id: str, folder: str):
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO folders (name, created_at) VALUES (?, ?)",
                     (folder, time.time()))
        conn.execute("UPDATE jobs SET folder = ? WHERE id = ?", (folder, job_id))


def delete_job(job_id: str):
    with get_db() as conn:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        conn.execute("DELETE FROM tags WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM jobs_fts WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM share_links WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM annotations WHERE job_id = ?", (job_id,))


def search_jobs(query: str, limit: int = 20, user_id: Optional[int] = None) -> list[dict]:
    """Full-text search across one owner's video transcripts and notes."""
    owner, owner_params = _owner_sql(user_id)
    with get_db() as conn:
        rows = conn.execute("""
            SELECT jobs.id, jobs.title, jobs.duration, jobs.created_at, jobs.word_count,
                   jobs.language, jobs.folder,
                   snippet(jobs_fts, 2, '<mark>', '</mark>', '...', 30) as snippet
            FROM jobs_fts
            JOIN jobs ON jobs.id = jobs_fts.job_id
            WHERE jobs_fts MATCH ? AND {owner}
            ORDER BY rank
            LIMIT ?
        """.format(owner=owner), (query, *owner_params, limit)).fetchall()
    results = []
    for row in rows:
        r = dict(row)
        r["tags"] = get_job_tags(r["id"])
        results.append(r)
    return results


def get_all_tags(user_id: Optional[int] = None) -> list[dict]:
    """Get one owner's tags with their counts."""
    owner, params = _owner_sql(user_id)
    with get_db() as conn:
        rows = conn.execute(f"""
            SELECT tags.tag, COUNT(*) as count
            FROM tags JOIN jobs ON jobs.id = tags.job_id
            WHERE {owner}
            GROUP BY tags.tag ORDER BY count DESC
        """, params).fetchall()
    return [dict(r) for r in rows]


def get_all_folders(user_id: Optional[int] = None) -> list[dict]:
    """Folders that hold this owner's jobs (plus 'default'), with job counts.

    Folder names live in one shared table, so other users' folders are
    filtered out rather than listed with a zero count.
    """
    owner, params = _owner_sql(user_id, "j")
    with get_db() as conn:
        rows = conn.execute(f"""
            SELECT f.name, f.color, COUNT(j.id) as job_count
            FROM folders f
            LEFT JOIN jobs j ON j.folder = f.name AND {owner}
            GROUP BY f.name
            HAVING job_count > 0 OR f.name = 'default'
            ORDER BY f.created_at
        """, params).fetchall()
    return [dict(r) for r in rows]


def get_stats(user_id: Optional[int] = None) -> dict:
    """Get one owner's analytics/stats."""
    owner, params = _owner_sql(user_id)
    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) as c FROM jobs WHERE {owner}", params).fetchone()["c"]
        total_words = conn.execute(
            f"SELECT COALESCE(SUM(word_count), 0) as c FROM jobs WHERE {owner}", params
        ).fetchone()["c"]
        langs = conn.execute(
            f"SELECT language, COUNT(*) as c FROM jobs WHERE {owner} GROUP BY language", params
        ).fetchall()
        recent = conn.execute(
            f"SELECT title, created_at FROM jobs WHERE {owner} ORDER BY created_at DESC LIMIT 5", params
        ).fetchall()

    return {
        "total_videos": total,
        "total_words": total_words,
        "languages": {r["language"]: r["c"] for r in langs},
        "recent": [dict(r) for r in recent],
    }

def purge_old_jobs(days: int = 30) -> int:
    """Delete jobs older than specified days and purge physical files for compliance."""
    cutoff = time.time() - (days * 86400)
    count = 0
    with get_db() as conn:
        rows = conn.execute("SELECT id FROM jobs WHERE created_at < ?", (cutoff,)).fetchall()
        for row in rows:
            job_id = row["id"]
            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            conn.execute("DELETE FROM tags WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM jobs_fts WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM share_links WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM annotations WHERE job_id = ?", (job_id,))

            # Delete physical folders safely
            import shutil
            job_dir = settings.jobs_dir / job_id
            if job_dir.exists():
                shutil.rmtree(job_dir, ignore_errors=True)
                
            count += 1
            logger.info(f"Purged old job {job_id} for data retention compliance.")
    return count



# ─── Share links (persisted so they survive restarts) ─────────────

def create_share_link(token: str, job_id: str, user_id: Optional[int]) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO share_links (token, job_id, user_id, created_at) VALUES (?, ?, ?, ?)",
            (token, job_id, user_id, time.time()),
        )


def resolve_share_link(token: str) -> Optional[str]:
    with get_db() as conn:
        row = conn.execute("SELECT job_id FROM share_links WHERE token = ?", (token,)).fetchone()
    return row["job_id"] if row else None



# ─── Edited notes ─────────────────────────────────────────────────

def update_job_result(job_id: str, result: dict) -> bool:
    """Replace a stored job's result JSON and re-index its notes for search."""
    notes = result.get("notes", "") or ""
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE jobs SET result_json = ? WHERE id = ?",
            (json.dumps(result, ensure_ascii=False), job_id),
        )
        if cur.rowcount == 0:
            return False
        row = conn.execute("SELECT title, transcript FROM jobs WHERE id = ?", (job_id,)).fetchone()
        conn.execute("DELETE FROM jobs_fts WHERE job_id = ?", (job_id,))
        conn.execute(
            "INSERT INTO jobs_fts (job_id, title, transcript, notes) VALUES (?, ?, ?, ?)",
            (job_id, row["title"], (row["transcript"] or "")[:50000], notes[:20000]),
        )
    return True


# ─── Annotations ──────────────────────────────────────────────────

def list_annotations(job_id: str) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, seconds, text, created_at, updated_at FROM annotations "
            "WHERE job_id = ? ORDER BY seconds, id", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def add_annotation(job_id: str, user_id: Optional[int], seconds: float, text: str) -> dict:
    now = time.time()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO annotations (job_id, user_id, seconds, text, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (job_id, user_id, seconds, text, now, now)
        )
        ann_id = cur.lastrowid
    return {"id": ann_id, "seconds": seconds, "text": text, "created_at": now, "updated_at": now}


def update_annotation(job_id: str, ann_id: int, seconds: Optional[float], text: Optional[str]) -> Optional[dict]:
    """Edit one annotation of this job. None if it does not exist (or is another job's)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, seconds, text, created_at FROM annotations WHERE id = ? AND job_id = ?",
            (ann_id, job_id),
        ).fetchone()
        if not row:
            return None
        new_seconds = row["seconds"] if seconds is None else seconds
        new_text = row["text"] if text is None else text
        now = time.time()
        conn.execute(
            "UPDATE annotations SET seconds = ?, text = ?, updated_at = ? WHERE id = ?",
            (new_seconds, new_text, now, ann_id),
        )
    return {"id": ann_id, "seconds": new_seconds, "text": new_text,
            "created_at": row["created_at"], "updated_at": now}


def delete_annotation(job_id: str, ann_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM annotations WHERE id = ? AND job_id = ?", (ann_id, job_id))
    return cur.rowcount > 0
