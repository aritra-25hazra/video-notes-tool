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

            -- Action items turned into tasks the user can assign and track
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                source_index INTEGER,
                text TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'todo',
                priority TEXT NOT NULL DEFAULT 'medium',
                status TEXT NOT NULL DEFAULT 'open',
                assignee TEXT,
                due_date TEXT,
                seconds REAL,
                position INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_job ON tasks(job_id, position);

            -- Jobs whose AI action items were already copied into tasks, so
            -- deleting every task does not bring them back.
            CREATE TABLE IF NOT EXISTS task_seeds (
                job_id TEXT PRIMARY KEY,
                seeded_at REAL NOT NULL
            );

            -- Exam mode: one row per attempt. questions_json is the server's
            -- copy with the answer key; the browser never gets it before
            -- submitting.
            CREATE TABLE IF NOT EXISTS exam_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'all',
                questions_json TEXT NOT NULL,
                total INTEGER NOT NULL,
                time_limit INTEGER,
                started_at REAL NOT NULL,
                submitted_at REAL,
                correct INTEGER,
                answers_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_exam_attempts_job ON exam_attempts(job_id, started_at);

            -- One row per graded answer: weak topics are computed from these.
            CREATE TABLE IF NOT EXISTS exam_answers (
                attempt_id INTEGER NOT NULL,
                job_id TEXT NOT NULL,
                qid TEXT NOT NULL,
                topic TEXT NOT NULL,
                correct INTEGER NOT NULL,
                answered_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_exam_answers_job ON exam_answers(job_id, answered_at);

            -- Connected services (Notion). secret is encrypted (services/secret_box.py);
            -- owner_key is the user id, or 0 in single-user mode.
            CREATE TABLE IF NOT EXISTS integrations (
                owner_key INTEGER NOT NULL,
                provider TEXT NOT NULL,
                secret TEXT NOT NULL,
                meta_json TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (owner_key, provider)
            );

            -- Videos waiting, processing or failed: enough to run them again
            -- after a restart. A job leaves this table when it is saved to
            -- jobs, cancelled, or its failure expires.
            CREATE TABLE IF NOT EXISTS job_queue (
                job_id TEXT PRIMARY KEY,
                user_id INTEGER,
                url TEXT,
                label TEXT,              -- what the user calls it: the URL or file name
                upload_name TEXT,        -- the upload inside the job folder
                live_title TEXT,         -- set for live recordings (pretranscript.json)
                language TEXT NOT NULL,
                note_style TEXT NOT NULL,
                state TEXT NOT NULL,     -- queued | running | failed
                error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                notify_email TEXT,       -- "email me when it's ready"
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_job_queue_user ON job_queue(user_id);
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
        conn.execute("DELETE FROM tasks WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM task_seeds WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM exam_attempts WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM exam_answers WHERE job_id = ?", (job_id,))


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

def get_job_ids_older_than(days: int = 30) -> list[str]:
    """Jobs past the retention window. main._delete_job_everywhere removes them,
    so expiry cleans the same places a manual delete does."""
    cutoff = time.time() - (days * 86400)
    with get_db() as conn:
        rows = conn.execute("SELECT id FROM jobs WHERE created_at < ?", (cutoff,)).fetchall()
    return [r["id"] for r in rows]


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


# ─── Tasks (action items the user tracks) ─────────────────────────

TASK_COLUMNS = ("id", "job_id", "source_index", "text", "category", "priority", "status",
                "assignee", "due_date", "seconds", "position", "created_at", "updated_at",
                "completed_at")
# Columns update_task may change; it builds SQL from these names only.
TASK_EDITABLE = ("text", "category", "priority", "status", "assignee", "due_date", "seconds")
_TASK_SELECT = "SELECT " + ", ".join(TASK_COLUMNS) + " FROM tasks"


def tasks_seeded(job_id: str) -> bool:
    with get_db() as conn:
        row = conn.execute("SELECT 1 FROM task_seeds WHERE job_id = ?", (job_id,)).fetchone()
    return row is not None


def seed_tasks(job_id: str, items: list) -> bool:
    """Copy a job's AI action items into tasks, once per job.

    ``items`` are dicts with source_index, text, category, priority, seconds.
    The seed marker and the rows go in one transaction, so two requests racing
    here seed once. Returns True when this call did the seeding.
    """
    now = time.time()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO task_seeds (job_id, seeded_at) VALUES (?, ?)", (job_id, now)
        )
        if cur.rowcount == 0:
            return False
        start = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM tasks WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
        conn.executemany(
            "INSERT INTO tasks (job_id, source_index, text, category, priority, status, "
            "seconds, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)",
            [(job_id, it.get("source_index"), it["text"], it["category"], it["priority"],
              it.get("seconds"), start + n, now, now) for n, it in enumerate(items)],
        )
    return True


def get_unseeded_job_results(user_id: Optional[int]) -> list:
    """(job_id, result_json) of the owner's finished jobs that have no tasks yet."""
    owner, params = _owner_sql(user_id)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT id, result_json FROM jobs WHERE {owner} AND result_json IS NOT NULL "
            "AND id NOT IN (SELECT job_id FROM task_seeds)", params
        ).fetchall()
    return [(r["id"], r["result_json"]) for r in rows]


def list_tasks(job_id: str) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            _TASK_SELECT + " WHERE job_id = ? ORDER BY position, id", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def list_user_tasks(user_id: Optional[int], include_done: bool = False, limit: int = 500) -> list[dict]:
    """Tasks across all of one owner's videos: undone first, soonest due first."""
    owner, params = _owner_sql(user_id)
    done = "" if include_done else "AND t.status != 'done'"
    cols = ", ".join(f"t.{c}" for c in TASK_COLUMNS)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT {cols}, jobs.title AS job_title FROM tasks t "
            f"JOIN jobs ON jobs.id = t.job_id WHERE {owner} {done} "
            "ORDER BY t.status = 'done', t.due_date IS NULL, t.due_date, "
            "jobs.created_at DESC, t.position, t.id LIMIT ?",
            (*params, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def count_tasks(job_id: str) -> int:
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks WHERE job_id = ?", (job_id,)).fetchone()[0]


def create_task(job_id: str, fields: dict) -> dict:
    now = time.time()
    with get_db() as conn:
        position = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM tasks WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
        status = fields.get("status", "open")
        cur = conn.execute(
            "INSERT INTO tasks (job_id, text, category, priority, status, assignee, due_date, "
            "seconds, position, created_at, updated_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, fields["text"], fields.get("category", "todo"), fields.get("priority", "medium"),
             status, fields.get("assignee"), fields.get("due_date"), fields.get("seconds"),
             position, now, now, now if status == "done" else None),
        )
        row = conn.execute(_TASK_SELECT + " WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def update_task(job_id: str, task_id: int, changes: dict) -> Optional[dict]:
    """Change some fields of one task of this job. None if it is not this job's."""
    unknown = set(changes) - set(TASK_EDITABLE)
    if unknown:
        raise ValueError(f"Not editable: {sorted(unknown)}")
    with get_db() as conn:
        row = conn.execute(
            _TASK_SELECT + " WHERE id = ? AND job_id = ?", (task_id, job_id)
        ).fetchone()
        if not row:
            return None
        now = time.time()
        sets = {**changes, "updated_at": now}
        if "status" in changes and changes["status"] != row["status"]:
            sets["completed_at"] = now if changes["status"] == "done" else None
        assignments = ", ".join(f"{col} = ?" for col in sets)
        conn.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", (*sets.values(), task_id))
        row = conn.execute(_TASK_SELECT + " WHERE id = ?", (task_id,)).fetchone()
    return dict(row)


def delete_task(job_id: str, task_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM tasks WHERE id = ? AND job_id = ?", (task_id, job_id))
    return cur.rowcount > 0


# ─── Exam mode ────────────────────────────────────────────────────

_ATTEMPT_COLUMNS = ("id, job_id, mode, questions_json, total, time_limit, started_at, "
                    "submitted_at, correct, answers_json")


def _attempt(row) -> dict:
    a = dict(row)
    a["questions"] = json.loads(a.pop("questions_json"))
    a["answers"] = json.loads(a.pop("answers_json") or "{}")
    return a


def create_exam_attempt(job_id: str, mode: str, questions: list, time_limit: Optional[int]) -> dict:
    """Start an attempt. Any unfinished attempt of this job is dropped:
    there is one exam in progress per video at a time."""
    now = time.time()
    with get_db() as conn:
        conn.execute("DELETE FROM exam_attempts WHERE job_id = ? AND submitted_at IS NULL", (job_id,))
        cur = conn.execute(
            "INSERT INTO exam_attempts (job_id, mode, questions_json, total, time_limit, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, mode, json.dumps(questions, ensure_ascii=False), len(questions), time_limit, now),
        )
        row = conn.execute(f"SELECT {_ATTEMPT_COLUMNS} FROM exam_attempts WHERE id = ?",
                           (cur.lastrowid,)).fetchone()
    return _attempt(row)


def get_exam_attempt(job_id: str, attempt_id: int) -> Optional[dict]:
    with get_db() as conn:
        row = conn.execute(f"SELECT {_ATTEMPT_COLUMNS} FROM exam_attempts WHERE id = ? AND job_id = ?",
                           (attempt_id, job_id)).fetchone()
    return _attempt(row) if row else None


def submit_exam_attempt(job_id: str, attempt_id: int, answers: dict, graded: list) -> Optional[float]:
    """Record a graded attempt once. Returns the submit time, or None if it
    was already submitted (or is not this job's): a double click or a
    second tab cannot count the same exam twice."""
    now = time.time()
    correct = sum(1 for q in graded if q["correct"])
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE exam_attempts SET submitted_at = ?, correct = ?, answers_json = ? "
            "WHERE id = ? AND job_id = ? AND submitted_at IS NULL",
            (now, correct, json.dumps(answers), attempt_id, job_id),
        )
        if cur.rowcount == 0:
            return None
        conn.executemany(
            "INSERT INTO exam_answers (attempt_id, job_id, qid, topic, correct, answered_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(attempt_id, job_id, q["qid"], q["topic"], int(q["correct"]), now) for q in graded],
        )
    return now


def list_exam_attempts(job_id: str, limit: int = 20) -> list[dict]:
    """Finished attempts, newest first, without their questions."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, mode, total, correct, time_limit, started_at, submitted_at FROM exam_attempts "
            "WHERE job_id = ? AND submitted_at IS NOT NULL ORDER BY submitted_at DESC, id DESC LIMIT ?",
            (job_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def unfinished_exam_attempt(job_id: str) -> Optional[dict]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, mode, total, time_limit, started_at FROM exam_attempts "
            "WHERE job_id = ? AND submitted_at IS NULL ORDER BY started_at DESC, id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
    return dict(row) if row else None


def exam_answer_rows(job_id: str) -> list:
    """(topic, correct) of every graded answer for this video, newest first."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT topic, correct FROM exam_answers WHERE job_id = ? "
            "ORDER BY answered_at DESC, rowid DESC", (job_id,)
        ).fetchall()
    return [(r["topic"], bool(r["correct"])) for r in rows]


def exam_question_history(job_id: str) -> dict:
    """qid -> whether the latest answer to that question was right."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT qid, correct FROM exam_answers WHERE job_id = ? ORDER BY answered_at, rowid",
            (job_id,),
        ).fetchall()
    return {r["qid"]: bool(r["correct"]) for r in rows}  # later rows overwrite earlier


def user_exam_answer_rows(user_id: Optional[int]) -> list:
    """(job_id, job_title, topic, correct) across one owner's videos, newest first."""
    owner, params = _owner_sql(user_id)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT a.job_id, jobs.title, a.topic, a.correct FROM exam_answers a "
            f"JOIN jobs ON jobs.id = a.job_id WHERE {owner} "
            "ORDER BY a.answered_at DESC, a.rowid DESC", params
        ).fetchall()
    return [(r["job_id"], r["title"], r["topic"], bool(r["correct"])) for r in rows]


# ─── Integrations ─────────────────────────────────────────────────

def save_integration(owner_key: int, provider: str, sealed_secret: str, meta: dict) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO integrations (owner_key, provider, secret, meta_json, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_key, provider) DO UPDATE SET secret = excluded.secret, "
            "meta_json = excluded.meta_json, updated_at = excluded.updated_at",
            (owner_key, provider, sealed_secret, json.dumps(meta), time.time()),
        )


def get_integration(owner_key: int, provider: str) -> Optional[dict]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT secret, meta_json, updated_at FROM integrations WHERE owner_key = ? AND provider = ?",
            (owner_key, provider),
        ).fetchone()
    if not row:
        return None
    return {"secret": row["secret"], "meta": json.loads(row["meta_json"]), "updated_at": row["updated_at"]}


def delete_integration(owner_key: int, provider: str) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM integrations WHERE owner_key = ? AND provider = ?", (owner_key, provider))
    return cur.rowcount > 0


def delete_integrations(owner_key: int) -> int:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM integrations WHERE owner_key = ?", (owner_key,))
    return cur.rowcount


# ─── Privacy: everything one owner has stored ────────────────────

def user_data_counts(user_id: Optional[int]) -> dict:
    """What "delete all my data" would remove, by kind. user_id=None (auth
    disabled) counts everything."""
    owner, params = _owner_sql(user_id)
    per_job = {
        "tasks": "tasks",
        "pinned_notes": "annotations",
        "share_links": "share_links",
    }
    with get_db() as conn:
        def count(sql: str) -> int:
            return conn.execute(sql.format(owner=owner), params).fetchone()[0]

        counts = {"videos": count("SELECT COUNT(*) FROM jobs WHERE {owner}")}
        for key, table in per_job.items():
            counts[key] = count(f"SELECT COUNT(*) FROM {table} t JOIN jobs ON jobs.id = t.job_id WHERE {{owner}}")
        counts["exams"] = count("SELECT COUNT(*) FROM exam_attempts t JOIN jobs ON jobs.id = t.job_id "
                                "WHERE {owner} AND t.submitted_at IS NOT NULL")
    return counts


# ─── Job queue ────────────────────────────────────────────────────

def queue_add(job_id: str, user_id: Optional[int], language: str, note_style: str, label: str,
              url: Optional[str] = None, upload_name: Optional[str] = None,
              live_title: Optional[str] = None) -> None:
    now = time.time()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO job_queue (job_id, user_id, url, label, upload_name, live_title, language, note_style,"
            " state, attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'queued', 0, ?, ?)",
            (job_id, user_id, url, label, upload_name, live_title, language, note_style, now, now))


def queue_get(job_id: str) -> Optional[dict]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM job_queue WHERE job_id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def queue_all() -> list:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM job_queue ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def queue_set(job_id: str, state: str, error: Optional[str] = None, bump_attempts: bool = False) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE job_queue SET state = ?, error = ?, updated_at = ?,"
            " attempts = attempts + ? WHERE job_id = ?",
            (state, error, time.time(), 1 if bump_attempts else 0, job_id))


def queue_remove(job_id: str) -> None:
    with get_db() as conn:
        conn.execute("DELETE FROM job_queue WHERE job_id = ?", (job_id,))


def queue_set_notify(job_id: str, email: Optional[str]) -> None:
    with get_db() as conn:
        conn.execute("UPDATE job_queue SET notify_email = ? WHERE job_id = ?", (email, job_id))
