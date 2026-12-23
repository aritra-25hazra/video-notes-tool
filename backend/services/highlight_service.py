"""Highlight reel service.

Cuts a short "best moments" video out of a source video using the LLM-generated
`timestamps` (importance high/medium) produced by the notes pipeline.

Design notes
────────────
* Every public entry point is ``async`` and does *all* blocking work through
  ``asyncio.create_subprocess_exec`` (ffmpeg / ffprobe / yt-dlp), so the event
  loop is never blocked and no ``run_in_executor`` wrapper is required.
* Nothing raises for an expected failure (no video, ffmpeg missing, bad clip
  window, download blocked...). The caller always gets a dict; a degraded run
  carries ``"error"`` and empty clips so the endpoint can 200 with a message.
* Clips are cut with a filter_complex ``trim``/``concat`` graph (re-encode)
  instead of the concat demuxer + stream copy — stream copy on non-keyframe
  boundaries yields frozen/black leading frames.
"""
import asyncio
import json
import logging
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── Tunables ───────────────────────────────────────────────────────────────
FFMPEG_BIN = "ffmpeg"        # main.py puts a plain-named binary on PATH
FFPROBE_BIN = "ffprobe"
HIGHLIGHT_FILENAME = "highlights.mp4"
SIDECAR_FILENAME = "highlights.json"
TMP_PREFIX = "highlights.tmp."   # every in-flight encode gets its own tmp file

PRE_ROLL = 1.5               # start each clip a moment before the marked beat
MERGE_GAP = 1.0              # windows closer than this are fused into one clip
MIN_CLIP = 0.8               # anything shorter than this after clamping is dropped
MAX_SUMMARY_CHARS = 240
FFMPEG_TIMEOUT = 900         # seconds — a runaway encode must not wedge the app
DOWNLOAD_TIMEOUT = 600
PROBE_TIMEOUT = 60

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".mpg", ".mpeg", ".ts")
_AUDIO_ONLY_STEMS = ("audio",)   # job_dir/audio.wav is the pipeline's audio scratch file


# ── yt-dlp discovery (mirrors services/video_service.py) ───────────────────
def _find_ytdlp() -> str:
    """Locate the yt-dlp binary the same way video_service does."""
    try:
        from services import video_service  # reuse the already-resolved path
        path = getattr(video_service, "YTDLP_PATH", None)
        if path:
            return str(path)
    except Exception:  # pragma: no cover - import-time environment issue only
        pass
    found = shutil.which("yt-dlp")
    if found:
        return found
    candidate = Path(sys.executable).parent / "yt-dlp"
    if candidate.exists():
        return str(candidate)
    user_bin = (
        Path.home() / "Library" / "Python"
        / "{}.{}".format(sys.version_info.major, sys.version_info.minor) / "bin" / "yt-dlp"
    )
    if user_bin.exists():
        return str(user_bin)
    return "yt-dlp"


def _ffmpeg_location() -> Optional[str]:
    """Absolute ffmpeg path to hand yt-dlp for muxing (best-effort)."""
    found = shutil.which(FFMPEG_BIN)
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


# ── Public API ─────────────────────────────────────────────────────────────
_JOB_LOCKS: Dict[str, asyncio.Lock] = {}


def _job_lock(job_id: str) -> asyncio.Lock:
    """One lock per job so two concurrent builds cannot clobber each other."""
    lock = _JOB_LOCKS.get(job_id)
    if lock is None:
        lock = asyncio.Lock()
        _JOB_LOCKS[job_id] = lock
    return lock


async def create_highlight_reel(
    job_id: str,
    job_dir: Path,
    timestamps: list,
    video_path: Optional[Path] = None,
    url: Optional[str] = None,
    max_clips: int = 8,
    clip_len: float = 12.0,
    regenerate: bool = False,
) -> dict:
    """Build ``<job_dir>/highlights.mp4`` from the job's key timestamps.

    Async and non-blocking: ffprobe / ffmpeg / yt-dlp all run as awaited
    subprocesses, so no ``run_in_executor`` wrapper is needed. Never raises
    for an expected failure — on any problem it returns
    ``{"video_url": "", "clips": [], "duration_s": 0.0, "size_mb": 0.0,
    "error": "..."}``.

    Serialized per ``job_id``: a second call for the same job waits for the
    first to finish (and then usually just hits the cache) instead of racing
    it and leaving a half-written mp4 behind.

    See :func:`_build_reel` for the full argument documentation.
    """
    async with _job_lock(str(job_id)):
        return await _build_reel(
            job_id, job_dir, timestamps, video_path, url,
            max_clips, clip_len, regenerate,
        )


async def _build_reel(
    job_id: str,
    job_dir: Path,
    timestamps: list,
    video_path: Optional[Path] = None,
    url: Optional[str] = None,
    max_clips: int = 8,
    clip_len: float = 12.0,
    regenerate: bool = False,
) -> dict:
    """Build ``<job_dir>/highlights.mp4`` from the job's key timestamps.

    Async and non-blocking: ffprobe / ffmpeg / yt-dlp all run as awaited
    subprocesses. Never raises for an expected failure — on any problem it
    returns ``{"video_url": "", "clips": [], "duration_s": 0, "size_mb": 0,
    "error": "..."}``.

    Args:
        job_id: job identifier — used only to build the playback URL.
        job_dir: the job's directory; output and any download land here.
        timestamps: pipeline `timestamps` list
            ``[{"time","seconds","summary","importance"}, ...]``.
        video_path: source video if already on disk. When ``None`` the job dir
            is scanned for a video file, then ``url`` is downloaded.
        url: source URL, downloaded with yt-dlp at <=480p if no local file.
        max_clips: hard cap on clips *after* merging (>=1).
        clip_len: nominal length of one clip in seconds (>=1).
        regenerate: ``False`` reuses an existing highlights.mp4.

    Returns:
        ``{"video_url": str, "clips": [{"start","end","summary"}],
           "duration_s": float, "size_mb": float}`` (+ ``"error"`` if degraded).
        Clip ``start``/``end`` are offsets into the SOURCE video.
    """
    job_dir = Path(job_dir)
    out_path = job_dir / HIGHLIGHT_FILENAME
    sidecar = job_dir / SIDECAR_FILENAME
    video_url = "/api/highlights/{}/video".format(job_id)

    try:
        max_clips = max(1, int(max_clips))
    except (TypeError, ValueError):
        max_clips = 8
    try:
        clip_len = max(1.0, float(clip_len))
    except (TypeError, ValueError):
        clip_len = 12.0

    # ── 1. Cache ───────────────────────────────────────────────────────────
    # The cached file is re-probed rather than trusted on size alone: a reel left
    # truncated by a crash or a kill is non-empty but unplayable, and serving it
    # forever is worse than spending one ffprobe. A bad one falls through to a
    # rebuild below.
    if not regenerate and out_path.exists() and out_path.stat().st_size > 0:
        probed = await _probe(out_path)
        if probed.get("ok") and probed.get("has_video"):
            cached = _load_sidecar(sidecar)
            clips = cached.get("clips") if cached else None
            if not clips:
                clips = _clips_payload(_select_windows(timestamps, max_clips, clip_len))
            duration = float(cached.get("duration_s", 0) or 0) if cached else 0.0
            if duration <= 0:
                duration = probed.get("duration", 0.0) or _sum_clip_len(clips)
            logger.info("[%s] highlight reel served from cache (%s clips)", job_id, len(clips))
            return {
                "video_url": video_url,
                "clips": clips,
                "duration_s": round(float(duration), 2),
                "size_mb": _size_mb(out_path),
            }
        logger.warning("[%s] cached highlight reel is unreadable — rebuilding", job_id)

    # ── 2. Pick + merge the clip windows ───────────────────────────────────
    windows = _select_windows(timestamps, max_clips, clip_len)
    if not windows:
        return _degraded("No usable timestamps to build a highlight reel from.")

    # ── 3. Obtain the source video ─────────────────────────────────────────
    source = await _resolve_source(job_dir, video_path, url)
    if source is None:
        return _degraded(
            "No source video available for this job. Re-run with an uploaded "
            "file, or make sure the video URL is downloadable."
        )

    # ── 4. Probe: real duration + stream layout ────────────────────────────
    probe = await _probe(source)
    if not probe.get("ok"):
        return _degraded("Could not read the source video (ffprobe/ffmpeg failed).")
    if not probe.get("has_video"):
        return _degraded("The source file has no video stream — nothing to cut.")

    duration = float(probe.get("duration") or 0.0)
    has_audio = bool(probe.get("has_audio"))

    # ── 5. Clamp to the real duration (a clip starting past EOF => broken mp4)
    # Now that the runtime is known, re-pick from the beats that actually exist
    # so a hallucinated out-of-range timestamp does not eat the clip budget.
    if duration > 0:
        rebuilt = _select_windows(_in_range(timestamps, duration), max_clips, clip_len)
        if rebuilt:
            windows = rebuilt
    windows = _clamp_windows(windows, duration)
    if not windows:
        return _degraded(
            "All highlight moments fall outside the video's {:.0f}s runtime.".format(duration)
        )

    # ── 6. Cut + concat ────────────────────────────────────────────────────
    # Unique per invocation: two builds for the same job must never share a tmp
    # file (one would rename the other's half-written mp4 into place).
    tmp_path = job_dir / "{}{}.mp4".format(TMP_PREFIX, uuid.uuid4().hex[:12])
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        if tmp_path.exists():
            tmp_path.unlink()
    except OSError as exc:
        return _degraded("Cannot write into the job directory: {}".format(exc))

    cmd = _build_ffmpeg_cmd(source, tmp_path, windows, has_audio)
    logger.info(
        "[%s] cutting %s clip(s) from %s (audio=%s)",
        job_id, len(windows), source.name, has_audio,
    )
    rc, _out, err = await _run(cmd, FFMPEG_TIMEOUT)

    if rc != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
        logger.error("[%s] ffmpeg highlight cut failed (rc=%s): %s", job_id, rc, _tail(err))
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return _degraded("ffmpeg failed to build the highlight reel.")

    # Only publish a file ffprobe agrees is a real, playable video — a truncated
    # mp4 (no moov atom) is non-zero in size and would otherwise poison the cache.
    tmp_probe = await _probe(tmp_path)
    if not tmp_probe.get("ok") or not tmp_probe.get("has_video"):
        logger.error("[%s] ffmpeg produced an unreadable highlight reel", job_id)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return _degraded("The generated highlight reel was unreadable — please retry.")

    try:
        tmp_path.replace(out_path)
    except OSError as exc:
        logger.error("[%s] could not finalize highlights.mp4: %s", job_id, exc)
        return _degraded("Could not save the highlight reel: {}".format(exc))

    # ── 7. Real numbers ────────────────────────────────────────────────────
    clips = _clips_payload(windows)
    duration_s = float(tmp_probe.get("duration") or 0.0) or _sum_clip_len(clips)
    payload = {
        "video_url": video_url,
        "clips": clips,
        "duration_s": round(duration_s, 2),
        "size_mb": _size_mb(out_path),
    }
    _write_sidecar(sidecar, payload)
    logger.info(
        "[%s] highlight reel ready: %s clips, %.1fs, %.2f MB",
        job_id, len(clips), payload["duration_s"], payload["size_mb"],
    )
    return payload


# ── Selection + merging ────────────────────────────────────────────────────
def _select_windows(timestamps: Any, max_clips: int, clip_len: float) -> List[Dict[str, Any]]:
    """Choose clip windows: all `high` beats first, then `medium` to fill.

    Overlapping / adjacent windows are FUSED into a single clip so two beats a
    few seconds apart never produce duplicated footage. Returns chronologically
    sorted ``[{"start","end","summaries":[...]}]``.
    """
    tiers: Dict[str, List[Dict[str, Any]]] = {"high": [], "medium": [], "low": []}
    if not isinstance(timestamps, (list, tuple)):
        return []

    for item in timestamps:
        if not isinstance(item, dict):
            continue
        seconds = _parse_seconds(item)
        if seconds is None:
            continue
        importance = str(item.get("importance") or "medium").strip().lower()
        if importance not in tiers:
            importance = "medium"
        start = max(0.0, seconds - PRE_ROLL)
        summary = str(item.get("summary") or "").strip()
        tiers[importance].append({
            "start": start,
            "end": start + clip_len,
            "summaries": [summary] if summary else [],
        })

    for bucket in tiers.values():
        bucket.sort(key=lambda w: w["start"])

    candidates = tiers["high"] + tiers["medium"]
    if not candidates:
        candidates = tiers["low"]      # nothing was ranked — still ship something
    if not candidates:
        return []

    # Greedy: accept a candidate only while the MERGED count stays within budget.
    # A candidate that fuses into an existing window is free, so dense clusters
    # collapse instead of eating the budget.
    accepted: List[Dict[str, Any]] = []
    for cand in candidates:
        trial = _merge_windows(accepted + [cand])
        if len(trial) <= max_clips:
            accepted.append(cand)

    return _merge_windows(accepted)


def _merge_windows(windows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sort chronologically and fuse overlapping/adjacent windows."""
    if not windows:
        return []
    ordered = sorted(windows, key=lambda w: (w["start"], w["end"]))
    merged: List[Dict[str, Any]] = [{
        "start": ordered[0]["start"],
        "end": ordered[0]["end"],
        "summaries": list(ordered[0].get("summaries") or []),
    }]
    for win in ordered[1:]:
        current = merged[-1]
        if win["start"] <= current["end"] + MERGE_GAP:
            current["end"] = max(current["end"], win["end"])
            for text in (win.get("summaries") or []):
                if text not in current["summaries"]:
                    current["summaries"].append(text)
        else:
            merged.append({
                "start": win["start"],
                "end": win["end"],
                "summaries": list(win.get("summaries") or []),
            })
    return merged


def _clamp_windows(windows: List[Dict[str, Any]], duration: float) -> List[Dict[str, Any]]:
    """Clip every window to the real runtime; drop the ones that fall off the end."""
    if duration <= 0:
        return windows          # unknown runtime — let ffmpeg's own trim clamp it
    kept: List[Dict[str, Any]] = []
    for win in windows:
        start = max(0.0, float(win["start"]))
        if start >= duration - MIN_CLIP:
            continue            # starts at/past EOF → ffmpeg would emit a broken file
        end = min(float(win["end"]), duration)
        if end - start < MIN_CLIP:
            continue
        kept.append({"start": start, "end": end, "summaries": win.get("summaries") or []})
    return kept


def _in_range(timestamps: Any, duration: float) -> List[Dict[str, Any]]:
    """Drop beats that start at/after the real end of the video."""
    if not isinstance(timestamps, (list, tuple)) or duration <= 0:
        return list(timestamps) if isinstance(timestamps, (list, tuple)) else []
    kept = []
    for item in timestamps:
        if not isinstance(item, dict):
            continue
        seconds = _parse_seconds(item)
        if seconds is None:
            continue
        if max(0.0, seconds - PRE_ROLL) < duration - MIN_CLIP:
            kept.append(item)
    return kept


def _clips_payload(windows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Endpoint shape: [{"start": float, "end": float, "summary": str}]."""
    clips = []
    for win in windows:
        summary = " / ".join([s for s in (win.get("summaries") or []) if s])
        if len(summary) > MAX_SUMMARY_CHARS:
            summary = summary[:MAX_SUMMARY_CHARS - 1].rstrip() + "…"
        clips.append({
            "start": round(float(win["start"]), 2),
            "end": round(float(win["end"]), 2),
            "summary": summary,
        })
    return clips


def _parse_seconds(item: Dict[str, Any]) -> Optional[float]:
    """Read `seconds`, falling back to parsing the `time` string."""
    raw = item.get("seconds")
    if raw is not None:
        try:
            value = float(raw)
            if value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    text = str(item.get("time") or "").strip()
    if not text:
        return None
    parts = text.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    total = 0.0
    for num in nums:
        total = total * 60.0 + num
    return total if total >= 0 else None


# ── Source video resolution ────────────────────────────────────────────────
async def _resolve_source(
    job_dir: Path, video_path: Optional[Path], url: Optional[str]
) -> Optional[Path]:
    """Use the given file, else a video already in job_dir, else download it."""
    if video_path:
        candidate = Path(video_path)
        if candidate.exists() and candidate.stat().st_size > 0:
            return candidate
        logger.warning("Provided video_path does not exist: %s", candidate)

    local = _find_local_video(job_dir)
    if local is not None:
        logger.info("Reusing local source video: %s", local.name)
        return local

    if url:
        downloaded = await _download_video(url, job_dir)
        if downloaded is not None:
            return downloaded
    return None


def _find_local_video(job_dir: Path) -> Optional[Path]:
    """Largest video-ish file already sitting in the job dir (uploads land here)."""
    try:
        entries = list(job_dir.iterdir())
    except OSError:
        return None
    found = []
    for path in entries:
        if not path.is_file():
            continue
        if path.name == HIGHLIGHT_FILENAME or path.name.startswith(TMP_PREFIX):
            continue
        if path.stem.lower() in _AUDIO_ONLY_STEMS:
            continue
        if path.suffix.lower() in VIDEO_EXTS and path.stat().st_size > 0:
            found.append(path)
    if not found:
        return None
    found.sort(key=lambda p: p.stat().st_size, reverse=True)
    return found[0]


async def _download_video(url: str, job_dir: Path) -> Optional[Path]:
    """Fetch a modest-quality copy with yt-dlp (same invocation style as video_service)."""
    job_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        _find_ytdlp(),
        "--rm-cache-dir",
        "--extractor-args", "youtube:player_client=android,ios,tv;player_skip=web,mweb",
        "-f", "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480][ext=mp4]/best[height<=480]/best",
        "--merge-output-format", "mp4",
        "--output", str(job_dir / "source.%(ext)s"),
        "--no-playlist",
        "--no-check-certificates",
        "--legacy-server-connect",
        "--force-ipv4",
        "--geo-bypass",
        "--quiet",
        "--no-warnings",
    ]
    ffmpeg_loc = _ffmpeg_location()
    if ffmpeg_loc:
        # Insert as a whole flag/value pair right after the binary — inserting
        # anywhere else can land between another option and its value.
        cmd[1:1] = ["--ffmpeg-location", ffmpeg_loc]
    cmd.append(url)

    logger.info("Downloading highlight source video: %s", url)
    rc, _out, err = await _run(cmd, DOWNLOAD_TIMEOUT)
    if rc != 0:
        logger.error("yt-dlp video download failed (rc=%s): %s", rc, _tail(err))
        return None

    for path in sorted(job_dir.glob("source.*"), key=lambda p: p.stat().st_size, reverse=True):
        if path.suffix.lower() in VIDEO_EXTS and path.stat().st_size > 0:
            return path
    logger.error("yt-dlp reported success but no video file appeared in %s", job_dir)
    return None


# ── Probing ────────────────────────────────────────────────────────────────
async def _probe(path: Path) -> Dict[str, Any]:
    """Duration + stream layout. Tries ffprobe, falls back to parsing ffmpeg -i."""
    result = {"ok": False, "duration": 0.0, "has_audio": False, "has_video": False}
    if not path or not Path(path).exists():
        return result

    rc, out, _err = await _run(
        [FFPROBE_BIN, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        PROBE_TIMEOUT,
    )
    if rc == 0 and out.strip():
        try:
            data = json.loads(out)
            duration = 0.0
            try:
                duration = float(data.get("format", {}).get("duration") or 0.0)
            except (TypeError, ValueError):
                duration = 0.0
            for stream in data.get("streams", []) or []:
                kind = stream.get("codec_type")
                if kind == "audio":
                    result["has_audio"] = True
                elif kind == "video" and stream.get("disposition", {}).get("attached_pic") != 1:
                    result["has_video"] = True
                if duration <= 0:
                    try:
                        duration = max(duration, float(stream.get("duration") or 0.0))
                    except (TypeError, ValueError):
                        pass
            result["duration"] = max(0.0, duration)
            result["ok"] = True
            return result
        except (ValueError, TypeError) as exc:
            logger.warning("ffprobe output unparseable for %s: %s", path, exc)

    # Fallback: ffmpeg -i writes the same information to stderr and exits non-zero.
    _rc2, _out2, err2 = await _run([FFMPEG_BIN, "-hide_banner", "-i", str(path)], PROBE_TIMEOUT)
    if not err2:
        return result
    match = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", err2)
    if match:
        result["duration"] = (
            int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
        )
    result["has_video"] = bool(re.search(r"Stream #\d+:\d+.*: Video:", err2))
    result["has_audio"] = bool(re.search(r"Stream #\d+:\d+.*: Audio:", err2))
    result["ok"] = result["has_video"] or result["has_audio"]
    return result


# ── ffmpeg graph ───────────────────────────────────────────────────────────
def _build_ffmpeg_cmd(
    source: Path, out_path: Path, windows: List[Dict[str, Any]], has_audio: bool
) -> List[str]:
    """trim/concat filter_complex — re-encodes, so no frozen keyframe artifacts."""
    chains: List[str] = []
    for idx, win in enumerate(windows):
        start = float(win["start"])
        end = float(win["end"])
        chains.append(
            "[0:v]trim=start={:.3f}:end={:.3f},setpts=PTS-STARTPTS[v{}]".format(start, end, idx)
        )
        if has_audio:
            chains.append(
                "[0:a]atrim=start={:.3f}:end={:.3f},asetpts=PTS-STARTPTS[a{}]".format(start, end, idx)
            )

    n = len(windows)
    if has_audio:
        # interleave [v0][a0][v1][a1]... — concat wants them paired per segment
        pairs = "".join("[v{}][a{}]".format(i, i) for i in range(n))
        chains.append("{}concat=n={}:v=1:a=1[outv][outa]".format(pairs, n))
    else:
        vids = "".join("[v{}]".format(i) for i in range(n))
        chains.append("{}concat=n={}:v=1:a=0[outv]".format(vids, n))

    cmd = [
        FFMPEG_BIN, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(source),
        "-filter_complex", ";".join(chains),
        "-map", "[outv]",
    ]
    if has_audio:
        cmd += ["-map", "[outa]"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p",
    ]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", str(out_path)]
    return cmd


# ── Subprocess plumbing ────────────────────────────────────────────────────
async def _run(cmd: List[str], timeout: float) -> Tuple[int, str, str]:
    """Run a command, capturing stdout/stderr. Returns (rc, stdout, stderr)."""
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        logger.error("Binary not found: %s", cmd[0])
        return 127, "", "{} not found on PATH".format(cmd[0])
    except OSError as exc:
        logger.error("Could not start %s: %s", cmd[0], exc)
        return 126, "", str(exc)

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.error("Timed out after %ss: %s", timeout, cmd[0])
        try:
            process.kill()
            await process.communicate()
        except Exception:
            pass
        return 124, "", "{} timed out after {}s".format(cmd[0], timeout)

    return (
        process.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


# ── Small helpers ──────────────────────────────────────────────────────────
def _degraded(message: str) -> Dict[str, Any]:
    """Never raise for an expected failure — hand back an empty, tagged payload."""
    logger.warning("Highlight reel unavailable: %s", message)
    return {"video_url": "", "clips": [], "duration_s": 0.0, "size_mb": 0.0, "error": message}


def _sum_clip_len(clips: List[Dict[str, Any]]) -> float:
    total = 0.0
    for clip in clips or []:
        try:
            total += max(0.0, float(clip.get("end", 0)) - float(clip.get("start", 0)))
        except (TypeError, ValueError):
            continue
    return total


def _size_mb(path: Path) -> float:
    try:
        return round(path.stat().st_size / (1024.0 * 1024.0), 2)
    except OSError:
        return 0.0


def _load_sidecar(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError) as exc:
        logger.debug("Could not read highlight sidecar %s: %s", path, exc)
    return None


def _write_sidecar(path: Path, payload: Dict[str, Any]) -> None:
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logger.debug("Could not write highlight sidecar %s: %s", path, exc)


def _tail(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text
