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
_ffmpeg_real = _iio_ffmpeg.get_ffmpeg_exe()
_ffmpeg_bin_dir = pathlib.Path(tempfile.gettempdir()) / "videonotes_ffmpeg_bin"
_ffmpeg_bin_dir.mkdir(exist_ok=True)
_ffmpeg_link = _ffmpeg_bin_dir / "ffmpeg"
if not _ffmpeg_link.exists():
    _ffmpeg_link.symlink_to(_ffmpeg_real)
os.environ["PATH"] = str(_ffmpeg_bin_dir) + os.pathsep + os.environ.get("PATH", "")
# ───────────────────────────────────────────────────────────────────────────

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Optional
import time

from fastapi import (
    Depends, FastAPI, UploadFile, File, Form, HTTPException, Request,
    WebSocket, WebSocketDisconnect,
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
    NotesUpdate, AnnotationCreate, AnnotationUpdate,
)
from services import video_service, transcription, llm_processor, rag_service
from services import analytics_service, content_service
import database as db
import security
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

# ─── Init Database ─────────────────────────────────────────────────
db.init_db()

# ─── In-memory job store ───────────────────────────────────────────
jobs: dict[str, dict] = {}


def require_job(job_id: str, request: Request) -> dict:
    """Dependency for every /{job_id} route: the caller must own the job.

    Someone else's job answers 404, exactly like a missing one, so job ids
    cannot be probed. In single-user mode (AUTH_DISABLED) everything passes
    and the route reports its own 404s.
    """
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
    asyncio.create_task(_retention_engine_loop())

async def _retention_engine_loop():
    """Daily background task to purge expired data."""
    while True:
        try:
            count = db.purge_old_jobs(days=30)
            if count > 0:
                logger.info(f"Purged {count} old jobs for data compliance.")
        except Exception as e:
            logger.error(f"Retention engine error: {e}")
        await asyncio.sleep(86400)  # Run once a day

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

    lang = Language.coerce(language)

    jobs[job_id] = {
        "status": None,
        "result": None,
        "error": None,
        "language": lang.value,
        "note_style": note_style,
        "url": url,
        "user_id": owner_of(user),
    }
    update_job(job_id, ProcessingStage.QUEUED)

    # Start background processing
    asyncio.create_task(_process_pipeline(job_id, url, file, lang, job_dir, note_style))

    return {"job_id": job_id, "message": "Processing started"}


@app.get("/api/status/{job_id}", dependencies=JobAccess)
async def get_status_sse(job_id: str):
    """SSE endpoint for real-time progress updates."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")

    async def event_generator():
        last_stage = None
        while True:
            status = jobs[job_id].get("status", {})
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


@app.get("/api/status-poll/{job_id}", dependencies=JobAccess)
async def get_status_poll(job_id: str):
    """Polling endpoint for status (fallback for SSE issues)."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")
    return jobs[job_id].get("status", {})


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

    return result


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

    md = _build_markdown_export(result, db.list_annotations(job_id))
    return JSONResponse({"markdown": md, "filename": f"{result['title']}_notes.md"})


# ─── Processing Pipeline ──────────────────────────────────────────

async def _process_pipeline(
    job_id: str,
    url: Optional[str],
    file: Optional[UploadFile],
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

        elif file and transcript_data is None:
            update_job(job_id, ProcessingStage.DOWNLOADING, "(saving upload)")
            upload_path = job_dir / Path(file.filename or "upload.mp4").name
            content = await file.read()
            upload_path.write_bytes(content)
            # Keep the source video around — slides OCR and highlight reels need it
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

        update_job(job_id, ProcessingStage.COMPLETED)
        logger.info(f"[{job_id}] Pipeline complete: {video_title}")

    except Exception as e:
        logger.error(f"[{job_id}] Pipeline failed: {e}", exc_info=True)
        jobs[job_id]["error"] = str(e)
        update_job(job_id, ProcessingStage.FAILED, str(e))


def _build_markdown_export(result: dict, annotations: Optional[list] = None) -> str:
    """Build a Markdown export of the results (plus the user's pinned notes)."""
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

    md += "\n---\n\n## ✅ Action Items\n\n"
    for action in result.get("actions", []):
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
    db.delete_job(job_id)
    if job_id in jobs:
        del jobs[job_id]
    return {"ok": True}


@app.get("/api/stats")
async def get_stats(user: dict = Depends(current_user)):
    return db.get_stats(user_id=owner_of(user))


# ─── Phase 4-5: Quiz, Subtitles, Speakers ─────────────────────────

@app.get("/api/quiz/{job_id}", dependencies=JobAccess)
async def generate_quiz(job_id: str, num_questions: int = 10):
    """Generate quiz questions from video content."""
    from services import quiz_service

    if job_id not in jobs or not jobs[job_id].get("result"):
        # Try loading from database
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        transcript = job.get("transcript", "")
        language = job.get("language", "en")
    else:
        result = jobs[job_id]["result"]
        transcript = result.get("notes", "")
        language = result.get("language", "en")

    quiz = await quiz_service.generate_quiz(transcript, num_questions, language)
    return quiz


@app.get("/api/quiz/{job_id}/export", dependencies=JobAccess)
async def export_quiz_anki(job_id: str):
    """Export flashcards as Anki-importable CSV."""
    from services import quiz_service

    quiz = await generate_quiz(job_id, 15)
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
                    for i, w in enumerate(result.get("notes", "").split(". ")[:50])]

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
    response = JSONResponse(result)
    security.set_session_cookie(response, request, result["token"])
    return response


@app.post("/api/auth/logout")
async def logout():
    response = JSONResponse({"ok": True})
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
async def send_email(job_id: str, to_email: str = Form(...)):
    """Send notes via email (requires SMTP config in .env)."""
    from services import export_service

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        result = job.get("result_json", {})

    import os
    sent = await export_service.send_email_summary(
        to_email, result,
        smtp_host=os.getenv("SMTP_HOST"),
        smtp_port=int(os.getenv("SMTP_PORT", "587")),
        smtp_user=os.getenv("SMTP_USER"),
        smtp_pass=os.getenv("SMTP_PASS"),
    )
    return {"sent": sent}


@app.post("/api/export/slack/{job_id}", dependencies=JobAccess)
async def send_slack(job_id: str, webhook_url: str = Form(...)):
    """Send summary to Slack."""
    from services import export_service

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        raise HTTPException(404, "Job not found")

    sent = await export_service.send_slack_webhook(webhook_url, result)
    return {"sent": sent}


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

    email = export_service.generate_follow_up_email(result)
    return {"email_draft": email}


@app.get("/api/integrations/gdrive")
async def gdrive_status():
    from services.export_service import generate_google_drive_stub
    return generate_google_drive_stub()


@app.get("/api/integrations/notion")
async def notion_status():
    from services.export_service import generate_notion_stub
    return generate_notion_stub()


# ─── AI Meeting Coach ─────────────────────────────────────────────

@app.get("/api/coach/{job_id}", dependencies=JobAccess)
async def meeting_coach(job_id: str):
    """Get AI coaching tips for improving meetings."""
    from services.llm_processor import _call_llm

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        result = job.get("result_json", {})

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

    import asyncio
    loop = asyncio.get_event_loop()
    raw = await loop.run_in_executor(None, _call_llm, prompt)

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0]
        tips = json.loads(cleaned)
    except Exception:
        tips = [{"tip": raw[:500], "category": "general"}]

    return {"tips": tips, "grade": effectiveness.get("grade", "N/A")}


# ─── Reading List Generator ───────────────────────────────────────

@app.get("/api/reading-list/{job_id}", dependencies=JobAccess)
async def generate_reading_list(job_id: str):
    """Generate a reading list based on video topics."""
    from services.llm_processor import _call_llm

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        result = job.get("result_json", {})

    notes = result.get("notes", "")[:3000]

    prompt = f"""Based on these video notes, suggest 8-10 related resources for further learning.
Return ONLY a JSON array with objects having: "title", "author", "type" (book/article/paper/video/course), "url" (Wikipedia or known URL if possible), "relevance" (why this is relevant).

Notes:
{notes}

Return the JSON array:"""

    import asyncio
    loop = asyncio.get_event_loop()
    raw = await loop.run_in_executor(None, _call_llm, prompt)

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0]
        resources = json.loads(cleaned)
    except Exception:
        resources = []

    return {"reading_list": resources}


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
    return {k: v for k, v in result.items() if k != "notes_original"}


# ─── Key Quotes ──────────────────────────────────────────────────

@app.get("/api/quotes/{job_id}", dependencies=JobAccess)
async def get_key_quotes(job_id: str):
    """Extract the most impactful quotes from the video."""
    from services.llm_processor import _call_llm

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        job = db.get_job(job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        result = job.get("result_json", {})

    notes = result.get("notes", "")[:4000]
    timestamps = result.get("timestamps", [])
    ts_context = "\n".join(f"{t.get('time','')} — {t.get('summary','')}" for t in timestamps[:20])

    prompt = f"""Extract the 8 most impactful, memorable, or insightful quotes from this video transcript.
Return ONLY a JSON array of objects with "text" (the quote) and "time" (approximate timestamp or empty string).

Timestamps context:
{ts_context}

Notes:
{notes}

Return JSON array:"""

    import asyncio as _asyncio
    loop = _asyncio.get_event_loop()
    raw = await loop.run_in_executor(None, _call_llm, prompt)

    try:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0]
        quotes = json.loads(cleaned)
    except Exception:
        quotes = []

    return {"quotes": quotes}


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
    notes = result.get("notes", "")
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
    """Delete a job from the DB and free memory."""
    db.delete_job(job_id)
    jobs.pop(job_id, None)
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
async def get_mindmap(job_id: str, use_llm: bool = True):
    """Hierarchical mind map of the video, as an SVG-ready tree + Mermaid text."""
    from services import mindmap_service

    result = _load_result_any(job_id)
    try:
        return await mindmap_service.build_mindmap(result, use_llm=use_llm)
    except Exception as e:
        logger.error(f"[{job_id}] Mind map failed: {e}", exc_info=True)
        raise HTTPException(500, f"Mind map generation failed: {e}")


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
    for item in url_list:
        job_id = str(uuid.uuid4())[:8]
        job_dir = settings.jobs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        jobs[job_id] = {
            "status": None, "result": None, "error": None,
            "language": lang.value, "note_style": note_style, "url": item,
            "user_id": owner_of(user),
        }
        update_job(job_id, ProcessingStage.QUEUED)
        asyncio.create_task(
            _process_pipeline(job_id, item, None, lang, job_dir, note_style)
        )
        started.append({"job_id": job_id, "url": item})

    return {"count": len(started), "jobs": started}


# ─── Spaced repetition (SM-2) ─────────────────────────────────────

@app.post("/api/srs/seed/{job_id}", dependencies=JobAccess)
async def srs_seed(job_id: str, num_cards: int = 15, user: dict = Depends(require_job)):
    """Generate flashcards for a video and add them to the review deck."""
    from services import srs_service, quiz_service

    result = _load_result_any(job_id)
    source = result.get("notes", "")
    if not source:
        raise HTTPException(400, "No notes available for this job")

    quiz = await quiz_service.generate_quiz(
        source, num_cards, result.get("language", "en")
    )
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

    lang = Language.coerce(language)
    jobs[job_id] = {
        "status": None, "result": None, "error": None,
        "language": lang.value, "note_style": note_style, "url": "",
        "user_id": owner_of(user),
    }
    update_job(job_id, ProcessingStage.QUEUED)
    asyncio.create_task(_process_pipeline(
        job_id, None, None, lang, job_dir, note_style,
        pretranscript=pretranscript, live_title=title,
    ))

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
    result["notes"] = body.notes
    result["summary"] = body.notes[:500]
    result["notes_version"] = current + 1
    result["notes_edited_at"] = time.time()
    _save_result(job_id, result)
    return _notes_state(result)


@app.post("/api/notes/{job_id}/revert", dependencies=JobAccess)
async def revert_notes(job_id: str):
    """Throw away edits and restore the AI-generated notes."""
    result = dict(_load_result_any(job_id))
    if "notes_original" not in result:
        raise HTTPException(400, "These notes have not been edited")
    result["notes"] = result.pop("notes_original")
    result["summary"] = result["notes"][:500]
    result.pop("notes_edited_at", None)
    result["notes_version"] = int(result.get("notes_version", 0)) + 1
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
