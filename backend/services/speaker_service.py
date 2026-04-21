"""Speaker analysis service.

Provides basic speaker segmentation, talk-time analysis, and sentiment detection
using transcript segments (without requiring pyannote-audio).
"""
import re
import logging
from collections import Counter, defaultdict

logger = logging.getLogger(__name__)


def analyze_speakers(segments: list[dict]) -> dict:
    """Analyze speaker patterns from transcript segments.

    Uses heuristic speaker detection: looks for speaker indicators, voice changes,
    and long pauses to estimate speaker turns.

    Returns:
        {
            "speaker_count_estimate": int,
            "speaker_turns": int,
            "talk_time": [{speaker, seconds, percentage, segments}],
            "timeline": [{start, end, speaker}],
        }
    """
    # Detect speaker patterns in text
    speaker_pattern = r'^(?:Speaker\s*\d|[A-Z][a-z]+\s*:|Person\s*\d|Participant\s*\d)'
    turns = []
    current_speaker = "Speaker 1"
    speaker_segments = defaultdict(lambda: {"seconds": 0, "segment_count": 0})

    for i, seg in enumerate(segments):
        text = seg["text"].strip()

        # Check for explicit speaker labels
        match = re.match(speaker_pattern, text)
        if match:
            current_speaker = match.group().strip().rstrip(":")

        # Heuristic: detect speaker changes via long pauses
        elif i > 0:
            gap = seg["start"] - segments[i - 1]["end"]
            if gap > 2.0:
                # Alternate between speakers on significant pauses
                if current_speaker == "Speaker 1":
                    current_speaker = "Speaker 2"
                else:
                    current_speaker = "Speaker 1"

        duration = seg["end"] - seg["start"]
        speaker_segments[current_speaker]["seconds"] += duration
        speaker_segments[current_speaker]["segment_count"] += 1

        turns.append({
            "start": round(seg["start"], 1),
            "end": round(seg["end"], 1),
            "speaker": current_speaker,
        })

    total_time = sum(s["seconds"] for s in speaker_segments.values()) or 1

    talk_time = []
    for speaker, data in sorted(speaker_segments.items()):
        talk_time.append({
            "speaker": speaker,
            "seconds": round(data["seconds"], 1),
            "percentage": round((data["seconds"] / total_time) * 100, 1),
            "segments": data["segment_count"],
        })

    return {
        "speaker_count_estimate": len(speaker_segments),
        "speaker_turns": len(set(t["speaker"] for t in turns)),
        "talk_time": talk_time,
        "timeline": turns[:100],  # Limit for UI
    }


async def analyze_sentiment(segments: list[dict]) -> dict:
    """Analyze overall sentiment of the transcript.

    Uses simple keyword-based approach — no external API needed.
    """
    positive_words = {
        "good", "great", "excellent", "amazing", "wonderful", "fantastic",
        "love", "happy", "excited", "thank", "thanks", "perfect", "awesome",
        "beautiful", "success", "agree", "yes", "absolutely", "brilliant",
    }
    negative_words = {
        "bad", "terrible", "awful", "horrible", "hate", "angry", "problem",
        "issue", "wrong", "fail", "failed", "unfortunately", "sorry",
        "disagree", "no", "never", "worst", "poor", "difficult", "hard",
    }

    pos_count = 0
    neg_count = 0
    total_words = 0
    sentiment_timeline = []

    for seg in segments:
        words = seg["text"].lower().split()
        total_words += len(words)
        seg_pos = sum(1 for w in words if w in positive_words)
        seg_neg = sum(1 for w in words if w in negative_words)
        pos_count += seg_pos
        neg_count += seg_neg

        if seg_pos + seg_neg > 0:
            score = (seg_pos - seg_neg) / (seg_pos + seg_neg)
            sentiment_timeline.append({
                "time": round(seg["start"], 1),
                "score": round(score, 2),
                "label": "positive" if score > 0.3 else "negative" if score < -0.3 else "neutral",
            })

    if total_words == 0:
        return {"overall": "neutral", "score": 0, "positive": 0, "negative": 0, "timeline": []}

    overall_score = (pos_count - neg_count) / max(pos_count + neg_count, 1)

    return {
        "overall": "positive" if overall_score > 0.2 else "negative" if overall_score < -0.2 else "neutral",
        "score": round(overall_score, 2),
        "positive_count": pos_count,
        "negative_count": neg_count,
        "timeline": sentiment_timeline[:50],
    }
