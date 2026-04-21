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

            -- Full-text search index
            CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(
                job_id,
                title,
                transcript,
                notes,
                content='',
                tokenize='porter'
            );
        """)
    logger.info(f"Database initialized at {DB_PATH}")


def save_job(job_id: str, title: str, url: str, language: str,
             duration: str, word_count: int, result: dict,
             analytics: dict, content: dict, transcript: str):
    """Save a completed job to the database."""
    now = time.time()
    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO jobs
            (id, title, url, language, duration, word_count, status, created_at, completed_at,
             result_json, analytics_json, content_json, transcript)
            VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?)
        """, (
            job_id, title, url or '', language, duration, word_count,
            now, now,
            json.dumps(result, ensure_ascii=False),
            json.dumps(analytics, ensure_ascii=False),
            json.dumps(content, ensure_ascii=False),
            transcript,
        ))

        # Index for FTS
        notes = result.get("notes", "")
        conn.execute("""
            INSERT OR REPLACE INTO jobs_fts (job_id, title, transcript, notes)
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


def get_all_jobs(folder: str = None, limit: int = 50, offset: int = 0) -> list[dict]:
    """Get all jobs with optional folder filter."""
    with get_db() as conn:
        if folder and folder != 'all':
            rows = conn.execute(
                "SELECT * FROM jobs WHERE folder = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (folder, limit, offset)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset)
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


def search_jobs(query: str, limit: int = 20) -> list[dict]:
    """Full-text search across all video transcripts and notes."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT jobs.id, jobs.title, jobs.duration, jobs.created_at, jobs.word_count,
                   jobs.language, jobs.folder,
                   snippet(jobs_fts, 2, '<mark>', '</mark>', '...', 30) as snippet
            FROM jobs_fts
            JOIN jobs ON jobs.id = jobs_fts.job_id
            WHERE jobs_fts MATCH ?
            ORDER BY rank
            LIMIT ?
        """, (query, limit)).fetchall()
    results = []
    for row in rows:
        r = dict(row)
        r["tags"] = get_job_tags(r["id"])
        results.append(r)
    return results


def get_all_tags() -> list[dict]:
    """Get all tags with their counts."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT tag, COUNT(*) as count
            FROM tags GROUP BY tag ORDER BY count DESC
        """).fetchall()
    return [dict(r) for r in rows]


def get_all_folders() -> list[dict]:
    """Get all folders with job counts."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT f.name, f.color, COUNT(j.id) as job_count
            FROM folders f
            LEFT JOIN jobs j ON j.folder = f.name
            GROUP BY f.name
            ORDER BY f.created_at
        """).fetchall()
    return [dict(r) for r in rows]


def get_stats() -> dict:
    """Get global analytics/stats."""
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) as c FROM jobs").fetchone()["c"]
        total_words = conn.execute("SELECT COALESCE(SUM(word_count), 0) as c FROM jobs").fetchone()["c"]
        langs = conn.execute("SELECT language, COUNT(*) as c FROM jobs GROUP BY language").fetchall()
        recent = conn.execute(
            "SELECT title, created_at FROM jobs ORDER BY created_at DESC LIMIT 5"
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
            
            # Delete physical folders safely
            import shutil
            job_dir = settings.jobs_dir / job_id
            if job_dir.exists():
                shutil.rmtree(job_dir, ignore_errors=True)
                
            count += 1
            logger.info(f"Purged old job {job_id} for data retention compliance.")
    return count
