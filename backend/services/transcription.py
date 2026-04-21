"""Speech-to-text transcription using OpenAI Whisper."""
import logging
import whisper
from pathlib import Path
from config import settings

logger = logging.getLogger(__name__)

# Global model cache
_model = None


def _get_model():
    """Load Whisper model (cached)."""
    global _model
    if _model is None:
        logger.info(f"Loading Whisper model: {settings.whisper_model}")
        _model = whisper.load_model(settings.whisper_model)
        logger.info("Whisper model loaded successfully")
    return _model


async def transcribe(audio_path: Path) -> dict:
    """Transcribe an audio file using OpenAI Whisper.

    Args:
        audio_path: Path to WAV audio file

    Returns:
        Dictionary with:
            - text: Full transcript text
            - segments: List of {start, end, text} dicts
            - language: Detected language code
    """
    import asyncio

    logger.info(f"Transcribing: {audio_path}")

    # Run Whisper in a thread pool to avoid blocking the event loop
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _transcribe_sync, str(audio_path))

    segments = []
    for seg in result.get("segments", []):
        segments.append({
            "start": seg["start"],
            "end": seg["end"],
            "text": seg["text"].strip(),
        })

    full_text = result.get("text", "").strip()
    detected_lang = result.get("language", "en")

    logger.info(
        f"Transcription complete: {len(segments)} segments, "
        f"language={detected_lang}, {len(full_text)} chars"
    )

    return {
        "text": full_text,
        "segments": segments,
        "language": detected_lang,
    }


def _transcribe_sync(audio_path: str) -> dict:
    """Synchronous transcription wrapper."""
    import os
    
    # Check if the file is extremely small (< 1KB), which usually means just a header and no audio.
    if not os.path.exists(audio_path) or os.path.getsize(audio_path) < 1000:
        raise ValueError("The video contains no recognizable audio track or is too short to transcribe.")

    try:
        model = _get_model()
        result = model.transcribe(
            audio_path,
            verbose=False,
            word_timestamps=False,
            fp16=False,  # Use FP32 for CPU compatibility
        )
        return result
    except Exception as e:
        if "cannot reshape tensor of 0 elements" in str(e):
            raise ValueError("The audio track is functionally empty (no speech detected) and cannot be transcribed.")
        raise e


def format_timestamp(seconds: float) -> str:
    """Convert seconds to HH:MM:SS format."""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def get_timestamped_transcript(segments: list) -> str:
    """Create a formatted transcript with timestamps.

    Returns a string like:
        [00:00] Hello everyone, welcome to this lecture.
        [00:15] Today we'll discuss machine learning.
    """
    lines = []
    for seg in segments:
        ts = format_timestamp(seg["start"])
        lines.append(f"[{ts}] {seg['text']}")
    return "\n".join(lines)
