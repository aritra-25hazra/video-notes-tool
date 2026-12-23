"""Quiz and flashcard generation service.

Generates quizzes from video content and exports to Anki-compatible format.
"""
import json
import logging

logger = logging.getLogger(__name__)


async def generate_quiz(transcript: str, num_questions: int = 10, language: str = "en") -> dict:
    """Generate quiz questions from video transcript using LLM.

    Returns:
        {
            "title": str,
            "questions": [{question, options, correct_answer, explanation}],
            "flashcards": [{front, back}],
        }
    """
    from services.llm_processor import _call_llm

    import languages as _langs

    lang_inst = ""
    if _langs.normalize(language) != "en":
        lang_inst = "Generate ALL output in %s. %s " % (
            _langs.get_name(language), _langs.instruction(language))

    prompt = f"""{lang_inst}You are an expert educator. Based on the following transcript, generate:

1. {num_questions} multiple-choice quiz questions (4 options each)
2. {num_questions} flashcards (front: question, back: answer)

Return ONLY valid JSON in this format:
{{
  "questions": [
    {{
      "question": "...",
      "options": ["A) ...", "B) ...", "C) ...", "D) ..."],
      "correct_answer": "A",
      "explanation": "..."
    }}
  ],
  "flashcards": [
    {{
      "front": "What is ...?",
      "back": "..."
    }}
  ]
}}

Transcript:
{transcript[:8000]}

Generate the quiz JSON:"""

    import asyncio
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _call_llm, prompt)

    try:
        cleaned = result.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1]
            cleaned = cleaned.rsplit("```", 1)[0]
        data = json.loads(cleaned)
        return {
            "title": "Video Quiz",
            "questions": data.get("questions", [])[:num_questions],
            "flashcards": data.get("flashcards", [])[:num_questions],
        }
    except (json.JSONDecodeError, Exception) as e:
        logger.warning(f"Failed to parse quiz: {e}")
        return {"title": "Video Quiz", "questions": [], "flashcards": []}


def export_anki_csv(flashcards: list[dict]) -> str:
    """Export flashcards as Anki-importable CSV (tab-separated)."""
    lines = []
    for card in flashcards:
        front = card.get("front", "").replace("\t", " ").replace("\n", "<br>")
        back = card.get("back", "").replace("\t", " ").replace("\n", "<br>")
        lines.append(f"{front}\t{back}")
    return "\n".join(lines)
