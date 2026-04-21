"""RAG (Retrieval-Augmented Generation) service using ChromaDB."""
import logging
from pathlib import Path
import chromadb
from chromadb.config import Settings as ChromaSettings
from config import settings

logger = logging.getLogger(__name__)

# Global ChromaDB client
_client = None


def _get_client():
    """Get or create the ChromaDB client."""
    global _client
    if _client is None:
        _client = chromadb.Client(ChromaSettings(
            anonymized_telemetry=False,
            is_persistent=True,
            persist_directory=str(settings.chroma_dir),
        ))
        logger.info(f"ChromaDB initialized at: {settings.chroma_dir}")
    return _client


async def index_transcript(job_id: str, segments: list[dict]) -> int:
    """Index transcript segments into ChromaDB for RAG.

    Args:
        job_id: Unique job identifier (used as collection name)
        segments: List of {start, end, text} transcript segments

    Returns:
        Number of chunks indexed
    """
    import asyncio

    loop = asyncio.get_event_loop()
    count = await loop.run_in_executor(None, _index_sync, job_id, segments)
    return count


def _index_sync(job_id: str, segments: list[dict]) -> int:
    """Synchronous indexing into ChromaDB."""
    client = _get_client()

    # Create or get collection for this job
    collection_name = f"job_{job_id.replace('-', '_')}"

    # Delete existing collection if it exists
    try:
        client.delete_collection(collection_name)
    except Exception:
        pass

    collection = client.create_collection(
        name=collection_name,
        metadata={"hnsw:space": "cosine"},
    )

    # Chunk segments into groups of 3-5 for better context
    chunks = []
    chunk_size = 4
    for i in range(0, len(segments), chunk_size):
        group = segments[i:i + chunk_size]
        text = " ".join(seg["text"] for seg in group)
        start_time = group[0]["start"]
        end_time = group[-1]["end"]

        from services.transcription import format_timestamp
        time_range = f"{format_timestamp(start_time)} - {format_timestamp(end_time)}"

        chunks.append({
            "text": text,
            "start": start_time,
            "end": end_time,
            "time_range": time_range,
        })

    if not chunks:
        return 0

    # Add chunks to collection
    collection.add(
        ids=[f"chunk_{i}" for i in range(len(chunks))],
        documents=[c["text"] for c in chunks],
        metadatas=[{
            "start": c["start"],
            "end": c["end"],
            "time_range": c["time_range"],
        } for c in chunks],
    )

    logger.info(f"Indexed {len(chunks)} chunks for job {job_id}")
    return len(chunks)


async def query_transcript(job_id: str, question: str, n_results: int = 5) -> list[dict]:
    """Query the indexed transcript using semantic search.

    Args:
        job_id: Job identifier
        question: User's question
        n_results: Number of results to return

    Returns:
        List of {text, time_range, distance} dicts
    """
    import asyncio

    loop = asyncio.get_event_loop()
    results = await loop.run_in_executor(None, _query_sync, job_id, question, n_results)
    return results


def _query_sync(job_id: str, question: str, n_results: int) -> list[dict]:
    """Synchronous query on ChromaDB."""
    client = _get_client()
    collection_name = f"job_{job_id.replace('-', '_')}"

    try:
        collection = client.get_collection(collection_name)
    except Exception:
        logger.warning(f"Collection not found for job: {job_id}")
        return []

    results = collection.query(
        query_texts=[question],
        n_results=min(n_results, collection.count()),
    )

    matches = []
    if results and results["documents"]:
        for i, doc in enumerate(results["documents"][0]):
            metadata = results["metadatas"][0][i] if results["metadatas"] else {}
            distance = results["distances"][0][i] if results["distances"] else 0

            matches.append({
                "text": doc,
                "time_range": metadata.get("time_range", ""),
                "start": metadata.get("start", 0),
                "end": metadata.get("end", 0),
                "distance": distance,
            })

    return matches


async def cleanup_job(job_id: str):
    """Delete the collection for a job."""
    client = _get_client()
    collection_name = f"job_{job_id.replace('-', '_')}"
    try:
        client.delete_collection(collection_name)
        logger.info(f"Cleaned up collection for job: {job_id}")
    except Exception:
        pass
