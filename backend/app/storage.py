import uuid
from pathlib import Path

from fastapi import UploadFile

from app.config import settings
from app.transcription import validate_audio_file


def get_upload_dir() -> Path:
    """Ensure upload directory exists and return its absolute path."""
    return settings.get_upload_dir()


async def save_uploaded_file(upload_file: UploadFile, meeting_id: int) -> str:
    """Save an incoming audio stream or file to disk and return its absolute path."""
    upload_dir = get_upload_dir()
    original_extension = Path(upload_file.filename or "audio.webm").suffix.lower()
    if not original_extension or len(original_extension) > 10:
        original_extension = ".audio"

    filename = f"meeting_{meeting_id}_{uuid.uuid4().hex[:8]}{original_extension}"
    target_path = (upload_dir / filename).resolve()
    temporary_path = target_path.with_name(f"{target_path.name}.part")
    total_bytes = 0

    try:
        with temporary_path.open("wb") as buffer:
            while chunk := await upload_file.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > settings.max_audio_upload_bytes:
                    raise ValueError("Audio upload exceeds the configured size limit.")
                buffer.write(chunk)

        if total_bytes == 0:
            raise ValueError("Audio upload is empty.")
        validate_audio_file(temporary_path)
        temporary_path.replace(target_path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    finally:
        await upload_file.close()

    return str(target_path)


def delete_file_if_exists(file_path: str) -> None:
    """Remove a stored file if it exists."""
    try:
        p = Path(file_path)
        if not p.is_absolute():
            candidate = get_upload_dir() / p.name
            if candidate.exists():
                p = candidate
        if p.exists() and p.is_file():
            p.unlink()
    except OSError:
        pass
