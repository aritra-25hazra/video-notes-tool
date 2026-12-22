"""Cross-library semantic search.

`rag_service` builds one ChromaDB collection **per job**, which answers questions
about a single video. This service maintains ONE extra collection —
``global_library`` — that holds chunks from *every* video the user has ever
processed, so a single query can be asked against the whole library.

It deliberately reuses ``rag_service._get_client()``: a second
``chromadb.Client`` pointed at the same ``persist_directory`` causes lock and
state conflicts, so there must only ever be one client process-wide.

All ChromaDB work is blocking, so the public coroutines hop into a thread via
``loop.run_in_executor``. The one exception is :func:`get_global_stats`, which is
a plain sync function (metadata-only read) — the integrator may call it directly
or wrap it, see its docstring.
"""
import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Optional

from config import settings
from services.rag_service import _get_client

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

GLOBAL_COLLECTION = "global_library"

# Same chunking as rag_service so results are comparable across both indexes.
CHUNK_SIZE = 4

# Paging size when walking the whole collection for stats.
_PAGE = 1000

# ChromaDB refuses an ``add()`` larger than its max batch size (5461 by default),
# which would silently fail a whole long video. Adds are split into batches; the
# client is asked for its real limit and this is only the fallback.
_FALLBACK_BATCH = 4000


# ─────────────────────────────────────────────────────────────────────────────
# Internals
# ─────────────────────────────────────────────────────────────────────────────

def _get_collection():
    """Get (or create) the single cross-video collection.

    Returns None if ChromaDB is unavailable — callers degrade instead of raising.
    """
    try:
        client = _get_client()
        return client.get_or_create_collection(
            name=GLOBAL_COLLECTION,
            metadata={"hnsw:space": "cosine"},
        )
    except Exception as e:
        logger.error(f"Could not open global collection: {e}")
        return None


def _chunk_segments(segments: list) -> list:
    """Group transcript segments into chunks of CHUNK_SIZE (mirrors rag_service)."""
    from services.transcription import format_timestamp

    chunks = []
    if not segments or not isinstance(segments, (list, tuple)):
        return chunks

    # Anything that is not a {"start","end","text"} mapping is dropped rather
    # than crashing the caller (rule: degrade, never raise).
    clean = [seg for seg in segments if isinstance(seg, dict)]
    if not clean:
        return chunks

    for i in range(0, len(clean), CHUNK_SIZE):
        group = clean[i:i + CHUNK_SIZE]
        # `or ""` (not a default) so a literal None value never becomes "None".
        text = " ".join(str(seg.get("text") or "").strip() for seg in group).strip()
        if not text:
            # ChromaDB rejects empty documents; silence is not an error here.
            continue

        try:
            start_time = float(group[0].get("start") or 0)
            end_time = float(group[-1].get("end") or 0)
        except (TypeError, ValueError):
            start_time, end_time = 0.0, 0.0

        chunks.append({
            "index": i,
            "text": text,
            "start": start_time,
            "end": end_time,
            "time_range": f"{format_timestamp(start_time)} - {format_timestamp(end_time)}",
        })

    return chunks


def _clamp_score(distance: Any) -> float:
    """Convert a ChromaDB cosine distance into a 0..1 relevance score."""
    try:
        d = float(distance)
    except (TypeError, ValueError):
        return 0.0
    score = 1.0 - d
    if score < 0.0:
        score = 0.0
    elif score > 1.0:
        score = 1.0
    return round(score, 4)


def _job_is_indexed(collection, job_id: str) -> bool:
    """True if at least one chunk for this job already lives in the collection."""
    try:
        existing = collection.get(where={"job_id": job_id}, limit=1)
        return bool(existing and existing.get("ids"))
    except Exception:
        return False


def _max_batch() -> int:
    """ChromaDB's per-``add()`` ceiling, with a conservative fallback."""
    try:
        size = int(_get_client().get_max_batch_size())
        if size > 0:
            return size
    except Exception:
        pass
    return _FALLBACK_BATCH


# ─────────────────────────────────────────────────────────────────────────────
# Indexing
# ─────────────────────────────────────────────────────────────────────────────

def _index_sync(job_id: str, title: str, segments: list) -> int:
    """Blocking body of :func:`index_globally`. Idempotent per job_id."""
    collection = _get_collection()
    if collection is None:
        return 0

    job_id = str(job_id or "").strip()
    if not job_id:
        logger.warning("Global index: refusing to index a blank job_id")
        return 0

    # Idempotency: drop this job's previous chunks before re-adding.
    try:
        collection.delete(where={"job_id": job_id})
    except Exception as e:
        logger.warning(f"Global index: could not clear old chunks for {job_id}: {e}")

    chunks = _chunk_segments(segments)
    if not chunks:
        logger.info(f"Global index: nothing to index for job {job_id}")
        return 0

    safe_title = str(title or job_id)

    # Namespaced ids — re-indexing one video can never collide with another.
    ids = [f"{job_id}__{c['index']}" for c in chunks]
    documents = [c["text"] for c in chunks]
    metadatas = [{
        "job_id": job_id,
        "title": safe_title,
        "start": c["start"],
        "end": c["end"],
        "time_range": c["time_range"],
    } for c in chunks]

    # A long lecture can produce more chunks than ChromaDB accepts in one add()
    # (5461 by default) — an unbatched add would fail the whole video.
    batch = _max_batch()
    added = 0
    for offset in range(0, len(ids), batch):
        stop = offset + batch
        try:
            collection.add(
                ids=ids[offset:stop],
                documents=documents[offset:stop],
                metadatas=metadatas[offset:stop],
            )
        except Exception as e:
            logger.error(f"Global index failed for job {job_id} at chunk {offset}: {e}")
            break
        added += len(ids[offset:stop])

    if not added:
        return 0

    logger.info(f"Globally indexed {added} chunks for job {job_id} ({safe_title})")
    return added


async def index_globally(job_id: str, title: str, segments: list) -> int:
    """Add one video's transcript to the cross-library collection.

    Idempotent: any chunks previously stored for ``job_id`` are deleted first, so
    reprocessing the same video never duplicates entries.

    Args:
        job_id: Unique job identifier.
        title: Human-readable video title (stored as chunk metadata).
        segments: List of ``{"start": float, "end": float, "text": str}``.

    Returns:
        Number of chunks indexed (0 on any failure — never raises).
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _index_sync, job_id, title, segments)


def _remove_sync(job_id: str) -> None:
    """Blocking body of :func:`remove_from_global`."""
    collection = _get_collection()
    if collection is None:
        return
    job_id = str(job_id or "").strip()
    if not job_id:
        return
    try:
        collection.delete(where={"job_id": job_id})
        logger.info(f"Removed job {job_id} from global library")
    except Exception as e:
        logger.warning(f"Could not remove job {job_id} from global library: {e}")


async def remove_from_global(job_id: str) -> None:
    """Delete every chunk belonging to ``job_id`` from the global collection.

    Safe to call for a job that was never indexed. Never raises.
    """
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _remove_sync, job_id)


# ─────────────────────────────────────────────────────────────────────────────
# Search
# ─────────────────────────────────────────────────────────────────────────────

def _search_sync(query: str, limit: int, job_ids: Optional[list]) -> dict:
    """Blocking body of :func:`search_global`."""
    # The echoed key is always a str, whatever the caller passed in.
    query = str(query) if query is not None else ""
    empty = {"query": query, "results": [], "count": 0}

    if not query.strip():
        return empty

    collection = _get_collection()
    if collection is None:
        return empty

    # Querying a collection with count()==0 raises in some Chroma versions.
    try:
        total = collection.count()
    except Exception as e:
        logger.error(f"Global search: count() failed: {e}")
        return empty
    if not total:
        return empty

    try:
        wanted = int(limit) if limit else 10
    except (TypeError, ValueError):
        wanted = 10
    n_results = max(1, min(wanted, total))

    where = None
    if job_ids:
        # A bare string would otherwise be iterated character by character.
        if isinstance(job_ids, str):
            job_ids = [job_ids]
        try:
            ids = [str(j) for j in job_ids if j]
        except TypeError:
            ids = []
        if ids:
            where = {"job_id": {"$in": ids}}

    try:
        if where is not None:
            raw = collection.query(query_texts=[query], n_results=n_results, where=where)
        else:
            raw = collection.query(query_texts=[query], n_results=n_results)
    except Exception as e:
        logger.error(f"Global search failed for query {query!r}: {e}")
        return empty

    results = []
    documents = (raw or {}).get("documents") or []
    if documents and documents[0]:
        metadatas = (raw.get("metadatas") or [[]])[0] or []
        distances = (raw.get("distances") or [[]])[0] or []

        for i, doc in enumerate(documents[0]):
            meta = metadatas[i] if i < len(metadatas) and metadatas[i] else {}
            distance = distances[i] if i < len(distances) else 1.0
            try:
                start = float(meta.get("start", 0) or 0)
            except (TypeError, ValueError):
                start = 0.0

            results.append({
                "job_id": meta.get("job_id", ""),
                "title": meta.get("title", ""),
                "text": doc,
                "time_range": meta.get("time_range", ""),
                "start": start,
                "score": _clamp_score(distance),
            })

    return {"query": query, "results": results, "count": len(results)}


async def search_global(query: str, limit: int = 10, job_ids: Optional[list] = None) -> dict:
    """Semantic search across every indexed video in the library.

    Args:
        query: Natural-language question or phrase.
        limit: Maximum matches to return (clamped to the collection size).
        job_ids: Optional subset of job ids to restrict the search to.

    Returns:
        ``{"query": str,
           "results": [{"job_id", "title", "text", "time_range", "start", "score"}],
           "count": int}``
        where ``score`` is ``1 - cosine_distance`` clamped to [0, 1].
        Returns an empty result set (never raises) on any failure or when the
        library has not been indexed yet.
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _search_sync, query, limit, job_ids)


# ─────────────────────────────────────────────────────────────────────────────
# Stats
# ─────────────────────────────────────────────────────────────────────────────

def get_global_stats(job_ids: Optional[list] = None) -> dict:
    """Return ``{"videos": int, "chunks": int}`` for the global library.

    With ``job_ids``, only chunks of those jobs are counted (one user's share
    of the library); None counts everything.

    BLOCKING (sync) — it is a metadata-only ChromaDB read, fast enough to call
    directly from a request handler, but the integrator may wrap it in
    ``run_in_executor`` if preferred. Never raises.
    """
    collection = _get_collection()
    if collection is None:
        return {"videos": 0, "chunks": 0}

    try:
        chunks = collection.count()
    except Exception as e:
        logger.error(f"Global stats: count() failed: {e}")
        return {"videos": 0, "chunks": 0}

    if not chunks:
        return {"videos": 0, "chunks": 0}

    allowed = None if job_ids is None else {str(j) for j in job_ids}
    if allowed is not None and not allowed:
        return {"videos": 0, "chunks": 0}

    seen = set()
    counted = 0
    offset = 0
    try:
        while offset < chunks:
            page = collection.get(limit=_PAGE, offset=offset, include=["metadatas"])
            metas = (page or {}).get("metadatas") or []
            if not metas:
                break
            for meta in metas:
                jid = (meta or {}).get("job_id")
                if not jid or (allowed is not None and jid not in allowed):
                    continue
                seen.add(jid)
                counted += 1
            offset += len(metas)
    except Exception as e:
        logger.warning(f"Global stats: could not enumerate metadata: {e}")

    return {"videos": len(seen), "chunks": chunks if allowed is None else counted}


# ─────────────────────────────────────────────────────────────────────────────
# Backfill of existing history
# ─────────────────────────────────────────────────────────────────────────────

def _read_job_title(job_dir: Path, job_id: str) -> str:
    """Best-effort title lookup from the job's result.json."""
    result_file = job_dir / "result.json"
    if result_file.exists():
        try:
            with open(result_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            title = data.get("title")
            if title:
                return str(title)
        except Exception as e:
            logger.debug(f"Could not read title for {job_id}: {e}")
    return job_id


def _backfill_sync() -> dict:
    """Blocking body of :func:`backfill_all`."""
    report = {"indexed": 0, "skipped": 0, "errors": 0, "chunks": 0, "total": 0}

    collection = _get_collection()
    if collection is None:
        return report

    jobs_dir = Path(settings.jobs_dir)
    if not jobs_dir.exists():
        return report

    for transcript_file in sorted(jobs_dir.glob("*/transcript.json")):
        job_dir = transcript_file.parent
        job_id = job_dir.name
        report["total"] += 1

        if _job_is_indexed(collection, job_id):
            report["skipped"] += 1
            continue

        try:
            with open(transcript_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            segments = data.get("segments") or []
        except Exception as e:
            logger.warning(f"Backfill: unreadable transcript for {job_id}: {e}")
            report["errors"] += 1
            continue

        if not segments:
            report["skipped"] += 1
            continue

        added = _index_sync(job_id, _read_job_title(job_dir, job_id), segments)
        if added:
            report["indexed"] += 1
            report["chunks"] += added
        else:
            report["errors"] += 1

    logger.info(
        f"Global backfill complete: indexed={report['indexed']} "
        f"skipped={report['skipped']} errors={report['errors']}"
    )
    return report


async def backfill_all() -> dict:
    """Index every past job that is not in the global library yet.

    Walks ``<settings.jobs_dir>/*/transcript.json`` so the feature works against
    the user's existing history immediately, not only on newly processed videos.
    Already-indexed jobs and jobs with no segments are skipped.

    Returns:
        ``{"indexed": int, "skipped": int, "errors": int, "chunks": int, "total": int}``
        Never raises — a broken job directory is counted in ``errors``.
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _backfill_sync)
