"""Emotion / engagement arc service.

Builds a *time-series* sentiment + engagement curve over a transcript so the UI can
draw "how the room felt, minute by minute" and surface the moments that mattered.

This deliberately does NOT duplicate `speaker_service.analyze_sentiment`, which
reports one overall keyword tally plus a per-segment blip list. What is added here:
    * fixed-width time buckets (default 60s) instead of ragged per-segment rows
    * negation handling ("not clear" is negative, not positive)
    * intensifier weighting ("very confusing" hits harder than "confusing")
    * an `energy` channel derived from pace + punctuation density
    * emotional peaks (the extremes) and score volatility

Pure stdlib, deterministic, no network, no new pip deps. `analyze_emotion_arc` is a
plain SYNC function — the integrator wraps it in `loop.run_in_executor`.
"""
import re
import math
import logging
import statistics
from collections import Counter

logger = logging.getLogger(__name__)

# ─── Tuning constants ──────────────────────────────────────
NEUTRAL_BAND = 0.15          # |score| below this reads as "neutral"
INTENSIFIER_WINDOW = 2       # tokens before a term that can boost it
INTENSIFIER_BOOST = 1.5      # "very good" -> 1.5x
MAX_TERM_WEIGHT = 2.25       # cap stacked intensifiers ("very extremely good")
NEGATION_WINDOW = 3          # tokens before a term that can flip it
NEGATION_DAMPING = 0.9       # a flipped term is slightly weaker than a plain one
CONFIDENCE_K = 1.0           # damps buckets resting on only one or two sentiment terms
SNIPPET_CHARS = 160          # representative text truncation
MAX_PEAKS = 5                # 3-5 "moments that mattered"
MIN_BUCKET_SECONDS = 1.0     # _format_time has 1s resolution — narrower buckets collide
MAX_BUCKET_SECONDS = 86400.0 # keeps `idx * width` finite for any sane transcript

_EPS = 1e-9
_TOKEN_RE = re.compile(r"[a-z][a-z']*")
# Negation/intensifier scope must not leak across a sentence or clause boundary,
# and _TOKEN_RE throws punctuation away, so split on it up front.
_CLAUSE_RE = re.compile(r"[.!?;:,\n\r]+")

# ─── Lexicon (self-contained — no NLTK/VADER download) ─────
# Register is tuned for lectures, tutorials and meetings, not movie reviews.
_POSITIVE_RAW = {
    "great", "good", "excellent", "amazing", "wonderful", "fantastic", "awesome", "brilliant",
    "perfect", "superb", "terrific", "outstanding", "impressive", "remarkable", "beautiful",
    "elegant", "nice", "lovely", "solid", "strong", "robust", "reliable", "stable", "efficient",
    "powerful", "clean", "clear", "clearly", "simple", "simply", "easy", "easier", "easiest",
    "straightforward", "intuitive", "obvious", "helpful", "useful", "valuable", "beneficial",
    "effective", "productive", "successful", "success", "succeed", "succeeded", "works", "worked",
    "working", "solved", "solve", "solves", "solution", "fixed", "fixes", "resolved", "resolves",
    "correct", "correctly", "accurate", "precise", "proven", "confirmed", "validated", "verified",
    "agree", "agreed", "agreement", "yes", "exactly", "confident", "confidence", "love", "enjoy",
    "enjoyed", "happy", "glad", "excited", "exciting", "interesting", "fascinating", "cool", "fun",
    "engaging", "important", "crucial", "essential", "significant", "best", "better", "improve",
    "improved", "improves", "improvement", "optimize", "optimized", "optimal", "advantage",
    "benefit", "benefits", "progress", "achieve", "achieved", "achievement", "complete",
    "completed", "ready", "thanks", "thank", "appreciate", "welcome", "congratulations", "congrats",
    "safe", "secure", "smooth", "smoothly", "seamless", "flexible", "scalable", "neat", "handy",
    "recommend", "recommended", "supported", "opportunity", "promising", "encouraging",
    "satisfied", "insightful", "insight", "clarity", "mastered", "bravo", "delighted",
}

_NEGATIVE_RAW = {
    "bad", "terrible", "awful", "horrible", "worst", "worse", "poor", "weak", "fragile", "broken",
    "breaks", "broke", "fail", "fails", "failed", "failing", "failure", "failures", "error",
    "errors", "bug", "bugs", "buggy", "crash", "crashes", "crashed", "issue", "issues", "problem",
    "problems", "problematic", "trouble", "difficult", "difficulty", "hard", "harder", "hardest",
    "complicated", "complexity", "confusing", "confused", "confusion", "unclear", "ambiguous",
    "vague", "tricky", "messy", "mess", "ugly", "hacky", "slow", "slower", "sluggish", "laggy",
    "expensive", "costly", "wasteful", "waste", "wasted", "wrong", "incorrect", "inaccurate",
    "invalid", "mistake", "mistakes", "flaw", "flawed", "defect", "defective", "risky",
    "dangerous", "unsafe", "insecure", "vulnerable", "unstable", "unreliable", "inconsistent",
    "deprecated", "obsolete", "outdated", "blocked", "blocker", "blocking", "stuck", "stalled",
    "delayed", "delay", "missing", "missed", "lost", "lacking", "limitation", "limitations",
    "limited", "bottleneck", "overhead", "regression", "degraded", "unfortunately", "sorry",
    "apologize", "disagree", "frustrated", "frustrating", "frustration", "annoying", "annoyed",
    "disappointing", "disappointed", "boring", "bored", "tedious", "exhausting", "overwhelming",
    "overwhelmed", "stressful", "worried", "concerning", "afraid", "doubt", "unfortunate",
    "painful", "struggle", "struggling", "hate", "dislike", "awkward", "useless", "worthless",
    "pointless", "redundant", "corrupted", "leaking", "rejected", "refused", "conflict",
    "conflicts", "deadlock", "impossible", "insufficient", "inefficient", "unsupported",
}

INTENSIFIERS = frozenset({
    "very", "extremely", "really", "incredibly", "absolutely", "totally", "completely", "highly",
    "especially", "particularly", "remarkably", "truly", "deeply", "seriously", "terribly",
    "awfully", "hugely", "enormously", "massively", "utterly", "super", "exceptionally",
    "extraordinarily", "immensely", "profoundly", "thoroughly", "entirely", "insanely",
    "ridiculously", "unbelievably", "amazingly", "too", "quite",
})

# Both spellings — Whisper output is inconsistent about apostrophes.
NEGATIONS = frozenset({
    "not", "no", "never", "none", "nobody", "nothing", "nowhere", "neither", "nor", "cannot",
    "cant", "can't", "dont", "don't", "doesnt", "doesn't", "didnt", "didn't", "isnt", "isn't",
    "arent", "aren't", "wasnt", "wasn't", "werent", "weren't", "wont", "won't", "wouldnt",
    "wouldn't", "shouldnt", "shouldn't", "couldnt", "couldn't", "hasnt", "hasn't", "havent",
    "haven't", "hadnt", "hadn't", "aint", "ain't", "without", "lack", "lacks", "hardly", "barely",
    "scarcely", "rarely", "seldom",
})

# Defensive: a token must belong to exactly one class, otherwise it double-counts.
POSITIVE_WORDS = frozenset(_POSITIVE_RAW - INTENSIFIERS - NEGATIONS)
NEGATIVE_WORDS = frozenset(_NEGATIVE_RAW - _POSITIVE_RAW - INTENSIFIERS - NEGATIONS)

# score <= -0.15 -> negative | -0.15 < score < 0.15 -> neutral | else positive
_SENTIMENT_BANDS = [
    (-NEUTRAL_BAND, "negative"),
    (NEUTRAL_BAND - _EPS, "neutral"),
    (1.0, "positive"),
]

_EMPTY_SUMMARY = {
    "overall": "neutral",
    "avg_score": 0.0,
    "positive_pct": 0.0,
    "negative_pct": 0.0,
    "neutral_pct": 0.0,
    "volatility": 0.0,
}


# ─── Public API ────────────────────────────────────────────
def analyze_emotion_arc(segments: list[dict], bucket_seconds: float = 60.0) -> dict:
    """Build the sentiment/engagement timeline for a transcript.

    Plain SYNC function (no network, no I/O, deterministic) — the caller should run it
    via `loop.run_in_executor(None, analyze_emotion_arc, segments)`.

    Args:
        segments: transcript segments, `[{"start": float, "end": float, "text": str}, ...]`
        bucket_seconds: width of each timeline bucket in seconds (default 60)

    Returns:
        {
            "timeline": [{time, seconds, score, label, energy, text}],
            "summary": {overall, avg_score, positive_pct, negative_pct, neutral_pct, volatility},
            "peaks":   [{time, seconds, label, score, text}],
        }
        An empty / unusable transcript yields a well-formed zeroed payload, never an error.
    """
    try:
        return _build_arc(segments, bucket_seconds)
    except Exception as e:  # never let an optional feature break the pipeline
        logger.warning(f"Emotion arc failed, returning empty payload: {e}")
        return _empty_payload()


# ─── Core ──────────────────────────────────────────────────
def _build_arc(segments: list[dict], bucket_seconds: float) -> dict:
    clean = _clean_segments(segments)
    if not clean:
        return _empty_payload()

    width = _safe_width(bucket_seconds)
    video_start = min(s["start"] for s in clean)
    video_end = max(s["end"] for s in clean)
    total_words = sum(s["words"] for s in clean)
    span_minutes = max((video_end - video_start) / 60.0, _EPS)
    mean_wpm = max(total_words / span_minutes, _EPS)

    buckets = {}
    for seg in clean:
        idx = int(max(seg["start"], 0.0) // width)
        b = buckets.get(idx)
        if b is None:
            b = buckets[idx] = {
                "pos": 0.0, "neg": 0.0, "terms": 0, "words": 0, "marks": 0,
                "best_text": "", "best_mag": -1.0,
            }

        pos_w, neg_w, terms = _score_text(seg["text"])
        b["pos"] += pos_w
        b["neg"] += neg_w
        b["terms"] += terms
        b["words"] += seg["words"]
        b["marks"] += seg["text"].count("!") + seg["text"].count("?")

        # Representative snippet = the single most emotionally loaded segment.
        seg_mag = abs(pos_w - neg_w) / max(1, terms) if terms else 0.0
        if seg_mag > b["best_mag"]:
            b["best_mag"] = seg_mag
            b["best_text"] = seg["text"]

    # ─── Timeline ───
    timeline = []
    for idx in sorted(buckets):
        b = buckets[idx]
        b_start = idx * width
        b_end = min(b_start + width, video_end)
        b_span_min = max(b_end - max(b_start, video_start), _EPS) / 60.0

        # Net polarity, damped by how many sentiment terms it actually rests on:
        # a 40-word filler bucket containing one "error" must not read as -1.0 and
        # then outrank a genuinely emphatic bucket in `peaks`.
        raw = (b["pos"] - b["neg"]) / max(1, b["terms"])
        confidence = b["terms"] / (b["terms"] + CONFIDENCE_K) if b["terms"] else 0.0
        # Round first, then label, so `score` and `label` can never disagree.
        score = round(_clamp(raw * confidence, -1.0, 1.0), 3)
        snippet = b["best_text"]

        timeline.append({
            "time": _format_time(b_start),
            "seconds": round(b_start, 1),
            "score": score,
            "label": _sentiment_label(score),
            "energy": _energy(b["words"], b["marks"], b_span_min, mean_wpm),
            "text": _snippet(snippet),
        })

    scores = [row["score"] for row in timeline]

    # ─── Peaks: the most emotionally extreme buckets ───
    ranked = [row for row in timeline if abs(row["score"]) > 0.0]
    ranked.sort(key=lambda r: (-abs(r["score"]), r["seconds"]))
    peaks = [
        {
            "time": row["time"],
            "seconds": row["seconds"],
            "label": row["label"],
            "score": row["score"],
            "text": row["text"],
        }
        for row in ranked[:MAX_PEAKS]
    ]

    # ─── Summary ───
    avg_score = round(sum(scores) / len(scores), 3) if scores else 0.0
    pcts = _label_percentages([row["label"] for row in timeline])
    volatility = round(statistics.pstdev(scores), 3) if len(scores) > 1 else 0.0

    logger.info(
        f"Emotion arc: {len(timeline)} buckets, avg={avg_score}, "
        f"volatility={volatility}, {len(peaks)} peaks"
    )

    return {
        "timeline": timeline,
        "summary": {
            "overall": _sentiment_label(avg_score),
            "avg_score": avg_score,
            "positive_pct": pcts["positive"],
            "negative_pct": pcts["negative"],
            "neutral_pct": pcts["neutral"],
            "volatility": volatility,
        },
        "peaks": peaks,
    }


def _score_text(text: str) -> tuple:
    """Polarity of a whole segment, scored one clause at a time.

    Scoring per clause keeps negation and intensifier windows from reaching across a
    sentence or comma boundary — without this, "That is not true. Excellent job."
    lets "not" flip "excellent" into the negative.
    """
    pos_weight = 0.0
    neg_weight = 0.0
    terms = 0
    for clause in _CLAUSE_RE.split(text):
        if not clause.strip():
            continue
        pos, neg, count = _score_tokens(_tokenize(clause))
        pos_weight += pos
        neg_weight += neg
        terms += count
    return pos_weight, neg_weight, terms


def _score_tokens(tokens: list[str]) -> tuple:
    """Weighted polarity of a token list.

    Returns `(positive_weight, negative_weight, sentiment_term_count)`.
    Intensifiers in the preceding `INTENSIFIER_WINDOW` tokens scale the term;
    an odd number of negations in the preceding `NEGATION_WINDOW` tokens flips it
    (so "not bad" is positive, and "not never wrong" stays negative).
    """
    pos_weight = 0.0
    neg_weight = 0.0
    terms = 0

    for i, tok in enumerate(tokens):
        if tok in POSITIVE_WORDS:
            polarity = 1.0
        elif tok in NEGATIVE_WORDS:
            polarity = -1.0
        else:
            continue

        weight = 1.0
        for j in range(max(0, i - INTENSIFIER_WINDOW), i):
            if tokens[j] in INTENSIFIERS:
                weight *= INTENSIFIER_BOOST
        weight = min(weight, MAX_TERM_WEIGHT)

        negations = sum(1 for j in range(max(0, i - NEGATION_WINDOW), i) if tokens[j] in NEGATIONS)
        if negations % 2 == 1:
            polarity = -polarity
            weight *= NEGATION_DAMPING

        terms += 1
        if polarity > 0:
            pos_weight += weight
        else:
            neg_weight += weight

    return pos_weight, neg_weight, terms


def _energy(words: int, marks: int, span_minutes: float, mean_wpm: float) -> float:
    """Engagement proxy in [0, 1]: pace relative to the video's own mean, plus !/? density.

    A bucket at the video's average pace lands near 0.5; half-pace floors at 0,
    1.5x pace tops out. Exclamations and questions add up to 20%.
    """
    wpm = words / max(span_minutes, _EPS)
    ratio = wpm / max(mean_wpm, _EPS)
    pace = _clamp(ratio - 0.5, 0.0, 1.0)                      # 0.5x -> 0.0, 1.5x -> 1.0
    marks_per_100 = (marks / max(words, 1)) * 100.0
    punct = _clamp(marks_per_100 / 4.0, 0.0, 1.0)
    return round(_clamp(0.8 * pace + 0.2 * punct, 0.0, 1.0), 3)


def _label_percentages(labels: list[str]) -> dict:
    """Bucket-label distribution as percentages that sum to exactly 100.0."""
    if not labels:
        return {"positive": 0.0, "negative": 0.0, "neutral": 0.0}

    counts = Counter(labels)
    total = len(labels)
    raw = {k: (counts.get(k, 0) / total) * 100.0 for k in ("positive", "negative", "neutral")}
    out = {k: round(v, 1) for k, v in raw.items()}

    # Push rounding drift onto the largest slice so the three always sum to 100.
    drift = round(100.0 - sum(out.values()), 1)
    if abs(drift) >= 0.05:
        biggest = max(raw, key=lambda k: raw[k])
        out[biggest] = round(out[biggest] + drift, 1)
    return out


# ─── Helpers ───────────────────────────────────────────────
def _clean_segments(segments) -> list[dict]:
    """Drop anything malformed; normalise to {start, end, text, words}."""
    clean = []
    if not segments:
        return clean

    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = seg.get("text") or ""
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            start = float(seg.get("start") or 0.0)
            end = float(seg.get("end") or 0.0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            continue  # json.load() happily parses NaN / Infinity literals
        if start < 0:
            start = 0.0
        if end < start:
            end = start
        clean.append({
            "start": start,
            "end": end,
            "text": text.strip(),
            "words": len(text.split()),
        })
    return clean


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower().replace("’", "'"))


def _safe_width(bucket_seconds) -> float:
    try:
        width = float(bucket_seconds)
    except (TypeError, ValueError):
        return 60.0
    if not math.isfinite(width) or width <= 0:
        return 60.0
    return _clamp(width, MIN_BUCKET_SECONDS, MAX_BUCKET_SECONDS)


def _snippet(text: str, limit: int = SNIPPET_CHARS) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _sentiment_label(score: float) -> str:
    return _rate_label(score, _SENTIMENT_BANDS)


def _empty_payload() -> dict:
    return {"timeline": [], "summary": dict(_EMPTY_SUMMARY), "peaks": []}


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
