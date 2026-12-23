"""Mind map generation service.

Turns a processed video ``result`` dict into a hierarchical mind map:

  * ``tree``    — a clean recursive structure the frontend renders as an
                  interactive SVG with NO external library.
  * ``mermaid`` — valid Mermaid ``mindmap`` source for copy / export.

Two paths are available:
  * **LLM path** (preferred) — asks the model to organise notes / chapters /
    concepts into strict JSON. Parsed defensively; any failure falls through.
  * **Deterministic fallback** — pure Python, no network, always works. It
    picks the richest available structure: model-written chapters (level 1,
    enriched with the timestamps and concepts inside each chapter's time
    range), the markdown headings / bold section lines / bullets of
    ``result["notes"]``, or the ``timestamps`` bucketed into timed branches.
    ``content_service.segment_chapters`` builds chapter titles from the first
    few transcript words, so an untitled chapter list loses to the notes
    headings — see ``_chapters_are_titled``.

Depth is capped at 3 (root > chapter > concept > keyword) and breadth at 7
children per node — that is a hard readability constraint, enforced by
``_clamp`` on every path, including the LLM one.

Blocking work: ``build_mindmap`` is ``async`` and dispatches the SYNC
``llm_processor._call_llm`` through ``loop.run_in_executor``. Everything else
here is pure CPU-light sync code; ``build_mindmap_sync`` is a network-free
entry point the integrator may call directly.
"""
import json
import logging
import re
from typing import Any, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ─── Tuning / shape constants ──────────────────────────────
MAX_DEPTH = 3            # root is depth 0 → root > chapter > concept > keyword
MAX_CHILDREN = 7         # breadth cap, enforced on every node
MAX_LABEL_CHARS = 64
MAX_LABEL_WORDS = 10
# ``llm_processor._call_llm`` retries Ollama 3x @ 300s then walks a 5-model
# Gemini chain with exponential backoff — worst case ~15 minutes. This is a
# plain GET, so stop waiting and serve the deterministic tree instead.
LLM_TIMEOUT_S = 75.0

KIND_ROOT = "root"
KIND_CHAPTER = "chapter"
KIND_CONCEPT = "concept"
KIND_KEYWORD = "keyword"
KIND_DETAIL = "detail"
VALID_KINDS = (KIND_ROOT, KIND_CHAPTER, KIND_CONCEPT, KIND_KEYWORD, KIND_DETAIL)
_DEPTH_KIND = {0: KIND_ROOT, 1: KIND_CHAPTER, 2: KIND_CONCEPT, 3: KIND_KEYWORD}

_HEADING_RE = re.compile(r'^\s{0,3}(#{1,6})\s+(.*\S)\s*#*\s*$')
# `llm_processor` writes its section headers as a whole-line bold run
# (``**II. Pricing**``) rather than an ATX heading — without this the notes tree
# collapses into one flat level and degenerates into "Part 1 … Part 7".
_BOLD_HEADING_RE = re.compile(r'^\s{0,3}\*\*([^*].{0,78}?)\*\*\s*:?\s*$')
_FENCE_RE = re.compile(r'^\s{0,3}(?:```|~~~)')
_BULLET_RE = re.compile(r'^([ \t]*)(?:[-*+•‣●◦]|\d{1,2}[.)])\s+(.*\S)\s*$')
_MD_NOISE_RE = re.compile(r'(?:\*\*|\*|__|~~|`)')
_TIME_TOKEN_RE = re.compile(r'\b(\d{1,3}):([0-5]\d)(?::([0-5]\d))?\b')
_TIME_CHUNK_RE = re.compile(
    r'[\(\[\{]?\s*\d{1,3}:[0-5]\d(?::[0-5]\d)?'
    r'(?:\s*(?:-|–|—|to|until)\s*\d{1,3}:[0-5]\d(?::[0-5]\d)?)?\s*[\)\]\}]?'
)
_MERMAID_BAD_RE = re.compile(r'[()\[\]{}<>"`|;#&]')
_WS_RE = re.compile(r'\s+')
_TOKEN_RE = re.compile(r'[a-z0-9]+')


# ─── Public API ────────────────────────────────────────────
async def build_mindmap(result: dict, use_llm: bool = True) -> dict:
    """Build the ``GET /api/mindmap/{job_id}`` payload from a processed result.

    ASYNC: the LLM call is sync and is dispatched via ``loop.run_in_executor``.
    Never raises — on any failure it degrades to the deterministic tree, and in
    the worst case to a root-only mind map.

    Args:
        result: the persisted ``result.json`` dict (``title``, ``notes``,
                ``summary``, ``timestamps``, ``content_analysis`` …).
        use_llm: try the LLM path first. Set False for a guaranteed offline,
                 zero-latency build.

    Returns:
        ``{"title": str, "mermaid": str, "tree": {...}, "node_count": int}``
    """
    result = result if isinstance(result, dict) else {}
    title = _clean_label(result.get("title")) or "Mind Map"

    tree = None
    if use_llm:
        try:
            tree = await _llm_tree(result, title)
        except Exception as e:  # network, quota, parse — all non-fatal
            logger.warning(f"Mindmap LLM path failed, using deterministic fallback: {e}")
            tree = None

    # "source" tells callers whether the LLM produced the tree; the API caches
    # only LLM trees, so a fallback outline is retried next time.
    source = "llm" if tree is not None else "outline"
    try:
        if tree is None:
            tree = _deterministic_tree(result, title)
        return {**_payload(title, tree), "source": source}
    except Exception as e:  # HARD RULE: an optional feature never crashes a caller
        logger.warning(f"Mindmap build failed for {result.get('job_id')!r}: {e}")
        return {**_empty_payload(title), "source": "outline"}


def build_mindmap_sync(result: dict) -> dict:
    """Deterministic, network-free mind map. Safe to call from any thread.

    SYNC — no blocking I/O at all (pure string / dict work).
    """
    result = result if isinstance(result, dict) else {}
    title = _clean_label(result.get("title")) or "Mind Map"
    try:
        return _payload(title, _deterministic_tree(result, title))
    except Exception as e:
        logger.warning(f"Mindmap build failed for {result.get('job_id')!r}: {e}")
        return _empty_payload(title)


def to_mermaid(tree: dict) -> str:
    """Render a tree as Mermaid ``mindmap`` source (2 spaces per level)."""
    try:
        return _to_mermaid(tree)
    except Exception as e:
        logger.warning(f"Mermaid render failed: {e}")
        return "mindmap\n  root((Mind Map))"


def count_nodes(tree: dict) -> int:
    """Total nodes in the tree, including the root."""
    if not isinstance(tree, dict):
        return 0
    total = 1
    for child in tree.get("children") or []:
        total += count_nodes(child)
    return total


# ─── Payload assembly ──────────────────────────────────────
def _empty_payload(title: str) -> dict:
    """Degraded but schema-valid payload — a root-only mind map."""
    label = _clean_label(title) or "Mind Map"
    return {
        "title": label,
        "mermaid": "mindmap\n  root(({0}))".format(_mermaid_label(label) or "Mind Map"),
        "tree": _node(label, KIND_ROOT),
        "node_count": 1,
    }



def _payload(title: str, tree: Optional[dict]) -> dict:
    if not isinstance(tree, dict):
        tree = _node(title, KIND_ROOT)
    tree = _clamp(tree, 0)
    tree["kind"] = KIND_ROOT
    if not tree.get("label"):
        tree["label"] = title
    return {
        "title": title,
        "mermaid": to_mermaid(tree),
        "tree": tree,
        "node_count": count_nodes(tree),
    }


# ─── Node helpers ──────────────────────────────────────────
def _node(label: str, kind: str, seconds: Optional[float] = None,
          children: Optional[List[dict]] = None) -> dict:
    return {
        "label": label,
        "children": children if children is not None else [],
        "seconds": seconds,
        "kind": kind,
    }


def _clamp(node: dict, depth: int = 0) -> dict:
    """Enforce label hygiene, depth <= MAX_DEPTH and breadth <= MAX_CHILDREN."""
    label = _clean_label(node.get("label"))
    kind = node.get("kind")
    if depth == 0:
        kind = KIND_ROOT
    elif kind not in VALID_KINDS or kind == KIND_ROOT:
        kind = _DEPTH_KIND.get(depth, KIND_DETAIL)
    elif kind == KIND_CHAPTER and depth >= 2 and _num(node.get("seconds")) is None:
        kind = KIND_CONCEPT

    out: List[dict] = []
    if depth < MAX_DEPTH:
        seen = set()
        for child in node.get("children") or []:
            if not isinstance(child, dict):
                if isinstance(child, str):
                    child = {"label": child}
                else:
                    continue
            clamped = _clamp(child, depth + 1)
            key = clamped["label"].lower()
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(clamped)
            if len(out) >= MAX_CHILDREN:
                break

    return {
        "label": label or ("Mind Map" if depth == 0 else "…"),
        "children": out,
        "seconds": _num(node.get("seconds")),
        "kind": kind,
    }


def _group_wide(children: List[dict], kind: str = KIND_CHAPTER,
                _prefix: str = "") -> List[dict]:
    """Bucket an over-wide level into <= MAX_CHILDREN groups instead of losing nodes.

    Recurses when a single bucket would itself be over-wide (n > MAX_CHILDREN**2),
    otherwise ``_clamp`` would silently drop the overflow.
    """
    if len(children) <= MAX_CHILDREN:
        return children
    size = -(-len(children) // MAX_CHILDREN)  # ceil
    groups: List[dict] = []
    for i in range(0, len(children), size):
        part = children[i:i + size]
        number = "{0}{1}".format(_prefix, len(groups) + 1)
        secs = part[0].get("seconds") if part else None
        label = "Part {0}".format(number)
        if secs is not None:
            label = "{0} · {1}".format(label, _fmt_time(secs))
        if len(part) > MAX_CHILDREN:
            part = _group_wide(part, kind, "{0}.".format(number))
        groups.append(_node(label, kind, secs, part))
    return groups


# ─── Label / number helpers ────────────────────────────────
def _clean_label(text: Any) -> str:
    """Strip markdown noise and newlines, collapse whitespace, truncate."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = _MD_NOISE_RE.sub("", text)
    text = _WS_RE.sub(" ", text).strip()
    text = text.strip(" -:;,.–—")
    if not text:
        return ""
    words = text.split(" ")
    if len(words) > MAX_LABEL_WORDS:
        text = " ".join(words[:MAX_LABEL_WORDS]) + "…"
    if len(text) > MAX_LABEL_CHARS:
        text = text[:MAX_LABEL_CHARS - 1].rstrip() + "…"
    return text


def _mermaid_label(text: Any) -> str:
    """Mermaid mindmap chokes on brackets / quotes / markup — scrub them out.

    Also guards against ``:::`` (Mermaid class syntax) and leading characters
    that the indentation-sensitive parser would misread.
    """
    label = _clean_label(text)
    label = label.replace("&", "and")
    label = _MERMAID_BAD_RE.sub(" ", label)
    label = re.sub(r':{2,}', ':', label)              # kills ``::`` / ``:::``
    label = _WS_RE.sub(" ", label).strip()
    label = label.lstrip("-:.• ").strip()
    if len(label) > MAX_LABEL_CHARS:
        label = label[:MAX_LABEL_CHARS].rstrip()
    return label


def _split_time(text: str) -> Tuple[str, Optional[float]]:
    """Pull a leading/trailing ``MM:SS`` (or range) out of a label.

    Returns ``(clean_label, seconds_or_None)``.
    """
    if not text:
        return "", None
    match = _TIME_TOKEN_RE.search(text)
    if not match:
        return text, None
    seconds = _hms_to_seconds(match.group(1), match.group(2), match.group(3))
    stripped = _TIME_CHUNK_RE.sub(" ", text, count=2)
    stripped = _WS_RE.sub(" ", stripped).strip(" -:;,–—")
    return (stripped or text), seconds


def _hms_to_seconds(a: str, b: str, c: Optional[str]) -> float:
    if c is not None:
        return float(int(a) * 3600 + int(b) * 60 + int(c))
    return float(int(a) * 60 + int(b))


def _first_num(*values: Any) -> Optional[float]:
    """First value that coerces to a number. NOT ``a or b`` — 0.0 is valid."""
    for value in values:
        number = _num(value)
        if number is not None:
            return number
    return None


def _num(value: Any) -> Optional[float]:
    """Coerce to a non-negative float, accepting ``HH:MM:SS`` strings. Else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if f != f or f in (float("inf"), float("-inf")) or f < 0:
            return None
        return round(f, 2)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        match = _TIME_TOKEN_RE.search(text)
        if match:
            return _hms_to_seconds(match.group(1), match.group(2), match.group(3))
        try:
            f = float(text)
        except ValueError:
            return None
        return round(f, 2) if f >= 0 else None
    return None


def _fmt_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return "{0:02d}:{1:02d}:{2:02d}".format(h, m, s)
    return "{0:02d}:{1:02d}".format(m, s)


def _tokens(text: str) -> set:
    return set(_TOKEN_RE.findall((text or "").lower()))


# ─── Deterministic fallback ────────────────────────────────
def _chapters_are_titled(result: dict) -> bool:
    """Do the chapters carry real titles, or transcript scrapings?

    ``content_service.segment_chapters`` builds its ``title`` from the first few
    words of the segment and emits no ``summary`` key, so those "titles" read as
    mid-sentence transcript ("bee mış Whom is this vahurang hold"). A chapter
    list that carries summaries came from a model and can be trusted as level 1;
    one that does not loses to the notes headings.
    """
    analysis = result.get("content_analysis")
    if not isinstance(analysis, dict):
        return False
    chapters = [c for c in (analysis.get("chapters") or []) if isinstance(c, dict)]
    if not chapters:
        return False
    titled = sum(1 for c in chapters
                 if isinstance(c.get("summary"), str) and c.get("summary").strip())
    return titled * 2 >= len(chapters)


def _deterministic_tree(result: dict, title: str) -> dict:
    """Network-free tree. Best available structure first, then timestamps."""
    if _chapters_are_titled(result):
        builders = (_tree_from_chapters, _tree_from_notes, _tree_from_timestamps)
    else:
        builders = (_tree_from_notes, _tree_from_chapters, _tree_from_timestamps)
    best = None
    for build in builders:
        try:
            candidate = build(result, title)
        except Exception as e:
            logger.warning(f"Mindmap builder {build.__name__} failed: {e}")
            continue
        if not candidate:
            continue
        kids = candidate.get("children") or []
        if len(kids) >= 2:
            _append_key_terms(candidate, result)
            return candidate
        if best is None and kids:
            best = candidate

    if best is not None:
        _append_key_terms(best, result)
        return best

    root = _node(title, KIND_ROOT)
    root["children"] = _keyword_nodes(result, limit=MAX_CHILDREN, kind=KIND_CONCEPT)
    return root


def _tree_from_chapters(result: dict, title: str) -> Optional[dict]:
    """Level 1 = timed chapters; level 2 = timestamps + concepts inside each range."""
    analysis = result.get("content_analysis")
    if not isinstance(analysis, dict):
        return None
    chapters = analysis.get("chapters") or []
    if not isinstance(chapters, list) or not chapters:
        return None

    concepts = analysis.get("concepts") or []
    timestamps = result.get("timestamps") or []

    branches: List[dict] = []
    for index, chapter in enumerate(chapters):
        if not isinstance(chapter, dict):
            continue
        start = _num(chapter.get("start"))
        if start is None:
            start = _num(chapter.get("start_time"))
        end = _num(chapter.get("end"))
        if end is None:
            end = _num(chapter.get("end_time"))

        raw_title = chapter.get("title") or chapter.get("summary") or ""
        label, embedded = _split_time(str(raw_title))
        label = _clean_label(label)
        if not label:
            label = "Chapter {0}".format(chapter.get("chapter_number") or index + 1)
        if start is None:
            start = embedded

        details = _details_in_range(chapter, timestamps, start, end)
        concept_nodes = _concepts_in_range(concepts, start, end)
        children = _blend(details, concept_nodes, MAX_CHILDREN)
        branches.append(_node(label, KIND_CHAPTER, start, children))

    if not branches:
        return None

    return _node(title, KIND_ROOT, None, _group_wide(branches))


def _details_in_range(chapter: dict, timestamps: list,
                      start: Optional[float], end: Optional[float]) -> List[dict]:
    """Chapter summary sentences + the result timestamps inside [start, end)."""
    details: List[dict] = []

    summary = chapter.get("summary")
    if isinstance(summary, str) and summary.strip():
        for sentence in _sentences(summary, limit=3):
            details.append(_node(_clean_label(sentence), KIND_DETAIL, start))

    if isinstance(timestamps, list):
        for entry in timestamps:
            if not isinstance(entry, dict):
                continue
            secs = _num(entry.get("seconds"))
            if secs is None:
                secs = _num(entry.get("time"))
            if secs is None:
                continue
            if start is not None and secs < start - 0.5:
                continue
            if end is not None and secs >= end:
                continue
            label = _clean_label(entry.get("summary") or entry.get("text") or entry.get("title"))
            if not label:
                continue
            details.append(_node(label, KIND_DETAIL, secs))

    return details


def _concepts_in_range(concepts: list, start: Optional[float],
                       end: Optional[float]) -> List[dict]:
    nodes: List[dict] = []
    if not isinstance(concepts, list):
        return nodes
    for item in concepts:
        if isinstance(item, str):
            label, secs = _clean_label(item), None
        elif isinstance(item, dict):
            label = _clean_label(item.get("concept") or item.get("name") or item.get("label"))
            secs = _num(item.get("seconds"))
            if secs is None:
                secs = _num(item.get("time"))
        else:
            continue
        if not label:
            continue
        if secs is not None:
            if start is not None and secs < start - 0.5:
                continue
            if end is not None and secs >= end:
                continue
        elif start is not None:
            continue  # untimed concept: cannot be assigned to a chapter
        nodes.append(_node(label, KIND_CONCEPT, secs))
    return nodes


def _blend(primary: List[dict], secondary: List[dict], cap: int) -> List[dict]:
    """Fill up to ``cap`` slots, reserving a share for the secondary list."""
    if cap <= 0:
        return []
    if not secondary:
        return primary[:cap]
    if not primary:
        return secondary[:cap]
    secondary_share = min(len(secondary), max(1, cap // 3))
    primary_share = min(len(primary), cap - secondary_share)
    secondary_share = min(len(secondary), cap - primary_share)
    return primary[:primary_share] + secondary[:secondary_share]


def _keyword_nodes(result: dict, limit: int = 6, kind: str = KIND_KEYWORD) -> List[dict]:
    analysis = result.get("content_analysis")
    if not isinstance(analysis, dict):
        return []
    raw = analysis.get("keywords")
    if isinstance(raw, dict):
        raw = raw.get("keywords") or raw.get("word_cloud_data") or []
    if not isinstance(raw, list):
        return []
    nodes: List[dict] = []
    for item in raw:
        if isinstance(item, str):
            word = item
        elif isinstance(item, dict):
            word = item.get("word") or item.get("text") or item.get("phrase") or item.get("label")
        else:
            continue
        label = _clean_label(word)
        if not label:
            continue
        nodes.append(_node(label, kind))
        if len(nodes) >= limit:
            break
    return nodes


def _append_key_terms(root: dict, result: dict) -> None:
    """Spend a spare root slot on a 'Key Terms' branch when one is available."""
    children = root.get("children") or []
    if len(children) >= MAX_CHILDREN:
        return
    existing = _all_labels(root)
    keywords = [k for k in _keyword_nodes(result, limit=MAX_CHILDREN * 3)
                if k["label"].lower() not in existing][:MAX_CHILDREN]
    if len(keywords) < 3:
        return
    children.append(_node("Key Terms", KIND_CONCEPT, None, keywords))
    root["children"] = children


def _all_labels(node: dict) -> set:
    """Every label already present in the tree, lower-cased."""
    labels = {(node.get("label") or "").lower()}
    for child in node.get("children") or []:
        if isinstance(child, dict):
            labels |= _all_labels(child)
    return labels


def _tree_from_notes(result: dict, title: str) -> Optional[dict]:
    """Level 1 = markdown headings of ``result["notes"]``, level 2 = their bullets."""
    notes = result.get("notes")
    if not isinstance(notes, str) or not notes.strip():
        return None

    root = _node(title, KIND_ROOT)
    stack: List[Tuple[int, dict]] = [(0, root)]
    heading_level = 0
    atx_level = 0
    in_fence = False

    for raw_line in notes.splitlines():
        line = raw_line.rstrip()
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence or not line.strip():
            continue  # code is not structure — a `# comment` is not a heading

        heading = _HEADING_RE.match(line)
        bold = None if heading else _BOLD_HEADING_RE.match(line)
        if heading:
            level = min(len(heading.group(1)), 6)
            text = heading.group(2)
            kind = KIND_CHAPTER
            heading_level = level
            atx_level = level
        elif bold:
            # A whole-line bold run sits one level under the last real heading.
            level = min(atx_level + 1, 6)
            text = bold.group(1)
            kind = KIND_CHAPTER
            heading_level = level
        else:
            bullet = _BULLET_RE.match(line)
            if not bullet:
                continue
            indent = len(bullet.group(1).replace("\t", "  "))
            level = heading_level + 1 + min(indent // 2, 2)
            text = bullet.group(2)
            kind = KIND_DETAIL

        label, seconds = _split_time(text)
        label = _clean_label(label)
        if not label:
            continue

        while len(stack) > 1 and stack[-1][0] >= level:
            stack.pop()
        parent = stack[-1][1]
        node = _node(label, kind, seconds)
        parent["children"].append(node)
        stack.append((level, node))

    children = root.get("children") or []
    # A single `# Title` wrapper heading — promote its children to level 1.
    while len(children) == 1 and len(children[0].get("children") or []) >= 2:
        children = children[0]["children"]
    if not children:
        return None

    root["children"] = _group_wide(children)
    return root


def _tree_from_timestamps(result: dict, title: str) -> Optional[dict]:
    """Last resort: bucket the key moments into a handful of timed branches."""
    timestamps = result.get("timestamps")
    if not isinstance(timestamps, list) or not timestamps:
        return None

    nodes: List[dict] = []
    for entry in timestamps:
        if not isinstance(entry, dict):
            continue
        secs = _num(entry.get("seconds"))
        if secs is None:
            secs = _num(entry.get("time"))
        label = _clean_label(entry.get("summary") or entry.get("text"))
        if not label:
            continue
        nodes.append(_node(label, KIND_DETAIL, secs))

    if not nodes:
        return None

    return _node(title, KIND_ROOT, None, _group_wide(nodes))


def _sentences(text: str, limit: int = 3) -> List[str]:
    parts = [p.strip() for p in re.split(r'(?<=[.!?])\s+|\n+', text or "") if p.strip()]
    return parts[:limit]


# ─── LLM path ──────────────────────────────────────────────
def _discard_future(future: Any) -> None:
    """Retrieve a timed-out future's outcome so asyncio does not log it."""
    try:
        future.exception()
    except BaseException:  # CancelledError is a BaseException on 3.9
        pass


async def _llm_tree(result: dict, title: str) -> Optional[dict]:
    """Ask the model for a hierarchical JSON mind map. Returns None if unusable."""
    import asyncio
    from services.llm_processor import _call_llm

    prompt = _build_prompt(result, title)
    loop = asyncio.get_event_loop()
    future = loop.run_in_executor(None, _call_llm, prompt)

    # NOT asyncio.wait_for: it cancels-and-awaits, and an executor future that
    # has already started cannot be cancelled — so it would block for the full
    # run anyway. asyncio.wait just stops waiting; the worker thread is left to
    # finish and its result discarded.
    done, _pending = await asyncio.wait([future], timeout=LLM_TIMEOUT_S)
    if not done:
        future.add_done_callback(_discard_future)
        logger.warning(f"Mindmap LLM call exceeded {LLM_TIMEOUT_S:.0f}s, using deterministic fallback")
        return None
    raw = future.result()  # re-raises inside the caller's try/except

    data = _extract_json(raw)
    if data is None:
        logger.warning("Mindmap LLM reply contained no parsable JSON")
        return None

    tree = _tree_from_llm_json(data, result, title)
    if tree is None:
        return None

    # A one-branch or empty map is worse than the deterministic one.
    if count_nodes(_clamp(tree, 0)) < 4:
        logger.warning("Mindmap LLM tree too thin, falling back")
        return None
    return tree


def _build_prompt(result: dict, title: str) -> str:
    analysis = result.get("content_analysis") if isinstance(result.get("content_analysis"), dict) else {}
    chapters = analysis.get("chapters") or []
    concepts = analysis.get("concepts") or []
    timestamps = result.get("timestamps") or []

    chapter_lines = []
    for index, chapter in enumerate(chapters[:20]):
        if not isinstance(chapter, dict):
            continue
        secs = _num(chapter.get("start"))
        stamp = _fmt_time(secs) if secs is not None else "--:--"
        chapter_lines.append("- [{0} | seconds={1}] {2}".format(
            stamp, secs if secs is not None else "null",
            _clean_label(chapter.get("title")) or "Chapter {0}".format(index + 1)))

    moment_lines = []
    for entry in timestamps[:20]:
        if not isinstance(entry, dict):
            continue
        secs = _first_num(entry.get("seconds"), entry.get("time"))
        stamp = _fmt_time(secs) if secs is not None else "--:--"
        summary = _clean_label(entry.get("summary"))
        if summary:
            moment_lines.append("- [{0} | seconds={1}] {2}".format(
                stamp, secs if secs is not None else "null", summary))

    concept_names = []
    for item in concepts[:20]:
        if isinstance(item, dict):
            name = _clean_label(item.get("concept") or item.get("name"))
        else:
            name = _clean_label(item)
        if name:
            concept_names.append(name)

    keyword_names = [n["label"] for n in _keyword_nodes(result, limit=15)]
    heading_lines = ["- " + h for h in _notes_headings(result.get("notes") or "")[:20]]

    context_parts = ["VIDEO TITLE: {0}".format(title)]
    summary = result.get("summary")
    if isinstance(summary, str) and summary.strip():
        context_parts.append("SUMMARY:\n{0}".format(summary.strip()[:900]))
    if chapter_lines:
        context_parts.append("TIMED CHAPTERS:\n{0}".format("\n".join(chapter_lines)))
    if moment_lines:
        context_parts.append("KEY MOMENTS:\n{0}".format("\n".join(moment_lines)))
    if heading_lines:
        context_parts.append("NOTE SECTIONS:\n{0}".format("\n".join(heading_lines)))
    if concept_names:
        context_parts.append("CONCEPTS: {0}".format(", ".join(concept_names)))
    if keyword_names:
        context_parts.append("KEYWORDS: {0}".format(", ".join(keyword_names)))
    if len(context_parts) < 3:
        notes = result.get("notes")
        if isinstance(notes, str) and notes.strip():
            context_parts.append("NOTES:\n{0}".format(notes.strip()[:4000]))

    context = "\n\n".join(context_parts)

    return """You are building a MIND MAP of a video for a study app.

Organise the material below into a hierarchy: a short central topic, then the main
branches, then their sub-points.

Return ONLY valid JSON. No prose, no markdown fences, no comments.

{{
  "root": "short central topic, max 5 words",
  "branches": [
    {{
      "label": "main branch, max 6 words",
      "seconds": 0,
      "children": [
        {{"label": "sub point, max 7 words", "seconds": null, "children": [
          {{"label": "leaf keyword, max 4 words", "seconds": null}}
        ]}}
      ]
    }}
  ]
}}

HARD RULES:
- 3 to 7 branches. 2 to 6 children per branch. At most ONE further level below that.
- Labels are plain text: no parentheses, brackets, braces, quotes, colons or newlines.
- "seconds" MUST be a number copied from a `seconds=` value listed below, or null.
  Never invent a timestamp.
- Branches should follow the chronological order of the video.
- Cover the whole video, not just the beginning.

=== MATERIAL ===
{0}

Return the JSON object now:""".format(context)


def _extract_json(text: str) -> Optional[Any]:
    """Strip markdown fences then parse — mirrors ``llm_processor._clean_json``
    with an extra brace-slice pass for models that wrap JSON in prose."""
    if not isinstance(text, str) or not text.strip():
        return None

    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
        cleaned = cleaned.rsplit("```", 1)[0]
    elif "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 3:
            block = parts[1]
            if "\n" in block:
                head, rest = block.split("\n", 1)
                block = rest if head.strip().lower() in ("json", "json5", "") else block
            cleaned = block
    cleaned = cleaned.strip()

    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, ValueError):
        pass

    for opener, closer in (("{", "}"), ("[", "]")):
        start = cleaned.find(opener)
        end = cleaned.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(cleaned[start:end + 1])
            except (json.JSONDecodeError, ValueError):
                continue
    return None


def _tree_from_llm_json(data: Any, result: dict, title: str) -> Optional[dict]:
    root_label = title
    branches: Any = None

    if isinstance(data, list):
        branches = data
    elif isinstance(data, dict):
        for key in ("root", "title", "label", "name", "topic", "central"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                root_label = _clean_label(value) or title
                break
            if isinstance(value, dict):
                data = value
                root_label = _clean_label(value.get("label") or value.get("name")) or title
                break
        for key in ("branches", "children", "nodes", "tree", "mindmap", "topics"):
            value = data.get(key)
            if isinstance(value, list) and value:
                branches = value
                break
            if isinstance(value, dict):
                root_label = _clean_label(value.get("label") or value.get("name")) or root_label
                nested = value.get("children") or value.get("branches")
                if isinstance(nested, list) and nested:
                    branches = nested
                    break
    if not isinstance(branches, list) or not branches:
        return None

    index = _seconds_index(result)
    children = []
    for raw in branches:
        node = _convert_llm_node(raw, 1, index)
        if node is not None:
            children.append(node)
    if not children:
        return None

    return _node(root_label or title, KIND_ROOT, None, _group_wide(children))


def _convert_llm_node(raw: Any, depth: int, index: List[Tuple[set, str, float]]) -> Optional[dict]:
    kind = _DEPTH_KIND.get(depth, KIND_DETAIL)

    if isinstance(raw, str):
        label = _clean_label(raw)
        return _node(label, kind, _lookup_seconds(label, index)) if label else None
    if not isinstance(raw, dict):
        return None

    label = ""
    for key in ("label", "name", "title", "text", "topic"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            label = _clean_label(value)
            break
    if not label:
        return None

    seconds = _first_num(raw.get("seconds"), raw.get("time"),
                         raw.get("timestamp"), raw.get("start"))
    if seconds is None:
        seconds = _lookup_seconds(label, index)

    children: List[dict] = []
    if depth < MAX_DEPTH:
        raw_children: Any = None
        for key in ("children", "nodes", "branches", "subtopics", "items"):
            value = raw.get(key)
            if isinstance(value, list) and value:
                raw_children = value
                break
        for child in raw_children or []:
            node = _convert_llm_node(child, depth + 1, index)
            if node is not None:
                children.append(node)
            if len(children) >= MAX_CHILDREN:
                break

    return _node(label, kind, seconds, children)


def _seconds_index(result: dict) -> List[Tuple[set, str, float]]:
    """(token set, normalised text, seconds) for every timed label we know of."""
    entries: List[Tuple[set, str, float]] = []

    def add(text: Any, seconds: Optional[float]) -> None:
        if seconds is None:
            return
        label = _clean_label(text)
        if not label:
            return
        tokens = _tokens(label)
        if tokens:
            entries.append((tokens, " ".join(sorted(tokens)), seconds))

    analysis = result.get("content_analysis") if isinstance(result.get("content_analysis"), dict) else {}
    for chapter in analysis.get("chapters") or []:
        if isinstance(chapter, dict):
            add(chapter.get("title"), _num(chapter.get("start")))
    for entry in result.get("timestamps") or []:
        if isinstance(entry, dict):
            add(entry.get("summary"), _first_num(entry.get("seconds"), entry.get("time")))
    for concept in analysis.get("concepts") or []:
        if isinstance(concept, dict):
            add(concept.get("concept"), _num(concept.get("seconds")))
    return entries


def _lookup_seconds(label: str, index: List[Tuple[set, str, float]]) -> Optional[float]:
    """Attach a timestamp only on a confident match — a wrong seek is worse than none."""
    tokens = _tokens(label)
    if not tokens or not index:
        return None
    best_score = 0.0
    best_seconds = None
    for other_tokens, _joined, seconds in index:
        if not other_tokens:
            continue
        overlap = len(tokens & other_tokens)
        if not overlap:
            continue
        score = overlap / float(min(len(tokens), len(other_tokens)))
        if score > best_score:
            best_score = score
            best_seconds = seconds
    if best_score >= 0.7 and best_seconds is not None:
        return best_seconds
    return None


def _notes_headings(notes: str) -> List[str]:
    headings = []
    for line in (notes or "").splitlines():
        match = _HEADING_RE.match(line.rstrip())
        if match:
            label = _clean_label(match.group(2))
            if label:
                headings.append(label)
    return headings


# ─── Mermaid rendering ─────────────────────────────────────
def _to_mermaid(tree: dict) -> str:
    """Emit Mermaid `mindmap` syntax — 2 spaces per level, sanitised labels.

        mindmap
          root((Central Topic))
            Branch one
              Sub point
    """
    root_label = _mermaid_label((tree or {}).get("label")) or "Mind Map"
    lines = ["mindmap", "  root(({0}))".format(root_label)]
    seen = set([root_label.lower()])

    def walk(node: dict, depth: int) -> None:
        for child in node.get("children") or []:
            if not isinstance(child, dict):
                continue
            # A label made only of scrubbed characters ("()", "[[]]") must NOT
            # take its whole subtree down with it — substitute a placeholder so
            # the Mermaid source stays 1:1 with ``tree`` / ``node_count``.
            label = _mermaid_label(child.get("label")) or "…"
            unique = label
            suffix = 2
            while unique.lower() in seen:
                unique = "{0} {1}".format(label, suffix)
                suffix += 1
            seen.add(unique.lower())
            lines.append("  " * (depth + 1) + unique)
            walk(child, depth + 1)

    walk(tree or {}, 1)
    return "\n".join(lines)
