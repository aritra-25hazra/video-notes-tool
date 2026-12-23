"""Video Notes Tool — FastAPI Backend.

Converts long videos into organized notes, timestamps,
action items with bilingual support and RAG-based Q&A.
"""
# Fix macOS SSL certificate issue
import os
import ssl
import certifi
os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
ssl._create_default_https_context = ssl.create_default_context

# ── Make imageio_ffmpeg's bundled binary discoverable as "ffmpeg" ──────────
# yt-dlp, openai-whisper, pydub etc. all call "ffmpeg" by name.
# imageio_ffmpeg ships a binary but with a versioned filename. We create a
# temporary symlink so any subprocess can find it as plain "ffmpeg".
import tempfile, shutil, pathlib
import imageio_ffmpeg as _iio_ffmpeg


def _link_ffmpeg(real: str, bin_dir: pathlib.Path) -> None:
    """Make bin_dir/ffmpeg a symlink to real. The link outlives what it points
    to (a rebuilt venv, a newer imageio-ffmpeg), so a stale or broken link is
    replaced: in one atomic step, so "ffmpeg" never goes missing meanwhile."""
    bin_dir.mkdir(exist_ok=True)
    link = bin_dir / "ffmpeg"
    if link.is_symlink() and os.readlink(link) == real:
        return
    tmp = bin_dir / f"ffmpeg.{os.getpid()}.tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(real)
    os.replace(tmp, link)


_ffmpeg_real = _iio_ffmpeg.get_ffmpeg_exe()
_ffmpeg_bin_dir = pathlib.Path(tempfile.gettempdir()) / "videonotes_ffmpeg_bin"
_link_ffmpeg(_ffmpeg_real, _ffmpeg_bin_dir)
os.environ["PATH"] = str(_ffmpeg_bin_dir) + os.pathsep + os.environ.get("PATH", "")
# ───────────────────────────────────────────────────────────────────────────

import asyncio
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Optional
import time

from fastapi import (
    Depends, FastAPI, UploadFile, File, Form, HTTPException, Query, Request,
    Response, WebSocket, WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from sse_starlette.sse import EventSourceResponse

from config import settings
import languages
from models import (
    Language, ProcessingStage, ProcessRequest,
    ProcessingStatus, ChatMessage, ChatResponse,
    NotesUpdate, AnnotationCreate, AnnotationUpdate, TaskCreate, TaskUpdate,
    ExamStart, ExamSubmit, NotionConnect, AccountErase,
)
from services import video_service, transcription, llm_processor, rag_service
from services import analytics_service, content_service, task_service, exam_service
from services import doc_export, notion_service, secret_box, mailer, slack_service
import database as db
import security
import body_limit
from security import current_user, require_admin, owner_of
from services import auth_service

# ─── Logging ───────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("video-notes")

# ─── App ───────────────────────────────────────────────────────────
app = FastAPI(
    title="Video Notes Tool",
    description="Convert videos into organized notes, timestamps, and action items",
    version="1.0.0",
)

# Not "*": with allow_credentials, Starlette echoes back whatever Origin sent
# the session cookie, which would let any website read a signed-in user's
# notes. The bundled frontend is same-origin; the browser extension sends an
# API key (no cookie) and its host permission already exempts it from CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=r"^chrome-extension://[a-p]{32}$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Attach the caller to request.state.user; refuse private routes without one."""
    if request.method == "OPTIONS":
        return await call_next(request)  # CORS preflights never carry credentials
    request.state.user = security.resolve_user(request)
    if request.state.user is None and not security.is_public(request.method, request.url.path):
        return JSONResponse({"detail": "Login required"}, status_code=401)
    return await call_next(request)


@app.middleware("http")
async def audit_log_middleware(request: Request, call_next):
    """Enterprise Audit Logging Middleware."""
    start_time = time.time()
    process_time = 0.0
    response = None
    try:
        response = await call_next(request)
        process_time = time.time() - start_time
    except Exception as e:
        process_time = time.time() - start_time
        logger.error(f"[AUDIT] Exception on {request.method} {request.url.path}: {e}")
        raise e
    finally:
        if request.url.path.startswith("/api/") and request.url.path not in ["/api/status-poll", "/api/health"]:
            status_code = response.status_code if response else 500
            client_ip = request.client.host if request.client else "unknown"
            logger.info(f"[AUDIT] {client_ip} | {request.method} {request.url.path} | Status: {status_code} | Time: {process_time:.3f}s")
    return response


# ─── Request size limits ───────────────────────────────────────────
VOICE_CLIP_MAX_MB = 25
DEFAULT_BODY_MAX_MB = 2  # JSON and forms; notes (200k characters) fit easily


def _body_limit(path: str) -> tuple:
    if path == "/api/process":
        mb = settings.max_upload_mb
        # +1 MB: the form fields and multipart boundaries around the file
        return (mb + 1) * body_limit.MB, f"That file is larger than the {mb} MB upload limit."
    if path == "/api/transcribe-audio":
        return (VOICE_CLIP_MAX_MB + 1) * body_limit.MB, f"Recording too large (max {VOICE_CLIP_MAX_MB} MB)."
    return DEFAULT_BODY_MAX_MB * body_limit.MB, "Request too large."


# Added last, so it is the outermost middleware: nothing reads a body before it.
app.add_middleware(body_limit.BodySizeLimit, limit_for=_body_limit)

# ─── Init Database ─────────────────────────────────────────────────
db.init_db()

# ─── In-memory job store ───────────────────────────────────────────
jobs: dict[str, dict] = {}


# Job ids are generated by us (8 hex chars); anything else, like "..", must
# never reach a path such as settings.jobs_dir / job_id.
_SAFE_JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def require_job(job_id: str, request: Request) -> dict:
    """Dependency for every /{job_id} route: the caller must own the job.

    Someone else's job answers 404, exactly like a missing one, so job ids
    cannot be probed. In single-user mode (AUTH_DISABLED) ownership is not
    checked and the route reports its own 404s.
    """
    if not _SAFE_JOB_ID.match(job_id or ""):
        raise HTTPException(404, "Job not found")
    user = current_user(request)
    if user.get("local"):
        return user
    mem = jobs.get(job_id)
    if mem is not None:
        exists, owner = True, mem.get("user_id")
    else:
        exists, owner = db.get_job_owner(job_id)
    if not exists or not security.may_access(user, owner):
        raise HTTPException(404, "Job not found")
    return user


JobAccess = [Depends(require_job)]

# ─── Stages with progress mapping ─────────────────────────────────
STAGE_PROGRESS = {
    ProcessingStage.QUEUED: 0,
    ProcessingStage.DOWNLOADING: 10,
    ProcessingStage.EXTRACTING_AUDIO: 20,
    ProcessingStage.TRANSCRIBING: 35,
    ProcessingStage.GENERATING_NOTES: 55,
    ProcessingStage.EXTRACTING_TIMESTAMPS: 70,
    ProcessingStage.EXTRACTING_ACTIONS: 80,
    ProcessingStage.INDEXING_RAG: 85,
    ProcessingStage.ANALYZING: 92,
    ProcessingStage.TRANSLATING: 97,
    ProcessingStage.COMPLETED: 100,
    ProcessingStage.FAILED: -1,
}

STAGE_MESSAGES = {
    ProcessingStage.QUEUED: "Job queued...",
    ProcessingStage.DOWNLOADING: "Downloading video...",
    ProcessingStage.EXTRACTING_AUDIO: "Extracting audio track...",
    ProcessingStage.TRANSCRIBING: "Transcribing speech to text (this may take a while)...",
    ProcessingStage.GENERATING_NOTES: "Generating organized notes with AI...",
    ProcessingStage.EXTRACTING_TIMESTAMPS: "Identifying key timestamps...",
    ProcessingStage.EXTRACTING_ACTIONS: "Extracting action items...",
    ProcessingStage.INDEXING_RAG: "Building search index for Q&A...",
    ProcessingStage.ANALYZING: "Running deep analytics (pace, keywords, chapters)...",
    ProcessingStage.TRANSLATING: "Translating content...",
    ProcessingStage.COMPLETED: "Processing complete!",
    ProcessingStage.FAILED: "Processing failed.",
}


def update_job(job_id: str, stage: ProcessingStage, extra_msg: str = ""):
    """Update job status."""
    msg = STAGE_MESSAGES.get(stage, "Processing...")
    if extra_msg:
        msg = f"{msg} {extra_msg}"
    jobs[job_id]["status"] = {
        "job_id": job_id,
        "stage": stage.value,
        "progress": STAGE_PROGRESS.get(stage, 0),
        "message": msg,
    }
    logger.info(f"[{job_id}] {stage.value}: {msg}")


# ─── API Endpoints ────────────────────────────────────────────────

@app.on_event("startup")
async def startup_event():
    """Start enterprise background engines."""
    logger.info("Starting up Enterprise services...")
    if settings.auth_disabled:
        logger.warning("AUTH_DISABLED is set: no login required, all data visible to every caller")
    else:
        try:
            auth_service.claim_orphans_for_admin()
        except Exception as e:
            logger.error(f"Could not assign ownerless jobs to the admin: {e}")
    try:
        await _resume_queue()
    except Exception as e:
        logger.error(f"Could not resume the processing queue: {e}")
    asyncio.get_event_loop().run_in_executor(None, _sweep_orphan_job_dirs)
    asyncio.create_task(_expire_failed_jobs_loop())
    if settings.retention_days:
        logger.warning(f"RETENTION_DAYS={settings.retention_days}: jobs older than that are deleted daily")
        asyncio.create_task(_retention_engine_loop(settings.retention_days))
    else:
        logger.info("Retention off: jobs are kept until their owner deletes them")

async def _retention_engine_loop(days: int):
    """Daily background task to purge jobs older than RETENTION_DAYS."""
    while True:
        try:
            old = db.get_job_ids_older_than(days=days)
            for job_id in old:
                await _delete_job_everywhere(job_id)
            if old:
                logger.info(f"Purged {len(old)} old jobs for data compliance.")
        except Exception as e:
            logger.error(f"Retention engine error: {e}")
        await asyncio.sleep(86400)  # Run once a day


async def _delete_job_everywhere(job_id: str) -> None:
    """Remove every trace of a job, not just its database row.

    A job leaves data in: the jobs/tags/search/share/annotation/task/exam tables, the
    SRS deck, its own Chroma collection (chat), the shared cross-video
    library, the job directory on disk (uploaded video, audio, transcript,
    slides, highlight reel, audio recap) and, while processing, memory plus
    a running pipeline task.
    """
    if not _SAFE_JOB_ID.match(job_id or ""):
        raise ValueError(f"Refusing to delete unsafe job id {job_id!r}")

    mem = jobs.pop(job_id, None) or {}
    for lock_key in [k for k in _ai_locks if k.startswith(job_id + ":")]:
        _ai_locks.pop(lock_key, None)
    task = mem.get("task")
    if task is not None and not task.done():
        task.cancel()  # a deleted job must not finish and save itself again

    db.queue_remove(job_id)
    await _purge_job_data(job_id)
    logger.info(f"[{job_id}] Job deleted everywhere")


async def _purge_job_data(job_id: str, keep: frozenset = frozenset()) -> None:
    """Everything of a job outside the in-memory store: database rows, study
    cards, chat and search indexes, and its directory on disk (but for the
    files named in ``keep``)."""
    from services import srs_service, global_search_service

    if not _SAFE_JOB_ID.match(job_id or ""):
        raise ValueError(f"Refusing to purge unsafe job id {job_id!r}")
    db.delete_job(job_id)
    srs_service.delete_job_cards(job_id)
    for cleanup in (rag_service.cleanup_job, global_search_service.remove_from_global):
        try:
            await cleanup(job_id)
        except Exception as e:
            logger.warning(f"[{job_id}] {cleanup.__module__} cleanup failed: {e}")

    job_dir = settings.jobs_dir / job_id
    if job_dir.exists() and job_dir.resolve().parent == settings.jobs_dir.resolve():
        def remove():
            if not keep:
                shutil.rmtree(job_dir, ignore_errors=True)
                return
            for entry in job_dir.iterdir():
                if entry.name in keep and entry.is_file() and not entry.is_symlink():
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
        await asyncio.get_event_loop().run_in_executor(None, remove)


# ─── Processing queue ─────────────────────────────────────────────
# Every video goes through db.job_queue, so a restart resumes what was waiting
# or running. At most MAX_CONCURRENT_JOBS run at once; status and results
# stay in `jobs` (memory) as before.
FAILED_KEEP_S = 86400  # a failed job keeps its upload this long, for "Try again"
MAX_RESUMES = 3        # server restarts in the middle of one job before giving up
_job_slots = None      # (event loop, semaphore): made on first use, per loop


def _slots() -> asyncio.Semaphore:
    global _job_slots
    loop = asyncio.get_event_loop()
    if _job_slots is None or _job_slots[0] is not loop:
        _job_slots = (loop, asyncio.Semaphore(settings.max_concurrent_jobs))
    return _job_slots[1]


def _kept_files(row: Optional[dict]) -> frozenset:
    """Files a failed job keeps so it can run again: its upload or live transcript."""
    if not row:
        return frozenset()
    if row.get("live_title") is not None:
        return frozenset({"pretranscript.json"})
    name = row.get("upload_name") or ""
    return frozenset({name}) if name and Path(name).name == name else frozenset()


def _job_source(row: dict) -> Optional[dict]:
    """What the pipeline needs to run a queued job, or None when it is gone."""
    job_dir = settings.jobs_dir / row["job_id"]
    if row.get("live_title") is not None:
        try:
            return {"pretranscript": json.loads((job_dir / "pretranscript.json").read_text()),
                    "live_title": row["live_title"]}
        except (OSError, ValueError):
            return None
    if row.get("upload_name"):
        name = row["upload_name"]
        path = job_dir / name
        return {"upload_path": path} if Path(name).name == name and path.is_file() else None
    return {"url": row["url"]} if row.get("url") else None


def _remember(job_id: str, user_id: Optional[int], language: str, note_style: str,
              url: Optional[str], label: str) -> dict:
    jobs[job_id] = {"status": None, "result": None, "error": None, "language": language,
                    "note_style": note_style, "url": url, "user_id": user_id,
                    "label": label, "queued_at": time.time()}
    return jobs[job_id]


def _enqueue(job_id: str, user_id: Optional[int], language: str, note_style: str, label: str,
             url: Optional[str] = None, upload_name: Optional[str] = None,
             live_title: Optional[str] = None) -> None:
    db.queue_add(job_id, user_id, language, note_style, label[:200],
                 url=url, upload_name=upload_name, live_title=live_title)
    _remember(job_id, user_id, language, note_style, url, label[:200])
    update_job(job_id, ProcessingStage.QUEUED)
    _schedule(job_id)


def _schedule(job_id: str) -> None:
    jobs[job_id]["task"] = asyncio.create_task(_run_job(job_id))


async def _run_job(job_id: str) -> None:
    """Wait for a free slot, then run the pipeline for one queued job."""
    async with _slots():
        row = db.queue_get(job_id)
        if row is None or job_id not in jobs:
            return  # cancelled while it waited
        source = _job_source(row)
        if source is None:
            await _on_job_failed(job_id, "The uploaded file is gone. Upload the video again.")
        else:
            db.queue_set(job_id, "running")
            job_dir = settings.jobs_dir / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            await _process_pipeline(
                job_id, source.get("url"), source.get("upload_path"), Language.coerce(row["language"]),
                job_dir, row["note_style"], pretranscript=source.get("pretranscript"),
                live_title=source.get("live_title"))
    await _notify_finished(job_id)


async def _notify_finished(job_id: str) -> None:
    """Email the address left with "Email me when it's ready", once, when
    the video is done or has failed. Counts against the sender's email limits."""
    import html as _html
    mem = jobs.get(job_id) or {}
    to = mem.pop("notify_email", None)
    if not to:
        return
    db.queue_set_notify(job_id, None)
    stage = (mem.get("status") or {}).get("stage")
    cfg = mailer.smtp_settings()
    if not cfg or stage not in (ProcessingStage.COMPLETED.value, ProcessingStage.FAILED.value):
        return
    refused = mailer.limits.take(str(mem.get("user_id") or "local"), mailer.daily_limit())
    if refused:
        logger.warning(f"[{job_id}] Ready email not sent: {refused}")
        return
    title = " ".join(str((mem.get("result") or {}).get("title") or mem.get("label") or "your video").split())[:150]
    link = f"{settings.app_url}/app?job={job_id}" if settings.app_url else None
    if stage == ProcessingStage.COMPLETED.value:
        subject = f"Your notes are ready: {title}"
        lines = [f'VideoNotes AI has finished "{title}".']
        action = ("Open your notes", link) if link else ("Open VideoNotes AI to read them.", None)
    else:
        subject = f"Processing failed: {title}"
        lines = [f'VideoNotes AI could not process "{title}".', mem.get("error") or ""]
        action = (("Try again (possible for a day)", link) if link else
                  ("You can try again from the History page for a day.", None)) if _can_retry(job_id) else \
                 ("Submit the video again to retry.", None)
    footer = "You asked to be emailed when this video was processed. Nothing else will be sent."
    text = "\n".join(lines + ["", f"{action[0]}: {action[1]}" if action[1] else action[0], "", "--", footer]) + "\n"
    body = "".join(f"<p>{_html.escape(line)}</p>" for line in lines if line)
    body += (f'<p><a href="{_html.escape(action[1], quote=True)}">{_html.escape(action[0])}</a></p>' if action[1]
             else f"<p>{_html.escape(action[0])}</p>")
    body += f'<hr><p style="color:#64748b;font-size:12px">{_html.escape(footer)}</p>'
    msg = mailer.build_message(cfg, to, subject, text, f'<!DOCTYPE html><html><body>{body}</body></html>')
    outcome = "failed"
    try:
        await asyncio.get_event_loop().run_in_executor(None, mailer.send, cfg, msg)
        outcome = "sent"
    except mailer.MailError as e:
        logger.warning(f"[{job_id}] Ready email failed: {e}")
    auth_service.log_action(mem.get("user_id"), "email_notify", job_id,
                            details=f"{outcome}, to @{to.rsplit('@', 1)[1].lower()}")


def _can_retry(job_id: str) -> bool:
    row = db.queue_get(job_id)
    return bool(row and row["state"] == "failed" and _job_source(row) is not None)


async def _on_job_failed(job_id: str, error: str) -> None:
    """Show the error and delete what the attempt produced. A queued job keeps
    its upload (or live transcript) for a day so it can be tried again; the
    rest, partial audio and indexes included, goes now."""
    if job_id in jobs:
        jobs[job_id]["error"] = error
        update_job(job_id, ProcessingStage.FAILED, error)
    try:
        if db.get_job_owner(job_id)[0]:
            return  # it was saved after all; deleting is the user's call
        row = db.queue_get(job_id)
        await _purge_job_data(job_id, keep=_kept_files(row))
        if row:
            db.queue_set(job_id, "failed", error[:500])
        logger.info(f"[{job_id}] Removed the files of the failed job")
    except Exception as e:
        logger.warning(f"[{job_id}] Could not clean up after the failed job: {e}")


async def _resume_queue() -> None:
    """At startup: put back in line what was waiting or running when the
    server stopped, and show failures that can still be retried."""
    for row in db.queue_all():
        job_id = row["job_id"]
        if not _SAFE_JOB_ID.match(job_id or ""):
            db.queue_remove(job_id)
            continue
        if job_id in jobs:
            continue
        _remember(job_id, row["user_id"], row["language"], row["note_style"], row["url"], row["label"] or "")
        jobs[job_id]["queued_at"] = row["created_at"]
        if row.get("notify_email") and row["state"] != "failed":
            jobs[job_id]["notify_email"] = row["notify_email"]
        if row["state"] == "failed":
            jobs[job_id]["error"] = row["error"] or "Processing failed."
            update_job(job_id, ProcessingStage.FAILED, jobs[job_id]["error"])
            continue
        interrupted = row["state"] == "running"
        if interrupted and row["attempts"] + 1 >= MAX_RESUMES:
            db.queue_set(job_id, "running", bump_attempts=True)
            await _on_job_failed(job_id, f"The server stopped {MAX_RESUMES} times while processing "
                                         "this video, so it was not started again.")
            continue
        db.queue_set(job_id, "queued", bump_attempts=interrupted)
        update_job(job_id, ProcessingStage.QUEUED, "(resumed after a server restart)")
        _schedule(job_id)
        logger.info(f"[{job_id}] Back in the queue after a restart")


async def _expire_failed_jobs() -> int:
    """Delete failed jobs (and the uploads they kept) after FAILED_KEEP_S."""
    expired = [r["job_id"] for r in db.queue_all()
               if r["state"] == "failed" and time.time() - r["updated_at"] > FAILED_KEEP_S]
    for job_id in expired:
        try:
            await _delete_job_everywhere(job_id)
        except Exception as e:
            logger.warning(f"[{job_id}] Could not remove the expired failed job: {e}")
    return len(expired)


async def _expire_failed_jobs_loop():
    while True:
        try:
            await _expire_failed_jobs()
        except Exception as e:
            logger.error(f"Failed-job expiry error: {e}")
        await asyncio.sleep(3600)


def _jobs_ahead(job_id: str) -> int:
    """Videos that go before a waiting one: those running and those queued earlier."""
    mine = jobs.get(job_id, {}).get("queued_at", 0)
    ahead = 0
    for other_id, mem in list(jobs.items()):
        stage = (mem.get("status") or {}).get("stage")
        if other_id == job_id or stage in (None, ProcessingStage.COMPLETED.value, ProcessingStage.FAILED.value):
            continue
        if stage != ProcessingStage.QUEUED.value or mem.get("queued_at", 0) < mine:
            ahead += 1
    return ahead


ORPHAN_MIN_AGE_S = 3600  # leave anything touched in the last hour alone


def _sweep_orphan_job_dirs(min_age_s: float = ORPHAN_MIN_AGE_S) -> tuple:
    """Remove job directories that no saved job owns: left by jobs that
    failed before failures were cleaned up, or that were still processing
    when the server stopped. Returns (directories removed, bytes freed).

    Runs at startup, when nothing is processing; the age check also keeps
    it away from a job another server process has just started.
    """
    root = settings.jobs_dir
    if not root.is_dir():
        return 0, 0
    saved = set(db.get_user_job_ids(None)) | {r["job_id"] for r in db.queue_all()}  # every owner
    now = time.time()
    removed, freed = 0, 0
    for d in root.iterdir():
        if not d.is_dir() or d.is_symlink() or not _SAFE_JOB_ID.match(d.name):
            continue
        if d.name in saved or d.name in jobs:
            continue
        try:
            stats = [d.stat()] + [f.stat() for f in d.rglob("*") if f.is_file() and not f.is_symlink()]
        except OSError as e:  # changed while we looked: leave it for next time
            logger.warning(f"Skipped leftover job folder {d.name}: {e}")
            continue
        if now - max(s.st_mtime for s in stats) < min_age_s:
            continue
        size = sum(s.st_size for s in stats[1:])
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            removed, freed = removed + 1, freed + size
    if removed:
        logger.info(f"Removed {removed} leftover job folder(s) ({freed / 1e6:.1f} MB) "
                    "from failed or interrupted processing")
    return removed, freed

@app.get("/api/health")
async def health():
    """Expanded health check for monitoring."""
    import yt_dlp
    db_ok = True
    try: db.get_all_jobs(limit=1)
    except Exception: db_ok = False
    return {
        "status": "healthy", "version": "2.0.0",
        "db": "ok" if db_ok else "error",
        "jobs_in_memory": len(jobs),
        "yt_dlp_version": yt_dlp.version.__version__,
    }


@app.post("/api/process")
async def process_video(
    url: Optional[str] = Form(None),
    language: str = Form("en"),
    note_style: str = Form("standard"),
    file: Optional[UploadFile] = File(None),
    user: dict = Depends(current_user),
):
    """Start processing a video (URL or file upload)."""
    if not url and not file:
        raise HTTPException(400, "Provide either a URL or upload a file")

    if settings.gemini_api_key in ("", "your_gemini_api_key_here"):
        raise HTTPException(
            500,
            "GEMINI_API_KEY not configured. Set it in the .env file."
        )

    job_id = str(uuid.uuid4())[:8]
    job_dir = settings.jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    # Save the upload now, while the request is open: the pipeline runs after
    # the response, when Starlette has already closed the uploaded file.
    upload_path = None
    if file is not None and not url:
        try:
            upload_path = await _save_upload(file, job_dir)
        except BaseException:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise

    lang = Language.coerce(language)
    label = url or " ".join(Path(file.filename or "").name.split()) or "Uploaded video"
    _enqueue(job_id, owner_of(user), lang.value, note_style, label, url=url,
             upload_name=upload_path.name if upload_path else None)
    return {"job_id": job_id, "message": "Processing started"}


# Extensions an upload keeps (others are dropped; ffmpeg reads the content anyway).
_MEDIA_SUFFIXES = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".mpeg", ".mpg", ".3gp", ".wmv",
                   ".flv", ".ts", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac"}


async def _save_upload(file: UploadFile, job_dir: Path) -> Path:
    """Copy an uploaded video or audio file into the job directory, off the
    event loop. The name is ours ("source" + the original extension): the
    client's filename could be "..", or clash with files the pipeline writes."""
    limit = settings.max_upload_mb * body_limit.MB
    if file.size is not None and file.size > limit:
        raise HTTPException(413, f"That file is larger than the {settings.max_upload_mb} MB upload limit.")
    suffix = Path(file.filename or "").suffix.lower()
    dest = job_dir / ("source" + (suffix if suffix in _MEDIA_SUFFIXES else ""))

    def copy() -> int:
        file.file.seek(0)
        with dest.open("wb") as out:
            shutil.copyfileobj(file.file, out, body_limit.MB)
        return dest.stat().st_size

    size = await asyncio.get_event_loop().run_in_executor(None, copy)
    if size == 0:
        raise HTTPException(400, "The uploaded file is empty.")
    if size > limit:
        raise HTTPException(413, f"That file is larger than the {settings.max_upload_mb} MB upload limit.")
    return dest


@app.get("/api/limits")
async def limits():
    """Limits the frontend checks before sending anything."""
    return {"max_upload_mb": settings.max_upload_mb, "email": mailer.smtp_settings() is not None}


@app.get("/api/status/{job_id}", dependencies=JobAccess)
async def get_status_sse(job_id: str):
    """SSE endpoint for real-time progress updates."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")

    async def event_generator():
        last_stage = None
        while True:
            if job_id not in jobs:  # cancelled
                break
            status = _status_of(job_id)
            current_stage = status.get("stage")

            if current_stage != last_stage:
                last_stage = current_stage
                yield {
                    "event": "status",
                    "data": json.dumps(status),
                }

            if current_stage in (ProcessingStage.COMPLETED.value, ProcessingStage.FAILED.value):
                break

            await asyncio.sleep(0.5)

    return EventSourceResponse(event_generator())


def _status_of(job_id: str) -> dict:
    status = dict(jobs[job_id].get("status") or {})
    stage = status.get("stage")
    if stage == ProcessingStage.QUEUED.value:
        ahead = _jobs_ahead(job_id)
        if ahead:
            status["message"] = f"Waiting in line: {ahead} video{'s' if ahead > 1 else ''} ahead of this one."
    elif stage == ProcessingStage.FAILED.value:
        status["can_retry"] = _can_retry(job_id)
    status["email_when_done"] = bool(jobs[job_id].get("notify_email"))
    return status


@app.get("/api/status-poll/{job_id}", dependencies=JobAccess)
async def get_status_poll(job_id: str):
    """Polling endpoint for status (fallback for SSE issues)."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")
    return _status_of(job_id)


@app.get("/api/queue")
async def my_queue(user: dict = Depends(current_user)):
    """The caller's videos that are waiting, processing or failed."""
    items = []
    for job_id, mem in list(jobs.items()):
        if not security.may_access(user, mem.get("user_id")):
            continue
        status = _status_of(job_id) if mem.get("status") else {}
        if status.get("stage") in (None, ProcessingStage.COMPLETED.value):
            continue
        items.append({"job_id": job_id, "label": mem.get("label") or "Video", "stage": status["stage"],
                      "progress": status.get("progress", 0), "message": status.get("message", ""),
                      "error": mem.get("error"), "can_retry": status.get("can_retry", False),
                      "queued_at": mem.get("queued_at", 0)})
    items.sort(key=lambda i: i["queued_at"])
    return {"jobs": items, "max_concurrent": settings.max_concurrent_jobs}


@app.post("/api/jobs/{job_id}/cancel", dependencies=JobAccess)
async def cancel_job(job_id: str):
    """Stop a waiting or running video (or drop a failed one) and delete its files."""
    if db.get_job_owner(job_id)[0]:
        raise HTTPException(409, "This video has finished processing. Delete it from History instead.")
    if job_id not in jobs and not db.queue_get(job_id):
        raise HTTPException(404, "Job not found")
    await _delete_job_everywhere(job_id)
    return {"cancelled": True}


@app.post("/api/jobs/{job_id}/notify", dependencies=JobAccess)
async def notify_when_done(job_id: str, email: str = Form(...)):
    """Email this address once the video is processed (or fails)."""
    to = (email or "").strip()
    if not mailer.valid_address(to):
        raise HTTPException(400, "Enter one valid email address.")
    if not mailer.smtp_settings():
        raise HTTPException(503, "Email is not set up on this server.")
    mem = jobs.get(job_id)
    stage = ((mem or {}).get("status") or {}).get("stage")
    if not mem or stage in (None, ProcessingStage.COMPLETED.value, ProcessingStage.FAILED.value):
        raise HTTPException(409, "This video has already finished.")
    mem["notify_email"] = to
    db.queue_set_notify(job_id, to)
    return {"email_when_done": True}


@app.delete("/api/jobs/{job_id}/notify", dependencies=JobAccess)
async def stop_notify(job_id: str):
    if job_id in jobs:
        jobs[job_id].pop("notify_email", None)
    db.queue_set_notify(job_id, None)
    return {"email_when_done": False}


@app.post("/api/jobs/{job_id}/retry", dependencies=JobAccess)
async def retry_job(job_id: str):
    """Run a failed video again, from its kept upload or its URL."""
    row = db.queue_get(job_id)
    if not row or row["state"] != "failed":
        raise HTTPException(409, "Only a video that failed can be tried again.")
    if _job_source(row) is None:
        raise HTTPException(409, "The uploaded file is no longer kept. Upload the video again.")
    db.queue_set(job_id, "queued")
    mem = jobs.get(job_id) or _remember(job_id, row["user_id"], row["language"], row["note_style"],
                                        row["url"], row["label"] or "")
    mem.update(error=None, result=None, queued_at=time.time())
    update_job(job_id, ProcessingStage.QUEUED, "(trying again)")
    _schedule(job_id)
    return {"job_id": job_id, "queued": True}


@app.get("/api/results/{job_id}", dependencies=JobAccess)
async def get_results(job_id: str):
    """Get processed results for a job."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")

    job = jobs[job_id]
    if job.get("error"):
        raise HTTPException(500, job["error"])

    result = job.get("result")
    if not result:
        raise HTTPException(202, "Still processing")

    return _client_result(result)


@app.post("/api/chat/{job_id}", dependencies=JobAccess)
async def chat_with_video(job_id: str, message: ChatMessage):
    """RAG-based Q&A over the video content."""
    if job_id in jobs:
        if not jobs[job_id].get("result"):
            raise HTTPException(400, "Video hasn't been processed yet")
    elif not db.get_job(job_id):
        # Older jobs survive restarts in the DB; their RAG index persists on disk
        raise HTTPException(404, "Job not found")

    # Query RAG index
    relevant_chunks = await rag_service.query_transcript(
        job_id, message.question, n_results=5
    )

    if not relevant_chunks:
        return ChatResponse(
            answer="I couldn't find relevant information in the video for that question.",
            sources=[],
        )

    # Build numbered, timestamped context so the model can cite moments
    context_parts = []
    sources = []
    for i, chunk in enumerate(relevant_chunks, start=1):
        start_ts = transcription.format_timestamp(chunk.get("start", 0))
        context_parts.append(f"Excerpt {i} [{start_ts}]: {chunk['text']}")
        sources.append({
            "text": chunk["text"][:200],
            "time_range": chunk["time_range"],
            "start": chunk.get("start", 0),
        })

    context = "\n\n".join(context_parts)

    # Generate answer using LLM
    answer = await llm_processor.answer_question(
        message.question, context, message.language.value
    )

    return ChatResponse(answer=answer, sources=sources)


@app.get("/api/export/{job_id}", dependencies=JobAccess)
async def export_markdown(job_id: str):
    """Export results as Markdown.

    Reads through to disk/DB so exports keep working after a restart, when the
    in-memory job store is empty.
    """
    result = _load_result_any(job_id)
    if not result:
        raise HTTPException(400, "No results available")

    md = _build_markdown_export(result, db.list_annotations(job_id), _tasks_if_seeded(job_id))
    return JSONResponse({"markdown": md, "filename": f"{result['title']}_notes.md"})


# ─── Processing Pipeline ──────────────────────────────────────────

async def _process_pipeline(
    job_id: str,
    url: Optional[str],
    upload_path: Optional[Path],
    language: Language,
    job_dir: Path,
    note_style: str = "standard",
    pretranscript: Optional[dict] = None,
    live_title: Optional[str] = None,
):
    """Main processing pipeline — runs as background task."""
    try:
        audio_path = None
        video_title = "Uploaded Video"
        video_source_path = None

        # Step 1: Get video info + transcript
        # A live session hands us a finished transcript, so acquisition is skipped.
        transcript_data = pretranscript
        if transcript_data is not None:
            video_title = live_title or "Live Recording"
        IS_CLOUD = bool(os.environ.get("SPACE_ID") or os.environ.get("HF_SPACE_ID"))

        if url and transcript_data is None:
            update_job(job_id, ProcessingStage.DOWNLOADING)

            video_id = video_service.extract_video_id(url)

            # Try to get title via yt-dlp (non-blocking — failure is OK)
            if not IS_CLOUD and video_id:
                try:
                    info = await video_service.get_video_info(url)
                    video_title = info.get("title", f"YouTube Video ({video_id})")
                except Exception:
                    video_title = f"YouTube Video ({video_id})"
            else:
                video_title = f"YouTube Video ({video_id})" if video_id else "Video"

            # --- Primary: YouTube Transcript API (fast, no download needed) ---
            if video_id:
                try:
                    transcript_data = await video_service.get_youtube_transcript(video_id, language.value)
                    logger.info(f"[{job_id}] Transcript via YouTube API ({len(transcript_data['segments'])} segments)")
                except Exception as e:
                    logger.warning(f"[{job_id}] Transcript API failed: {e}")

            # --- Fallback: yt-dlp audio download + Whisper (local only) ---
            if transcript_data is None:
                if IS_CLOUD:
                    raise RuntimeError(
                        "This video does not have auto-generated captions. "
                        "In cloud mode, please upload the video file directly instead of a URL."
                    )
                logger.info(f"[{job_id}] Falling back to yt-dlp audio download + Whisper")
                update_job(job_id, ProcessingStage.DOWNLOADING, "(downloading audio)")
                audio_path = await video_service.download_youtube_audio(url, job_dir)

        elif upload_path and transcript_data is None:
            # Saved by /api/process. Kept: slides OCR and highlight reels need it.
            video_source_path = upload_path

            update_job(job_id, ProcessingStage.EXTRACTING_AUDIO)
            audio_path = await video_service.extract_audio_from_file(
                upload_path, job_dir
            )

        # Step 2: Transcribe (only if we don't have transcript yet)
        if transcript_data is None:
            if not audio_path or not audio_path.exists():
                raise RuntimeError("Failed to obtain audio file")
            update_job(job_id, ProcessingStage.TRANSCRIBING)
            transcript_data = await transcription.transcribe(audio_path)
        else:
            update_job(job_id, ProcessingStage.TRANSCRIBING, "(using YouTube captions)")

        full_text = transcript_data["text"]
        segments = transcript_data["segments"]

        timestamped_text = transcription.get_timestamped_transcript(segments)

        # Save transcript for later use (subtitles, speakers)
        transcript_path = job_dir / "transcript.json"
        transcript_path.write_text(json.dumps(
            {"text": full_text, "segments": segments},
            ensure_ascii=False
        ))

        # Step 3: Generate notes + timestamps + actions in ONE API call
        update_job(job_id, ProcessingStage.GENERATING_NOTES, "(generating notes, timestamps & actions...)")
        llm_result = await llm_processor.generate_all(
            full_text, timestamped_text, language.value
        )
        notes = llm_result["notes"]
        timestamps = llm_result["timestamps"]
        actions = llm_result["actions"]

        # Step 4: Index for RAG (per-video collection + shared library)
        update_job(job_id, ProcessingStage.INDEXING_RAG)
        await rag_service.index_transcript(job_id, segments)
        try:
            from services import global_search_service
            await global_search_service.index_globally(job_id, video_title, segments)
        except Exception as e:
            logger.warning(f"[{job_id}] Global library indexing skipped: {e}")

        # Step 5: Run deep analytics & content analysis
        update_job(job_id, ProcessingStage.ANALYZING)
        import asyncio as _aio
        loop = _aio.get_event_loop()
        analytics_data = await loop.run_in_executor(
            None, analytics_service.run_full_analytics,
            segments, full_text, actions, timestamps
        )
        content_data = await loop.run_in_executor(
            None, content_service.run_full_content_analysis, segments
        )

        # Step 6: Translate whenever the target language isn't English
        if language != Language.ENGLISH:
            update_job(job_id, ProcessingStage.TRANSLATING,
                       f"(translating to {languages.get_name(language.value)})")
            translated = await llm_processor.translate_content(
                {"notes": notes}, language.value
            )
            notes = translated["notes"]

        # Build duration string
        duration_str = None
        if segments:
            total_seconds = int(segments[-1]["end"])
            duration_str = video_service.format_duration(total_seconds)

        # Save results
        result = {
            "job_id": job_id,
            "url": url or "",
            "title": video_title,
            "summary": notes[:500] if notes else "",
            "notes": notes,
            "timestamps": timestamps,
            "actions": actions,
            "language": language.value,
            "duration": duration_str,
            "word_count": len(full_text.split()),
            "analytics": analytics_data,
            "content_analysis": content_data,
            "video_path": str(video_source_path) if video_source_path else "",
        }

        jobs[job_id]["result"] = result

        # Save to disk for persistence
        result_path = job_dir / "result.json"
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))

        # Save to database
        db.save_job(
            job_id=job_id,
            title=video_title,
            url=url or "",
            language=language.value,
            duration=duration_str,
            word_count=len(full_text.split()),
            result=result,
            analytics=analytics_data,
            content=content_data,
            transcript=full_text,
            user_id=jobs[job_id].get("user_id"),
        )

        db.queue_remove(job_id)
        update_job(job_id, ProcessingStage.COMPLETED)
        logger.info(f"[{job_id}] Pipeline complete: {video_title}")

    except Exception as e:
        logger.error(f"[{job_id}] Pipeline failed: {e}", exc_info=True)
        await _on_job_failed(job_id, str(e))


def _build_markdown_export(result: dict, annotations: Optional[list] = None,
                           tasks: Optional[list] = None) -> str:
    """Build a Markdown export of the results (plus the user's pinned notes).

    ``tasks`` (the user's tracked tasks) replaces the AI's raw action items
    once the user has opened them; None means they never have.
    """
    md = f"# {result['title']}\n\n"

    if result.get("duration"):
        md += f"**Duration:** {result['duration']}  \n"
    if result.get("word_count"):
        md += f"**Words:** {result['word_count']:,}  \n"
    md += "\n---\n\n"

    md += "## 📝 Notes\n\n"
    md += result.get("notes", "No notes generated.") + "\n\n"

    md += "---\n\n## ⏱️ Key Timestamps\n\n"
    md += "| Time | Description | Importance |\n"
    md += "|------|-------------|------------|\n"
    for ts in result.get("timestamps", []):
        importance = ts.get("importance", "medium")
        icon = "🔴" if importance == "high" else "🟡" if importance == "medium" else "🟢"
        md += f"| {ts.get('time', '')} | {ts.get('summary', '')} | {icon} {importance} |\n"

    if tasks is not None:
        md += "\n---\n\n## ✅ Tasks\n\n"
        md += task_service.markdown_checklist(tasks) or "No tasks.\n"
    else:
        md += "\n---\n\n## ✅ Action Items\n\n"
        for action in result.get("actions", []):
            if not isinstance(action, dict):
                continue  # model output: skip malformed items
            priority = action.get("priority", "medium")
            icon = "🔴" if priority == "high" else "🟡" if priority == "medium" else "🟢"
            category = action.get("category", "todo")
            md += f"- {icon} **[{category.upper()}]** {action.get('task', '')} *(Priority: {priority})*\n"

    if annotations:
        md += "\n---\n\n## 📌 My Notes\n\n"
        for ann in annotations:
            md += f"- **[{transcription.format_timestamp(ann['seconds'])}]** {ann['text']}\n"

    return md

# ─── History & Dashboard API ──────────────────────────────────────

@app.get("/api/history")
async def get_history(folder: str = "all", limit: int = 50, offset: int = 0,
                      user: dict = Depends(current_user)):
    """Get the caller's processed videos."""
    return {"jobs": db.get_all_jobs(folder, limit, offset, user_id=owner_of(user))}


@app.get("/api/history/{job_id}", dependencies=JobAccess)
async def get_history_job(job_id: str):
    """Get a single historical job with full data."""
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    result = job.get("result_json", {})
    if isinstance(result, dict):
        result["analytics"] = job.get("analytics_json", {})
        result["content_analysis"] = job.get("content_json", {})
        if not result.get("url"):
            result["url"] = job.get("url", "")
        return _client_result(result)
    return result


@app.get("/api/search")
async def search_videos(q: str, limit: int = 20, user: dict = Depends(current_user)):
    """Full-text search across the caller's video transcripts and notes."""
    if not q.strip():
        return {"results": []}
    return {"results": db.search_jobs(q, limit, user_id=owner_of(user))}


@app.get("/api/tags")
async def get_tags(user: dict = Depends(current_user)):
    return {"tags": db.get_all_tags(user_id=owner_of(user))}


@app.post("/api/tags/{job_id}", dependencies=JobAccess)
async def add_tag(job_id: str, tag: str):
    db.add_tag(job_id, tag)
    return {"ok": True}


@app.delete("/api/tags/{job_id}", dependencies=JobAccess)
async def remove_tag(job_id: str, tag: str):
    db.remove_tag(job_id, tag)
    return {"ok": True}


@app.get("/api/folders")
async def get_folders(user: dict = Depends(current_user)):
    return {"folders": db.get_all_folders(user_id=owner_of(user))}


@app.post("/api/folders/{job_id}", dependencies=JobAccess)
async def move_job(job_id: str, folder: str):
    db.move_to_folder(job_id, folder)
    return {"ok": True}


@app.delete("/api/jobs/{job_id}", dependencies=JobAccess)
async def delete_job(job_id: str):
    await _delete_job_everywhere(job_id)
    return {"ok": True}


@app.get("/api/stats")
async def get_stats(user: dict = Depends(current_user)):
    return db.get_stats(user_id=owner_of(user))


# ─── Phase 4-5: Quiz, Subtitles, Speakers ─────────────────────────

QUIZ_MAX_QUESTIONS = 30


async def _quiz_for(job_id: str, num_questions: int, regenerate: bool = False) -> tuple:
    """(quiz, cached) built from the notes, generated once per notes version."""
    from services import quiz_service

    async def produce(result: dict) -> tuple:
        # Notes are what the user reads and may have edited; the raw
        # transcript is only a fallback for jobs without notes.
        source = doc_export.strip_highlights(result.get("notes") or "")
        if not source.strip():
            source = (db.get_job(job_id) or {}).get("transcript", "") or ""
        try:
            quiz = await quiz_service.generate_quiz(source, num_questions, result.get("language", "en"))
        except Exception as e:
            logger.warning(f"[{job_id}] Quiz generation failed: {e}")
            quiz = {"title": "Video Quiz", "questions": [], "flashcards": []}
        return quiz, bool(quiz.get("questions") or quiz.get("flashcards"))

    return await _cached_ai(job_id, f"quiz:{num_questions}", produce,
                            follows_notes=True, regenerate=regenerate)


@app.get("/api/quiz/{job_id}", dependencies=JobAccess)
async def generate_quiz(job_id: str, num_questions: int = 10, regenerate: bool = False):
    """Quiz questions and flashcards; the same set until regenerate=true or the notes change."""
    num_questions = max(1, min(num_questions, QUIZ_MAX_QUESTIONS))
    quiz, cached = await _quiz_for(job_id, num_questions, regenerate)
    return {**quiz, "cached": cached}


@app.get("/api/quiz/{job_id}/export", dependencies=JobAccess)
async def export_quiz_anki(job_id: str):
    """Export the flashcards shown in the Quiz panel as Anki-importable CSV.

    Uses the panel's default set (10), so the export matches what the user
    saw instead of paying for a second, different quiz.
    """
    from services import quiz_service

    quiz, _ = await _quiz_for(job_id, 10)
    csv_content = quiz_service.export_anki_csv(quiz.get("flashcards", []))
    return JSONResponse({
        "csv": csv_content,
        "filename": f"flashcards_{job_id}.csv",
        "count": len(quiz.get("flashcards", [])),
    })


@app.get("/api/subtitles/{job_id}", dependencies=JobAccess)
async def get_subtitles(job_id: str, format: str = "srt"):
    """Generate SRT or VTT subtitles from transcript."""
    from services import subtitle_service

    job_dir = settings.jobs_dir / job_id
    result_path = job_dir / "result.json"

    if result_path.exists():
        result = json.loads(result_path.read_text())
    elif job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        raise HTTPException(404, "Job not found")

    # We need segments, check for transcription data
    transcript_path = job_dir / "transcript.json"
    if transcript_path.exists():
        segments = json.loads(transcript_path.read_text()).get("segments", [])
    else:
        # Try to get from the timestamps as fallback
        segments = [{"start": i * 5, "end": (i + 1) * 5, "text": w}
                    for i, w in enumerate(doc_export.strip_highlights(result.get("notes", "")).split(". ")[:50])]

    if format == "vtt":
        content = subtitle_service.generate_vtt(segments)
        ext = "vtt"
    else:
        content = subtitle_service.generate_srt(segments)
        ext = "srt"

    return JSONResponse({
        "content": content,
        "filename": f"subtitles_{job_id}.{ext}",
        "format": ext,
    })


@app.get("/api/speakers/{job_id}", dependencies=JobAccess)
async def get_speaker_analysis(job_id: str):
    """Analyze speaker patterns and talk time."""
    from services import speaker_service

    job_dir = settings.jobs_dir / job_id
    transcript_path = job_dir / "transcript.json"

    if transcript_path.exists():
        data = json.loads(transcript_path.read_text())
        segments = data.get("segments", [])
    else:
        raise HTTPException(404, "Transcript data not found")

    speakers = speaker_service.analyze_speakers(segments)
    sentiment = await speaker_service.analyze_sentiment(segments)

    return {
        "speakers": speakers,
        "sentiment": sentiment,
    }


# ─── Auth Endpoints ───────────────────────────────────────────────

def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.get("/api/auth/me")
async def auth_me(request: Request):
    """Who is signed in. 401 means show the login screen."""
    if settings.auth_disabled:
        return {"auth_disabled": True, "user": {"id": None, "username": "local", "role": "admin"}}
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "Not signed in")
    return {"auth_disabled": False,
            "user": {"id": user["user_id"], "username": user["username"], "role": user["role"]}}


@app.post("/api/auth/register")
async def register(request: Request, username: str = Form(...), password: str = Form(...),
                   email: str = Form(None)):
    try:
        user = auth_service.register_user(username, password, email)
    except ValueError as e:
        raise HTTPException(400, str(e))
    auth_service.log_action(user["id"], "register", "user", ip=_client_ip(request))
    # Sign straight in: a registration that then asks for the same password is friction.
    token = auth_service.create_token(user["id"], user["username"], user["role"])
    response = JSONResponse({"ok": True, "user": user})
    security.set_session_cookie(response, request, token)
    return response


@app.post("/api/auth/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    ip = _client_ip(request)
    if security.login_throttle.blocked(ip, username):
        raise HTTPException(429, "Too many failed attempts. Try again in 15 minutes.")
    result = auth_service.login_user(username, password)
    if not result:
        security.login_throttle.fail(ip, username)
        raise HTTPException(401, "Invalid username or password")
    security.login_throttle.reset(ip, username)
    auth_service.log_action(result["user"]["id"], "login", "user", ip=ip)
    # The token goes only into the HttpOnly cookie, never to page scripts.
    response = JSONResponse({"user": result["user"]})
    security.set_session_cookie(response, request, result["token"])
    return response


@app.post("/api/auth/logout")
async def logout(request: Request):
    """Sign out: the session ends on the server too, not just in this browser."""
    token = request.cookies.get(security.COOKIE_NAME)
    if token:
        auth_service.end_session(token)
    response = JSONResponse({"ok": True})
    security.clear_session_cookie(response)
    return response


@app.post("/api/auth/logout-all")
async def logout_everywhere(request: Request, user: dict = Depends(current_user)):
    """End every browser session of this account, this one included."""
    if user.get("local"):
        raise HTTPException(400, "There are no sessions while AUTH_DISABLED is set.")
    ended = auth_service.end_all_sessions(user["user_id"])
    auth_service.log_action(user["user_id"], "logout_all", details=f"{ended} sessions",
                            ip=_client_ip(request))
    response = JSONResponse({"ok": True, "ended": ended})
    security.clear_session_cookie(response)
    return response


@app.get("/api/auth/api-keys")
async def list_api_keys(user: dict = Depends(current_user)):
    if user.get("local"):
        return {"keys": []}
    return {"keys": auth_service.list_api_keys(user["user_id"])}


@app.post("/api/auth/api-keys")
async def create_api_key(name: str = Form("Browser extension"), user: dict = Depends(current_user)):
    """Create a key for the browser extension or scripts. Shown once."""
    if user.get("local"):
        raise HTTPException(400, "API keys are not needed while AUTH_DISABLED is set")
    key = auth_service.generate_api_key(user["user_id"], name)
    auth_service.log_action(user["user_id"], "create_api_key", str(key["id"]))
    return key


@app.delete("/api/auth/api-keys/{key_id}")
async def revoke_api_key(key_id: int, user: dict = Depends(current_user)):
    if user.get("local") or not auth_service.revoke_api_key(user["user_id"], key_id):
        raise HTTPException(404, "Key not found")
    auth_service.log_action(user["user_id"], "revoke_api_key", str(key_id))
    return {"ok": True}


# ─── Privacy: delete all my data ──────────────────────────────────

def _memory_jobs(user: dict) -> list:
    """The caller's jobs in the in-memory store (some not saved yet)."""
    return [job_id for job_id, mem in list(jobs.items()) if security.may_access(user, mem.get("user_id"))]


async def _erase_user_data(user: dict) -> dict:
    """Delete everything the caller has stored, keeping the account itself.

    Every video goes through _delete_job_everywhere (database rows, files,
    chat and search indexes, running pipelines). Then what is not tied to a
    video: study cards, the Notion connection and open live recordings.
    """
    from services import srs_service, live_service

    uid = owner_of(user)
    queued = [r["job_id"] for r in db.queue_all() if security.may_access(user, r["user_id"])]
    job_ids = sorted(set(db.get_user_job_ids(uid)) | set(_memory_jobs(user)) | set(queued))
    cards = srs_service.count_user_cards(uid)  # before: deleting a video drops its cards
    failed = 0
    for job_id in job_ids:
        try:
            await _delete_job_everywhere(job_id)
        except Exception as e:
            failed += 1
            logger.error(f"[{job_id}] could not erase: {e}")
    srs_service.delete_user_cards(uid)  # any left over from videos already gone
    db.delete_integrations(_owner_key(user))
    for session_id, owner in list(_live_owners.items()):
        if security.may_access(user, owner):
            live_service.close_session(session_id)
            _live_owners.pop(session_id, None)
    return {"videos": len(job_ids) - failed, "study_cards": cards, "failed": failed}


@app.get("/api/account/data")
async def account_data(user: dict = Depends(current_user)):
    """What the caller has stored: shown before "delete all my data"."""
    from services import srs_service

    uid = owner_of(user)
    counts = db.user_data_counts(uid)
    stored = set(db.get_user_job_ids(uid))
    counts["processing"] = sum(1 for job_id in _memory_jobs(user) if job_id not in stored)
    counts["study_cards"] = srs_service.count_user_cards(uid)
    account = None
    if not user.get("local"):
        blocked = auth_service.sole_admin(user["user_id"])
        account = {
            "username": user["username"],
            "api_keys": len(auth_service.list_api_keys(user["user_id"])),
            "can_delete": not blocked,
            "reason": ("You are the only admin, so the account stays while other accounts exist. "
                       "Your data can still be deleted.") if blocked else None,
        }
    return {
        "single_user": bool(user.get("local")),
        "counts": counts,
        "notion_connected": db.get_integration(_owner_key(user), "notion") is not None,
        "account": account,
    }


@app.post("/api/account/erase")
async def erase_account_data(body: AccountErase, request: Request, user: dict = Depends(current_user)):
    """Delete all of the caller's data, and the account too if asked.

    Confirmed with the account password (throttled like sign-in), or by
    typing DELETE in single-user mode where there is no password.
    """
    local = bool(user.get("local"))
    if local:
        if body.delete_account:
            raise HTTPException(400, "There is no account to delete while AUTH_DISABLED is set.")
        if (body.confirm or "").strip() != "DELETE":
            raise HTTPException(400, "Type DELETE to confirm.")
    else:
        ip, name = _client_ip(request), user["username"]
        if security.login_throttle.blocked(ip, name):
            raise HTTPException(429, "Too many wrong passwords. Try again in 15 minutes.")
        if not auth_service.check_password(user["user_id"], body.password or ""):
            security.login_throttle.fail(ip, name)
            # 403, not 401: a 401 would make the page show the sign-in screen.
            raise HTTPException(403, "That password is not right.")
        security.login_throttle.reset(ip, name)
        if body.delete_account and auth_service.sole_admin(user["user_id"]):
            raise HTTPException(400, "You are the only admin, so the account can't be deleted while "
                                     "other accounts exist. Delete only your data instead.")

    deleted = await _erase_user_data(user)
    if deleted["failed"]:
        raise HTTPException(500, f"Could not delete {deleted['failed']} video(s); everything else is gone. "
                                 "Try again." + (" Your account was kept." if body.delete_account else ""))

    if body.delete_account:
        auth_service.delete_user(user["user_id"])
        auth_service.log_action(None, "delete_account", str(user["user_id"]))
        response = JSONResponse({"deleted": deleted, "account_deleted": True})
        security.clear_session_cookie(response)
        return response
    if not local:
        auth_service.log_action(user["user_id"], "erase_data", details=f"{deleted['videos']} videos",
                                ip=_client_ip(request))
    return {"deleted": deleted, "account_deleted": False}


@app.get("/api/auth/users", dependencies=[Depends(require_admin)])
async def list_users():
    return {"users": auth_service.get_all_users()}


# ─── Export Endpoints ─────────────────────────────────────────────

@app.get("/api/export/pdf/{job_id}", dependencies=JobAccess)
async def export_pdf(job_id: str):
    """Get HTML formatted for PDF export (client-side html2pdf.js)."""
    from services import export_service

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        result = job.get("result_json", {})

    html = export_service.export_to_pdf_html(result)
    return JSONResponse({"html": html, "title": result.get("title", "notes")})


@app.post("/api/export/email/{job_id}", dependencies=JobAccess)
async def send_email(job_id: str, request: Request, to_email: str = Form(...),
                     user: dict = Depends(current_user)):
    """Email the notes to one address, through the server's SMTP account.

    Rate limited per sender and for the whole server, and the message says
    who sent it, so the server's mail account can't be used to spam people.
    """
    to = (to_email or "").strip()
    if not mailer.valid_address(to):
        raise HTTPException(400, "Enter one valid email address.")
    cfg = mailer.smtp_settings()
    if not cfg:
        raise HTTPException(503, "Email is not set up on this server. Ask the admin to set SMTP_HOST, "
                                 "SMTP_USER and SMTP_PASS.")
    title, blocks = _export_document(job_id)
    refused = mailer.limits.take(str(user.get("user_id") or "local"), mailer.daily_limit())
    if refused:
        raise HTTPException(429, refused)

    who = None if user.get("local") else user.get("username")
    footer = ((f"{who} sent you these notes" if who else "These notes were sent to you")
              + " from VideoNotes AI. If you weren't expecting them, you can ignore this email.")
    msg = mailer.build_message(cfg, to, f"Notes: {title}",
                               doc_export.to_text(title, blocks, footer=footer),
                               doc_export.to_html(title, blocks, footer=footer))
    outcome = "failed"
    try:
        await asyncio.get_event_loop().run_in_executor(None, mailer.send, cfg, msg)
        outcome = "sent"
    except mailer.MailError as e:
        raise HTTPException(502, str(e))
    finally:
        # The domain only: the audit log is not a store of other people's addresses.
        auth_service.log_action(owner_of(user), "email_export", job_id,
                                details=f"{outcome}, to @{to.rsplit('@', 1)[1].lower()}",
                                ip=_client_ip(request))
    return {"sent": True}


@app.post("/api/export/slack/{job_id}", dependencies=JobAccess)
async def send_slack(job_id: str, webhook_url: str = Form(...)):
    """Post the results to a Slack channel through an incoming webhook."""
    url = (webhook_url or "").strip()
    if not slack_service.valid_webhook(url):
        raise HTTPException(400, "Use a Slack incoming webhook link (https://hooks.slack.com/...).")
    title, blocks = _export_document(job_id)
    try:
        await slack_service.post(url, slack_service.build_message(title, blocks))
    except slack_service.SlackError as e:
        raise HTTPException(502, str(e))
    return {"sent": True}


@app.get("/api/export/followup/{job_id}", dependencies=JobAccess)
async def get_followup_email(job_id: str):
    """Generate a follow-up email draft from action items."""
    from services import export_service

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        result = job.get("result_json", {})

    email = export_service.generate_follow_up_email(result, _tasks_if_seeded(job_id))
    return {"email_draft": email}


# ─── Integrations: Notion (server side) and Google Docs (browser side) ───
# Notion: the user's integration token is stored encrypted and never sent
# back; exports run on the server because Notion blocks browser calls.
# Google Docs: the browser signs in with Google and uploads the document
# itself, so the server keeps no Google tokens; it only builds the HTML.

def _owner_key(user: dict) -> int:
    return owner_of(user) or 0  # 0: single-user mode


def _notion_status(user: dict) -> dict:
    row = db.get_integration(_owner_key(user), "notion")
    if not row:
        return {"connected": False}
    meta = row["meta"]
    return {
        "connected": True,
        "usable": secret_box.unseal(row["secret"]) is not None,
        "workspace": meta.get("workspace"),
        "bot": meta.get("bot"),
        "parent": {k: meta["parent"].get(k) for k in ("type", "title", "url")},
        "updated_at": row["updated_at"],
    }


def _notion_http_error(e: "notion_service.NotionError") -> HTTPException:
    return HTTPException(502 if e.status >= 500 else 400, e.message)


@app.get("/api/integrations")
async def integrations_status(user: dict = Depends(current_user)):
    client_id = settings.google_client_id
    return {
        "notion": _notion_status(user),
        "google": {"configured": bool(client_id), "client_id": client_id},
    }


@app.put("/api/integrations/notion")
async def connect_notion(body: NotionConnect, user: dict = Depends(current_user)):
    """Check the token and the target page with Notion, then save them."""
    token = (body.token or "").strip()
    if not token:
        saved = db.get_integration(_owner_key(user), "notion")
        token = secret_box.unseal(saved["secret"]) if saved else None
        if not token:
            raise HTTPException(400, "Paste your Notion integration secret.")
    try:
        me = await notion_service.whoami(token)
        parent = await notion_service.resolve_parent(token, body.parent)
    except notion_service.NotionError as e:
        raise _notion_http_error(e)
    db.save_integration(_owner_key(user), "notion", secret_box.seal(token), {**me, "parent": parent})
    return _notion_status(user)


@app.delete("/api/integrations/notion")
async def disconnect_notion(user: dict = Depends(current_user)):
    db.delete_integration(_owner_key(user), "notion")
    return {"connected": False}


def _export_document(job_id: str) -> tuple:
    """(title, blocks) for Notion and Google Docs: notes, moments, tasks, pinned notes."""
    result = _load_result_any(job_id)
    if not result.get("url"):
        result = {**result, "url": (db.get_job(job_id) or {}).get("url") or ""}
    blocks = doc_export.build_document(result, _tasks_if_seeded(job_id), db.list_annotations(job_id))
    return result.get("title") or "Video notes", blocks


@app.post("/api/notion/export/{job_id}", dependencies=JobAccess)
async def export_to_notion(job_id: str, user: dict = Depends(current_user)):
    row = db.get_integration(_owner_key(user), "notion")
    if not row:
        raise HTTPException(400, "Connect Notion first.")
    token = secret_box.unseal(row["secret"])
    if not token:
        raise HTTPException(400, "Connect Notion again: the server's secret key has changed.")
    title, blocks = _export_document(job_id)
    try:
        url = await notion_service.create_page(token, row["meta"]["parent"], title,
                                               doc_export.to_notion_blocks(blocks))
    except notion_service.NotionError as e:
        raise _notion_http_error(e)
    return {"url": url}


@app.get("/api/export/{job_id}/doc", dependencies=JobAccess)
async def export_document_html(job_id: str):
    """The results as one HTML document, for the browser to upload to Google Docs."""
    title, blocks = _export_document(job_id)
    return {"title": title, "html": doc_export.to_html(title, blocks)}


# ─── AI Meeting Coach ─────────────────────────────────────────────

@app.get("/api/coach/{job_id}", dependencies=JobAccess)
async def meeting_coach(job_id: str, regenerate: bool = False):
    """AI coaching tips. They depend only on the analytics, which never change
    after processing, so they are generated once per job."""

    async def produce(result: dict) -> tuple:
        analytics = result.get("analytics", {})
        effectiveness = analytics.get("meeting_effectiveness", {})
        fillers = analytics.get("filler_words", {})
        pace = analytics.get("speaking_pace", {})
        prompt = f"""You are an expert meeting/presentation coach. Based on these analytics, provide 5-7 specific, actionable tips:

Meeting Score: {effectiveness.get('score', 'N/A')}/100 (Grade: {effectiveness.get('grade', 'N/A')})
Filler Words: {fillers.get('total_fillers', 0)} ({fillers.get('filler_rate', 0)}/min)
Speaking Pace: {pace.get('average_wpm', 0)} WPM ({pace.get('pace_label', 'N/A')})
Action Items Found: {len(result.get('actions', []))}
Duration: {result.get('duration', 'N/A')}

Provide coaching tips as a JSON array of objects with "tip" and "category" (communication/structure/engagement/preparation) fields. Return ONLY JSON."""
        parsed = await _llm_json(prompt)
        tips = [
            {"tip": str(t.get("tip", "")).strip(), "category": str(t.get("category", "general") or "general")}
            for t in (parsed if isinstance(parsed, list) else [])
            if isinstance(t, dict) and str(t.get("tip", "")).strip()
        ]
        return {"tips": tips, "grade": effectiveness.get("grade", "N/A")}, bool(tips)

    data, cached = await _cached_ai(job_id, "coach", produce, follows_notes=False, regenerate=regenerate)
    if not data["tips"]:
        raise HTTPException(502, "Could not generate coaching tips right now. Please try again.")
    return {**data, "cached": cached}


# ─── Reading List Generator ───────────────────────────────────────

@app.get("/api/reading-list/{job_id}", dependencies=JobAccess)
async def generate_reading_list(job_id: str, regenerate: bool = False):
    """Further-reading suggestions from the notes, generated once per notes version."""

    async def produce(result: dict) -> tuple:
        notes = doc_export.strip_highlights(result.get("notes", ""))[:3000]
        prompt = f"""Based on these video notes, suggest 8-10 related resources for further learning.
Return ONLY a JSON array with objects having: "title", "author", "type" (book/article/paper/video/course), "url" (Wikipedia or known URL if possible), "relevance" (why this is relevant).

Notes:
{notes}

Return the JSON array:"""
        parsed = await _llm_json(prompt)
        items = [r for r in (parsed if isinstance(parsed, list) else [])
                 if isinstance(r, dict) and str(r.get("title", "")).strip()]
        return items, bool(items)

    items, cached = await _cached_ai(job_id, "reading_list", produce,
                                     follows_notes=True, regenerate=regenerate)
    return {"reading_list": items, "cached": cached}


# ─── Automation Endpoints ─────────────────────────────────────────

@app.post("/api/webhook")
async def receive_webhook(event_type: str = Form("process"), payload: str = Form("{}")):
    """Receive webhooks from Zapier/Make."""
    from services.automation_service import WebhookHandler
    data = json.loads(payload)
    result = await WebhookHandler.handle(event_type, data)
    return result


@app.get("/api/youtube/rss")
async def check_youtube_rss(channel_url: str):
    """Check a YouTube channel for new videos."""
    from services.automation_service import check_youtube_rss
    videos = check_youtube_rss(channel_url)
    return {"videos": videos}


@app.get("/api/compare")
async def compare_meetings(job_a: str, job_b: str, request: Request):
    """Compare two video/meeting results."""
    from services.automation_service import generate_meeting_comparison

    require_job(job_a, request)
    require_job(job_b, request)

    result_a = None
    result_b = None

    for jid, target in [(job_a, "a"), (job_b, "b")]:
        if jid in jobs and jobs[jid].get("result"):
            if target == "a":
                result_a = jobs[jid]["result"]
            else:
                result_b = jobs[jid]["result"]
        else:
            job = db.get_job(jid)
            if not job:
                raise HTTPException(404, f"Job {jid} not found")
            if target == "a":
                result_a = job.get("result_json", {})
            else:
                result_b = job.get("result_json", {})

    comparison = generate_meeting_comparison(result_a, result_b)
    return comparison


# ─── Audit Log ────────────────────────────────────────────────────

@app.get("/api/audit-log", dependencies=[Depends(require_admin)])
async def get_audit_log(limit: int = 100):
    return {"log": auth_service.get_audit_log(limit)}


# ─── Share Links ─────────────────────────────────────────────────

import secrets as _secrets

@app.post("/api/share/{job_id}", dependencies=JobAccess)
async def create_share_link(job_id: str, user: dict = Depends(require_job)):
    """Generate a read-only share token for a job (persisted across restarts)."""
    if job_id not in jobs and not db.get_job(job_id):
        raise HTTPException(404, "Job not found")
    token = _secrets.token_urlsafe(16)
    db.create_share_link(token, job_id, owner_of(user))
    return {"token": token, "job_id": job_id}


@app.get("/api/share/{token}/result")
async def get_shared_result(token: str):
    """Fetch results via share token (read-only, no login)."""
    job_id = db.resolve_share_link(token)
    if not job_id:
        raise HTTPException(404, "Share link not found or expired")
    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Results not found")
        result = job.get("result_json", {})
    # Viewers see the notes as they stand now, not the AI draft they replaced.
    return _client_result(result, shared=True)


# ─── Cached AI outputs ───────────────────────────────────────────
# Quotes, quiz, coach, reading list and mind map each cost an LLM call, and
# the UI asks for them on every visit. Each is generated once and stored on
# the job's result under ai_cache[key]. Outputs built from the notes carry the
# notes_version they came from and are regenerated after an edit.

_ai_locks: dict = {}


async def _llm_json(prompt: str):
    """Run the LLM off the event loop and parse JSON from its reply. None on any failure."""
    from services.llm_processor import _call_llm

    loop = asyncio.get_event_loop()
    try:
        raw = await loop.run_in_executor(None, _call_llm, prompt)
        cleaned = (raw or "").strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0]
        return json.loads(cleaned)
    except Exception as e:
        logger.warning(f"LLM JSON call failed: {e}")
        return None


def _content_version(result: dict) -> int:
    """The notes version that AI outputs follow. Adding or removing a highlight
    makes a new notes_version but keeps this one, so it costs no LLM calls."""
    return int(result.get("notes_content_version", result.get("notes_version", 0)))


def _ai_cache_hit(result: dict, key: str, follows_notes: bool) -> Optional[dict]:
    """The cached entry for key, if it is still valid for these notes."""
    version = _content_version(result) if follows_notes else 0
    entry = (result.get("ai_cache") or {}).get(key)
    if isinstance(entry, dict) and entry.get("version") == version:
        return entry
    return None


async def _cached_ai(job_id: str, key: str, produce, *, follows_notes: bool, regenerate: bool = False) -> tuple:
    """(value, was_cached) for one AI output of a job.

    produce(result) -> (value, cacheable). Failed or empty answers are not
    cacheable, so the next request tries again instead of being stuck.
    """
    def version_of(result: dict) -> int:
        return _content_version(result) if follows_notes else 0

    def hit(result: dict):
        return _ai_cache_hit(result, key, follows_notes)

    if not regenerate:
        entry = hit(_load_result_any(job_id))
        if entry:
            return entry["value"], True

    # One generation at a time per job+output: a double click or two tabs
    # opening together cost one call, and the second waits for the first.
    lock = _ai_locks.setdefault(f"{job_id}:{key}", asyncio.Lock())
    async with lock:
        result = _load_result_any(job_id)
        if not regenerate:
            entry = hit(result)
            if entry:
                return entry["value"], True
        value, cacheable = await produce(result)
        if cacheable:
            # Re-read before writing: the notes may have been edited during the
            # LLM call, and saving the copy from before would undo that edit.
            latest = dict(_load_result_any(job_id))
            if version_of(latest) == version_of(result):
                cache = dict(latest.get("ai_cache") or {})
                cache[key] = {"version": version_of(latest), "value": value, "created_at": time.time()}
                latest["ai_cache"] = cache
                _save_result(job_id, latest)
        return value, False


def _client_result(result: dict, shared: bool = False) -> dict:
    """A result as sent to the browser: without the AI cache (it has its own
    endpoints and can be large), and for share links without the AI draft."""
    hidden = {"ai_cache", "quotes_cache"} | ({"notes_original"} if shared else set())
    return {k: v for k, v in result.items() if k not in hidden}


# ─── Key Quotes ──────────────────────────────────────────────────

@app.get("/api/quotes/{job_id}", dependencies=JobAccess)
async def get_key_quotes(job_id: str, regenerate: bool = False):
    """The video's most impactful quotes. The results page asks for these on
    every load, so they are generated once per notes version."""

    async def produce(result: dict) -> tuple:
        notes = doc_export.strip_highlights(result.get("notes", ""))[:4000]
        timestamps = result.get("timestamps", [])
        ts_context = "\n".join(f"{t.get('time','')} — {t.get('summary','')}" for t in timestamps[:20])
        prompt = f"""Extract the 8 most impactful, memorable, or insightful quotes from this video transcript.
Return ONLY a JSON array of objects with "text" (the quote) and "time" (approximate timestamp or empty string).

Timestamps context:
{ts_context}

Notes:
{notes}

Return JSON array:"""
        parsed = await _llm_json(prompt)
        quotes = [
            {"text": str(q.get("text", "")).strip(), "time": str(q.get("time", "") or "")}
            for q in (parsed if isinstance(parsed, list) else [])
            if isinstance(q, dict) and str(q.get("text", "")).strip()
        ]
        return quotes, bool(quotes)

    quotes, cached = await _cached_ai(job_id, "quotes", produce, follows_notes=True, regenerate=regenerate)
    return {"quotes": quotes, "cached": cached}


# ─── Audio Recap (Neural TTS) ────────────────────────────────────

def _load_result_any(job_id: str) -> dict:
    """Fetch a job's result from memory first, then the database."""
    if job_id in jobs and jobs[job_id].get("result"):
        return jobs[job_id]["result"]
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    result = job.get("result_json", {})
    if isinstance(result, dict) and not result.get("language"):
        result["language"] = job.get("language", "en")
    return result


@app.post("/api/podcast/{job_id}", dependencies=JobAccess)
async def create_audio_recap(job_id: str, regenerate: bool = False):
    """Generate (or reuse) a neural-TTS audio recap of the notes."""
    from services import tts_service

    result = _load_result_any(job_id)
    notes = doc_export.strip_highlights(result.get("notes", ""))  # read aloud: no "==" markers
    if not notes:
        raise HTTPException(400, "No notes available for this job")

    job_dir = settings.jobs_dir / job_id
    try:
        path = await tts_service.generate_audio_recap(
            job_id=job_id,
            title=result.get("title", "Video"),
            notes=notes,
            language=result.get("language", "en"),
            job_dir=job_dir,
            regenerate=regenerate,
        )
    except Exception as e:
        logger.error(f"[{job_id}] Audio recap failed: {e}")
        raise HTTPException(502, "Audio recap generation failed. Check the server's internet connection and try again.")

    return {
        "audio_url": f"/api/podcast/{job_id}/audio",
        "size_kb": path.stat().st_size // 1024,
    }


@app.get("/api/podcast/{job_id}/audio", dependencies=JobAccess)
async def get_audio_recap(job_id: str):
    """Serve the generated recap MP3."""
    from services.tts_service import RECAP_FILENAME
    path = settings.jobs_dir / job_id / RECAP_FILENAME
    if not path.exists():
        raise HTTPException(404, "No audio recap generated yet")
    return FileResponse(str(path), media_type="audio/mpeg", filename=f"recap_{job_id}.mp3")


# ─── Voice Ask (Speech-to-Text) ──────────────────────────────────

@app.post("/api/transcribe-audio")
async def transcribe_audio_snippet(file: UploadFile = File(...)):
    """Transcribe a short voice recording (used by chat voice input)."""
    content = await file.read()
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(413, "Recording too large (max 25MB)")
    if len(content) < 1000:
        raise HTTPException(400, "Recording is empty or too short")

    # Never trust the client filename — write to a random name in the upload dir
    suffix = Path(file.filename or "clip.webm").suffix.lower()
    if suffix not in (".webm", ".ogg", ".wav", ".mp3", ".m4a", ".mp4"):
        suffix = ".webm"
    tmp_path = settings.upload_dir / f"voice_{uuid.uuid4().hex[:12]}{suffix}"
    tmp_path.write_bytes(content)

    try:
        data = await transcription.transcribe(tmp_path)
        return {"text": data["text"], "language": data["language"]}
    except Exception as e:
        logger.error(f"Voice transcription failed: {e}")
        raise HTTPException(500, "Could not transcribe the recording")
    finally:
        tmp_path.unlink(missing_ok=True)


# ─── DB / History Endpoints ──────────────────────────────────────

@app.get("/api/db/jobs")
async def list_all_jobs(limit: int = 50, offset: int = 0, q: Optional[str] = None,
                        user: dict = Depends(current_user)):
    """List the caller's processed jobs for the history dashboard."""
    if q:
        raw = db.search_jobs(q, limit=limit, user_id=owner_of(user))
    else:
        raw = db.get_all_jobs(limit=limit, offset=offset, user_id=owner_of(user))
    # Normalize: DB uses 'id', frontend expects 'job_id'
    result_jobs = []
    for j in raw:
        j_out = dict(j)
        j_out["job_id"] = j_out.get("id", "")
        mem = jobs.get(j_out["job_id"], {})
        if mem.get("url") and not j_out.get("url"):
            j_out["url"] = mem["url"]
        result_jobs.append(j_out)
    return {"jobs": result_jobs, "total": len(result_jobs)}



@app.delete("/api/db/jobs/{job_id}", dependencies=JobAccess)
async def delete_job_endpoint(job_id: str):
    """Delete a job and everything derived from it."""
    await _delete_job_everywhere(job_id)
    return {"deleted": job_id}


# ═══════════════════════════════════════════════════════════════════
#  NEW FEATURES — slides OCR, mind map, highlight reel, languages,
#  global search, playlists, spaced repetition, live transcription,
#  emotion arc.
# ═══════════════════════════════════════════════════════════════════

VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".mpeg", ".mpg")
_GENERATED_VIDEOS = ("highlights.mp4",)


def _video_source_for(job_id: str):
    """Locate a job's source video: a local upload if we kept one, else its URL."""
    job_dir = settings.jobs_dir / job_id
    video_path = None
    if job_dir.exists():
        for candidate in sorted(job_dir.iterdir()):
            if candidate.name in _GENERATED_VIDEOS:
                continue
            if candidate.suffix.lower() in VIDEO_SUFFIXES and candidate.is_file():
                video_path = candidate
                break

    try:
        result = _load_result_any(job_id)
    except Exception:
        result = {}

    if video_path is None:
        stored = (result or {}).get("video_path") or ""
        if stored and Path(stored).exists():
            video_path = Path(stored)

    url = (result or {}).get("url") or jobs.get(job_id, {}).get("url") or ""
    return video_path, url


# ─── Languages ────────────────────────────────────────────────────

@app.get("/api/languages")
async def get_languages():
    """All supported output languages (code, name, native name, flag)."""
    return languages.list_languages()


# ─── Slides OCR (on-screen text / diagrams / code) ────────────────

@app.post("/api/slides/{job_id}", dependencies=JobAccess)
async def extract_slides(job_id: str, max_frames: int = 12, regenerate: bool = False):
    """Read text off the video's slides — the pipeline is otherwise audio-only."""
    from services import ocr_service

    job_dir = settings.jobs_dir / job_id
    if not job_dir.exists():
        raise HTTPException(404, "Job not found")

    video_path, url = _video_source_for(job_id)
    if not video_path and not url:
        raise HTTPException(
            400,
            "No video available for this job. Slide reading needs the original "
            "video — upload the file instead of using captions-only mode.",
        )

    try:
        data = await ocr_service.extract_slides(
            job_id=job_id,
            job_dir=job_dir,
            video_path=video_path,
            url=url or None,
            max_frames=max_frames,
            regenerate=regenerate,
        )
    except Exception as e:
        logger.error(f"[{job_id}] Slide extraction failed: {e}", exc_info=True)
        raise HTTPException(500, f"Slide extraction failed: {e}")

    return data


@app.get("/api/slides/{job_id}/frame/{name}", dependencies=JobAccess)
async def get_slide_frame(job_id: str, name: str):
    """Serve one extracted slide frame."""
    safe = Path(name).name  # never trust a client-supplied path
    path = settings.jobs_dir / job_id / "slides" / safe
    if not path.exists() or path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
        raise HTTPException(404, "Frame not found")
    return FileResponse(str(path), media_type="image/jpeg")


# ─── Mind map ─────────────────────────────────────────────────────

@app.get("/api/mindmap/{job_id}", dependencies=JobAccess)
async def get_mindmap(job_id: str, use_llm: bool = True, regenerate: bool = False):
    """Hierarchical mind map of the video, as an SVG-ready tree + Mermaid text."""
    from services import mindmap_service

    if not use_llm:  # the outline build is local and instant: nothing to cache
        return mindmap_service.build_mindmap_sync(_plain_notes(_load_result_any(job_id)))

    async def produce(result: dict) -> tuple:
        payload = await mindmap_service.build_mindmap(_plain_notes(result), use_llm=True)
        # Only the AI map is cached; caching the fallback outline would stop
        # a later request from ever getting the AI version.
        return payload, payload.get("source") == "llm"

    payload, cached = await _cached_ai(job_id, "mindmap", produce, follows_notes=True, regenerate=regenerate)
    return {**payload, "cached": cached}


# ─── Highlight reel ───────────────────────────────────────────────

@app.post("/api/highlights/{job_id}", dependencies=JobAccess)
async def make_highlights(job_id: str, max_clips: int = 8, clip_len: float = 12.0,
                          regenerate: bool = False):
    """Cut the high-importance moments into a short highlight video."""
    from services import highlight_service

    job_dir = settings.jobs_dir / job_id
    if not job_dir.exists():
        raise HTTPException(404, "Job not found")

    result = _load_result_any(job_id)
    timestamps = result.get("timestamps", [])
    if not timestamps:
        raise HTTPException(400, "No timestamps available to build a reel from")

    video_path, url = _video_source_for(job_id)
    if not video_path and not url:
        raise HTTPException(400, "No video available for this job")

    data = await highlight_service.create_highlight_reel(
        job_id=job_id,
        job_dir=job_dir,
        timestamps=timestamps,
        video_path=video_path,
        url=url or None,
        max_clips=max_clips,
        clip_len=clip_len,
        regenerate=regenerate,
    )
    if data.get("error") and not data.get("video_url"):
        raise HTTPException(500, data["error"])
    return data


@app.get("/api/highlights/{job_id}/video", dependencies=JobAccess)
async def get_highlight_video(job_id: str):
    """Serve the generated highlight reel."""
    path = settings.jobs_dir / job_id / "highlights.mp4"
    if not path.exists():
        raise HTTPException(404, "No highlight reel generated yet")
    return FileResponse(str(path), media_type="video/mp4",
                        filename=f"highlights_{job_id}.mp4")


# ─── Cross-video semantic search ──────────────────────────────────

def _visible_job_ids(user: dict) -> Optional[list]:
    """Job ids the caller may search, or None for "everything" (single-user mode)."""
    if user.get("local"):
        return None
    return db.get_user_job_ids(owner_of(user))


@app.get("/api/search/global")
async def search_global(q: str, limit: int = 10, user: dict = Depends(current_user)):
    """Semantic search across every video the caller has processed."""
    from services import global_search_service

    if not q or not q.strip():
        raise HTTPException(400, "Query is required")
    job_ids = _visible_job_ids(user)
    if job_ids is not None and not job_ids:
        # An empty filter means "no filter" to the search service: never pass one.
        return {"query": q.strip(), "results": [], "count": 0}
    return await global_search_service.search_global(q.strip(), limit=limit, job_ids=job_ids)


@app.post("/api/search/global/backfill", dependencies=[Depends(require_admin)])
async def backfill_global_index():
    """Index pre-existing jobs into the shared library (one-time catch-up)."""
    from services import global_search_service
    return await global_search_service.backfill_all()


@app.get("/api/search/global/stats")
async def global_index_stats(user: dict = Depends(current_user)):
    from services import global_search_service
    return global_search_service.get_global_stats(job_ids=_visible_job_ids(user))


# ─── Playlists / batch processing ─────────────────────────────────

@app.post("/api/playlist/expand")
async def expand_playlist(url: str = Form(...), max_videos: int = Form(20)):
    """Expand a YouTube playlist or channel into its individual videos."""
    from services import playlist_service
    return await playlist_service.expand_playlist(url, max_videos=max_videos)


@app.post("/api/playlist/process")
async def process_playlist(urls: str = Form(...), language: str = Form("en"),
                           note_style: str = Form("standard"),
                           user: dict = Depends(current_user)):
    """Queue a batch of videos. `urls` is a JSON array of video URLs."""
    try:
        url_list = json.loads(urls)
    except Exception:
        raise HTTPException(400, "`urls` must be a JSON array of video URLs")
    if not isinstance(url_list, list) or not url_list:
        raise HTTPException(400, "`urls` must be a non-empty JSON array")
    if len(url_list) > 25:
        raise HTTPException(400, "Batch limited to 25 videos at a time")

    lang = Language.coerce(language)
    started = []
    if not all(isinstance(item, str) and item.strip() for item in url_list):
        raise HTTPException(400, "Every entry in `urls` must be a video URL")
    for item in url_list:
        job_id = str(uuid.uuid4())[:8]
        (settings.jobs_dir / job_id).mkdir(parents=True, exist_ok=True)
        _enqueue(job_id, owner_of(user), lang.value, note_style, item.strip(), url=item.strip())
        started.append({"job_id": job_id, "url": item})

    return {"count": len(started), "jobs": started}


# ─── Spaced repetition (SM-2) ─────────────────────────────────────

@app.post("/api/srs/seed/{job_id}", dependencies=JobAccess)
async def srs_seed(job_id: str, num_cards: int = 15, user: dict = Depends(require_job)):
    """Generate flashcards for a video and add them to the review deck."""
    from services import srs_service

    result = _load_result_any(job_id)
    if not result.get("notes", ""):
        raise HTTPException(400, "No notes available for this job")

    quiz, _ = await _quiz_for(job_id, max(1, min(num_cards, QUIZ_MAX_QUESTIONS)))
    cards = quiz.get("flashcards", [])
    if not cards:
        raise HTTPException(502, "Could not generate flashcards for this video")

    return await srs_service.seed_from_flashcards(
        job_id, result.get("title", "Video"), cards, user_id=owner_of(user)
    )


@app.get("/api/srs/due")
async def srs_due(limit: int = 20, user: dict = Depends(current_user)):
    """Cards that are due for review right now."""
    from services import srs_service
    return srs_service.get_due_cards(limit=limit, user_id=owner_of(user))


@app.post("/api/srs/review/{card_id}")
async def srs_review(card_id: int, quality: int, user: dict = Depends(current_user)):
    """Grade a card 0-5; SM-2 reschedules it."""
    from services import srs_service
    try:
        return srs_service.review_card(card_id, quality, user_id=owner_of(user))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError:
        raise HTTPException(404, "Card not found")


@app.get("/api/srs/stats")
async def srs_stats(user: dict = Depends(current_user)):
    from services import srs_service
    return srs_service.get_stats(user_id=owner_of(user))


# ─── Live transcription (WebSocket) ───────────────────────────────

# session_id -> owner. HTTP middleware does not run for WebSockets, so the
# socket authenticates itself and the finalize/state routes check this map.
_live_owners: dict = {}


def _require_live_session(session_id: str, user: dict) -> None:
    if user.get("local"):
        return
    if session_id not in _live_owners or not security.may_access(user, _live_owners[session_id]):
        raise HTTPException(404, "Live session not found")


@app.websocket("/ws/live/{session_id}")
async def live_transcribe(websocket: WebSocket, session_id: str):
    """Stream mic audio in; get rolling transcript text back."""
    from services import live_service

    user = security.resolve_user(websocket)
    if user is None:
        await websocket.close(code=4401)  # app-defined "unauthorized" close code
        return
    owner = owner_of(user)
    if session_id in _live_owners and not security.may_access(user, _live_owners[session_id]):
        await websocket.close(code=4403)
        return
    _live_owners[session_id] = owner

    await websocket.accept()
    live_service.get_or_create_session(session_id)
    logger.info(f"[live:{session_id}] WebSocket opened")

    try:
        while True:
            message = await websocket.receive()

            if message.get("type") == "websocket.disconnect":
                break

            chunk = message.get("bytes")
            if chunk is None:
                command = (message.get("text") or "").strip()
                if command == "stop":
                    break
                if command == "ping":
                    await websocket.send_json({"type": "pong"})
                continue

            try:
                update = await live_service.handle_chunk(session_id, chunk)
            except Exception as e:
                logger.error(f"[live:{session_id}] chunk failed: {e}")
                await websocket.send_json({"type": "error", "message": str(e)})
                continue

            if update:
                payload = {"type": "partial"}
                payload.update(update)
                await websocket.send_json(payload)

    except WebSocketDisconnect:
        logger.info(f"[live:{session_id}] client disconnected")
    except Exception as e:
        logger.error(f"[live:{session_id}] WebSocket error: {e}")
    finally:
        try:
            state = live_service.session_state(session_id)
            await websocket.send_json({"type": "closed", "state": state})
        except Exception:
            pass


@app.post("/api/live/{session_id}/finalize")
async def finalize_live(session_id: str, language: str = Form("en"),
                        title: str = Form("Live Recording"),
                        note_style: str = Form("standard"),
                        user: dict = Depends(current_user)):
    """Close a live session and run the normal notes pipeline over its transcript."""
    from services import live_service

    _require_live_session(session_id, user)

    job_id = str(uuid.uuid4())[:8]
    job_dir = settings.jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        try:
            data = await live_service.finalize_session(session_id, job_dir)
        except Exception as e:
            logger.error(f"[live:{session_id}] finalize failed: {e}", exc_info=True)
            raise HTTPException(500, f"Could not finalize the recording: {e}")

        text = (data or {}).get("text", "")
        if not text.strip():
            raise HTTPException(400, "Nothing was recorded in this session")

        transcript_path = job_dir / "transcript.json"
        if transcript_path.exists():
            pretranscript = json.loads(transcript_path.read_text())
        else:
            pretranscript = {"text": text, "segments": data.get("segments", [])}
        # On disk, so the queue can run (or rerun) it after a restart.
        (job_dir / "pretranscript.json").write_text(json.dumps(pretranscript, ensure_ascii=False))
    except BaseException:
        shutil.rmtree(job_dir, ignore_errors=True)  # no job will ever own it
        raise

    lang = Language.coerce(language)
    _enqueue(job_id, owner_of(user), lang.value, note_style, title or "Live Recording",
             live_title=title or "Live Recording")

    live_service.close_session(session_id)
    _live_owners.pop(session_id, None)

    return {
        "job_id": job_id,
        "text": text,
        "word_count": data.get("word_count", len(text.split())),
        "duration_s": data.get("duration_s", 0),
    }


@app.get("/api/live/{session_id}/state")
async def live_state(session_id: str, user: dict = Depends(current_user)):
    from services import live_service
    _require_live_session(session_id, user)
    return live_service.session_state(session_id)


# ─── Emotion / engagement arc ─────────────────────────────────────

@app.get("/api/emotion/{job_id}", dependencies=JobAccess)
async def get_emotion_arc(job_id: str, bucket_seconds: float = 60.0):
    """Sentiment + engagement timeline across the video."""
    from services import emotion_service

    transcript_path = settings.jobs_dir / job_id / "transcript.json"
    if not transcript_path.exists():
        raise HTTPException(404, "Transcript data not found for this job")

    segments = json.loads(transcript_path.read_text()).get("segments", [])
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        None, emotion_service.analyze_emotion_arc, segments, bucket_seconds
    )


# ─── Editable notes ───────────────────────────────────────────────

def _save_result(job_id: str, result: dict) -> None:
    """Write a changed result everywhere it is read from: memory, disk, DB."""
    if job_id in jobs and jobs[job_id].get("result") is not None:
        jobs[job_id]["result"] = result
    result_path = settings.jobs_dir / job_id / "result.json"
    if result_path.parent.exists():
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    db.update_job_result(job_id, result)


def _plain_notes(result: dict) -> dict:
    """The result with its notes' highlight markers removed, for code that
    turns note lines into labels (the mind map)."""
    return {**result, "notes": doc_export.strip_highlights(result.get("notes") or "")}


def _set_notes(result: dict, notes: str) -> None:
    """New notes text and version; the content version moves only when more
    than highlights changed."""
    same_words = doc_export.strip_highlights(notes) == doc_export.strip_highlights(result.get("notes", ""))
    content = _content_version(result)
    result["notes_version"] = int(result.get("notes_version", 0)) + 1
    result["notes_content_version"] = content if same_words else result["notes_version"]
    result["notes"] = notes
    result["summary"] = doc_export.strip_highlights(notes)[:500]


def _notes_state(result: dict) -> dict:
    return {
        "notes": result.get("notes", ""),
        "notes_version": int(result.get("notes_version", 0)),
        "edited": "notes_original" in result,
        "notes_edited_at": result.get("notes_edited_at"),
    }


# These handlers never await between reading the version and saving, so two
# requests cannot interleave on the event loop and both pass the check.
@app.put("/api/notes/{job_id}", dependencies=JobAccess)
async def update_notes(job_id: str, body: NotesUpdate):
    """Save the user's edited notes. 409 if another tab saved since base_version."""
    result = dict(_load_result_any(job_id))
    current = int(result.get("notes_version", 0))
    if body.base_version != current:
        raise HTTPException(409, {
            "message": "These notes were changed in another tab or window.",
            **_notes_state(result),
        })
    if "notes_original" not in result:
        result["notes_original"] = result.get("notes", "")  # keep the AI draft for "restore"
    _set_notes(result, body.notes)
    result["notes_edited_at"] = time.time()
    _save_result(job_id, result)
    return _notes_state(result)


@app.post("/api/notes/{job_id}/revert", dependencies=JobAccess)
async def revert_notes(job_id: str):
    """Throw away edits and restore the AI-generated notes."""
    result = dict(_load_result_any(job_id))
    if "notes_original" not in result:
        raise HTTPException(400, "These notes have not been edited")
    _set_notes(result, result.pop("notes_original"))
    result.pop("notes_edited_at", None)
    _save_result(job_id, result)
    return _notes_state(result)


# ─── Annotations: personal notes pinned to a moment ───────────────

@app.get("/api/annotations/{job_id}", dependencies=JobAccess)
async def list_annotations(job_id: str):
    _load_result_any(job_id)  # 404 for unknown jobs, also in single-user mode
    return {"annotations": db.list_annotations(job_id)}


@app.post("/api/annotations/{job_id}", dependencies=JobAccess)
async def add_annotation(job_id: str, body: AnnotationCreate, user: dict = Depends(current_user)):
    _load_result_any(job_id)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Note text is empty")
    return db.add_annotation(job_id, owner_of(user), round(body.seconds, 2), text)


@app.patch("/api/annotations/{job_id}/{ann_id}", dependencies=JobAccess)
async def edit_annotation(job_id: str, ann_id: int, body: AnnotationUpdate):
    text = body.text.strip() if body.text is not None else None
    if text == "":
        raise HTTPException(422, "Note text is empty")
    seconds = round(body.seconds, 2) if body.seconds is not None else None
    updated = db.update_annotation(job_id, ann_id, seconds, text)
    if not updated:
        raise HTTPException(404, "Note not found")
    return updated


@app.delete("/api/annotations/{job_id}/{ann_id}", dependencies=JobAccess)
async def remove_annotation(job_id: str, ann_id: int):
    if not db.delete_annotation(job_id, ann_id):
        raise HTTPException(404, "Note not found")
    return {"ok": True}


# ─── Tasks: action items the user assigns and tracks ──────────────
# A job's AI action items are copied into the tasks table the first time
# its tasks are asked for; from then on the user's edits are the truth.

_TASK_CLEARABLE = ("assignee", "due_date", "seconds")


def _seed_from_result(job_id: str, result: dict) -> None:
    db.seed_tasks(job_id, task_service.tasks_from_actions((result or {}).get("actions")))


def _ensure_tasks(job_id: str) -> None:
    if not db.tasks_seeded(job_id):
        _seed_from_result(job_id, _load_result_any(job_id))


def _tasks_if_seeded(job_id: str) -> Optional[list]:
    """The user's tasks, or None if they never opened them (exports then use the AI list)."""
    return db.list_tasks(job_id) if db.tasks_seeded(job_id) else None


def _task_fields(body, names) -> dict:
    """Column values for the named fields of a TaskCreate/TaskUpdate body."""
    out = {}
    for name in names:
        value = getattr(body, name)
        if isinstance(value, str):
            value = value.strip() or None
        if value is None and name not in _TASK_CLEARABLE:
            raise HTTPException(422, "Task text is empty" if name == "text" else f"{name} cannot be empty")
        if name == "due_date" and value is not None:
            value = value.isoformat()
        elif name == "seconds" and value is not None:
            value = round(value, 2)
        out[name] = value
    return out


@app.get("/api/tasks")
async def list_my_tasks(include_done: bool = False, limit: int = 300,
                        user: dict = Depends(current_user)):
    """Tasks across all of the caller's videos, soonest due first."""
    owner = owner_of(user)
    for job_id, raw in db.get_unseeded_job_results(owner):
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            result = {}  # unreadable result: mark it seeded, do not retry forever
        _seed_from_result(job_id, result if isinstance(result, dict) else {})
    return {"tasks": db.list_user_tasks(owner, include_done, max(1, min(limit, 1000)))}


@app.get("/api/tasks/{job_id}", dependencies=JobAccess)
async def list_job_tasks(job_id: str):
    _ensure_tasks(job_id)
    return {"tasks": db.list_tasks(job_id)}


@app.post("/api/tasks/{job_id}", dependencies=JobAccess)
async def add_task(job_id: str, body: TaskCreate):
    _ensure_tasks(job_id)
    if db.count_tasks(job_id) >= task_service.MAX_TASKS_PER_JOB:
        raise HTTPException(400, f"A video can have at most {task_service.MAX_TASKS_PER_JOB} tasks")
    return db.create_task(job_id, _task_fields(body, TaskCreate.model_fields))


@app.patch("/api/tasks/{job_id}/{task_id}", dependencies=JobAccess)
async def edit_task(job_id: str, task_id: int, body: TaskUpdate):
    changes = _task_fields(body, body.model_fields_set)
    if not changes:
        raise HTTPException(422, "Nothing to change")
    updated = db.update_task(job_id, task_id, changes)
    if not updated:
        raise HTTPException(404, "Task not found")
    return updated


@app.delete("/api/tasks/{job_id}/{task_id}", dependencies=JobAccess)
async def remove_task(job_id: str, task_id: int):
    if not db.delete_task(job_id, task_id):
        raise HTTPException(404, "Task not found")
    return {"ok": True}


@app.get("/api/tasks/{job_id}/export", dependencies=JobAccess)
async def export_tasks(job_id: str, fmt: str = Query("ics", alias="format")):
    """Download tasks as a calendar (.ics, open tasks with a due date) or a CSV."""
    _ensure_tasks(job_id)
    result = _load_result_any(job_id)
    title = result.get("title") or "Video"
    url = result.get("url") or (db.get_job(job_id) or {}).get("url") or ""
    tasks = db.list_tasks(job_id)
    slug = task_service.file_slug(title)
    if fmt == "ics":
        if not task_service.calendar_tasks(tasks):
            raise HTTPException(400, "No open task has a due date yet")
        content = task_service.build_ics(tasks, title, url)
        media, filename = "text/calendar; charset=utf-8", f"{slug}-tasks.ics"
    elif fmt == "csv":
        content = task_service.build_csv(tasks, title, url)
        media, filename = "text/csv; charset=utf-8", f"{slug}-tasks.csv"
    else:
        raise HTTPException(422, "format must be ics or csv")
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ─── Exam mode: graded attempts and weak topics ───────────────────
# The question bank (with answers) lives in the AI cache, which never goes
# to the browser. An attempt stores its own copy of its questions, so
# grading and old results still work after the bank is regenerated.

EXAM_SECONDS_PER_QUESTION = 60
EXAM_GRACE_SECONDS = 15  # network slack before a timed attempt counts as overtime


async def _exam_bank(job_id: str, regenerate: bool = False) -> list:
    """The video's question bank, written once per notes version."""
    async def produce(result: dict) -> tuple:
        notes = doc_export.strip_highlights(result.get("notes") or "")
        if not notes.strip():
            notes = (db.get_job(job_id) or {}).get("transcript", "") or ""
        moments = [m for m in (result.get("timestamps") or []) if isinstance(m, dict)]
        lang = result.get("language", "en")
        lang_inst = ""
        if languages.normalize(lang) != "en":
            lang_inst = "Write ALL questions, options and explanations in %s. %s " % (
                languages.get_name(lang), languages.instruction(lang))
        data = await _llm_json(exam_service.build_prompt(notes, moments, exam_service.BANK_SIZE, lang_inst))
        bank = exam_service.parse_bank(data, moments)
        return bank, len(bank) >= 3  # a reply with almost nothing usable is retried next time

    bank, _ = await _cached_ai(job_id, "exam_bank", produce, follows_notes=True, regenerate=regenerate)
    return bank


def _attempt_summary(a: dict) -> dict:
    out = {k: a[k] for k in ("id", "mode", "total", "correct", "time_limit", "started_at", "submitted_at")}
    out["percent"] = round(100 * a["correct"] / a["total"]) if a["total"] else 0
    out["duration"] = round(a["submitted_at"] - a["started_at"], 1)
    return out


def _attempt_payload(a: dict) -> dict:
    """An attempt in progress: the questions without their answers."""
    return {
        "attempt_id": a["id"], "status": "in_progress", "mode": a["mode"], "total": a["total"],
        "time_limit": a["time_limit"], "started_at": a["started_at"], "server_time": time.time(),
        "questions": [exam_service.public_question(q) for q in a["questions"]],
    }


def _results_payload(a: dict) -> dict:
    graded = exam_service.grade(a["questions"], a["answers"])
    duration = a["submitted_at"] - a["started_at"]
    return {
        "attempt_id": a["id"], "status": "submitted", "mode": a["mode"],
        "total": a["total"], "correct": a["correct"],
        "percent": round(100 * a["correct"] / a["total"]) if a["total"] else 0,
        "time_limit": a["time_limit"], "started_at": a["started_at"], "submitted_at": a["submitted_at"],
        "duration": round(duration, 1),
        "overtime": bool(a["time_limit"]) and duration > a["time_limit"] + EXAM_GRACE_SECONDS,
        "questions": graded,
        "topics": exam_service.topic_breakdown(graded),
    }


def _exam_topics(job_id: str, bank: Optional[list]) -> list:
    """Mastery per topic, each with a moment to rewatch when the bank has one."""
    stats = exam_service.topic_stats(db.exam_answer_rows(job_id))
    moments, in_bank = {}, set()
    for q in bank or []:
        in_bank.add(q["topic"])
        if q.get("seconds") is not None:
            moments[q["topic"]] = min(moments.get(q["topic"], q["seconds"]), q["seconds"])
    for st in stats:
        st["seconds"] = moments.get(st["topic"])
        st["in_bank"] = st["topic"] in in_bank
    return stats


@app.get("/api/exam/{job_id}", dependencies=JobAccess)
async def exam_overview(job_id: str):
    """Topic mastery, past attempts and any unfinished attempt. Never calls the LLM."""
    entry = _ai_cache_hit(_load_result_any(job_id), "exam_bank", follows_notes=True)
    bank = entry["value"] if entry else None
    topics = _exam_topics(job_id, bank)
    weak = exam_service.weak_topics(topics)
    return {
        "topics": topics,
        "attempts": [_attempt_summary(a) for a in db.list_exam_attempts(job_id)],
        "in_progress": db.unfinished_exam_attempt(job_id),
        "bank": None if bank is None else {
            "size": len(bank),
            "weak_questions": sum(1 for q in bank if q["topic"] in weak),
        },
    }


@app.post("/api/exam/{job_id}/start", dependencies=JobAccess)
async def start_exam(job_id: str, body: ExamStart):
    bank = await _exam_bank(job_id, regenerate=body.fresh)
    if not bank:
        raise HTTPException(502, "Could not write exam questions right now. Try again in a moment.")
    weak = None
    if body.mode == "weak":
        weak = exam_service.weak_topics(exam_service.topic_stats(db.exam_answer_rows(job_id)))
        if not weak:
            raise HTTPException(400, "No weak topics yet. Take an exam first.")
    picked = exam_service.select_questions(bank, body.count, db.exam_question_history(job_id), weak)
    if not picked:
        raise HTTPException(400, "The current questions do not cover your weak topics. "
                                 "Take a regular exam with them first.")
    questions = [exam_service.present(q) for q in picked]
    time_limit = len(questions) * EXAM_SECONDS_PER_QUESTION if body.timed else None
    return _attempt_payload(db.create_exam_attempt(job_id, body.mode, questions, time_limit))


@app.get("/api/exam/{job_id}/attempts/{attempt_id}", dependencies=JobAccess)
async def get_exam_attempt(job_id: str, attempt_id: int):
    """Resume an unfinished attempt, or review a finished one."""
    attempt = db.get_exam_attempt(job_id, attempt_id)
    if not attempt:
        raise HTTPException(404, "Exam not found")
    return _results_payload(attempt) if attempt["submitted_at"] else _attempt_payload(attempt)


@app.post("/api/exam/{job_id}/attempts/{attempt_id}/submit", dependencies=JobAccess)
async def submit_exam(job_id: str, attempt_id: int, body: ExamSubmit):
    attempt = db.get_exam_attempt(job_id, attempt_id)
    if not attempt:
        raise HTTPException(404, "Exam not found")
    graded = exam_service.grade(attempt["questions"], body.answers)
    answers = {q["qid"]: q["chosen"] for q in graded if q["chosen"] is not None}
    if db.submit_exam_attempt(job_id, attempt_id, answers, graded) is None:
        raise HTTPException(409, "This exam was already submitted")
    payload = _results_payload(db.get_exam_attempt(job_id, attempt_id))
    entry = _ai_cache_hit(_load_result_any(job_id), "exam_bank", follows_notes=True)
    payload["topic_stats"] = _exam_topics(job_id, entry["value"] if entry else None)
    return payload


@app.get("/api/exam-topics")
async def weak_topics_everywhere(user: dict = Depends(current_user)):
    """Weak topics across all of the caller's videos, weakest first."""
    per_job, titles = {}, {}
    for job_id, title, topic, correct in db.user_exam_answer_rows(owner_of(user)):
        per_job.setdefault(job_id, []).append((topic, correct))
        titles[job_id] = title
    weak = []
    for job_id, rows in per_job.items():
        for st in exam_service.topic_stats(rows):
            if st["level"] == "weak":
                weak.append({**st, "job_id": job_id, "job_title": titles[job_id]})
    weak.sort(key=lambda w: (w["accuracy"], -w["answered"], w["topic"]))
    return {"topics": weak}


# ─── Serve Frontend ───────────────────────────────────────────────
frontend_dir = Path(__file__).parent.parent / "frontend"
if frontend_dir.exists():
    app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="static")

    @app.get("/")
    async def serve_landing():
        lp = frontend_dir / "landing.html"
        return FileResponse(str(lp if lp.exists() else frontend_dir / "index.html"))

    @app.get("/app")
    async def serve_app():
        return FileResponse(str(frontend_dir / "index.html"))

    @app.get("/history")
    async def serve_history():
        return FileResponse(str(frontend_dir / "history.html"))

    @app.get("/share/{token}")
    async def serve_share_page(token: str):
        return FileResponse(str(frontend_dir / "index.html"))

    @app.get("/dashboard")
    async def serve_dashboard():
        return FileResponse(str(frontend_dir / "index.html"))


# ─── Run ──────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8500, reload=True)
