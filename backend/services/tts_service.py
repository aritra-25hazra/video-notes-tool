"""Neural text-to-speech audio recaps using edge-tts (free Microsoft voices).

Generates a short spoken recap of the notes and saves it as an MP3 in the
job directory, so it is created once and served from disk afterwards.

Voices and script-language instructions come from the central registry in
``languages.py`` — every language it lists can be spoken here.
"""
import logging
import re
from pathlib import Path

import languages

logger = logging.getLogger(__name__)

RECAP_FILENAME = "recap.mp3"

# edge-tts struggles beyond a few thousand chars; recaps should be short anyway
MAX_SCRIPT_CHARS = 4500


def strip_markdown(text: str) -> str:
    """Flatten markdown notes into plain speakable text."""
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\*(.+?)\*", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^-{3,}$", "", text, flags=re.MULTILINE)
    text = re.sub(r"[|#>]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


# ─── Script fallback ───────────────────────────────────────
# edge-tts ships no Punjabi voice, and no voice in its catalogue renders Gurmukhi
# at all — the service drops the characters and returns zero audio bytes
# (verified against every *MultilingualNeural voice as well as hi-IN/ur-IN/en-IN).
# The Hindi voice does pronounce Punjabi correctly when the same words are
# written in Devanagari, so Gurmukhi is transliterated before synthesis.
# The two blocks are ISCII-aligned, so most of the map is a flat -0x100 shift
# (Gurmukhi U+0A00-U+0A7F -> Devanagari U+0900-U+097F).
_GURMUKHI_SHIFT_RANGES = (
    (0x0A01, 0x0A03),  # adak bindi, bindi, visarga
    (0x0A05, 0x0A0A),  # a aa i ii u uu
    (0x0A0F, 0x0A10),  # e ai
    (0x0A13, 0x0A28),  # o au, ka..na
    (0x0A2A, 0x0A30),  # pa..ra
    (0x0A32, 0x0A33),  # la lla
    (0x0A35, 0x0A36),  # va sha
    (0x0A38, 0x0A39),  # sa ha
    (0x0A3C, 0x0A3C),  # nukta
    (0x0A3E, 0x0A42),  # aa i ii u uu matras
    (0x0A47, 0x0A48),  # e ai matras
    (0x0A4B, 0x0A4D),  # o au matras, virama
    (0x0A59, 0x0A5B),  # khha ghha za
    (0x0A5C, 0x0A5C),  # rra -> dda+nukta
    (0x0A5E, 0x0A5E),  # fa
)

ADDAK = chr(0x0A71)      # doubles the consonant that follows it
VIRAMA = chr(0x094D)     # Devanagari halant, used to write the doubling
_GURMUKHI_LO = chr(0x0A00)
_GURMUKHI_HI = chr(0x0A7F)

# Gurmukhi nukta letters are normally stored decomposed (base + U+0A3C), and NFC
# will not recompose them — they sit in Unicode's composition exclusion table.
# Shifting each half separately is wrong for two of them: Gurmukhi sa+nukta is
# श, not "स़", and la+nukta is ळ, not "ल़". So map the pairs straight to their
# Devanagari letter. Written as codepoints on purpose — composed and decomposed
# glyphs are indistinguishable in an editor.
_NUKTA = 0x0A3C
_GURMUKHI_NUKTA_PAIRS = {
    chr(0x0A32) + chr(_NUKTA): chr(0x0933),  # la  + nukta -> LLA
    chr(0x0A38) + chr(_NUKTA): chr(0x0936),  # sa  + nukta -> SHA
    chr(0x0A16) + chr(_NUKTA): chr(0x0959),  # kha + nukta -> KHHA
    chr(0x0A17) + chr(_NUKTA): chr(0x095A),  # ga  + nukta -> GHHA
    chr(0x0A1C) + chr(_NUKTA): chr(0x095B),  # ja  + nukta -> ZA
    chr(0x0A21) + chr(_NUKTA): chr(0x095C),  # dda + nukta -> RRA
    chr(0x0A2B) + chr(_NUKTA): chr(0x095E),  # pha + nukta -> FA
}

_GURMUKHI_MAP = {chr(cp): chr(cp - 0x100)
                 for lo, hi in _GURMUKHI_SHIFT_RANGES
                 for cp in range(lo, hi + 1)}
_GURMUKHI_MAP.update({
    chr(0x0A70): chr(0x0902),            # tippi -> anusvara
    chr(0x0A72): chr(0x0907),            # iri (vowel bearer) -> I
    chr(0x0A73): chr(0x0909),            # ura (vowel bearer) -> U
    chr(0x0A75): chr(0x094D) + chr(0x092F),  # yakash -> subjoined YA
    chr(0x0A51): "",                     # udaat (tone mark, not spoken)
    chr(0x0A74): "",                     # ek onkar
    chr(0x0A76): "",                     # abbreviation sign
})
_GURMUKHI_MAP.update({chr(0x0A66 + n): str(n) for n in range(10)})  # digits

# Consonants only — the letters addak may geminate
_GURMUKHI_CONSONANTS = frozenset(
    [chr(cp) for cp in range(0x0A15, 0x0A29)]
    + [chr(cp) for cp in range(0x0A2A, 0x0A31)]
    + [chr(cp) for cp in (0x0A32, 0x0A33, 0x0A35, 0x0A36, 0x0A38, 0x0A39)]
    + [chr(cp) for cp in range(0x0A59, 0x0A5F)]
)

# The nukta pass above rewrites a few consonants to Devanagari before the main
# loop runs, so addak has to recognise those too or the gemination is dropped.
_DEVANAGARI_CONSONANTS = frozenset(
    [chr(cp) for cp in range(0x0915, 0x093A)]   # ka..ha
    + [chr(cp) for cp in range(0x0958, 0x0960)]  # qa..yya (nukta letters)
)


def _geminate_target(ch: str) -> str:
    """Devanagari consonant an addak should double, or "" if ch is not one."""
    if ch in _GURMUKHI_CONSONANTS:
        return _GURMUKHI_MAP.get(ch, "")
    if ch in _DEVANAGARI_CONSONANTS:
        return ch
    return ""


def to_speakable_script(text: str) -> str:
    """Rewrite text no voice can pronounce into an equivalent one that works.

    Currently only Gurmukhi -> Devanagari. Text without Gurmukhi is returned
    untouched, so this is safe to call on every script in every language.
    """
    if not text or not any(_GURMUKHI_LO <= ch <= _GURMUKHI_HI for ch in text):
        return text

    for pair, devanagari in _GURMUKHI_NUKTA_PAIRS.items():
        text = text.replace(pair, devanagari)

    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # addak geminates the next consonant: addak + KA -> KA + virama + KA
        if ch == ADDAK and i + 1 < n:
            doubled = _geminate_target(text[i + 1])
            if doubled:
                out.append(doubled + VIRAMA)
                i += 1
                continue
        # unmapped Gurmukhi (stray addak, rare signs) is dropped; everything
        # else — Devanagari from the pass above, Latin, digits — passes through
        keep = ch if (ch < _GURMUKHI_LO or ch > _GURMUKHI_HI) else ""
        out.append(_GURMUKHI_MAP.get(ch, keep))
        i += 1

    converted = "".join(out)
    logger.info("Transliterated Gurmukhi to Devanagari for TTS (no Gurmukhi voice exists)")
    return converted


def _build_recap_script(title: str, notes: str, language: str) -> str:
    """Ask the LLM for a tight spoken recap; fall back to the notes themselves.

    Blocking (sync LLM call) — callers must run it in an executor.
    """
    from services.llm_processor import _call_llm

    lang_instruction = languages.instruction(language)
    prompt = f"""You are writing a script for a short spoken audio recap of a video.
{lang_instruction}
Rules:
- 200 to 300 words, conversational, like a friendly host recapping the video.
- Cover the main ideas and end with the single most important takeaway.
- Plain text only: no markdown, no headers, no bullet points, no emojis, no stage directions.

Video title: {title}

Notes to recap:
{notes[:6000]}

Write only the script text:"""

    try:
        script = _call_llm(prompt).strip()
        # Guard against the model returning markdown anyway
        script = strip_markdown(script)
        if len(script) > 50:
            return script[:MAX_SCRIPT_CHARS]
        raise ValueError("LLM returned an unusably short script")
    except Exception as e:
        logger.warning(f"Recap script generation failed ({e}); falling back to raw notes")
        return strip_markdown(notes)[:MAX_SCRIPT_CHARS]


async def generate_audio_recap(
    job_id: str,
    title: str,
    notes: str,
    language: str,
    job_dir: Path,
    regenerate: bool = False,
) -> Path:
    """Create (or reuse) the MP3 recap for a job. Returns the file path.

    Async — the blocking LLM call runs in an executor, the synthesis is awaited.
    ``language`` accepts any code (or locale like ``"hi-IN"``) from
    ``languages.LANGUAGES``; anything unknown falls back to English.
    """
    import asyncio
    import edge_tts

    out_path = job_dir / RECAP_FILENAME
    if out_path.exists() and out_path.stat().st_size > 1000 and not regenerate:
        return out_path

    if not notes or not notes.strip():
        raise ValueError("No notes available to build an audio recap from")

    job_dir.mkdir(parents=True, exist_ok=True)

    loop = asyncio.get_event_loop()
    script = await loop.run_in_executor(
        None, _build_recap_script, title, notes, language
    )

    # Transliteration can lengthen the text (gemination, subjoined forms), so
    # re-apply the cap afterwards rather than before.
    script = to_speakable_script(script)[:MAX_SCRIPT_CHARS]
    if not script.strip():
        raise ValueError("Recap script is empty after cleanup — nothing to synthesize")

    voice = languages.get_voice(language)
    logger.info(
        f"[{job_id}] Synthesizing audio recap "
        f"({len(script)} chars, lang={languages.normalize(language)}, voice={voice})"
    )

    communicate = edge_tts.Communicate(script, voice)
    await communicate.save(str(out_path))

    if not out_path.exists() or out_path.stat().st_size < 1000:
        raise RuntimeError("TTS synthesis produced no audio")

    logger.info(f"[{job_id}] Audio recap saved: {out_path.stat().st_size // 1024} KB")
    return out_path
