"""Pydantic models for API requests and responses."""
from pydantic import BaseModel, Field, StrictInt
from typing import Dict, Literal, Optional
import datetime
from enum import Enum


class Language(str, Enum):
    """Supported output languages.

    Kept in sync with ``languages.LANGUAGES``, which owns the display name,
    flag and edge-tts voice for each code.
    """
    ENGLISH = "en"
    HINDI = "hi"
    BENGALI = "bn"
    TAMIL = "ta"
    TELUGU = "te"
    MARATHI = "mr"
    GUJARATI = "gu"
    KANNADA = "kn"
    MALAYALAM = "ml"
    PUNJABI = "pa"
    URDU = "ur"
    SPANISH = "es"
    FRENCH = "fr"
    GERMAN = "de"
    JAPANESE = "ja"
    CHINESE = "zh"
    ARABIC = "ar"
    PORTUGUESE = "pt"
    RUSSIAN = "ru"
    KOREAN = "ko"

    @classmethod
    def coerce(cls, value):
        """Best-effort parse of a client-supplied language code."""
        if not value:
            return cls.ENGLISH
        try:
            return cls(str(value).strip().lower())
        except ValueError:
            return cls.ENGLISH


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
    READING_SLIDES = "reading_slides"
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


# ─── Feature models (slides, mindmap, highlights, SRS, playlist) ──────────

class SlideEntry(BaseModel):
    index: int
    time: str
    seconds: float
    text: str
    frame_url: str
    is_duplicate: bool = False


class PlaylistRequest(BaseModel):
    url: str
    max_videos: int = 20


class PlaylistBatchRequest(BaseModel):
    urls: list[str]
    language: Language = Language.ENGLISH
    note_style: str = "standard"


class GlobalSearchResult(BaseModel):
    job_id: str
    title: str
    text: str
    time_range: str
    start: float
    score: float


# ─── Editable notes & annotations ─────────────────────────────────

MAX_NOTES_CHARS = 200_000
MAX_ANNOTATION_CHARS = 5_000


class NotesUpdate(BaseModel):
    notes: str = Field(..., max_length=MAX_NOTES_CHARS)
    # notes_version the editor started from; a mismatch means another tab saved first.
    base_version: int = 0


class AnnotationCreate(BaseModel):
    seconds: float = Field(0, ge=0, le=86_400)
    text: str = Field(..., min_length=1, max_length=MAX_ANNOTATION_CHARS)


class AnnotationUpdate(BaseModel):
    seconds: Optional[float] = Field(None, ge=0, le=86_400)
    text: Optional[str] = Field(None, min_length=1, max_length=MAX_ANNOTATION_CHARS)


MAX_TASK_CHARS = 1_000
MAX_ASSIGNEE_CHARS = 80
TaskStatus = Literal["open", "in_progress", "done"]
TaskPriority = Literal["high", "medium", "low"]
TaskCategory = Literal["todo", "decision", "follow-up", "question", "idea"]


class TaskCreate(BaseModel):
    text: str = Field(..., min_length=1, max_length=MAX_TASK_CHARS)
    priority: TaskPriority = "medium"
    category: TaskCategory = "todo"
    status: TaskStatus = "open"
    assignee: Optional[str] = Field(None, max_length=MAX_ASSIGNEE_CHARS)
    due_date: Optional[datetime.date] = None
    seconds: Optional[float] = Field(None, ge=0, le=86_400)


class TaskUpdate(BaseModel):
    """Only the fields sent change. null clears assignee, due_date and seconds."""
    text: Optional[str] = Field(None, min_length=1, max_length=MAX_TASK_CHARS)
    priority: Optional[TaskPriority] = None
    category: Optional[TaskCategory] = None
    status: Optional[TaskStatus] = None
    assignee: Optional[str] = Field(None, max_length=MAX_ASSIGNEE_CHARS)
    due_date: Optional[datetime.date] = None
    seconds: Optional[float] = Field(None, ge=0, le=86_400)


EXAM_MAX_QUESTIONS = 20  # the bank holds 20; an exam draws from it


class ExamStart(BaseModel):
    count: int = Field(10, ge=1, le=EXAM_MAX_QUESTIONS)
    mode: Literal["all", "weak"] = "all"
    timed: bool = False   # one minute per question
    fresh: bool = False   # write a new question bank first


class ExamSubmit(BaseModel):
    # question id -> index of the chosen option (null or missing: skipped)
    answers: Dict[str, Optional[StrictInt]] = Field(default_factory=dict, max_length=EXAM_MAX_QUESTIONS)


class NotionConnect(BaseModel):
    # Omit the token to keep the saved one and only change where exports go.
    token: Optional[str] = Field(None, max_length=300)
    parent: str = Field(..., min_length=1, max_length=2000)


class AccountErase(BaseModel):
    """Delete all of the caller's data, and optionally the account itself.
    password confirms it when accounts are on; with AUTH_DISABLED, confirm
    must be "DELETE"."""
    password: Optional[str] = Field(None, max_length=200)
    confirm: Optional[str] = Field(None, max_length=20)
    delete_account: bool = False
