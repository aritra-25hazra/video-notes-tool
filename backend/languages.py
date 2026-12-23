"""Central multi-language registry for VideoNotes AI.

Single source of truth for every language the product speaks: the display name,
the native name, a flag emoji for the UI, the neural voice used for audio
recaps, and the two-letter code Whisper expects for transcription.

Every ``tts_voice`` below was verified against a live ``edge_tts.list_voices()``
call (322 voices). Nothing here is guessed — if a voice id is not in that list
it does not appear in this file.

This module is pure data plus lookups: no I/O, no blocking work, safe to import
and call from anywhere (sync or async) on the event loop.
"""
import logging
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_CODE = "en"
DEFAULT_VOICE = "en-IN-NeerjaNeural"

# ─── Registry ──────────────────────────────────────────────
# code -> {"name", "native", "flag", "tts_voice", "whisper"}
# Indian languages are pinned to their *-IN voices so recaps keep a local accent.
LANGUAGES: dict = {
    "en": {"name": "English",   "native": "English",  "flag": "🇬🇧", "tts_voice": "en-IN-NeerjaNeural",  "whisper": "en"},
    "hi": {"name": "Hindi",     "native": "हिन्दी",     "flag": "🇮🇳", "tts_voice": "hi-IN-SwaraNeural",   "whisper": "hi"},
    "bn": {"name": "Bengali",   "native": "বাংলা",     "flag": "🇮🇳", "tts_voice": "bn-IN-TanishaaNeural", "whisper": "bn"},
    "ta": {"name": "Tamil",     "native": "தமிழ்",     "flag": "🇮🇳", "tts_voice": "ta-IN-PallaviNeural", "whisper": "ta"},
    "te": {"name": "Telugu",    "native": "తెలుగు",    "flag": "🇮🇳", "tts_voice": "te-IN-ShrutiNeural",  "whisper": "te"},
    "mr": {"name": "Marathi",   "native": "मराठी",     "flag": "🇮🇳", "tts_voice": "mr-IN-AarohiNeural",  "whisper": "mr"},
    "gu": {"name": "Gujarati",  "native": "ગુજરાતી",   "flag": "🇮🇳", "tts_voice": "gu-IN-DhwaniNeural",  "whisper": "gu"},
    "kn": {"name": "Kannada",   "native": "ಕನ್ನಡ",     "flag": "🇮🇳", "tts_voice": "kn-IN-SapnaNeural",   "whisper": "kn"},
    "ml": {"name": "Malayalam", "native": "മലയാളം",   "flag": "🇮🇳", "tts_voice": "ml-IN-SobhanaNeural", "whisper": "ml"},
    # No pa-* neural voice exists in edge-tts (verified), and no voice in the catalogue
    # can render Gurmukhi. Punjabi stays fully supported for transcription and notes;
    # its spoken recap uses the Hindi voice, which pronounces Punjabi correctly once
    # tts_service transliterates Gurmukhi to Devanagari. See TTS_FALLBACK_CODES below.
    "pa": {"name": "Punjabi",   "native": "ਪੰਜਾਬੀ",     "flag": "🇮🇳", "tts_voice": "hi-IN-SwaraNeural",   "whisper": "pa"},
    "ur": {"name": "Urdu",      "native": "اردو",      "flag": "🇮🇳", "tts_voice": "ur-IN-GulNeural",     "whisper": "ur"},
    "es": {"name": "Spanish",   "native": "Español",   "flag": "🇪🇸", "tts_voice": "es-ES-ElviraNeural",  "whisper": "es"},
    "fr": {"name": "French",    "native": "Français",  "flag": "🇫🇷", "tts_voice": "fr-FR-DeniseNeural",  "whisper": "fr"},
    "de": {"name": "German",    "native": "Deutsch",   "flag": "🇩🇪", "tts_voice": "de-DE-KatjaNeural",   "whisper": "de"},
    "ja": {"name": "Japanese",  "native": "日本語",     "flag": "🇯🇵", "tts_voice": "ja-JP-NanamiNeural",  "whisper": "ja"},
    "zh": {"name": "Chinese",   "native": "中文",       "flag": "🇨🇳", "tts_voice": "zh-CN-XiaoxiaoNeural", "whisper": "zh"},
    "ar": {"name": "Arabic",    "native": "العربية",    "flag": "🇸🇦", "tts_voice": "ar-SA-ZariyahNeural", "whisper": "ar"},
    "pt": {"name": "Portuguese", "native": "Português", "flag": "🇧🇷", "tts_voice": "pt-BR-FranciscaNeural", "whisper": "pt"},
    "ru": {"name": "Russian",   "native": "Русский",   "flag": "🇷🇺", "tts_voice": "ru-RU-SvetlanaNeural", "whisper": "ru"},
    "ko": {"name": "Korean",    "native": "한국어",     "flag": "🇰🇷", "tts_voice": "ko-KR-SunHiNeural",   "whisper": "ko"},
}

# Languages whose tts_voice is a documented stand-in rather than a native voice.
TTS_FALLBACK_CODES = frozenset({"pa"})

# Script hints appended to the LLM instruction so the model does not answer in
# the wrong writing system. None means the script is unambiguous.
_SCRIPTS: dict = {
    "hi": "Devanagari script",
    "bn": "Bengali script",
    "ta": "Tamil script",
    "te": "Telugu script",
    "mr": "Devanagari script",
    "gu": "Gujarati script",
    "kn": "Kannada script",
    "ml": "Malayalam script",
    "pa": "Gurmukhi script",
    "ur": "Perso-Arabic Nastaliq script, right-to-left",
    "ja": "kanji, hiragana and katakana as appropriate",
    "zh": "Simplified Chinese characters",
    "ar": "Modern Standard Arabic, Arabic script, right-to-left",
    "pt": "Brazilian Portuguese",
    "ru": "Cyrillic script",
    "ko": "Hangul",
}


# ─── Lookups ───────────────────────────────────────────────
def normalize(code: Optional[str]) -> str:
    """Reduce any locale-ish string to a registry code.

    ``"hi-IN"``, ``"HI"``, ``"en_US"``, ``"zh-Hans"`` all collapse to their
    primary subtag. Unknown or empty input returns ``DEFAULT_CODE``.
    """
    if not code or not isinstance(code, str):
        return DEFAULT_CODE
    primary = code.strip().lower().replace("_", "-").split("-")[0]
    return primary if primary in LANGUAGES else DEFAULT_CODE


def list_languages() -> "list[dict]":
    """Every supported language, in menu order, for ``GET /api/languages``.

    Returns ``[{"code", "name", "native", "flag"}, ...]`` — the UI-facing subset
    only; voice ids and Whisper codes stay server-side.
    """
    return [
        {"code": code, "name": meta["name"], "native": meta["native"], "flag": meta["flag"]}
        for code, meta in LANGUAGES.items()
    ]


def get_voice(code: str) -> str:
    """edge-tts voice id for a language. Falls back to ``en-IN-NeerjaNeural``."""
    resolved = normalize(code)
    voice = LANGUAGES.get(resolved, {}).get("tts_voice") or DEFAULT_VOICE
    if resolved in TTS_FALLBACK_CODES:
        logger.info(
            f"No native edge-tts voice for '{resolved}'; using stand-in voice {voice}"
        )
    return voice


def get_name(code: str) -> str:
    """English display name for a language. Unknown codes fall back to English."""
    return LANGUAGES.get(normalize(code), LANGUAGES[DEFAULT_CODE])["name"]


def get_native(code: str) -> str:
    """Endonym (the language's own name for itself)."""
    return LANGUAGES.get(normalize(code), LANGUAGES[DEFAULT_CODE])["native"]


def get_whisper(code: str) -> str:
    """Two-letter language code to hand Whisper. Falls back to ``en``."""
    return LANGUAGES.get(normalize(code), LANGUAGES[DEFAULT_CODE])["whisper"]


def is_supported(code: str) -> bool:
    """True only for a code that is actually in the registry.

    Unlike the getters this does *not* fall back, so callers can tell an
    unsupported code apart from an explicit ``"en"``. Locale forms such as
    ``"hi-IN"`` still count as supported.
    """
    if not code or not isinstance(code, str):
        return False
    return code.strip().lower().replace("_", "-").split("-")[0] in LANGUAGES


def instruction(code: str) -> str:
    """One-line LLM instruction pinning the output language and script.

    e.g. ``instruction("hi")`` -> ``"Write in Hindi (Devanagari script). Write
    the entire response in Hindi — do not switch to English except for
    technical terms that have no common translation."``
    """
    resolved = normalize(code)
    if resolved == DEFAULT_CODE:
        return "Write in clear, conversational English."

    name = LANGUAGES[resolved]["name"]
    script = _SCRIPTS.get(resolved)
    lead = f"Write in {name} ({script})." if script else f"Write in {name}."
    return (
        f"{lead} Write the entire response in {name} — do not switch to English "
        "except for technical terms that have no common translation."
    )
