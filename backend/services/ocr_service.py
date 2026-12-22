"""On-screen slide/diagram OCR — extracts visible text from video frames.

The rest of the pipeline is audio-only; this module adds vision. It samples
frames at scene changes (falling back to uniform sampling), runs each frame
through Gemini vision OCR, de-duplicates near-identical slides, and returns a
markdown block that can be appended to the generated notes.

Everything blocking (ffmpeg, yt-dlp, Gemini HTTP calls) is driven from the
event loop via ``asyncio`` subprocesses or ``loop.run_in_executor`` — the public
entry point ``extract_slides()`` is ``async`` and safe to await from FastAPI.
"""
import asyncio
import difflib
import json
import logging
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import settings
from services.transcription import format_timestamp

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Tunables
# ─────────────────────────────────────────────────────────────────────────────

SCENE_THRESHOLD = 0.3        # ffmpeg select='gt(scene,X)' sensitivity
MIN_SCENE_FRAMES = 3         # below this we fall back to uniform sampling
SCENE_OVERSAMPLE = 8         # scene pass grabs max_frames*N candidates, then spreads
SCENE_RAW_FLOOR = 64         # ...but never fewer than this many candidates
SCENE_COVERAGE = 0.8         # a capped scene pass must reach this fraction of the
                             # runtime, else it only saw the opening -> use uniform
FRAME_WIDTH = 1280           # downscale width for OCR (height auto)
JPEG_QUALITY = 3             # ffmpeg -q:v (2 = best, 31 = worst)
DEDUP_RATIO = 0.85           # difflib similarity above which a slide is a dupe
OCR_SLEEP_S = 1.0            # pause between vision calls (free-tier friendly)
MAX_FRAMES_CEILING = 40      # hard cap — max_frames arrives from a query string and
                             # every frame costs one Gemini call
DOWNLOAD_FORMAT = "worstvideo[height>=240]/worst"  # ~240-360p is plenty for OCR

# Model fallback chain — mirrors llm_processor._call_gemini's style. Verified
# against the live API: the *-latest aliases stay valid as dated models retire.
VISION_MODEL_CHAIN = [
    "gemini-flash-lite-latest",
    "gemini-2.5-flash",
    "gemini-flash-latest",
    "gemini-2.0-flash-lite",
]

OCR_PROMPT = (
    "You are an OCR engine for lecture/presentation video frames.\n"
    "Transcribe EVERY piece of visible text in this frame VERBATIM: slide titles, "
    "bullet points, code, formulas, diagram labels, axis labels and captions.\n"
    "Rules:\n"
    "- Preserve the reading order and line breaks. Keep bullets as '- ' lines.\n"
    "- Keep code and math exactly as written; wrap code in a markdown fence.\n"
    "- Do NOT describe the image, do NOT summarise, do NOT add commentary.\n"
    "- Ignore watermarks, webcam overlays, player chrome and subtitle burn-ins.\n"
    "- If the frame has no meaningful text (a talking head, a transition, a blank "
    "or purely decorative frame), reply with the exact token NO_TEXT and nothing else."
)

NO_TEXT_TOKEN = "NO_TEXT"

# Cached across calls: the first model in the chain that actually answered.
_working_model: Optional[str] = None
# Models that returned 404/NOT_FOUND — never retried in this process.
_dead_models = set()

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv")

# Artefacts other parts of the pipeline drop into the *same* job directory.
# Several of them carry a video container extension while holding audio only
# (yt-dlp's `audio.webm`, live_service's `live_audio.webm`) and one is a derived
# video with completely different timestamps (highlight_service's reel).
# Sampling any of them would silently produce wrong slides, so they are skipped.
GENERATED_STEMS = ("audio", "live_audio", "highlights", "session")
GENERATED_PREFIXES = ("highlights.tmp.",)
# Our own low-res download — always the best candidate when it is present.
DOWNLOAD_STEM = "slides_source"


def _is_generated_artifact(name: str) -> bool:
    """True for media another service wrote into the job dir (not the source video)."""
    lowered = name.lower()
    if any(lowered.startswith(prefix) for prefix in GENERATED_PREFIXES):
        return True
    return Path(lowered).stem in GENERATED_STEMS


# ─────────────────────────────────────────────────────────────────────────────
# Binary discovery (same approach as services.video_service)
# ─────────────────────────────────────────────────────────────────────────────

def _find_ytdlp() -> str:
    """Locate the yt-dlp binary — PATH, the interpreter's bin dir, then ~/Library."""
    found = shutil.which("yt-dlp")
    if found:
        return found
    bin_dir = Path(sys.executable).parent
    candidate = bin_dir / "yt-dlp"
    if candidate.exists():
        return str(candidate)
    user_bin = (
        Path.home() / "Library" / "Python"
        / "{}.{}".format(sys.version_info.major, sys.version_info.minor) / "bin" / "yt-dlp"
    )
    if user_bin.exists():
        return str(user_bin)
    return "yt-dlp"


def _find_ffmpeg() -> str:
    """ffmpeg is on PATH (main.py symlinks the imageio binary); fall back to imageio."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


YTDLP_PATH = _find_ytdlp()
FFMPEG_PATH = _find_ffmpeg()


class _Result(object):
    """Tiny stand-in for subprocess.CompletedProcess."""
    returncode = -1
    stdout = ""
    stderr = ""


async def _run_command(cmd: List[str], timeout: float = 900.0) -> _Result:
    """Run a command asynchronously; never raises for a non-zero exit."""
    result = _Result()
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as e:
        result.stderr = "binary not found: {}".format(e)
        return result
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            process.kill()
            # Reap it — an unwaited child leaves a zombie and asyncio complains
            # about the abandoned transport for the rest of the process' life.
            await process.wait()
        except Exception:
            pass
        result.stderr = "command timed out after {}s".format(timeout)
        return result
    result.returncode = process.returncode
    result.stdout = stdout.decode("utf-8", errors="replace")
    result.stderr = stderr.decode("utf-8", errors="replace")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Video acquisition
# ─────────────────────────────────────────────────────────────────────────────

def _discover_local_video(job_dir: Path) -> Optional[Path]:
    """Find the *source* video already sitting in the job directory.

    Skips the media other services generate into the same directory — the
    extracted `audio.*`, the live-session recording and the highlight reel —
    because those are either audio-only (zero frames) or carry timestamps that
    do not line up with the transcript. Our own `slides_source.*` download wins
    when it is present; otherwise the first real upload in name order.
    """
    candidates: List[Path] = []
    try:
        for child in sorted(job_dir.iterdir()):
            if not child.is_file() or child.suffix.lower() not in VIDEO_EXTS:
                continue
            if _is_generated_artifact(child.name):
                continue
            try:
                if child.stat().st_size <= 1024:
                    continue
            except OSError:
                continue
            candidates.append(child)
    except Exception:
        return None

    for child in candidates:
        if child.stem.lower() == DOWNLOAD_STEM:
            return child
    return candidates[0] if candidates else None


async def _download_low_res(url: str, job_dir: Path) -> Optional[Path]:
    """Download a low-resolution copy of the video with yt-dlp (~240-360p)."""
    job_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(job_dir / "slides_source.%(ext)s")

    cmd = [
        YTDLP_PATH,
        "--rm-cache-dir",
        "--extractor-args", "youtube:player_client=android,ios,tv;player_skip=web,mweb",
        "--ffmpeg-location", FFMPEG_PATH,
        "--format", DOWNLOAD_FORMAT,
        "--output", out_tmpl,
        "--no-playlist",
        "--no-check-certificates",
        "--legacy-server-connect",
        "--force-ipv4",
        "--geo-bypass",
        "--no-warnings",
        "--quiet",
        url,
    ]

    logger.info("OCR: downloading low-res video for slide extraction: %s", url)
    proc = await _run_command(cmd, timeout=900.0)
    if proc.returncode != 0:
        logger.warning("OCR: yt-dlp low-res download failed: %s", (proc.stderr or "").strip()[:300])
        return None

    for candidate in sorted(job_dir.glob("slides_source.*")):
        if candidate.is_file() and candidate.stat().st_size > 1024:
            return candidate
    logger.warning("OCR: yt-dlp reported success but no file was produced")
    return None


async def _probe_duration(video_path: Path) -> float:
    """Read the media duration by parsing ``ffmpeg -i`` stderr (no ffprobe needed)."""
    proc = await _run_command([FFMPEG_PATH, "-hide_banner", "-i", str(video_path)], timeout=120.0)
    blob = (proc.stderr or "") + (proc.stdout or "")
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", blob)
    if not match:
        return 0.0
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


# ─────────────────────────────────────────────────────────────────────────────
# Frame sampling
# ─────────────────────────────────────────────────────────────────────────────

def _clear_frames(slides_dir: Path) -> None:
    for old in slides_dir.glob("slide_*.jpg"):
        try:
            old.unlink()
        except OSError:
            pass


def _clear_raw(raw_dir: Path) -> None:
    """Remove the scene-detection scratch directory."""
    try:
        shutil.rmtree(str(raw_dir))
    except OSError:
        pass


def _promote_raw_frames(chosen: List[Path], slides_dir: Path) -> List[Path]:
    """Move the picked scratch frames into ``slides_dir`` as slide_NN.jpg."""
    promoted: List[Path] = []
    for i, src in enumerate(chosen):
        dest = slides_dir / "slide_{:02d}.jpg".format(i + 1)
        try:
            if dest.exists():
                dest.unlink()
            shutil.move(str(src), str(dest))
            promoted.append(dest)
        except OSError as exc:
            logger.warning("OCR: could not place frame %s: %s", src.name, exc)
    return promoted


def _spread_indices(total: int, wanted: int) -> List[int]:
    """Pick ``wanted`` indices spread evenly over ``range(total)``, ends included."""
    if total <= wanted:
        return list(range(total))
    if wanted <= 1:
        return [0] if total else []
    step = (total - 1) / float(wanted - 1)
    picked: List[int] = []
    for i in range(wanted):
        idx = int(round(i * step))
        if idx >= total:
            idx = total - 1
        if idx not in picked:
            picked.append(idx)
    return picked


def _parse_pts_times(stderr: str) -> List[float]:
    """Pull the per-frame presentation timestamps out of ffmpeg's showinfo lines."""
    times = []
    for raw in re.findall(r"pts_time:\s*([0-9.]+)", stderr or ""):
        try:
            times.append(float(raw))
        except ValueError:
            continue
    return times


async def _sample_frames(
    video_path: Path, slides_dir: Path, max_frames: int
) -> Tuple[List[Path], List[float], str]:
    """Extract up to ``max_frames`` frames.

    Tries scene-change detection first; if that yields fewer than
    ``MIN_SCENE_FRAMES`` frames — or only covered the opening of a long video
    because it hit its candidate cap — it falls back to uniform sampling
    derived from the clip duration.

    Returns (frame paths, timestamps in seconds, sampling mode).
    """
    slides_dir.mkdir(parents=True, exist_ok=True)
    out_tmpl = str(slides_dir / "slide_%02d.jpg")
    duration = await _probe_duration(video_path)

    # ── Pass 1: scene-change detection (frame 0 is always kept — scene score is
    #            undefined for the very first frame, so the opening slide would
    #            otherwise be lost).
    #
    #    The candidates go to a scratch directory and are then spread evenly
    #    across the whole timeline. Writing straight to `max_frames` images
    #    would keep only the FIRST max_frames scene changes, which on any real
    #    lecture means every slide comes from the opening minutes.
    _clear_frames(slides_dir)
    raw_dir = slides_dir / "_raw"
    _clear_raw(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_cap = max(max_frames * SCENE_OVERSAMPLE, SCENE_RAW_FLOOR)

    scene_vf = (
        "select='eq(n\\,0)+gt(scene\\,{thr})',showinfo,scale={w}:-1"
    ).format(thr=SCENE_THRESHOLD, w=FRAME_WIDTH)
    cmd = [
        FFMPEG_PATH, "-hide_banner", "-loglevel", "info",
        "-i", str(video_path),
        "-vf", scene_vf,
        "-vsync", "vfr",
        "-frames:v", str(raw_cap),
        "-q:v", str(JPEG_QUALITY),
        "-y", str(raw_dir / "raw_%04d.jpg"),
    ]
    proc = await _run_command(cmd, timeout=900.0)
    raw_frames = sorted(raw_dir.glob("raw_*.jpg"))
    if proc.returncode != 0 and not raw_frames:
        logger.warning("OCR: scene-detect pass failed: %s", (proc.stderr or "").strip()[-300:])

    raw_times = _align_times(_parse_pts_times(proc.stderr), len(raw_frames), fallback_step=0.0)

    # A capped run stopped decoding early: anything past the cap was never seen.
    truncated = (
        len(raw_frames) >= raw_cap
        and duration > 0
        and (not raw_times or raw_times[-1] < duration * SCENE_COVERAGE)
    )
    if truncated:
        logger.info(
            "OCR: scene pass hit its %d-frame cap at %.0fs of %.0fs — using uniform sampling instead",
            raw_cap, raw_times[-1] if raw_times else 0.0, duration,
        )

    if len(raw_frames) >= MIN_SCENE_FRAMES and not truncated:
        picked = _spread_indices(len(raw_frames), max_frames)
        frames = _promote_raw_frames([raw_frames[i] for i in picked], slides_dir)
        times = [raw_times[i] for i in picked][:len(frames)]
        _clear_raw(raw_dir)
        if frames:
            return frames, _align_times(times, len(frames), fallback_step=0.0), "scene"

    _clear_raw(raw_dir)

    # ── Pass 2: uniform sampling — one frame every N seconds.
    step = duration / float(max_frames) if duration > 0 else 10.0
    if step < 1.0:
        step = 1.0
    logger.info(
        "OCR: %d scene candidates unusable, falling back to uniform sampling every %.1fs (duration=%.1fs)",
        len(raw_frames), step, duration,
    )

    _clear_frames(slides_dir)
    uniform_vf = "fps=1/{step:.6f},showinfo,scale={w}:-1".format(step=step, w=FRAME_WIDTH)
    cmd = [
        FFMPEG_PATH, "-hide_banner", "-loglevel", "info",
        "-i", str(video_path),
        "-vf", uniform_vf,
        "-frames:v", str(max_frames),
        "-q:v", str(JPEG_QUALITY),
        "-y", out_tmpl,
    ]
    proc = await _run_command(cmd, timeout=900.0)
    frames = sorted(slides_dir.glob("slide_*.jpg"))
    if not frames:
        logger.warning("OCR: uniform sampling produced no frames: %s", (proc.stderr or "").strip()[-300:])
        return [], [], "none"

    times = _parse_pts_times(proc.stderr)
    times = _align_times(times, len(frames), fallback_step=step)
    return frames, times, "uniform"


def _align_times(times: List[float], count: int, fallback_step: float) -> List[float]:
    """Pad/trim the showinfo timestamps so there is exactly one per written frame."""
    aligned = list(times[:count])
    while len(aligned) < count:
        idx = len(aligned)
        if fallback_step > 0:
            aligned.append(idx * fallback_step)
        elif aligned:
            aligned.append(aligned[-1])
        else:
            aligned.append(0.0)
    return aligned


# ─────────────────────────────────────────────────────────────────────────────
# Gemini vision OCR
# ─────────────────────────────────────────────────────────────────────────────

def _ocr_frame_sync(image_bytes: bytes) -> str:
    """Blocking single-frame OCR. Walks the model chain; returns "" on failure."""
    global _working_model

    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        logger.warning("OCR: no Gemini API key configured — skipping vision OCR")
        return ""

    try:
        from google import genai
        from google.genai import types
    except Exception as e:  # pragma: no cover — SDK is a hard dependency of the project
        logger.warning("OCR: google-genai SDK unavailable: %s", e)
        return ""

    try:
        client = genai.Client(api_key=settings.gemini_api_key)
    except Exception as e:
        logger.warning("OCR: could not build Gemini client: %s", e)
        return ""

    chain = list(VISION_MODEL_CHAIN)
    if _working_model and _working_model in chain:
        chain.remove(_working_model)
        chain.insert(0, _working_model)

    for model_name in chain:
        if model_name in _dead_models:
            continue
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                    OCR_PROMPT,
                ],
            )
            _working_model = model_name
            return (response.text or "").strip()
        except Exception as e:
            err = str(e)
            if "404" in err or "NOT_FOUND" in err:
                logger.info("OCR: model %s is retired, dropping it from the chain", model_name)
                _dead_models.add(model_name)
                continue
            if "429" in err or "RESOURCE_EXHAUSTED" in err:
                logger.warning("OCR: model %s rate limited, trying next model", model_name)
                time.sleep(2)
                continue
            logger.warning("OCR: model %s failed: %s", model_name, err[:200])
            continue

    logger.warning("OCR: every vision model in the chain failed for this frame")
    return ""


async def _ocr_frames(frames: List[Path]) -> List[str]:
    """OCR every frame in order. One bad frame never kills the batch."""
    loop = asyncio.get_event_loop()
    texts = []
    for i, frame in enumerate(frames):
        text = ""
        try:
            data = frame.read_bytes()
            text = await loop.run_in_executor(None, _ocr_frame_sync, data)
        except Exception as e:
            logger.warning("OCR: frame %s failed: %s", frame.name, e)
            text = ""
        texts.append(_clean_ocr_text(text))
        if i < len(frames) - 1 and OCR_SLEEP_S > 0:
            await asyncio.sleep(OCR_SLEEP_S)
    return texts


def _clean_ocr_text(text: str) -> str:
    """Normalise the model's answer; NO_TEXT (and near-misses) collapse to ""."""
    if not text:
        return ""
    cleaned = text.strip()
    # Strip an outer markdown fence the model sometimes wraps the whole answer in.
    if cleaned.startswith("```") and cleaned.rstrip().endswith("```") and cleaned.count("```") == 2:
        body = cleaned.split("\n", 1)[1] if "\n" in cleaned else ""
        cleaned = body.rsplit("```", 1)[0].strip()
    if not cleaned:
        return ""
    # NO_TEXT, "no text", "**NO_TEXT**", "`no-text.`" … all mean "nothing here".
    probe = re.sub(r"[^A-Za-z]", "", cleaned).upper()
    if probe == NO_TEXT_TOKEN.replace("_", ""):
        return ""
    if len(cleaned) < 3:
        return ""
    return cleaned


# ─────────────────────────────────────────────────────────────────────────────
# De-duplication + merged markdown
# ─────────────────────────────────────────────────────────────────────────────

def _normalize(text: str) -> str:
    """Lowercase, drop punctuation, collapse whitespace — for similarity only.

    Script-agnostic on purpose: an earlier Latin+Devanagari-only character class
    normalised Tamil/Chinese/Arabic/Korean slides down to the empty string, which
    made ``_mark_duplicates`` flag every one of them as a duplicate and left
    ``merged_text`` empty for those languages.
    """
    kept = [ch.lower() if ch.isalnum() else " " for ch in text]
    return re.sub(r"\s+", " ", "".join(kept)).strip()


def _mark_duplicates(slides: List[Dict[str, Any]]) -> None:
    """Flag near-identical consecutive slides in place (never deletes them)."""
    last_kept = ""
    for slide in slides:
        text = slide.get("text") or ""
        if not text:
            slide["is_duplicate"] = True   # empty frames are excluded from merged_text
            continue
        norm = _normalize(text)
        if not norm:
            slide["is_duplicate"] = True
            continue
        if last_kept and difflib.SequenceMatcher(None, last_kept, norm).ratio() >= DEDUP_RATIO:
            slide["is_duplicate"] = True
            continue
        slide["is_duplicate"] = False
        last_kept = norm


def _build_merged_text(slides: List[Dict[str, Any]]) -> str:
    """Markdown block of the unique slides, ready to append to the notes."""
    kept = [s for s in slides if not s.get("is_duplicate") and (s.get("text") or "").strip()]
    if not kept:
        return ""
    lines = ["## On-Screen Slides", ""]
    for slide in kept:
        lines.append("### [{}] Slide {}".format(slide["time"], slide["index"]))
        lines.append("")
        lines.append(slide["text"].strip())
        lines.append("")
    return "\n".join(lines).strip()


def _empty_payload(source: str) -> Dict[str, Any]:
    return {"slides": [], "count": 0, "merged_text": "", "source": source}


# One extraction at a time per job — two concurrent POSTs would otherwise write
# into the same slides/ directory and hand each other half a run's frames.
_job_locks: Dict[str, "asyncio.Lock"] = {}


def _lock_for(job_id: str) -> "asyncio.Lock":
    lock = _job_locks.get(job_id)
    if lock is None:
        lock = asyncio.Lock()
        _job_locks[job_id] = lock
    return lock


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

async def extract_slides(
    job_id: str,
    job_dir: Path,
    video_path: Optional[Path] = None,
    url: Optional[str] = None,
    max_frames: int = 12,
    regenerate: bool = False,
) -> Dict[str, Any]:
    """Extract on-screen slide/diagram text from a video.

    ASYNC — all blocking work (ffmpeg, yt-dlp, Gemini HTTP) runs through
    asyncio subprocesses or ``loop.run_in_executor``. Await it directly from a
    FastAPI endpoint.

    Args:
        job_id: Job identifier — used to build each frame's ``frame_url``.
        job_dir: The job's directory. Frames land in ``<job_dir>/slides/`` and
            the payload is cached at ``<job_dir>/slides/slides.json``.
        video_path: An already-available video file. Used when it exists.
        url: Source URL — a low-res copy (~240-360p) is fetched with yt-dlp when
            no local video file is available.
        max_frames: Hard cap on sampled frames (default 12).
        regenerate: Ignore the cache and re-run the whole pipeline.

    Returns:
        ``{"slides": [{"index", "time", "seconds", "text", "frame_url",
        "is_duplicate"}], "count": int, "merged_text": str, "source": str}``

        Never raises for expected failures (no video, yt-dlp blocked, ffmpeg
        error, quota exhausted) — it returns an empty payload whose ``source``
        explains why. Frames whose OCR came back NO_TEXT are kept in the list
        with ``text == ""`` and ``is_duplicate == True`` so the thumbnail stays
        reachable while the frame is excluded from ``merged_text``.
    """
    async with _lock_for(job_id):
        return await _extract_slides_impl(
            job_id, Path(job_dir), video_path, url, max_frames, regenerate
        )


async def _extract_slides_impl(
    job_id: str,
    job_dir: Path,
    video_path: Optional[Path],
    url: Optional[str],
    max_frames: int,
    regenerate: bool,
) -> Dict[str, Any]:
    """Body of :func:`extract_slides`, always run under that job's lock."""
    slides_dir = job_dir / "slides"
    cache_path = slides_dir / "slides.json"

    # ── Cache ────────────────────────────────────────────────────────────────
    if not regenerate and cache_path.exists():
        try:
            with open(cache_path, "r", encoding="utf-8") as fh:
                cached = json.load(fh)
            if isinstance(cached, dict) and "slides" in cached:
                logger.info("OCR: serving cached slides for job %s", job_id)
                return cached
        except Exception as e:
            logger.warning("OCR: cache unreadable (%s), regenerating", e)

    # ── Resolve a video file ─────────────────────────────────────────────────
    source = ""
    resolved: Optional[Path] = None

    if video_path:
        candidate = Path(video_path)
        if candidate.exists() and candidate.is_file():
            resolved = candidate
            source = "file:{}".format(candidate.name)
        else:
            logger.warning("OCR: video_path %s does not exist", candidate)

    if resolved is None:
        local = _discover_local_video(job_dir)
        if local is not None:
            resolved = local
            source = "file:{}".format(local.name)

    if resolved is None and url:
        try:
            downloaded = await _download_low_res(url, job_dir)
        except Exception as e:
            logger.warning("OCR: low-res download raised: %s", e)
            downloaded = None
        if downloaded is not None:
            resolved = downloaded
            source = "download:{}".format(downloaded.name)
        else:
            return _empty_payload(
                "unavailable: could not download the video (yt-dlp failed or the "
                "host blocked the request) — upload the file to enable slide OCR"
            )

    if resolved is None:
        return _empty_payload(
            "unavailable: no video available for this job — pass video_path or url"
        )

    # ── Sample frames ────────────────────────────────────────────────────────
    try:
        wanted = int(max_frames)
    except (TypeError, ValueError):
        wanted = 12
    wanted = min(MAX_FRAMES_CEILING, max(1, wanted))

    try:
        frames, times, mode = await _sample_frames(resolved, slides_dir, wanted)
    except Exception as e:
        logger.warning("OCR: frame sampling failed: %s", e)
        return _empty_payload("unavailable: frame extraction failed ({})".format(e))

    if not frames:
        return _empty_payload("unavailable: no frames could be extracted from the video")

    # ── OCR ──────────────────────────────────────────────────────────────────
    texts = await _ocr_frames(frames)

    slides: List[Dict[str, Any]] = []
    for i, frame in enumerate(frames):
        seconds = float(times[i]) if i < len(times) else 0.0
        slides.append({
            "index": i + 1,
            "time": format_timestamp(seconds),
            "seconds": round(seconds, 2),
            "text": texts[i] if i < len(texts) else "",
            "frame_url": "/api/slides/{}/frame/{}".format(job_id, frame.name),
            "is_duplicate": False,
        })

    _mark_duplicates(slides)
    merged_text = _build_merged_text(slides)

    unique = sum(1 for s in slides if not s["is_duplicate"])
    payload = {
        "slides": slides,
        "count": len(slides),
        "merged_text": merged_text,
        "source": "{} ({} sampling, {}/{} unique)".format(source, mode, unique, len(slides)),
    }

    # ── Cache ────────────────────────────────────────────────────────────────
    try:
        slides_dir.mkdir(parents=True, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("OCR: could not write slides cache: %s", e)

    logger.info(
        "OCR: job %s — %d frames, %d unique slides, %d chars of merged text",
        job_id, len(slides), unique, len(merged_text),
    )
    return payload


def get_cached_slides(job_dir: Path) -> Optional[Dict[str, Any]]:
    """SYNC — return the cached payload for a job, or None. Cheap, no I/O beyond one read."""
    cache_path = Path(job_dir) / "slides" / "slides.json"
    if not cache_path.exists():
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.warning("OCR: could not read cached slides: %s", e)
        return None


def resolve_frame_path(job_dir: Path, name: str) -> Optional[Path]:
    """SYNC — safely map a frame name to a file inside ``<job_dir>/slides/``.

    Guards against path traversal; returns None if the name is not a real frame.
    """
    safe = os.path.basename(str(name))
    if not re.match(r"^slide_\d+\.jpg\Z", safe):
        return None
    candidate = Path(job_dir) / "slides" / safe
    try:
        if candidate.is_file():
            return candidate
    except OSError:
        pass
    return None
