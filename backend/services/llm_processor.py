"""LLM-based processing using Ollama (local) with Gemini fallback.

Uses Ollama's local API for free, unlimited inference.
Falls back to Gemini if Ollama is unavailable.
"""
import json
import logging
import time
import requests
from config import settings

logger = logging.getLogger(__name__)

# Ollama config
OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_MODEL = "gemma3:4b"

# Retry config
MAX_RETRIES = 3
BASE_DELAY = 5


def _call_ollama(prompt: str) -> str:
    """Call local Ollama API."""
    for attempt in range(MAX_RETRIES):
        try:
            response = requests.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={
                    "model": OLLAMA_MODEL,
                    "prompt": prompt,
                    "stream": False,
                    "options": {
                        "temperature": 0.3,
                        "num_predict": 4096,
                    },
                },
                timeout=300,  # 5 min timeout for long transcripts
            )
            response.raise_for_status()
            data = response.json()
            return data.get("response", "")
        except Exception as e:
            logger.warning(f"Ollama call failed (attempt {attempt + 1}): {e}")
            if attempt < MAX_RETRIES - 1:
                time.sleep(BASE_DELAY)
            else:
                raise RuntimeError(f"Ollama failed after {MAX_RETRIES} attempts: {e}")


def _call_gemini(prompt: str) -> str:
    """Fallback: call Gemini API with multi-model fallback and smart retry."""
    from google import genai
    import re

    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        raise RuntimeError("No Gemini API key configured")

    client = genai.Client(api_key=settings.gemini_api_key)

    # Model fallback chain — verified against the live API (models that actually exist)
    model_chain = [
        "gemini-2.0-flash-lite",    # Primary fallback: separate quota from gemini-2.0-flash
        "gemini-flash-lite-latest", # Alias: another separate quota pool
        "gemini-2.5-flash",         # Next gen: higher quota limits
        "gemini-flash-latest",      # Generic latest flash alias
        "gemini-2.0-flash",         # Last resort: original (may be exhausted)
    ]

    last_error = None
    for model_name in model_chain:
        for attempt in range(MAX_RETRIES):
            try:
                logger.info(f"Trying Gemini model: {model_name} (attempt {attempt + 1})")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                return response.text
            except Exception as e:
                err_str = str(e)
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                    # Try to parse retryDelay from the error response
                    retry_delay_match = re.search(r"'retryDelay':\s*'(\d+(?:\.\d+)?)s'", err_str)
                    if retry_delay_match:
                        delay = float(retry_delay_match.group(1)) + 2
                    else:
                        delay = BASE_DELAY * (2 ** attempt)

                    if attempt < MAX_RETRIES - 1:
                        logger.warning(f"Gemini model {model_name} rate limited (429), retrying in {delay:.0f}s...")
                        time.sleep(delay)
                    else:
                        logger.warning(f"Gemini model {model_name} quota exhausted, trying next model...")
                        last_error = e
                        break  # Try next model in chain
                else:
                    raise  # Non-quota error — re-raise immediately

    raise RuntimeError(f"All Gemini models exhausted their quota. Last error: {last_error}")


def _call_llm(prompt: str) -> str:
    """Try Ollama first, fall back to Gemini."""
    try:
        # Check if Ollama is running
        health = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=3)
        if health.status_code == 200:
            logger.info("Using Ollama (local)")
            return _call_ollama(prompt)
    except Exception:
        logger.info("Ollama not available, trying Gemini...")

    return _call_gemini(prompt)


async def generate_all(transcript: str, timestamped_transcript: str, language: str = "en") -> dict:
    """Generate notes, timestamps, AND actions in a SINGLE LLM call."""
    import asyncio

    lang_instruction = ""
    if language and language != "en":
        import languages as _langs
        lang_instruction = "Generate ALL output in %s. %s " % (
            _langs.get_name(language), _langs.instruction(language))

    prompt = f"""{lang_instruction}You are an expert video analyst and note-taker. Analyze the following video transcript and produce THREE outputs in a single response.

=== OUTPUT 1: ORGANIZED NOTES ===
Convert the transcript into well-organized, hierarchical notes.
- Use Markdown formatting with headers (##, ###), bullet points, and bold text
- Group related topics under clear section headers
- Highlight key concepts in **bold**
- Add a "Key Takeaways" section at the end

=== OUTPUT 2: KEY TIMESTAMPS ===
Identify 8-15 important moments from the timestamped transcript below.
Return as a JSON array with fields: "time" (string like "05:23"), "seconds" (number), "summary" (1-2 sentences), "importance" ("high"/"medium"/"low")

=== OUTPUT 3: ACTION ITEMS ===
Extract all action items, tasks, decisions, and follow-ups.
Return as a JSON array with fields: "task" (description), "priority" ("high"/"medium"/"low"), "category" ("todo"/"decision"/"follow-up"/"question"/"idea"), "timestamp" (string or null)
If no clear actions exist, create relevant study/review tasks based on content.

=== FORMAT YOUR RESPONSE EXACTLY LIKE THIS ===
---NOTES_START---
(your markdown notes here)
---NOTES_END---
---TIMESTAMPS_START---
(your JSON array here)
---TIMESTAMPS_END---
---ACTIONS_START---
(your JSON array here)
---ACTIONS_END---

=== PLAIN TRANSCRIPT ===
{transcript[:8000]}

=== TIMESTAMPED TRANSCRIPT ===
{timestamped_transcript[:4000]}

Generate all three outputs now:"""

    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _call_llm, prompt)

    return _parse_combined_response(result)


def _parse_combined_response(response: str) -> dict:
    """Parse the combined response into notes, timestamps, actions."""
    notes = ""
    timestamps = []
    actions = []

    # Extract notes
    try:
        if "---NOTES_START---" in response and "---NOTES_END---" in response:
            notes = response.split("---NOTES_START---")[1].split("---NOTES_END---")[0].strip()
        else:
            notes = response.split("---TIMESTAMPS_START---")[0].strip() if "---TIMESTAMPS_START---" in response else response
    except Exception as e:
        logger.warning(f"Failed to extract notes: {e}")
        notes = response[:2000]

    # Extract timestamps
    try:
        if "---TIMESTAMPS_START---" in response and "---TIMESTAMPS_END---" in response:
            ts_raw = response.split("---TIMESTAMPS_START---")[1].split("---TIMESTAMPS_END---")[0].strip()
            ts_raw = _clean_json(ts_raw)
            timestamps = json.loads(ts_raw)
    except (json.JSONDecodeError, Exception) as e:
        logger.warning(f"Failed to parse timestamps: {e}")

    # Extract actions
    try:
        if "---ACTIONS_START---" in response and "---ACTIONS_END---" in response:
            act_raw = response.split("---ACTIONS_START---")[1].split("---ACTIONS_END---")[0].strip()
            act_raw = _clean_json(act_raw)
            actions = json.loads(act_raw)
    except (json.JSONDecodeError, Exception) as e:
        logger.warning(f"Failed to parse actions: {e}")

    return {
        "notes": notes,
        "timestamps": timestamps,
        "actions": actions,
    }


def _clean_json(text: str) -> str:
    """Remove markdown code fences from JSON text."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        text = text.rsplit("```", 1)[0]
    return text.strip()


async def translate_content(content: dict, target_language: str = "hi") -> dict:
    """Translate notes into any supported language (no-op for English)."""
    import asyncio
    import languages as _langs

    if not target_language or target_language == "en":
        return content
    if not _langs.is_supported(target_language):
        logger.warning("Unsupported translation target %r — leaving content as-is", target_language)
        return content

    target_name = _langs.get_name(target_language)
    prompt = f"""Translate the following content to {target_name}. {_langs.instruction(target_language)}
Maintain ALL formatting, structure, and markdown exactly as it appears.
Do not translate code blocks, variable names, or technical identifiers — leave those in the original.

{content.get('notes', '')}

Return ONLY the translated notes (maintain markdown formatting):"""

    loop = asyncio.get_event_loop()
    translated_notes = await loop.run_in_executor(None, _call_llm, prompt)

    return {
        "notes": translated_notes,
        "timestamps": content.get("timestamps", []),
        "actions": content.get("actions", []),
    }


async def answer_question(question: str, context: str, language: str = "en") -> str:
    """Answer a question using RAG context from the transcript."""
    import asyncio

    lang_instruction = ""
    if language and language != "en":
        import languages as _langs
        lang_instruction = "Respond in %s. %s " % (
            _langs.get_name(language), _langs.instruction(language))

    prompt = f"""{lang_instruction}You are a helpful assistant that answers questions about a video based on its transcript.

Use ONLY the following transcript excerpts to answer the question. If the answer is not in the excerpts, say so.

Each excerpt is labeled with the timestamp where it starts in the video. When your answer uses information from an excerpt, cite that moment inline using its timestamp in square brackets, e.g. "The speaker introduces gradient descent [12:34] and later..." — use ONLY timestamps that appear in the excerpt labels, and cite the most relevant one or two moments.

Transcript excerpts:
{context}

Question: {question}

Provide a clear, concise answer with inline [MM:SS] citations:"""

    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _call_llm, prompt)
    return result
