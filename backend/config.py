"""Configuration management for the Video Notes Tool."""
import os
from pathlib import Path
from pydantic_settings import BaseSettings
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    whisper_model: str = os.getenv("WHISPER_MODEL", "base")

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
