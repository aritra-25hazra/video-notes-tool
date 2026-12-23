"""Configuration management for the Video Notes Tool."""
import os
from pathlib import Path
from typing import Optional
from pydantic_settings import BaseSettings
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    whisper_model: str = os.getenv("WHISPER_MODEL", "base")

    # Read from os.environ (properties, not fields) so pydantic never tries to
    # parse an empty AUTH_DISABLED= line as a bool and refuse to boot.
    @property
    def auth_disabled(self) -> bool:
        """AUTH_DISABLED=1 restores the old single-user mode: no login, and
        every request sees all data. Auth is on by default."""
        return os.getenv("AUTH_DISABLED", "").strip().lower() in ("1", "true", "yes")

    @property
    def retention_days(self) -> Optional[int]:
        """RETENTION_DAYS=N deletes jobs older than N days (checked daily).
        Unset, 0 or invalid keeps everything forever: deleting someone's notes
        must be a choice, not a default."""
        raw = os.getenv("RETENTION_DAYS", "").strip()
        try:
            days = int(raw)
        except ValueError:
            return None
        return days if days > 0 else None

    @property
    def google_client_id(self) -> Optional[str]:
        """GOOGLE_CLIENT_ID turns on "Save to Google Docs" (an OAuth web client
        id from Google Cloud). Not a secret: the browser needs it."""
        return os.getenv("GOOGLE_CLIENT_ID", "").strip() or None

    @property
    def max_upload_mb(self) -> int:
        """Largest video or audio file /api/process accepts (MAX_UPLOAD_MB, default 500)."""
        try:
            return max(1, int(os.getenv("MAX_UPLOAD_MB", "").strip() or 500))
        except ValueError:
            return 500

    @property
    def max_concurrent_jobs(self) -> int:
        """Videos processed at the same time (MAX_CONCURRENT_JOBS, default 2);
        the rest wait in line. Transcription is heavy, so keep this small."""
        try:
            return min(8, max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "").strip() or 2)))
        except ValueError:
            return 2

    @property
    def app_url(self) -> Optional[str]:
        """APP_URL: the address people open the app at (https://notes.example.com).
        Emails link to it; without it they carry no link, because a link built
        from the request's Host header could point anywhere."""
        url = os.getenv("APP_URL", "").strip().rstrip("/")
        return url if url.startswith(("https://", "http://")) and " " not in url else None

    @property
    def cors_origins(self) -> list:
        """Extra browser origins allowed to call the API with cookies (comma
        separated). The bundled frontend is same-origin and needs none."""
        raw = os.getenv("CORS_ORIGINS", "")
        return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]

    # Directories
    base_dir: Path = Path(__file__).parent
    data_dir: Path = Path(os.getenv("DATA_DIR", str(Path(__file__).parent / "data")))
    
    @property
    def upload_dir(self) -> Path: return self.data_dir / "uploads"
    @property
    def chroma_dir(self) -> Path: return self.data_dir / "chroma_data"
    @property
    def jobs_dir(self) -> Path: return self.data_dir / "jobs"

    class Config:
        env_file = ".env"
        extra = "ignore"

    def setup_dirs(self):
        """Create necessary directories."""
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.chroma_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
settings.setup_dirs()
