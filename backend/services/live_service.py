"""Live streaming transcription for an in-progress lecture/meeting.

Turns a browser ``MediaRecorder`` stream (fed in over a WebSocket) into rolling
partial transcripts while the audio is still being spoken, then produces a
normal ``transcript.json`` so the existing notes pipeline can run over it
unchanged.

THE CRUX — a MediaRecorder chunk is NOT a file
──────────────────────────────────────────────
``MediaRecorder.start(timeslice)`` emits WEBM/Opus *fragments*, not documents.
Only the FIRST blob carries the EBML header (EBML / Segment / Tracks /
CodecPrivate); every later blob is a bare SimpleBlock cluster. Handing chunk #7
to ffmpeg or Whisper on its own fails ("EBML header parsing failed") — later
chunks are simply not independently decodable.

So this module never decodes a chunk. It appends every chunk to one cumulative
per-session ``bytearray`` and mirrors that buffer into a single ``session.webm``
on disk. Every flush transcribes THAT file — a real, header-carrying container —
and keeps only the text after the previously transcribed cutoff. Because each
flush re-reads cumulative audio rather than a chunk, dropping an overlapping
flush is harmless: the next flush covers exactly the same audio again. That is
why one ``asyncio.Lock`` per session plus "skip if locked" is a correct policy.

Three practical consequences are handled explicitly:

* **Cost must not grow with session length.** The disk mirror is written by
  appending only the not-yet-written tail (never rewriting tens of MB every few
  seconds), and ffmpeg decodes only ``[cutoff - CONTEXT_OVERLAP_S, end]`` using
  input-side ``-ss``, which was measured accurate to ~10 ms even on cue-less
  MediaRecorder webm.
* **The tail of the file is always a half-written cluster.** ffmpeg logs
  "File ended prematurely" / "Error parsing Opus packet header" and still exits
  0 having decoded everything before the cut, so noisy stderr is never treated
  as failure; only a missing/empty output file is.
* **Whisper's view of a partial window is unreliable at its edges.** The last
  segment is usually clipped mid-word, so a partial flush holds it back and the
  next flush re-emits it complete; and Whisper can return timestamps *past* the
  end of the audio it was handed, so every segment is clamped to the decoded
  window before it can drag the cutoff past the buffer and starve every later
  flush.

Blocking work: every ffmpeg run is an asyncio subprocess, Whisper goes through
``transcription.transcribe`` (which already uses ``run_in_executor``), and file
IO is pushed to the default executor. ``get_or_create_session``,
``close_session`` and ``session_state`` are cheap sync functions and safe to
call from a request handler.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import re
import shutil
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import settings
from services import transcription

logger = logging.getLogger(__name__)

# ─── Tuning ─────────────────────────────────────────────────────────────────
MIN_FLUSH_SECONDS = 6.0        # don't re-transcribe more often than this
CONTEXT_OVERLAP_S = 3.0        # audio re-fed before the cutoff, for context
MAX_WINDOW_SECONDS = 45.0      # hard cap on how much audio one flush decodes
MIN_DECODE_SECONDS = 12.0      # widen a short window backwards; Whisper needs context
MIN_WINDOW_SECONDS = 1.0       # below this Whisper has nothing useful to do
TAIL_GUARD_SECONDS = 1.0       # a segment ending this close to the cut is held back
CUTOFF_TOLERANCE_S = 0.25      # re-transcription jitter around the cutoff
EPSILON_S = 0.05               # below this a segment covers no real audio

MAX_SESSION_SECONDS = 90 * 60          # 90 minutes of wall clock
MAX_BUFFER_BYTES = 200 * 1024 * 1024   # 200 MB of raw container bytes
IDLE_EXPIRY_SECONDS = 2 * 3600         # abandoned sessions are swept on next use
FFMPEG_TIMEOUT_S = 300.0

SAMPLE_RATE = 16000
AUDIO_FILENAME = "session.webm"        # extension is cosmetic; ffmpeg probes content
FINAL_AUDIO_NAME = "live_audio.webm"   # copied into the job dir on finalize

# ffmpeg: main.py symlinks imageio's binary onto PATH as plain "ffmpeg";
# fall back to the bundled path when this module is used outside that setup.
def _resolve_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # pragma: no cover - imageio_ffmpeg is a hard dep of the app
        return "ffmpeg"


FFMPEG_PATH = _resolve_ffmpeg()

_LIVE_ROOT = settings.data_dir / "live"


# ─── Session object ─────────────────────────────────────────────────────────
class LiveSession:
    """One in-progress recording: cumulative buffer, committed text, timing.

    Never instantiate directly — use :func:`get_or_create_session` so the
    module-level registry and the temp directory stay in sync.
    """

    def __init__(self, session_id: str):
        self.session_id: str = session_id
        self.dir: Path = _LIVE_ROOT / _safe_id(session_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.audio_path: Path = self.dir / AUDIO_FILENAME
        # A stale file from a crashed run with the same id would corrupt the
        # new stream (two EBML headers), so always start clean.
        with contextlib.suppress(Exception):
            if self.audio_path.exists():
                self.audio_path.unlink()

        self.buffer: bytearray = bytearray()   # every chunk, in arrival order
        self.flushed_bytes: int = 0            # how much of it is already on disk
        self.chunk_count: int = 0

        self.segments: List[Dict[str, Any]] = []   # committed, absolute times
        self.committed_text: str = ""
        self.cutoff_s: float = 0.0             # audio time already turned into text
        self.audio_s: float = 0.0              # decoded length of the buffer
        self.language: str = ""

        now = time.monotonic()
        self.started_at: float = now
        self.started_wall: float = time.time()
        self.last_activity: float = now
        self.last_flush_at: float = now

        self.finalized: bool = False
        self.error: Optional[str] = None
        self.error_code: Optional[str] = None
        self._lock: Optional[asyncio.Lock] = None

    # asyncio.Lock() on 3.9 binds to the running loop, so build it lazily from
    # inside a coroutine rather than in __init__ (which may be called sync).
    def lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def elapsed_s(self) -> float:
        return time.monotonic() - self.started_at

    def is_busy(self) -> bool:
        return self._lock is not None and self._lock.locked()


_SESSIONS: Dict[str, LiveSession] = {}


# ─── Registry ───────────────────────────────────────────────────────────────
def _safe_id(session_id: str) -> str:
    """Path-safe directory name for a session id that arrives from a URL."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", session_id or "")[:48].strip("._-")
    digest = hashlib.md5((session_id or "").encode("utf-8")).hexdigest()[:8]
    return "{}_{}".format(cleaned or "session", digest)


def get_or_create_session(session_id: str) -> LiveSession:
    """Return the live session for ``session_id``, creating it on first use.

    Sync and cheap. Also sweeps sessions abandoned for more than
    ``IDLE_EXPIRY_SECONDS`` so a dropped WebSocket cannot leak temp files.
    """
    _purge_idle()
    session = _SESSIONS.get(session_id)
    if session is None:
        session = LiveSession(session_id)
        _SESSIONS[session_id] = session
        logger.info("[live:%s] session started (dir=%s)", session_id, session.dir)
    return session


def close_session(session_id: str) -> None:
    """Drop a session from the registry and delete its temp directory. Sync."""
    session = _SESSIONS.pop(session_id, None)
    if session is None:
        return
    shutil.rmtree(session.dir, ignore_errors=True)
    logger.info(
        "[live:%s] session closed (%.1fs, %d chunks, %d words)",
        session_id, session.elapsed_s(), session.chunk_count,
        len(session.committed_text.split()),
    )


def _purge_idle() -> None:
    now = time.monotonic()
    stale = [
        sid for sid, s in _SESSIONS.items()
        if now - s.last_activity > IDLE_EXPIRY_SECONDS
    ]
    for sid in stale:
        logger.warning("[live:%s] purging idle session", sid)
        close_session(sid)


def session_state(session_id: str) -> dict:
    """Snapshot of a session for a status endpoint. Sync, never raises."""
    session = _SESSIONS.get(session_id)
    if session is None:
        return {
            "exists": False, "session_id": session_id, "elapsed_s": 0.0,
            "audio_s": 0.0, "bytes": 0, "chunks": 0, "segments": 0,
            "word_count": 0, "text": "", "transcribing": False,
            "finalized": False, "error": None,
        }
    return {
        "exists": True,
        "session_id": session_id,
        "elapsed_s": round(session.elapsed_s(), 2),
        "audio_s": round(session.audio_s, 2),
        "bytes": len(session.buffer),
        "chunks": session.chunk_count,
        "segments": len(session.segments),
        "word_count": len(session.committed_text.split()),
        "text": session.committed_text,
        "transcribing": session.is_busy(),
        "finalized": session.finalized,
        "error": session.error,
    }


# ─── Chunk intake ───────────────────────────────────────────────────────────
async def handle_chunk(session_id: str, audio_bytes: bytes) -> Optional[dict]:
    """Buffer one MediaRecorder blob and, when due, transcribe the session.

    Returns ``None`` when the chunk was only buffered (the common case: no flush
    was due, a flush is already in flight, or the flush produced no new *stable*
    text yet), otherwise::

        {"text": <new text only>, "full_text": str, "elapsed_s": float,
         "is_partial": True}

    On a limit breach it returns a sticky error dict instead::

        {"error": str, "code": "session_limit"|"buffer_limit", "text": "",
         "full_text": str, "elapsed_s": float, "is_partial": False}

    The integrator should forward that to the client and close the socket; every
    later call returns the same dict and no further audio is buffered. Audio
    captured before the breach is intact and ``finalize_session`` still works.
    """
    session = get_or_create_session(session_id)

    if session.error:
        return _limit_payload(session)

    if audio_bytes:
        session.buffer.extend(audio_bytes)
        session.chunk_count += 1
    session.last_activity = time.monotonic()

    # ── Caps: refuse to grow rather than OOM ──
    if session.elapsed_s() > MAX_SESSION_SECONDS:
        return _fail(
            session, "session_limit",
            "Live session reached the {}-minute limit. Stop and save it, then "
            "start a new one.".format(int(MAX_SESSION_SECONDS // 60)),
        )
    if len(session.buffer) > MAX_BUFFER_BYTES:
        return _fail(
            session, "buffer_limit",
            "Live session reached the {} MB audio limit. Stop and save it, then "
            "start a new one.".format(int(MAX_BUFFER_BYTES // (1024 * 1024))),
        )

    # ── Flush gating: enough new audio, and nothing already running ──
    now = time.monotonic()
    if now - session.last_flush_at < MIN_FLUSH_SECONDS:
        return None
    if len(session.buffer) <= session.flushed_bytes and session.flushed_bytes:
        return None
    if session.is_busy():
        # An overlapping flush is redundant — the buffer is cumulative, so the
        # in-flight run will cover this audio anyway.
        return None

    async with session.lock():
        # Timed from the START of the flush so a slow Whisper run doesn't add
        # its own duration to the gap before the next one.
        session.last_flush_at = time.monotonic()
        try:
            return await _flush(session)
        except Exception as e:  # never kill the socket over one bad flush
            logger.warning("[live:%s] flush failed: %s", session_id, e)
            return None


def _fail(session: LiveSession, code: str, message: str) -> dict:
    session.error = message
    session.error_code = code
    logger.warning("[live:%s] %s: %s", session.session_id, code, message)
    return _limit_payload(session)


def _limit_payload(session: LiveSession) -> dict:
    return {
        "error": session.error,
        "code": session.error_code,
        "text": "",
        "full_text": session.committed_text,
        "elapsed_s": round(session.elapsed_s(), 2),
        "is_partial": False,
    }


# ─── Partial flush ──────────────────────────────────────────────────────────
async def _flush(session: LiveSession) -> Optional[dict]:
    """Transcribe the buffer from the cutoff onward and commit the new text.

    Caller must hold ``session.lock()``.
    """
    await _mirror_to_disk(session)
    window_start = max(0.0, session.cutoff_s - CONTEXT_OVERLAP_S)

    outcome = await _decode_and_transcribe(session, window_start, final=False)
    if outcome is None:
        return None

    segments, buffer_end = outcome
    session.audio_s = buffer_end

    # Keep only what starts after the cutoff — everything before it is context
    # we deliberately re-fed to Whisper and have already emitted.
    fresh = [s for s in segments if s["start"] >= session.cutoff_s - CUTOFF_TOLERANCE_S]

    # Hold back a segment that runs into the cut: it is almost certainly a
    # clipped half-sentence. The next flush re-emits it complete.
    if fresh and fresh[-1]["end"] >= buffer_end - TAIL_GUARD_SECONDS:
        fresh = fresh[:-1]

    fresh = [s for s in fresh if s["text"]]
    if session.segments:
        # Overlapping re-transcription can re-cut the boundary sentence; never
        # let a partial walk the timeline backwards.
        last_start = session.segments[-1]["start"]
        fresh = [s for s in fresh if s["start"] >= last_start]
    if not fresh:
        return None

    session.segments.extend(fresh)
    session.cutoff_s = max(session.cutoff_s, min(fresh[-1]["end"], buffer_end))
    new_text = " ".join(s["text"] for s in fresh).strip()
    session.committed_text = (session.committed_text + " " + new_text).strip()

    logger.info(
        "[live:%s] +%d chars (cutoff=%.1fs / buffer=%.1fs)",
        session.session_id, len(new_text), session.cutoff_s, buffer_end,
    )
    return {
        "text": new_text,
        "full_text": session.committed_text,
        "elapsed_s": round(session.elapsed_s(), 2),
        "is_partial": True,
    }


# ─── Finalize ───────────────────────────────────────────────────────────────
async def finalize_session(session_id: str, job_dir: Path) -> dict:
    """Transcribe the whole session once more and write ``transcript.json``.

    ``job_dir`` is a normal job directory (``settings.jobs_dir / job_id``); the
    job id is taken from its name. Writes
    ``{"text": str, "segments": [{start, end, text}]}`` — byte-identical in shape
    to what ``_process_pipeline`` writes — plus a copy of the captured audio as
    ``live_audio.webm``, so the regular notes pipeline can run unchanged.

    Returns ``{"job_id", "text", "word_count", "duration_s"}``; an ``"error"``
    key is added (with empty text) when nothing usable was captured. Never
    raises. Waits for any in-flight partial flush. This can take a while — it is
    a full Whisper pass over the entire recording — so run it as a background
    job, not inside a short-lived request. The session is left in the registry
    so its state can still be read; call :func:`close_session` afterwards.
    """
    job_id = job_dir.name
    session = _SESSIONS.get(session_id)
    if session is None:
        logger.warning("[live:%s] finalize called for unknown session", session_id)
        return {
            "job_id": job_id, "text": "", "word_count": 0, "duration_s": 0.0,
            "error": "Live session not found (it may have already been closed).",
        }

    loop = asyncio.get_event_loop()
    async with session.lock():
        session.last_activity = time.monotonic()
        await _mirror_to_disk(session)

        text = session.committed_text
        segments = list(session.segments)
        duration = max(session.audio_s, session.cutoff_s)

        if len(session.buffer) == 0:
            error = "No audio was received for this session."
            logger.warning("[live:%s] finalize with empty buffer", session_id)
        else:
            error = None
            outcome = await _decode_and_transcribe(session, 0.0, final=True)
            if outcome is None:
                # Degrade to the partials we already committed rather than fail.
                logger.warning(
                    "[live:%s] final pass failed — keeping %d partial segments",
                    session_id, len(segments),
                )
            else:
                segments, duration = outcome
                segments = [s for s in segments if s["text"]]
                text = " ".join(s["text"] for s in segments).strip()
                session.segments = segments
                session.committed_text = text
                session.cutoff_s = duration
                session.audio_s = duration

            if not text:
                error = "No speech was detected in this session."

        try:
            await loop.run_in_executor(
                None, _write_outputs, job_dir, text, segments,
                session.audio_path if session.audio_path.exists() else None,
            )
        except Exception as e:
            logger.error("[live:%s] could not write transcript.json: %s", session_id, e)
            return {
                "job_id": job_id, "text": text,
                "word_count": len(text.split()), "duration_s": round(duration, 2),
                "error": "Failed to save the transcript: {}".format(e),
            }

        session.finalized = True

    payload = {
        "job_id": job_id,
        "text": text,
        "word_count": len(text.split()),
        "duration_s": round(duration, 2),
    }
    if error:
        payload["error"] = error
    logger.info(
        "[live:%s] finalized into %s: %d words, %.1fs",
        session_id, job_id, payload["word_count"], duration,
    )
    return payload


def _write_outputs(
    job_dir: Path,
    text: str,
    segments: List[Dict[str, Any]],
    audio_path: Optional[Path],
) -> None:
    """Blocking: write transcript.json + copy the audio. Runs in an executor."""
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "transcript.json").write_text(
        json.dumps({"text": text, "segments": segments}, ensure_ascii=False)
    )
    if audio_path is not None:
        with contextlib.suppress(Exception):
            shutil.copyfile(str(audio_path), str(job_dir / FINAL_AUDIO_NAME))


# ─── Audio plumbing ─────────────────────────────────────────────────────────
async def _mirror_to_disk(session: LiveSession) -> None:
    """Append the not-yet-written tail of the buffer to ``session.webm``.

    The file always ends up byte-identical to the whole accumulated buffer, but
    a 90-minute session never rewrites its ~20 MB every six seconds.
    """
    pending = bytes(session.buffer[session.flushed_bytes:])
    if not pending:
        return
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _append_bytes, session.audio_path, pending)
    session.flushed_bytes += len(pending)


def _append_bytes(path: Path, data: bytes) -> None:
    with open(str(path), "ab") as fh:
        fh.write(data)


async def _decode_and_transcribe(
    session: LiveSession,
    window_start: float,
    final: bool,
) -> Optional[Tuple[List[Dict[str, Any]], float]]:
    """Decode ``[window_start, end]`` of the buffer and run Whisper on it.

    Returns ``(segments_with_absolute_times, buffer_end_seconds)`` or ``None``
    when there was nothing decodable. Whisper reports times relative to the
    decoded window, so every start/end is shifted back to session time here.
    """
    wav_path = session.dir / ("final.wav" if final else "window.wav")
    if not await _decode_window(session.audio_path, window_start, wav_path):
        return None

    loop = asyncio.get_event_loop()
    window_len = await loop.run_in_executor(None, _wav_duration, wav_path)
    if window_len < MIN_WINDOW_SECONDS:
        return None
    buffer_end = window_start + window_len

    # Whisper reasons over a 30 s receptive field, so a three-second window is
    # transcribed badly (wrong language, invented words). If the cutoff is close
    # to the end of the buffer, reach further back for context — the extra text
    # is discarded afterwards by the cutoff filter.
    if not final and window_start > 0.0 and window_len < MIN_DECODE_SECONDS:
        earlier = max(0.0, buffer_end - MIN_DECODE_SECONDS)
        if earlier < window_start - 0.25:
            # Decode the wider window to its OWN file: a failed or short
            # re-decode must not clobber the perfectly good narrow window we
            # already have (and whose offset we would otherwise keep using).
            wide_path = session.dir / "window_wide.wav"
            if await _decode_window(session.audio_path, earlier, wide_path):
                wider = await loop.run_in_executor(None, _wav_duration, wide_path)
                if wider >= window_len:
                    wav_path = wide_path
                    window_start, window_len = earlier, wider
                    buffer_end = window_start + window_len

    offset = window_start

    # If transcription has fallen behind, decode kept up but Whisper won't:
    # keep the most recent MAX_WINDOW_SECONDS and skip the middle. The audio is
    # not lost — the final pass re-transcribes the whole recording.
    if not final and window_len > MAX_WINDOW_SECONDS:
        tail_path = session.dir / "window_tail.wav"
        dropped = await loop.run_in_executor(
            None, _slice_wav_tail, wav_path, tail_path, MAX_WINDOW_SECONDS
        )
        if dropped > 0:
            logger.warning(
                "[live:%s] transcription is %.1fs behind — skipping ahead",
                session.session_id, dropped,
            )
            wav_path = tail_path
            offset += dropped

    try:
        result = await transcription.transcribe(wav_path)
    except Exception as e:
        logger.warning("[live:%s] whisper failed: %s", session.session_id, e)
        return None

    if result.get("language"):
        session.language = result["language"]

    # Whisper happily returns timestamps past the end of the audio it was given
    # (it pads to 30 s and can hallucinate on a clipped tail). Left unclamped
    # those times push the cutoff beyond the buffer and every later flush
    # decodes an empty window — i.e. live output silently dies.
    #
    # Clamping alone is not enough: a segment that *starts* at or past the end
    # of the decoded audio describes audio that does not exist, so it is pure
    # hallucination. Clamping would collapse it onto the final instant, commit
    # its invented text and snap the cutoff to the very end of the buffer,
    # which skips whatever real speech sits under the tail guard.
    segments: List[Dict[str, Any]] = []
    for seg in result.get("segments", []):
        raw_start = float(seg["start"]) + offset
        if raw_start >= buffer_end - EPSILON_S:
            continue
        end = min(float(seg["end"]) + offset, buffer_end)
        start = min(max(raw_start, offset), end)
        if end - start <= EPSILON_S:   # collapsed by the clamp: no real audio
            continue
        segments.append({
            "start": round(start, 3),
            "end": round(end, 3),
            "text": (seg.get("text") or "").strip(),
        })
    return segments, buffer_end


async def _decode_window(src: Path, start: float, dst: Path) -> bool:
    """webm/Opus → 16 kHz mono PCM wav, decoding only from ``start`` onward.

    Input-side ``-ss`` is used deliberately: on cue-less MediaRecorder webm it
    still lands within ~10 ms of the requested position (measured) while
    skipping the decode of everything before it, which keeps flush cost flat
    over a long session.
    """
    if not src.exists() or src.stat().st_size == 0:
        return False

    cmd = [FFMPEG_PATH, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    if start > 0.05:
        cmd += ["-ss", "{:.3f}".format(start)]
    cmd += [
        "-i", str(src),
        "-vn",
        "-ac", "1",
        "-ar", str(SAMPLE_RATE),
        "-acodec", "pcm_s16le",
        "-f", "wav",
        str(dst),
    ]

    with contextlib.suppress(Exception):
        if dst.exists():
            dst.unlink()

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as e:
        logger.error("could not launch ffmpeg (%s): %s", FFMPEG_PATH, e)
        return False

    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=FFMPEG_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("ffmpeg timed out decoding live buffer — killing")
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        return False

    # A live buffer ALWAYS ends mid-cluster, so ffmpeg complains ("File ended
    # prematurely") while still writing every complete frame. Judge the output,
    # not the noise.
    if stderr:
        logger.debug("ffmpeg: %s", stderr.decode("utf-8", "ignore").strip()[:400])
    if not dst.exists() or dst.stat().st_size <= 44:
        logger.warning(
            "ffmpeg produced no audio (rc=%s): %s",
            proc.returncode,
            (stderr or b"").decode("utf-8", "ignore").strip()[:200],
        )
        return False
    return True


def _wav_duration(path: Path) -> float:
    """Blocking: seconds of audio in a wav file (header read only)."""
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as wf:
            rate = wf.getframerate() or SAMPLE_RATE
            return wf.getnframes() / float(rate)
    except Exception as e:
        logger.warning("could not read wav duration for %s: %s", path, e)
        return 0.0


def _slice_wav_tail(src: Path, dst: Path, seconds: float) -> float:
    """Blocking: keep only the last ``seconds`` of a wav. Returns secs dropped.

    PCM is trivially sliceable, so this costs one seek instead of a second
    ffmpeg pass — and only the kept frames are ever read into memory.
    """
    try:
        with contextlib.closing(wave.open(str(src), "rb")) as wf:
            rate = wf.getframerate() or SAMPLE_RATE
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            total = wf.getnframes()
            keep = min(total, int(seconds * rate))
            start = total - keep
            wf.setpos(start)
            frames = wf.readframes(keep)
        with contextlib.closing(wave.open(str(dst), "wb")) as out:
            out.setnchannels(channels)
            out.setsampwidth(width)
            out.setframerate(rate)
            out.writeframes(frames)
        return start / float(rate)
    except Exception as e:
        logger.warning("could not slice wav tail: %s", e)
        return 0.0
