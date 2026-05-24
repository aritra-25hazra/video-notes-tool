"""Video download and audio extraction service."""
import os
import re
import sys
import shutil
import subprocess
import logging
from pathlib import Path
from typing import Optional
from config import settings
import imageio_ffmpeg

logger = logging.getLogger(__name__)
FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()

# Auto-discover yt-dlp — works even when not in PATH (e.g. Mac Python 3.9 user install)
def _find_ytdlp() -> str:
    # 1. Check PATH first
    found = shutil.which("yt-dlp")
    if found:
        return found
    # 2. Check same bin dir as current Python interpreter
    bin_dir = Path(sys.executable).parent
    candidate = bin_dir / "yt-dlp"
    if candidate.exists():
        return str(candidate)
    # 3. Common Mac user-install location
    user_bin = Path.home() / "Library" / "Python" / f"{sys.version_info.major}.{sys.version_info.minor}" / "bin" / "yt-dlp"
    if user_bin.exists():
        return str(user_bin)
    return "yt-dlp"  # fallback — will raise clear error if missing

YTDLP_PATH = _find_ytdlp()
logger.info(f"yt-dlp resolved to: {YTDLP_PATH}")


def extract_video_id(url: str) -> Optional[str]:
    """Extract YouTube video ID from a URL."""
    patterns = [
        r'(?:v=|/v/|youtu\.be/|/embed/|/shorts/)([A-Za-z0-9_-]{11})',
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


async def get_youtube_transcript(video_id: str, language: str = "en") -> dict:
    """Fetch YouTube transcript via youtube-transcript-api (no audio download needed).
    
    Returns the same dict shape as transcription.transcribe():
        {text, segments, language}
    """
    import asyncio
    from youtube_transcript_api import YouTubeTranscriptApi
    from youtube_transcript_api._errors import NoTranscriptFound, TranscriptsDisabled

    def _fetch_sync():
        api = YouTubeTranscriptApi()
        t_list = api.list(video_id)

        # Priority: requested language → English → first available auto-generated → any
        preferred = [language, "en"]
        transcript = None

        # Try manual transcripts first
        try:
            transcript = t_list.find_manually_created_transcript(preferred)
        except Exception:
            pass

        # Then auto-generated
        if transcript is None:
            try:
                transcript = t_list.find_generated_transcript(preferred)
            except Exception:
                pass

        # Then absolutely anything
        if transcript is None:
            for t in t_list:
                transcript = t
                break

        if transcript is None:
            raise NoTranscriptFound(video_id, preferred, t_list)

        snippets = list(transcript.fetch())
        segments = [
            {"start": float(s.start), "end": float(s.start + s.duration), "text": s.text.strip()}
            for s in snippets
        ]
        full_text = " ".join(s["text"] for s in segments)
        return {
            "text": full_text,
            "segments": segments,
            "language": transcript.language_code,
        }

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _fetch_sync)



async def download_youtube_audio(url: str, output_dir: Path) -> Path:
    """Download audio from a YouTube video using yt-dlp.

    Args:
        url: YouTube video URL
        output_dir: Directory to save the audio file

    Returns:
        Path to the downloaded audio file (WAV format)
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "audio.wav"

    logger.info(f"Downloading audio from: {url}")

    cmd = [
        YTDLP_PATH,
        "--rm-cache-dir",
        "--extractor-args", "youtube:player_client=android,ios,tv;player_skip=web,mweb",
        "--ffmpeg-location", FFMPEG_PATH,
        "--extract-audio",
        "--audio-format", "wav",
        "--audio-quality", "0",
        "--output", str(output_dir / "audio.%(ext)s"),
        "--no-playlist",
        "--no-check-certificates",
        "--legacy-server-connect",
        "--force-ipv4",
        "--geo-bypass",
        "--quiet",
        url,
    ]

    try:
        process = await _run_command(cmd)
        if process.returncode != 0:
            if "Unsupported URL" in process.stderr:
                raise RuntimeError("Unsupported video link. Please provide a valid platform URL.")
            raise RuntimeError(f"Video download failed: {process.stderr.strip()}")

        # yt-dlp might create the file with different extensions during conversion
        wav_files = list(output_dir.glob("audio.wav"))
        if wav_files:
            return wav_files[0]

        # Fallback: find any audio file and convert
        audio_files = list(output_dir.glob("audio.*"))
        if audio_files:
            return await convert_to_wav(audio_files[0], output_path)

        raise FileNotFoundError("No audio file found after download")

    except FileNotFoundError:
        raise RuntimeError(
            "yt-dlp not found. Install with: pip install yt-dlp"
        )


async def extract_audio_from_file(video_path: Path, output_dir: Path) -> Path:
    """Extract audio from an uploaded video file.

    Args:
        video_path: Path to the video file
        output_dir: Directory to save the audio file

    Returns:
        Path to the extracted audio file (WAV format)
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "audio.wav"

    logger.info(f"Extracting audio from: {video_path}")

    return await convert_to_wav(video_path, output_path)


async def convert_to_wav(input_path: Path, output_path: Path) -> Path:
    """Convert any audio/video file to WAV format using ffmpeg."""
    cmd = [
        FFMPEG_PATH,
        "-i", str(input_path),
        "-vn",  # no video
        "-acodec", "pcm_s16le",
        "-ar", "16000",  # 16kHz sample rate (optimal for Whisper)
        "-ac", "1",  # mono
        "-y",  # overwrite
        str(output_path),
    ]

    process = await _run_command(cmd)
    if process.returncode != 0:
        raise RuntimeError(f"ffmpeg conversion failed: {process.stderr}")

    return output_path


async def get_video_info(url: str) -> dict:
    """Get video metadata (title, duration) from URL."""
    cmd = [
        YTDLP_PATH,
        "--rm-cache-dir",
        "--extractor-args", "youtube:player_client=android,ios,tv;player_skip=web,mweb",
        "--dump-json",
        "--no-download",
        "--no-playlist",
        "--no-check-certificates",
        "--legacy-server-connect",
        "--force-ipv4",
        url,
    ]

    try:
        process = await _run_command(cmd)
        if process.returncode != 0:
            return {"title": "Unknown", "duration": 0}

        import json
        info = json.loads(process.stdout)
        return {
            "title": info.get("title", "Unknown"),
            "duration": info.get("duration", 0),
            "channel": info.get("channel", "Unknown"),
        }
    except Exception:
        return {"title": "Unknown", "duration": 0}


def format_duration(seconds: int) -> str:
    """Format seconds into HH:MM:SS."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


async def _run_command(cmd: list) -> object:
    """Run a shell command asynchronously."""
    import asyncio

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()

    class Result:
        pass

    result = Result()
    result.returncode = process.returncode
    result.stdout = stdout.decode("utf-8", errors="replace")
    result.stderr = stderr.decode("utf-8", errors="replace")
    return result
