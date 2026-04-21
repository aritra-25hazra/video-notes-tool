"""Pydantic models for API requests and responses."""
from pydantic import BaseModel
from typing import Optional
from enum import Enum


class Language(str, Enum):
    ENGLISH = "en"
    HINDI = "hi"


class ProcessingStage(str, Enum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    EXTRACTING_AUDIO = "extracting_audio"
    TRANSCRIBING = "transcribing"
    GENERATING_NOTES = "generating_notes"
    EXTRACTING_TIMESTAMPS = "extracting_timestamps"
    EXTRACTING_ACTIONS = "extracting_actions"
    INDEXING_RAG = "indexing_rag"
    ANALYZING = "analyzing"
    TRANSLATING = "translating"
    COMPLETED = "completed"
    FAILED = "failed"


class ProcessRequest(BaseModel):
    url: Optional[str] = None
    language: Language = Language.ENGLISH


class ProcessingStatus(BaseModel):
    job_id: str
    stage: ProcessingStage
    progress: int  # 0-100
    message: str


class TimestampEntry(BaseModel):
    time: str  # formatted as HH:MM:SS
    seconds: float
    summary: str
    importance: str  # high, medium, low


class ActionItem(BaseModel):
    task: str
    priority: str  # high, medium, low
    category: str  # e.g., follow-up, decision, todo
    timestamp: Optional[str] = None


class NotesResult(BaseModel):
    job_id: str
    title: str
    summary: str
    notes: str  # Markdown formatted
    timestamps: list[TimestampEntry]
    actions: list[ActionItem]
    language: Language
    duration: Optional[str] = None
    word_count: Optional[int] = None


class ChatMessage(BaseModel):
    question: str
    language: Language = Language.ENGLISH


class ChatResponse(BaseModel):
    answer: str
    sources: list[dict]  # relevant transcript segments
