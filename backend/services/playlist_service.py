"""YouTube playlist / channel expansion service.

`video_service` hardcodes `--no-playlist` everywhere, so a course playlist can
never be ingested. This module fills that gap: it expands a playlist, mix or
channel URL into a flat, processable list of canonical watch URLs using yt-dlp's
`--flat-playlist -J` mode (metadata-only JSON dump — no download, fast).

`expand_playlist()` is **async** and shells out through
`asyncio.create_subprocess_exec`, so it never blocks the event loop and needs no
executor wrapping by the caller. It never raises for expected failures: a missing
yt-dlp binary, a private/invalid playlist, malformed JSON or a timeout on a huge
playlist all come back as an empty/partial payload carrying an `error` key.
"""
import os
import re
import sys
import json
import shutil
import asyncio
import logging
import importlib.util
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, parse_qs

logger = logging.getLogger(__name__)

# ─── Tunables ────────────────────────────────────────────────────────────────
EXPAND_TIMEOUT_S = 120        # generous but bounded — big playlists are slow
MAX_VIDEOS_CAP = 200          # hard ceiling regardless of what the caller asks
DEFAULT_MAX_VIDEOS = 20

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
_CHANNEL_PREFIXES = ("/@", "/c/", "/user/", "/channel/")
# yt-dlp uses these exact placeholder titles for entries it cannot see. Matched
# WHOLE-STRING (after stripping surrounding brackets), never as a substring — a
# real lecture titled "How I recovered a deleted video" must not be dropped.
_UNAVAILABLE_TITLES = frozenset((
    "private video",
    "deleted video",
    "removed video",
    "unavailable video",
    "video unavailable",
    "[private video]",
    "[deleted video]",
))


# ─── yt-dlp binary resolution (mirrors video_service._find_ytdlp) ────────────
def _is_runnable(path: Path) -> bool:
    """Cheap sanity check: executable, and its shebang interpreter still exists.

    A venv can carry a `yt-dlp` console-script left over from a moved/renamed
    venv whose shebang points at a deleted python — exec'ing that raises
    FileNotFoundError even though the file is right there.
    """
    try:
        if not path.is_file() or not os.access(str(path), os.X_OK):
            return False
        with open(str(path), "rb") as fh:
            first = fh.readline(512)
        if not first.startswith(b"#!"):
            return True  # real binary
        interp = first[2:].strip().split()[0].decode("utf-8", errors="replace")
        if interp.endswith("env"):
            return True  # /usr/bin/env resolves at run time
        return Path(interp).exists()
    except Exception:
        return False


def _find_ytdlp() -> List[str]:
    """Resolve a *runnable* yt-dlp invocation. Returns an argv prefix."""
    candidates: List[Path] = []
    # 1. Anything on PATH
    found = shutil.which("yt-dlp")
    if found:
        candidates.append(Path(found))
    # 2. Same bin dir as the running interpreter (the venv's own yt-dlp)
    candidates.append(Path(sys.executable).parent / "yt-dlp")
    # 3. Common Mac user-install location
    candidates.append(
        Path.home()
        / "Library"
        / "Python"
        / "{}.{}".format(sys.version_info.major, sys.version_info.minor)
        / "bin"
        / "yt-dlp"
    )
    for candidate in candidates:
        if _is_runnable(candidate):
            return [str(candidate)]
    # 4. The package itself, if importable — immune to broken console-script shims
    module_cmd = _module_cmd()
    if module_cmd:
        return module_cmd
    return ["yt-dlp"]  # fallback — surfaces as a clean error, never a crash


def _module_cmd() -> Optional[List[str]]:
    """`python -m yt_dlp` form, used when no runnable binary is found."""
    try:
        if importlib.util.find_spec("yt_dlp") is not None:
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None


YTDLP_CMD = _find_ytdlp()
YTDLP_PATH = YTDLP_CMD[0]
logger.info("playlist_service: yt-dlp resolved to: %s", " ".join(YTDLP_CMD))


def _launch_prefixes() -> List[List[str]]:
    """Argv prefixes to try, in order: the resolved binary, then `-m yt_dlp`."""
    prefixes = [list(YTDLP_CMD)]
    fallback = _module_cmd()
    if fallback and fallback != YTDLP_CMD:
        prefixes.append(fallback)
    return prefixes


# ─── URL classification ──────────────────────────────────────────────────────
def _parse(url: str) -> Any:
    """urlparse that tolerates a missing scheme ('youtube.com/playlist?list=..')."""
    raw = (url or "").strip()
    if raw and "://" not in raw and not raw.startswith("//"):
        raw = "https://" + raw
    try:
        return urlparse(raw)
    except Exception:
        return urlparse("")


def _is_youtube(netloc: str) -> bool:
    host = (netloc or "").split("@")[-1].split(":")[0].lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]
    return any(host == h or host.endswith("." + h) for h in _YOUTUBE_HOSTS)


def _classify(url: str) -> Dict[str, Any]:
    """Break a URL down into the bits the expander and the integrator care about.

    Returns {is_playlist, is_watch_with_list, playlist_id, video_id, is_channel}.
    """
    parsed = _parse(url)
    path = parsed.path or ""
    query = parse_qs(parsed.query or "")
    playlist_id = (query.get("list") or [None])[0]
    video_id = (query.get("v") or [None])[0]

    # youtu.be/<id> carries the video id in the path
    if not video_id and parsed.netloc and "youtu.be" in parsed.netloc.lower():
        tail = path.strip("/").split("/")[0]
        if _VIDEO_ID_RE.match(tail or ""):
            video_id = tail

    on_youtube = _is_youtube(parsed.netloc)
    is_channel = on_youtube and any(path.startswith(p) for p in _CHANNEL_PREFIXES)
    is_playlist_path = on_youtube and path.rstrip("/").endswith("/playlist")
    has_list = bool(playlist_id) and (on_youtube or not parsed.netloc)

    # A watch URL that also carries list= — a video *played from* a playlist.
    is_watch_with_list = bool(playlist_id and video_id)

    return {
        "is_playlist": bool(has_list or is_playlist_path or is_channel),
        "is_watch_with_list": is_watch_with_list,
        "playlist_id": playlist_id,
        "video_id": video_id,
        "is_channel": is_channel,
    }


def is_playlist_url(url: str) -> bool:
    """True if the URL points at a playlist, mix or channel (sync, instant).

    Covers `list=` on any YouTube URL (including a plain watch URL played from
    inside a playlist), `/playlist?list=..`, and the `/@handle`, `/c/..`,
    `/user/..`, `/channel/..` channel forms.
    """
    try:
        return _classify(url)["is_playlist"]
    except Exception as e:  # defensive — never let URL parsing break a caller
        logger.warning("is_playlist_url failed for %r: %s", url, e)
        return False


def _target_url(url: str, info: Dict[str, Any]) -> str:
    """Canonical URL to hand yt-dlp.

    A watch?v=..&list=PL.. URL is rewritten to /playlist?list=PL.. so yt-dlp
    enumerates the whole list. Auto-generated mixes (RD*/UL*) have no standalone
    playlist page, so those are passed through untouched.
    """
    pid = info.get("playlist_id")
    if pid and not pid.startswith(("RD", "UL")):
        return "https://www.youtube.com/playlist?list={}".format(pid)
    return (url or "").strip()


# ─── Formatting ──────────────────────────────────────────────────────────────
def _format_duration(seconds: Any) -> str:
    """Format seconds as HH:MM:SS / MM:SS (mirrors video_service.format_duration)."""
    try:
        total = int(float(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    if total < 0:
        total = 0
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    if hours > 0:
        return "{:02d}:{:02d}:{:02d}".format(hours, minutes, secs)
    return "{:02d}:{:02d}".format(minutes, secs)


def _empty(error: Optional[str] = None, title: str = "", info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Degraded payload — same shape as success, plus an `error` key."""
    info = info or {}
    payload = {
        "playlist_title": title,
        "count": 0,
        "videos": [],
        "playlist_id": info.get("playlist_id"),
        "is_watch_with_list": bool(info.get("is_watch_with_list")),
        "single_video_url": _single_video_url(info),
        "truncated": False,
    }
    if error:
        payload["error"] = error
    return payload


def _single_video_url(info: Dict[str, Any]) -> Optional[str]:
    """The one video a watch?v=..&list=.. URL was actually pointing at, if any."""
    vid = info.get("video_id")
    if vid and _VIDEO_ID_RE.match(vid):
        return "https://www.youtube.com/watch?v={}".format(vid)
    return None


# ─── Flat-JSON parsing ───────────────────────────────────────────────────────
def _walk_entries(node: Any, out: List[dict], limit: int) -> None:
    """Depth-first flatten of yt-dlp entries (channel dumps nest playlist tabs)."""
    if len(out) >= limit or not isinstance(node, dict):
        return
    entries = node.get("entries")
    if isinstance(entries, list):
        for child in entries:
            if len(out) >= limit:
                return
            _walk_entries(child, out, limit)
        return
    out.append(node)


def _entry_to_video(entry: dict, index: int) -> Optional[dict]:
    """Convert one flat entry to the payload shape, or None if unusable."""
    title = entry.get("title")
    if not title or not str(title).strip():
        return None  # private/deleted entries come back with a null title
    title = str(title).strip()
    if title.lower().strip("[]").strip() in _UNAVAILABLE_TITLES:
        return None
    if entry.get("availability") in ("private", "needs_auth"):
        return None

    vid = entry.get("id") or ""
    url = ""
    if _VIDEO_ID_RE.match(str(vid)):
        # Flat entries usually carry only the bare id — canonicalise it.
        url = "https://www.youtube.com/watch?v={}".format(vid)
    else:
        raw = entry.get("url") or entry.get("webpage_url") or ""
        if raw and not str(raw).startswith("http"):
            raw = "https://www.youtube.com/watch?v={}".format(raw)
        url = str(raw)
    if not url:
        return None

    return {
        "index": index,
        "url": url,
        "title": title,
        "duration": _format_duration(entry.get("duration")),
    }


# ─── Public API ──────────────────────────────────────────────────────────────
async def expand_playlist(url: str, max_videos: int = DEFAULT_MAX_VIDEOS) -> dict:
    """Expand a YouTube playlist/mix/channel URL into a list of video URLs.

    Async and non-blocking: runs `yt-dlp --flat-playlist -J` through
    `asyncio.create_subprocess_exec` with a bounded 120s budget. Never
    raises for expected failures — a bad URL, a private playlist, a missing
    yt-dlp binary or a timeout all return an empty/partial payload with `error`.

    Args:
        url: Playlist, mix, channel or watch-inside-a-playlist URL.
        max_videos: Cap on returned videos (1..200).

    Returns:
        {
          "playlist_title": str,
          "count": int,
          "videos": [{"index": int, "url": str, "title": str, "duration": str}],
          # advisory extras for the caller:
          "playlist_id": Optional[str],
          "is_watch_with_list": bool,   # URL was a video played from a playlist
          "single_video_url": Optional[str],  # that one video, so the UI can offer a choice
          "truncated": bool,            # more videos exist beyond max_videos
          "error": str                  # present ONLY on failure/partial results
        }
    """
    try:
        limit = int(max_videos)
    except (TypeError, ValueError):
        limit = DEFAULT_MAX_VIDEOS
    limit = max(1, min(limit, MAX_VIDEOS_CAP))

    info = _classify(url)
    if not info["is_playlist"]:
        logger.info("expand_playlist: not a playlist URL: %r", url)
        return _empty("Not a playlist URL — no 'list=' parameter, /playlist or channel path found.", info=info)

    target = _target_url(url, info)
    args = [
        "--flat-playlist",
        "-J",
        "--yes-playlist",
        "--playlist-end", str(limit + 1),  # +1 probe so we can report `truncated`
        "--extractor-args", "youtube:player_client=android,ios,tv;player_skip=web,mweb",
        "--ignore-errors",
        "--no-warnings",
        "--no-check-certificates",
        "--legacy-server-connect",
        "--force-ipv4",
        "--geo-bypass",
        target,
    ]

    logger.info("Expanding playlist (max %d): %s", limit, target)

    process = None
    launch_error = None
    for prefix in _launch_prefixes():
        try:
            process = await asyncio.create_subprocess_exec(
                *(list(prefix) + args),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            break
        except (FileNotFoundError, PermissionError, OSError) as e:
            # e.g. a console-script whose shebang python was deleted — try the next form
            launch_error = e
            logger.warning("Could not exec %s: %s", " ".join(prefix), e)

    if process is None:
        logger.error("yt-dlp could not be launched: %s", launch_error)
        return _empty(
            "yt-dlp not found or not runnable. Install with: pip install yt-dlp", info=info
        )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(process.communicate(), timeout=EXPAND_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("Playlist expansion timed out after %ss: %s", EXPAND_TIMEOUT_S, target)
        try:
            process.kill()
            await process.wait()
        except Exception:
            pass
        return _empty(
            "Playlist expansion timed out after {}s — try a smaller max_videos.".format(EXPAND_TIMEOUT_S),
            info=info,
        )

    stdout = (stdout_b or b"").decode("utf-8", errors="replace").strip()
    stderr = (stderr_b or b"").decode("utf-8", errors="replace").strip()

    if not stdout:
        detail = stderr.splitlines()[-1] if stderr else "yt-dlp returned no data"
        logger.warning("Playlist expansion produced no JSON (rc=%s): %s", process.returncode, detail)
        return _empty("Could not read playlist: {}".format(detail[:300]), info=info)

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        # -J normally emits one object; fall back to the last complete JSON line.
        data = None
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
        if data is None:
            logger.warning("Playlist JSON unparseable (rc=%s)", process.returncode)
            return _empty("Could not parse playlist metadata from yt-dlp.", info=info)

    if not isinstance(data, dict):
        # yt-dlp emits a bare `null` for a playlist that does not exist / is private
        detail = stderr.splitlines()[-1] if stderr else "playlist not found, private, or empty"
        logger.warning("Playlist returned no metadata object: %s", detail)
        return _empty("Could not read playlist: {}".format(detail[:300]), info=info)

    playlist_title = (
        data.get("title")
        or data.get("playlist_title")
        or data.get("channel")
        or data.get("uploader")
        or "Playlist"
    )

    flat: List[dict] = []
    _walk_entries(data, flat, limit + 1)
    # `--playlist-end limit+1` means reaching limit+1 entries proves more remain.
    truncated = len(flat) > limit

    # Filter FIRST, slice second: skipping a private entry must not shrink the
    # returned list below max_videos while a usable entry waits behind it.
    videos: List[dict] = []
    skipped = 0
    for entry in flat:
        video = _entry_to_video(entry if isinstance(entry, dict) else {}, len(videos) + 1)
        if video is None:
            skipped += 1
            continue
        videos.append(video)
    videos = videos[:limit]

    if skipped:
        logger.info("Skipped %d unavailable playlist entries", skipped)

    payload = {
        "playlist_title": str(playlist_title),
        "count": len(videos),
        "videos": videos,
        "playlist_id": info.get("playlist_id"),
        "is_watch_with_list": bool(info.get("is_watch_with_list")),
        "single_video_url": _single_video_url(info),
        "truncated": truncated,
    }

    if not videos:
        detail = stderr.splitlines()[-1] if stderr else "playlist is empty or fully unavailable"
        payload["error"] = "No playable videos found: {}".format(detail[:300])
        logger.warning("Playlist expanded to 0 videos: %s", target)
    else:
        logger.info("Expanded '%s' -> %d videos", payload["playlist_title"], len(videos))

    return payload
