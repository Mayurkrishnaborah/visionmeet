from pathlib import Path
from pydantic_settings import BaseSettings

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    secret_key: str = "dev-secret-key-change-in-production"
    database_url: str = f"sqlite:///{(BACKEND_DIR / 'visionmeet.db').as_posix()}"
    upload_dir: str = str((BACKEND_DIR / "uploads").resolve())
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    gemini_transcription_model: str = "gemini-3.5-transcribe"
    gemini_request_timeout_seconds: int = 120
    gemini_retry_attempts: int = 5
    transcription_provider: str = "gemini"
    transcription_fallback_provider: str = "faster-whisper"
    faster_whisper_model: str = "base"
    faster_whisper_device: str = "cpu"
    faster_whisper_compute_type: str = "int8"
    max_audio_upload_bytes: int = 104857600
    provider_retry_base_delay_seconds: float = 1.0
    analysis_primary_provider: str = "gemini"
    analysis_fallback_provider: str = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_timeout_seconds: int = 600
    ollama_retry_attempts: int = 2
    ollama_num_ctx: int = 8192
    ollama_max_transcript_chars: int = 12000
    access_token_expire_minutes: int = 1440
    algorithm: str = "HS256"

    model_config = {
        "env_file": str(BACKEND_DIR / ".env"),
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    def get_database_url(self) -> str:
        if self.database_url.startswith("sqlite:///./"):
            rel = self.database_url[len("sqlite:///./") :]
            abs_p = (BACKEND_DIR / rel).resolve().as_posix()
            return f"sqlite:///{abs_p}"
        return self.database_url

    def get_upload_dir(self) -> Path:
        p = Path(self.upload_dir)
        if not p.is_absolute():
            p = (BACKEND_DIR / p).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p


settings = Settings()
