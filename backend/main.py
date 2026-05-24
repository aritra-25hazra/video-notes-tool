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

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from sse_starlette.sse import EventSourceResponse

from config import settings
from models import (
    Language, ProcessingStage, ProcessRequest,
    ProcessingStatus, ChatMessage, ChatResponse,
)
from services import video_service, transcription, llm_processor, rag_service
from services import analytics_service, content_service
import database as db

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

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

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

    lang = Language.HINDI if language == "hi" else Language.ENGLISH

    jobs[job_id] = {
        "status": None,
        "result": None,
        "error": None,
        "language": lang.value,
        "note_style": note_style,
        "url": url,
    }
    update_job(job_id, ProcessingStage.QUEUED)

    # Start background processing
    asyncio.create_task(_process_pipeline(job_id, url, file, lang, job_dir, note_style))

    return {"job_id": job_id, "message": "Processing started"}


@app.get("/api/status/{job_id}")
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


@app.get("/api/status-poll/{job_id}")
async def get_status_poll(job_id: str):
    """Polling endpoint for status (fallback for SSE issues)."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")
    return jobs[job_id].get("status", {})


@app.get("/api/results/{job_id}")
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


@app.post("/api/chat/{job_id}")
async def chat_with_video(job_id: str, message: ChatMessage):
    """RAG-based Q&A over the video content."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")

    if not jobs[job_id].get("result"):
        raise HTTPException(400, "Video hasn't been processed yet")

    # Query RAG index
    relevant_chunks = await rag_service.query_transcript(
        job_id, message.question, n_results=5
    )

    if not relevant_chunks:
        return ChatResponse(
            answer="I couldn't find relevant information in the video for that question.",
            sources=[],
        )

    # Build context from retrieved chunks
    context_parts = []
    sources = []
    for chunk in relevant_chunks:
        context_parts.append(f"[{chunk['time_range']}] {chunk['text']}")
        sources.append({
            "text": chunk["text"][:200],
            "time_range": chunk["time_range"],
        })

    context = "\n\n".join(context_parts)

    # Generate answer using LLM
    answer = await llm_processor.answer_question(
        message.question, context, message.language.value
    )

    return ChatResponse(answer=answer, sources=sources)


@app.get("/api/export/{job_id}")
async def export_markdown(job_id: str):
    """Export results as Markdown."""
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")

    result = jobs[job_id].get("result")
    if not result:
        raise HTTPException(400, "No results available")

    md = _build_markdown_export(result)
    return JSONResponse({"markdown": md, "filename": f"{result['title']}_notes.md"})


# ─── Processing Pipeline ──────────────────────────────────────────

async def _process_pipeline(
    job_id: str,
    url: Optional[str],
    file: Optional[UploadFile],
    language: Language,
    job_dir: Path,
    note_style: str = "standard",
):
    """Main processing pipeline — runs as background task."""
    try:
        audio_path = None
        video_title = "Uploaded Video"

        # Step 1: Get video info + transcript
        transcript_data = None
        IS_CLOUD = bool(os.environ.get("SPACE_ID") or os.environ.get("HF_SPACE_ID"))

        if url:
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

        elif file:
            update_job(job_id, ProcessingStage.DOWNLOADING, "(saving upload)")
            upload_path = job_dir / file.filename
            content = await file.read()
            upload_path.write_bytes(content)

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

        # Step 4: Index for RAG
        update_job(job_id, ProcessingStage.INDEXING_RAG)
        await rag_service.index_transcript(job_id, segments)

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

        # Step 6: Translate if Hindi
        if language == Language.HINDI:
            update_job(job_id, ProcessingStage.TRANSLATING)
            translated = await llm_processor.translate_content(
                {"notes": notes}, "hi"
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
        )

        update_job(job_id, ProcessingStage.COMPLETED)
        logger.info(f"[{job_id}] Pipeline complete: {video_title}")

    except Exception as e:
        logger.error(f"[{job_id}] Pipeline failed: {e}", exc_info=True)
        jobs[job_id]["error"] = str(e)
        update_job(job_id, ProcessingStage.FAILED, str(e))


def _build_markdown_export(result: dict) -> str:
    """Build a Markdown export of the results."""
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

    return md

# ─── History & Dashboard API ──────────────────────────────────────

@app.get("/api/history")
async def get_history(folder: str = "all", limit: int = 50, offset: int = 0):
    """Get all processed videos."""
    return {"jobs": db.get_all_jobs(folder, limit, offset)}


@app.get("/api/history/{job_id}")
async def get_history_job(job_id: str):
    """Get a single historical job with full data."""
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    result = job.get("result_json", {})
    if isinstance(result, dict):
        result["analytics"] = job.get("analytics_json", {})
        result["content_analysis"] = job.get("content_json", {})
    return result


@app.get("/api/search")
async def search_videos(q: str, limit: int = 20):
    """Full-text search across all video transcripts and notes."""
    if not q.strip():
        return {"results": []}
    return {"results": db.search_jobs(q, limit)}


@app.get("/api/tags")
async def get_tags():
    return {"tags": db.get_all_tags()}


@app.post("/api/tags/{job_id}")
async def add_tag(job_id: str, tag: str):
    db.add_tag(job_id, tag)
    return {"ok": True}


@app.delete("/api/tags/{job_id}")
async def remove_tag(job_id: str, tag: str):
    db.remove_tag(job_id, tag)
    return {"ok": True}


@app.get("/api/folders")
async def get_folders():
    return {"folders": db.get_all_folders()}


@app.post("/api/folders/{job_id}")
async def move_job(job_id: str, folder: str):
    db.move_to_folder(job_id, folder)
    return {"ok": True}


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str):
    db.delete_job(job_id)
    if job_id in jobs:
        del jobs[job_id]
    return {"ok": True}


@app.get("/api/stats")
async def get_stats():
    return db.get_stats()


# ─── Phase 4-5: Quiz, Subtitles, Speakers ─────────────────────────

@app.get("/api/quiz/{job_id}")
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


@app.get("/api/quiz/{job_id}/export")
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


@app.get("/api/subtitles/{job_id}")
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


@app.get("/api/speakers/{job_id}")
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

@app.post("/api/auth/register")
async def register(username: str = Form(...), password: str = Form(...), email: str = Form(None)):
    from services import auth_service
    try:
        user = auth_service.register_user(username, password, email)
        auth_service.log_action(user["id"], "register", "user")
        return {"ok": True, "user": user}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/auth/login")
async def login(username: str = Form(...), password: str = Form(...)):
    from services import auth_service
    result = auth_service.login_user(username, password)
    if not result:
        raise HTTPException(401, "Invalid credentials")
    auth_service.log_action(result["user"]["id"], "login", "user")
    return result


@app.get("/api/auth/users")
async def list_users():
    from services import auth_service
    return {"users": auth_service.get_all_users()}


# ─── Export Endpoints ─────────────────────────────────────────────

@app.get("/api/export/pdf/{job_id}")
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


@app.post("/api/export/email/{job_id}")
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


@app.post("/api/export/slack/{job_id}")
async def send_slack(job_id: str, webhook_url: str = Form(...)):
    """Send summary to Slack."""
    from services import export_service

    if job_id in jobs and jobs[job_id].get("result"):
        result = jobs[job_id]["result"]
    else:
        raise HTTPException(404, "Job not found")

    sent = await export_service.send_slack_webhook(webhook_url, result)
    return {"sent": sent}


@app.get("/api/export/followup/{job_id}")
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

@app.get("/api/coach/{job_id}")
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

@app.get("/api/reading-list/{job_id}")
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
async def compare_meetings(job_a: str, job_b: str):
    """Compare two video/meeting results."""
    from services.automation_service import generate_meeting_comparison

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

@app.get("/api/audit-log")
async def get_audit_log(limit: int = 100):
    from services import auth_service
    return {"log": auth_service.get_audit_log(limit)}


# ─── Share Links ─────────────────────────────────────────────────

import secrets as _secrets
_share_tokens: dict[str, str] = {}  # token -> job_id

@app.post("/api/share/{job_id}")
async def create_share_link(job_id: str):
    """Generate a read-only share token for a job."""
    if job_id not in jobs and not db.get_job(job_id):
        raise HTTPException(404, "Job not found")
    token = _secrets.token_urlsafe(16)
    _share_tokens[token] = job_id
    return {"token": token, "job_id": job_id}


@app.get("/api/share/{token}/result")
async def get_shared_result(token: str):
    """Fetch results via share token (read-only)."""
    job_id = _share_tokens.get(token)
    if not job_id:
        raise HTTPException(404, "Share link not found or expired")
    if job_id in jobs and jobs[job_id].get("result"):
        return jobs[job_id]["result"]
    job = db.get_job(job_id)
    if job:
        return job.get("result_json", {})
    raise HTTPException(404, "Results not found")


# ─── Key Quotes ──────────────────────────────────────────────────

@app.get("/api/quotes/{job_id}")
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


# ─── DB / History Endpoints ──────────────────────────────────────

@app.get("/api/db/jobs")
async def list_all_jobs(limit: int = 50, offset: int = 0, q: Optional[str] = None):
    """List all processed jobs for the history dashboard."""
    if q:
        raw = db.search_jobs(q, limit=limit)
    else:
        raw = db.get_all_jobs(limit=limit, offset=offset)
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



@app.delete("/api/db/jobs/{job_id}")
async def delete_job_endpoint(job_id: str):
    """Delete a job from the DB and free memory."""
    db.delete_job(job_id)
    jobs.pop(job_id, None)
    return {"deleted": job_id}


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
