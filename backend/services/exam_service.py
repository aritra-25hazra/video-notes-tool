"""Exam mode: a question bank per video, graded attempts, weak-topic tracking.

Pure helpers: no database or LLM access here. main.py generates the bank
(through the shared AI cache), stores attempts and calls these.

Everything the model returns is untrusted: questions without four distinct
options or a valid answer are dropped, topics are trimmed, and a question's
moment in the video must be one of the key timestamps we gave the model.
"""
import hashlib
import random
import re
from typing import Optional

from models import EXAM_MAX_QUESTIONS

BANK_SIZE = EXAM_MAX_QUESTIONS  # one bank covers the longest exam
MIN_OPTIONS, MAX_OPTIONS = 3, 6
MAX_QUESTION_CHARS = 600
MAX_OPTION_CHARS = 300
MAX_EXPLANATION_CHARS = 1200
MAX_TOPIC_CHARS = 40
TOPIC_WINDOW = 10        # a topic's level comes from its last 10 answers
WEAK_BELOW = 0.6         # under 60% correct: weak
STRONG_FROM = 0.8        # 80% and up: strong
MIN_ANSWERS = 2          # fewer answers than this: not enough to judge

_OPTION_PREFIX = re.compile(r"^\s*\(?([A-Fa-f1-6])(?:\)|[.:\-])\s+")
_LETTER = re.compile(r"^\s*\(?([A-Fa-f])\)?\s*[.):]?\s*$")


def build_prompt(notes: str, moments: list, count: int, language_instruction: str = "") -> str:
    moment_lines = "\n".join(f"- {m['time']}: {m['summary']}" for m in moments[:30])
    moment_block = (
        f"\nKey moments of the video (time: what happens):\n{moment_lines}\n" if moment_lines else ""
    )
    return f"""{language_instruction}You are an examiner writing a practice exam for a student who studied the notes below.

Write {count} multiple-choice questions that test understanding, not trivia:
- Mix recall, understanding and application questions.
- Exactly 4 options per question, exactly one correct; make the wrong options plausible.
- Do not put letters or numbers in front of the options.
- "topic": a short topic name (2-4 words). Use between 3 and 6 distinct topics for the whole exam and repeat the exact same topic text for questions on the same topic.
- "moment": the time of the key moment below where the answer is explained, copied exactly, or null if none fits.
- "explanation": one or two sentences on why the answer is right.
{moment_block}
Return ONLY valid JSON:
{{"questions": [{{"question": "...", "options": ["...", "...", "...", "..."], "answer": 0, "explanation": "...", "topic": "...", "moment": "05:23"}}]}}
"answer" is the index (0-3) of the correct option.

Notes:
{notes[:10000]}"""


def _clean(text, limit: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _strip_labels(options: list) -> list:
    """Drop "A) " / "1. " labels, but only when every option has them in order:
    an answer such as "E. coli" must keep its "E."."""
    labels = [_OPTION_PREFIX.match(o) for o in options]
    if all(labels):
        found = [m.group(1).upper() for m in labels]
        if found in (list("ABCDEF"[:len(options)]), list("123456"[:len(options)])):
            return [_OPTION_PREFIX.sub("", o, count=1) for o in options]
    return options


def _answer_index(raw, options: list) -> Optional[int]:
    """The model writes the answer as 0-based index, a letter, or the option text."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if isinstance(raw, int):
        return raw if 0 <= raw < len(options) else None
    if isinstance(raw, str):
        m = _LETTER.match(raw)
        if m:
            index = ord(m.group(1).upper()) - ord("A")
            return index if index < len(options) else None
        wanted = {_clean(raw, MAX_OPTION_CHARS).casefold(),
                  _clean(_OPTION_PREFIX.sub("", raw, count=1), MAX_OPTION_CHARS).casefold()}
        for i, option in enumerate(options):
            if option.casefold() in wanted:
                return i
    return None


def question_id(question: str) -> str:
    """Stable id from the question text, so history survives a new bank."""
    return hashlib.sha1(question.casefold().encode("utf-8")).hexdigest()[:12]


def parse_bank(data, moments: list) -> list:
    """Normalize the model's JSON into bank questions; drop what is unusable.

    Each kept question: qid, question, options (plain text), answer (index),
    explanation, topic, seconds (from a key moment, or None).
    """
    raw = data.get("questions") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []
    moment_seconds = {}
    for m in moments:
        if isinstance(m, dict) and m.get("time") and isinstance(m.get("seconds"), (int, float)):
            moment_seconds[str(m["time"]).strip()] = float(m["seconds"])

    topics = {}   # casefold -> first spelling seen
    bank, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        question = _clean(item.get("question"), MAX_QUESTION_CHARS)
        options_raw = item.get("options")
        if not question or not isinstance(options_raw, list):
            continue
        options = [_clean(o, MAX_OPTION_CHARS) for o in _strip_labels([str(o) for o in options_raw])]
        if not (MIN_OPTIONS <= len(options) <= MAX_OPTIONS) or not all(options):
            continue
        if len({o.casefold() for o in options}) != len(options):
            continue  # duplicate options make the key ambiguous
        answer = _answer_index(item.get("answer", item.get("correct_answer")), options)
        if answer is None:
            continue
        qid = question_id(question)
        if qid in seen:
            continue
        seen.add(qid)
        topic = _clean(item.get("topic"), MAX_TOPIC_CHARS) or "General"
        topic = topics.setdefault(topic.casefold(), topic)
        moment = item.get("moment")
        bank.append({
            "qid": qid,
            "question": question,
            "options": options,
            "answer": answer,
            "explanation": _clean(item.get("explanation"), MAX_EXPLANATION_CHARS),
            "topic": topic,
            "seconds": moment_seconds.get(str(moment).strip()) if moment else None,
        })
    return bank


def select_questions(bank: list, count: int, history: dict, weak_topics: Optional[set] = None,
                     rng: Optional[random.Random] = None) -> list:
    """Pick up to `count` questions for one attempt.

    Questions answered wrong last time come first, then unseen ones, then
    ones already answered right; order is shuffled within each group and
    again at the end so the exam does not open with all the hard ones.
    With weak_topics, only questions from those topics are used.
    """
    rng = rng or random.Random()
    pool = [q for q in bank if weak_topics is None or q["topic"] in weak_topics]
    rng.shuffle(pool)

    def priority(q):
        last = history.get(q["qid"])
        return 1 if last is None else (2 if last else 0)

    chosen = sorted(pool, key=priority)[:count]
    rng.shuffle(chosen)
    return chosen


def present(question: dict, rng: Optional[random.Random] = None) -> dict:
    """A copy with the options in a fresh order (models favour 'A' for the answer)."""
    rng = rng or random.Random()
    order = list(range(len(question["options"])))
    rng.shuffle(order)
    return {
        **question,
        "options": [question["options"][i] for i in order],
        "answer": order.index(question["answer"]),
    }


def public_question(question: dict) -> dict:
    """What the browser sees during an attempt: no answer, topic or explanation."""
    return {"qid": question["qid"], "question": question["question"], "options": question["options"]}


def grade(snapshot: list, answers: dict) -> list:
    """Mark each question; a missing or out-of-range answer counts as wrong."""
    graded = []
    for q in snapshot:
        chosen = answers.get(q["qid"])
        if isinstance(chosen, bool) or not isinstance(chosen, int) or not 0 <= chosen < len(q["options"]):
            chosen = None
        graded.append({**q, "chosen": chosen, "correct": chosen == q["answer"]})
    return graded


def topic_breakdown(graded: list) -> list:
    """Correct / total per topic for one attempt, weakest first."""
    per = {}
    for q in graded:
        t = per.setdefault(q["topic"], {"topic": q["topic"], "correct": 0, "total": 0})
        t["total"] += 1
        t["correct"] += int(q["correct"])
    return sorted(per.values(), key=lambda t: (t["correct"] / t["total"], t["topic"]))


def level_of(correct: int, answered: int) -> str:
    if answered < MIN_ANSWERS:
        return "new"
    accuracy = correct / answered
    if accuracy < WEAK_BELOW:
        return "weak"
    return "strong" if accuracy >= STRONG_FROM else "fair"


_LEVEL_ORDER = {"weak": 0, "fair": 1, "new": 2, "strong": 3}


def topic_stats(rows: list) -> list:
    """Mastery per topic from answer rows (topic, correct), newest first.

    Only each topic's last TOPIC_WINDOW answers count, so getting better
    shows up instead of being buried under old mistakes.
    """
    recent = {}
    for topic, correct in rows:
        bucket = recent.setdefault(topic, [])
        if len(bucket) < TOPIC_WINDOW:
            bucket.append(bool(correct))
    stats = []
    for topic, marks in recent.items():
        correct = sum(marks)
        stats.append({
            "topic": topic,
            "answered": len(marks),
            "correct": correct,
            "accuracy": round(correct / len(marks), 3),
            "level": level_of(correct, len(marks)),
        })
    return sorted(stats, key=lambda s: (_LEVEL_ORDER[s["level"]], s["accuracy"], s["topic"]))


def weak_topics(stats: list) -> set:
    return {s["topic"] for s in stats if s["level"] == "weak"}
