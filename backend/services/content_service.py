"""Content analysis service for advanced NLP features.

Provides: concept linking, reading list generation, code snippet extraction,
keyword/topic extraction, auto-chapter segmentation, auto-tagging.
"""
import re
import logging
import math
from collections import Counter

logger = logging.getLogger(__name__)

# Stop words for keyword extraction
STOP_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "shall", "can", "need", "dare", "ought",
    "used", "to", "of", "in", "for", "on", "with", "at", "by", "from",
    "as", "into", "through", "during", "before", "after", "above", "below",
    "between", "out", "off", "over", "under", "again", "further", "then",
    "once", "here", "there", "when", "where", "why", "how", "all", "both",
    "each", "few", "more", "most", "other", "some", "such", "no", "nor",
    "not", "only", "own", "same", "so", "than", "too", "very", "just",
    "don", "now", "and", "but", "or", "if", "while", "that", "this",
    "these", "those", "it", "its", "i", "me", "my", "we", "our", "you",
    "your", "he", "him", "his", "she", "her", "they", "them", "their",
    "what", "which", "who", "whom", "okay", "yeah", "yes", "know", "like",
    "going", "think", "actually", "really", "right", "well", "about",
    "also", "get", "got", "go", "come", "make", "take", "see", "say",
    "said", "one", "two", "three", "much", "many", "even", "still",
    "thing", "things", "something", "way", "people", "let", "us",
}


def extract_keywords(segments: list[dict], top_n: int = 30) -> dict:
    """Extract keywords using TF-IDF-like scoring.

    Returns:
        {
            "keywords": [{word, score, count}],
            "word_cloud_data": [{text, value}],  # for word cloud visualization
            "top_bigrams": [{phrase, count}],
        }
    """
    full_text = " ".join(seg["text"] for seg in segments).lower()
    words = re.findall(r'\b[a-zA-Z]{3,}\b', full_text)

    # Filter stop words
    filtered = [w for w in words if w not in STOP_WORDS]
    word_counts = Counter(filtered)

    total = len(filtered) or 1
    # Score by frequency with diminishing returns (log)
    scored = []
    for word, count in word_counts.most_common(top_n * 2):
        score = round(count / total * 100 * math.log(count + 1), 2)
        scored.append({"word": word, "score": score, "count": count})

    scored = sorted(scored, key=lambda x: x["score"], reverse=True)[:top_n]

    # Bigrams (two-word phrases)
    bigrams = Counter()
    for i in range(len(filtered) - 1):
        bigram = f"{filtered[i]} {filtered[i + 1]}"
        bigrams[bigram] += 1

    top_bigrams = [{"phrase": p, "count": c} for p, c in bigrams.most_common(15) if c >= 2]

    # Word cloud data
    word_cloud = [{"text": kw["word"], "value": kw["count"]} for kw in scored[:40]]

    return {
        "keywords": scored,
        "word_cloud_data": word_cloud,
        "top_bigrams": top_bigrams,
    }


def segment_chapters(segments: list[dict], min_chapter_length: float = 60) -> list[dict]:
    """Auto-segment the video into logical chapters based on topic shifts.

    Uses a simple approach: detect large gaps + topic shift heuristics.

    Args:
        segments: Transcript segments
        min_chapter_length: Minimum chapter length in seconds

    Returns:
        List of {title, start, end, start_time, end_time, summary, segment_count}
    """
    if not segments:
        return []

    chapters = []
    current_chapter_start = 0
    current_chapter_segments = []

    for i, seg in enumerate(segments):
        current_chapter_segments.append(seg)

        # Detect chapter break conditions
        should_break = False

        if i < len(segments) - 1:
            gap = segments[i + 1]["start"] - seg["end"]
            elapsed = seg["end"] - segments[current_chapter_start]["start"] if current_chapter_start < len(segments) else 0

            # Long pause (> 5 seconds) after enough content
            if gap > 5.0 and elapsed > min_chapter_length:
                should_break = True

            # Chapter is getting long (> 5 min), look for natural breaks
            if elapsed > 300 and gap > 2.0:
                should_break = True

        # Last segment — close final chapter
        if i == len(segments) - 1:
            should_break = True

        if should_break and current_chapter_segments:
            start_seg = current_chapter_segments[0]
            end_seg = current_chapter_segments[-1]

            # Generate chapter title from first few words
            first_text = " ".join(s["text"] for s in current_chapter_segments[:3])
            title = _generate_chapter_title(first_text, len(chapters) + 1)

            chapters.append({
                "chapter_number": len(chapters) + 1,
                "title": title,
                "start": start_seg["start"],
                "end": end_seg["end"],
                "start_time": _format_time(start_seg["start"]),
                "end_time": _format_time(end_seg["end"]),
                "segment_count": len(current_chapter_segments),
                "word_count": sum(len(s["text"].split()) for s in current_chapter_segments),
            })

            current_chapter_segments = []
            current_chapter_start = i + 1

    return chapters


def extract_code_snippets(segments: list[dict]) -> list[dict]:
    """Detect and extract code-like content from transcript.

    Returns:
        List of {code, language, time, context}
    """
    code_indicators = [
        r'\bdef\s+\w+', r'\bclass\s+\w+', r'\bfunction\s+\w+',
        r'\bimport\s+\w+', r'\bfrom\s+\w+\s+import',
        r'\bconst\s+\w+', r'\blet\s+\w+', r'\bvar\s+\w+',
        r'\breturn\s+\w+', r'\bfor\s+\w+\s+in\b',
        r'\bif\s+.*:', r'\bwhile\s+.*:',
        r'\bprint\s*\(', r'\bconsole\.log\s*\(',
        r'\bpip\s+install\b', r'\bnpm\s+install\b',
        r'\bgit\s+(clone|push|pull|commit)\b',
        r'\bcurl\s+-', r'\bsudo\s+\w+',
        r'[a-zA-Z]+\.[a-zA-Z]+\(', # method calls
        r'===|!==|=>|->|\+=|-=',    # operators
    ]

    snippets = []

    for seg in segments:
        text = seg["text"].strip()
        match_count = 0

        for pattern in code_indicators:
            if re.search(pattern, text, re.IGNORECASE):
                match_count += 1

        if match_count >= 2:
            # Guess language
            language = "python"
            if any(kw in text.lower() for kw in ["const ", "let ", "var ", "console.", "=>"]):
                language = "javascript"
            elif any(kw in text.lower() for kw in ["public ", "private ", "void ", "class ", "import java"]):
                language = "java"
            elif any(kw in text.lower() for kw in ["git ", "curl ", "sudo ", "pip ", "npm ", "docker "]):
                language = "bash"

            snippets.append({
                "code": text,
                "language": language,
                "time": _format_time(seg["start"]),
                "seconds": seg["start"],
                "confidence": min(1.0, match_count * 0.3),
            })

    return snippets[:20]


def extract_concepts(segments: list[dict]) -> list[dict]:
    """Extract key concepts that can be linked to external resources.

    Returns:
        List of {concept, context, time, wikipedia_url}
    """
    import urllib.parse

    full_text = " ".join(seg["text"] for seg in segments)

    # Look for capitalized phrases (potential concepts/proper nouns)
    concept_pattern = r'\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\b'
    raw_concepts = re.findall(concept_pattern, full_text)

    # Count and filter
    concept_counts = Counter(raw_concepts)
    concepts = []
    seen = set()

    for concept, count in concept_counts.most_common(30):
        if count < 2 or len(concept) < 4:
            continue
        key = concept.lower()
        if key in seen or key in STOP_WORDS:
            continue
        seen.add(key)

        # Find first occurrence time
        first_time = 0
        context = ""
        for seg in segments:
            if concept in seg["text"]:
                first_time = seg["start"]
                context = seg["text"][:150]
                break

        wiki_url = f"https://en.wikipedia.org/wiki/{urllib.parse.quote(concept.replace(' ', '_'))}"

        concepts.append({
            "concept": concept,
            "count": count,
            "time": _format_time(first_time),
            "seconds": first_time,
            "context": context,
            "wikipedia_url": wiki_url,
        })

    return concepts[:20]


def auto_tag(segments: list[dict], keywords: list[dict]) -> list[str]:
    """Generate auto-tags for the video based on content analysis.

    Returns:
        List of tag strings
    """
    full_text = " ".join(seg["text"] for seg in segments).lower()

    # Category detection rules
    tag_rules = {
        "programming": ["code", "function", "variable", "algorithm", "programming", "developer", "api", "debug"],
        "machine-learning": ["machine learning", "neural network", "deep learning", "model", "training", "dataset", "ai"],
        "web-development": ["html", "css", "javascript", "react", "frontend", "backend", "api", "website"],
        "data-science": ["data", "analysis", "statistics", "pandas", "visualization", "dataset"],
        "meeting": ["meeting", "agenda", "team", "project", "deadline", "sprint", "standup"],
        "lecture": ["students", "class", "exam", "homework", "chapter", "textbook", "professor"],
        "tutorial": ["tutorial", "step by step", "how to", "guide", "learn", "beginner"],
        "podcast": ["episode", "listeners", "guests", "podcast", "show"],
        "presentation": ["slide", "presentation", "audience", "demo", "showcase"],
        "interview": ["interview", "candidate", "question", "answer", "position", "hire"],
        "math": ["equation", "theorem", "proof", "calculate", "formula", "mathematics"],
        "science": ["experiment", "hypothesis", "research", "study", "findings", "scientific"],
        "business": ["revenue", "market", "strategy", "customer", "growth", "sales"],
        "design": ["design", "user interface", "ux", "prototype", "wireframe", "figma"],
    }

    tags = []
    for tag, trigger_words in tag_rules.items():
        matches = sum(1 for w in trigger_words if w in full_text)
        if matches >= 2:
            tags.append(tag)

    # Add top keywords as tags
    if keywords:
        for kw in keywords[:5]:
            tag = kw["word"].lower()
            if tag not in tags and len(tag) > 3:
                tags.append(tag)

    return tags[:10]


def run_full_content_analysis(segments: list[dict]) -> dict:
    """Run all content analysis on the transcript.

    Returns combined content analysis dict.
    """
    logger.info(f"Running content analysis on {len(segments)} segments...")

    keywords_data = extract_keywords(segments)

    result = {
        "keywords": keywords_data,
        "chapters": segment_chapters(segments),
        "code_snippets": extract_code_snippets(segments),
        "concepts": extract_concepts(segments),
        "auto_tags": auto_tag(segments, keywords_data.get("keywords", [])),
    }

    logger.info(f"Content analysis complete: {len(result['chapters'])} chapters, "
                f"{len(result['code_snippets'])} code snippets, "
                f"{len(result['concepts'])} concepts, "
                f"{len(result['auto_tags'])} tags.")
    return result


# ─── Helpers ───────────────────────────────────────────────
def _format_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def _generate_chapter_title(text: str, chapter_num: int) -> str:
    """Generate a simple chapter title from the first few words."""
    words = text.split()[:8]
    title = " ".join(words)
    if len(title) > 60:
        title = title[:57] + "..."
    return title or f"Chapter {chapter_num}"
