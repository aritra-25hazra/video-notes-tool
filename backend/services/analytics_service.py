"""Analytics service for deep video/audio analysis.

Provides: filler word detection, speaking pace, silence detection,
difficulty scoring, question detection, meeting effectiveness scoring.
"""
import re
import logging
from collections import Counter

logger = logging.getLogger(__name__)

# Common filler words in English and Hindi
FILLER_WORDS_EN = {
    "um", "uh", "like", "you know", "basically", "actually", "literally",
    "right", "so", "well", "i mean", "kind of", "sort of", "you see",
    "okay so", "let me", "honestly", "obviously", "essentially",
}
FILLER_WORDS_HI = {
    "matlab", "toh", "acha", "haan", "woh", "basically", "actually",
    "dekho", "samjhe", "theek hai", "hai na",
}

QUESTION_PATTERNS = [
    r'\b(what|who|where|when|why|how|which|whose|whom)\b.*\?',
    r'\b(can|could|would|should|will|shall|do|does|did|is|are|was|were|have|has|had)\b.*\?',
    r'.*\?$',
]


def analyze_filler_words(segments: list[dict]) -> dict:
    """Detect and count filler words throughout the transcript.

    Returns:
        {
            "total_fillers": int,
            "filler_rate": float (per minute),
            "fillers": {word: count},
            "worst_segments": [{start, end, text, filler_count}],
        }
    """
    filler_counts = Counter()
    segment_fillers = []
    total_words = 0

    for seg in segments:
        text = seg["text"].lower().strip()
        words = text.split()
        total_words += len(words)

        seg_filler_count = 0
        for filler in FILLER_WORDS_EN | FILLER_WORDS_HI:
            count = text.count(filler)
            if count > 0:
                filler_counts[filler] += count
                seg_filler_count += count

        if seg_filler_count > 0:
            segment_fillers.append({
                "start": seg["start"],
                "end": seg["end"],
                "text": seg["text"],
                "filler_count": seg_filler_count,
            })

    total_fillers = sum(filler_counts.values())
    duration_minutes = max((segments[-1]["end"] if segments else 1) / 60, 0.1)
    filler_rate = round(total_fillers / duration_minutes, 2)

    # Sort worst segments by filler density
    worst = sorted(segment_fillers, key=lambda x: x["filler_count"], reverse=True)[:10]

    return {
        "total_fillers": total_fillers,
        "filler_rate": filler_rate,
        "filler_rate_label": _rate_label(filler_rate, [(2, "Excellent"), (5, "Good"), (10, "Average"), (999, "Needs Improvement")]),
        "fillers": dict(filler_counts.most_common(15)),
        "worst_segments": worst,
        "total_words": total_words,
    }


def analyze_speaking_pace(segments: list[dict]) -> dict:
    """Analyze words-per-minute throughout the video.

    Returns:
        {
            "average_wpm": float,
            "pace_timeline": [{time, wpm}],
            "fastest_segment": {start, end, wpm, text},
            "slowest_segment": {start, end, wpm, text},
        }
    """
    if not segments:
        return {"average_wpm": 0, "pace_timeline": [], "fastest_segment": None, "slowest_segment": None}

    pace_data = []
    for seg in segments:
        duration = seg["end"] - seg["start"]
        if duration < 0.5:
            continue
        words = len(seg["text"].split())
        wpm = round((words / duration) * 60, 1)
        pace_data.append({
            "start": seg["start"],
            "end": seg["end"],
            "wpm": wpm,
            "text": seg["text"][:100],
        })

    if not pace_data:
        return {"average_wpm": 0, "pace_timeline": [], "fastest_segment": None, "slowest_segment": None}

    avg_wpm = round(sum(p["wpm"] for p in pace_data) / len(pace_data), 1)
    fastest = max(pace_data, key=lambda x: x["wpm"])
    slowest = min(pace_data, key=lambda x: x["wpm"])

    # Create timeline with 30-second windows
    timeline = []
    window_size = 30
    if segments:
        total_duration = segments[-1]["end"]
        for t in range(0, int(total_duration), window_size):
            window_segs = [p for p in pace_data if p["start"] >= t and p["start"] < t + window_size]
            if window_segs:
                avg = round(sum(s["wpm"] for s in window_segs) / len(window_segs), 1)
                timeline.append({"time": t, "wpm": avg})

    return {
        "average_wpm": avg_wpm,
        "pace_label": _rate_label(avg_wpm, [(100, "Slow"), (140, "Moderate"), (170, "Fast"), (999, "Very Fast")]),
        "pace_timeline": timeline,
        "fastest_segment": fastest,
        "slowest_segment": slowest,
    }


def detect_silences(segments: list[dict], min_gap: float = 3.0) -> dict:
    """Detect significant pauses/silences between segments.

    Args:
        segments: Transcript segments
        min_gap: Minimum gap in seconds to count as silence

    Returns:
        {
            "total_silence_seconds": float,
            "silence_count": int,
            "silences": [{start, end, duration}],
            "silence_percentage": float,
        }
    """
    silences = []

    for i in range(1, len(segments)):
        gap = segments[i]["start"] - segments[i - 1]["end"]
        if gap >= min_gap:
            silences.append({
                "start": round(segments[i - 1]["end"], 1),
                "end": round(segments[i]["start"], 1),
                "duration": round(gap, 1),
            })

    total_duration = segments[-1]["end"] if segments else 1
    total_silence = sum(s["duration"] for s in silences)
    silence_pct = round((total_silence / max(total_duration, 1)) * 100, 1)

    return {
        "total_silence_seconds": round(total_silence, 1),
        "silence_count": len(silences),
        "silences": sorted(silences, key=lambda x: x["duration"], reverse=True)[:15],
        "silence_percentage": silence_pct,
        "total_duration": round(total_duration, 1),
    }


def score_difficulty(segments: list[dict]) -> dict:
    """Score the content difficulty based on vocabulary and sentence complexity.

    Returns:
        {
            "score": float (1-10),
            "level": "Beginner" | "Intermediate" | "Advanced",
            "avg_words_per_sentence": float,
            "unique_word_ratio": float,
            "long_word_percentage": float,
        }
    """
    full_text = " ".join(seg["text"] for seg in segments)
    words = full_text.lower().split()
    sentences = re.split(r'[.!?]+', full_text)
    sentences = [s.strip() for s in sentences if s.strip()]

    if not words:
        return {"score": 0, "level": "Unknown", "avg_words_per_sentence": 0, "unique_word_ratio": 0, "long_word_percentage": 0}

    total_words = len(words)
    unique_words = len(set(words))
    long_words = sum(1 for w in words if len(w) > 8)
    avg_sentence_len = round(total_words / max(len(sentences), 1), 1)
    unique_ratio = round(unique_words / max(total_words, 1), 3)
    long_word_pct = round((long_words / max(total_words, 1)) * 100, 1)

    # Composite score (1-10)
    score = min(10, round(
        (avg_sentence_len / 5) * 2 +      # sentence complexity
        unique_ratio * 3 +                  # vocabulary diversity
        (long_word_pct / 5) * 2 +          # technical vocabulary
        2                                   # base
    , 1))

    if score <= 3.5:
        level = "Beginner"
    elif score <= 6.5:
        level = "Intermediate"
    else:
        level = "Advanced"

    return {
        "score": score,
        "level": level,
        "avg_words_per_sentence": avg_sentence_len,
        "unique_word_ratio": unique_ratio,
        "long_word_percentage": long_word_pct,
    }


def detect_questions(segments: list[dict]) -> dict:
    """Find all questions asked in the transcript.

    Returns:
        {
            "total_questions": int,
            "questions": [{time, text, answered}],
            "unanswered_estimate": int,
        }
    """
    questions = []

    for seg in segments:
        text = seg["text"].strip()
        is_question = False

        if text.endswith("?"):
            is_question = True
        else:
            for pattern in QUESTION_PATTERNS:
                if re.search(pattern, text, re.IGNORECASE):
                    is_question = True
                    break

        if is_question:
            questions.append({
                "time": _format_time(seg["start"]),
                "seconds": seg["start"],
                "text": text,
            })

    return {
        "total_questions": len(questions),
        "questions": questions[:30],
    }


def score_meeting_effectiveness(transcript: str, actions: list, timestamps: list) -> dict:
    """Score meeting effectiveness based on structure, outcomes, and engagement.

    Returns:
        {
            "score": int (0-100),
            "grade": "A" | "B" | "C" | "D" | "F",
            "criteria": {criterion: {score, max, notes}},
            "suggestions": [str],
        }
    """
    criteria = {}
    suggestions = []
    total_score = 0

    # 1. Action items (0-25)
    action_count = len(actions) if actions else 0
    action_score = min(25, action_count * 5)
    criteria["action_items"] = {"score": action_score, "max": 25, "detail": f"{action_count} action items found"}
    if action_count == 0:
        suggestions.append("No action items detected — add clear next steps to make meetings productive")
    total_score += action_score

    # 2. Structure/timestamps (0-25)
    ts_count = len(timestamps) if timestamps else 0
    ts_score = min(25, ts_count * 3)
    criteria["structure"] = {"score": ts_score, "max": 25, "detail": f"{ts_count} key topics/segments found"}
    if ts_count < 3:
        suggestions.append("Meeting lacked clear topic transitions — consider using an agenda")
    total_score += ts_score

    # 3. Conciseness (0-25)
    word_count = len(transcript.split())
    minutes = max(word_count / 150, 1)  # ~150 WPM speaking
    concise_score = 25 if minutes < 30 else max(0, 25 - int((minutes - 30) / 5))
    criteria["conciseness"] = {"score": concise_score, "max": 25, "detail": f"~{int(minutes)} min of speaking"}
    if minutes > 60:
        suggestions.append("Meeting was over 60 minutes — consider shorter, focused sessions")
    total_score += concise_score

    # 4. Engagement (0-25) — based on variety of topics
    words = transcript.lower().split()
    unique_ratio = len(set(words)) / max(len(words), 1)
    engage_score = min(25, int(unique_ratio * 50))
    criteria["engagement"] = {"score": engage_score, "max": 25, "detail": f"{round(unique_ratio * 100)}% vocabulary diversity"}
    total_score += engage_score

    # Grade
    if total_score >= 85:
        grade = "A"
    elif total_score >= 70:
        grade = "B"
    elif total_score >= 55:
        grade = "C"
    elif total_score >= 40:
        grade = "D"
    else:
        grade = "F"

    if not suggestions:
        suggestions.append("Great meeting! Clear structure with actionable outcomes.")

    return {
        "score": total_score,
        "grade": grade,
        "criteria": criteria,
        "suggestions": suggestions,
    }


def run_full_analytics(segments: list[dict], transcript: str, actions: list, timestamps: list) -> dict:
    """Run all analytics on the video/audio content.

    Returns combined analytics dict.
    """
    logger.info(f"Running analytics on {len(segments)} segments...")

    result = {
        "filler_words": analyze_filler_words(segments),
        "speaking_pace": analyze_speaking_pace(segments),
        "silences": detect_silences(segments),
        "difficulty": score_difficulty(segments),
        "questions": detect_questions(segments),
        "meeting_effectiveness": score_meeting_effectiveness(transcript, actions, timestamps),
    }

    logger.info("Analytics complete.")
    return result


# ─── Helpers ───────────────────────────────────────────────
def _format_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def _rate_label(value: float, thresholds: list[tuple]) -> str:
    for threshold, label in thresholds:
        if value <= threshold:
            return label
    return thresholds[-1][1]
