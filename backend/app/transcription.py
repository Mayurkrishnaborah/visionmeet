import logging
import os
import re
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

from app.config import settings
from app.local_resources import LOCAL_MODEL_SEMAPHORE
from app.retries import call_with_retries

logger = logging.getLogger(__name__)
_TRANSCRIPTION_SEMAPHORE = threading.BoundedSemaphore(1)

TIMESTAMP_LINE = re.compile(
    r"^\[(?P<timestamp>(?:\d{1,2}:)?\d{1,2}:\d{2})\]\s*(?P<text>.+)$"
)
AUDIO_MIME_TYPES = {
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".mp4": "audio/mp4",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
}


class TranscriptionError(RuntimeError):
    """Raised when an audio file cannot be transcribed by any configured provider."""


class AudioValidationError(ValueError):
    """Raised when an uploaded file is not a readable audio recording."""


class TranscriptionProvider(Protocol):
    name: str

    def transcribe(self, audio_path: Path) -> Dict[str, Any]:
        ...


def _resolve_audio_path(audio_path: str) -> Path:
    path = Path(audio_path)
    if not path.is_absolute() and not path.exists():
        path = (settings.get_upload_dir() / path.name).resolve()
    if not path.is_file():
        raise TranscriptionError("Audio recording was not found on the server.")
    if path.stat().st_size == 0:
        raise TranscriptionError("Audio recording is empty.")
    if path.stat().st_size > settings.max_audio_upload_bytes:
        raise TranscriptionError("Audio recording exceeds the configured size limit.")
    return path


def validate_audio_file(audio_path: str | Path) -> Path:
    """Check that the file is a readable audio container before processing it."""
    path = Path(audio_path)
    if not path.is_file() or path.stat().st_size == 0:
        raise AudioValidationError("The uploaded audio file is empty or missing.")

    try:
        import av
        with av.open(str(path)) as container:
            if not container.streams.audio:
                raise AudioValidationError(
                    "The uploaded file contains no audio stream."
                )
            audio_stream = container.streams.audio[0]
            audio_packets = 0
            for packet in container.demux(audio_stream):
                if packet.size > 0:
                    audio_packets += 1
            if audio_packets == 0:
                raise AudioValidationError(
                    "The uploaded audio stream contains no audio data."
                )
    except AudioValidationError:
        raise
    except Exception as exc:
        raise AudioValidationError(
            "The uploaded file is not a readable audio recording."
        ) from exc

    return path


def _audio_mime_type(audio_path: Path) -> str:
    mime_type = AUDIO_MIME_TYPES.get(audio_path.suffix.lower())
    if not mime_type:
        raise TranscriptionError("The audio file type is not supported by Gemini.")
    return mime_type


def _is_placeholder_key(api_key: str) -> bool:
    return not api_key or not api_key.strip() or api_key.strip().lower() in {
        "your-gemini-api-key",
        "replace-me",
        "placeholder",
    }


def _with_provider_retries(operation, provider_name: str):
    try:
        return call_with_retries(
            operation=operation,
            attempts=settings.gemini_retry_attempts,
            delay_seconds=settings.provider_retry_base_delay_seconds,
            sleep=time.sleep,
        )
    except Exception as exc:
        logger.warning(
            "%s transcription request failed with %s",
            provider_name,
            type(exc).__name__,
        )
        raise


class GeminiTranscriptionProvider:
    name = "gemini"

    def transcribe(self, audio_path: Path) -> Dict[str, Any]:
        api_key = os.environ.get("GEMINI_API_KEY") or settings.gemini_api_key
        if _is_placeholder_key(api_key):
            raise TranscriptionError("Gemini transcription is not configured.")

        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=settings.gemini_request_timeout_seconds * 1000,
                api_version="v1beta",
            ),
        )
        uploaded_file = _with_provider_retries(
            lambda: client.files.upload(
                file=str(audio_path),
                config=types.UploadFileConfig(
                    mime_type=_audio_mime_type(audio_path)
                ),
            ),
            self.name,
        )

        try:
            audio_uri = getattr(uploaded_file, "uri", None)
            if not audio_uri:
                raise TranscriptionError(
                    "Gemini did not return a URI for the uploaded audio."
                )
            response = _with_provider_retries(
                lambda: client.interactions.create(
                    model=settings.gemini_transcription_model,
                    input=[
                        {
                            "type": "audio",
                            "uri": audio_uri,
                            "mime_type": _audio_mime_type(audio_path),
                        }
                    ],
                ),
                self.name,
            )
            text = (response.output_text or "").strip()
        finally:
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception as exc:
                logger.warning(
                    "Gemini temporary audio cleanup failed with %s",
                    type(exc).__name__,
                )

        if not text:
            raise TranscriptionError("Gemini returned an empty transcript.")
        return _normalize_transcript(text, language=None, duration=None)


@lru_cache(maxsize=2)
def _get_whisper_model(model_size: str, device: str, compute_type: str):
    """Load each CPU/INT8 model once and reuse it across recordings."""
    from faster_whisper import WhisperModel

    return WhisperModel(model_size, device=device, compute_type=compute_type)


# PyAV 14+ removed metadata_errors, which older faster-whisper versions still pass.
try:
    import av

    _original_av_open = av.open

    def _safe_av_open(*args, **kwargs):
        kwargs.pop("metadata_errors", None)
        return _original_av_open(*args, **kwargs)

    av.open = _safe_av_open
except ImportError:
    pass


def format_seconds(seconds: float) -> str:
    """Format floating seconds into HH:MM:SS or MM:SS."""
    total_seconds = max(0, int(seconds))
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    secs = total_seconds % 60
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _normalize_transcript(
    text: str, language: Optional[str], duration: Optional[float]
) -> Dict[str, Any]:
    lines: List[str] = []
    segments: List[Dict[str, Any]] = []
    raw_parts: List[str] = []

    for line in text.splitlines():
        clean_line = line.strip()
        if not clean_line:
            continue
        match = TIMESTAMP_LINE.match(clean_line)
        if match:
            timestamp = match.group("timestamp")
            segment_text = match.group("text").strip()
            parts = [int(value) for value in timestamp.split(":")]
            seconds = parts[-1] + parts[-2] * 60
            if len(parts) == 3:
                seconds += parts[0] * 3600
            lines.append(f"[{timestamp}] {segment_text}")
            segments.append(
                {"start": float(seconds), "end": float(seconds), "text": segment_text}
            )
            raw_parts.append(segment_text)
        else:
            lines.append(clean_line)
            raw_parts.append(clean_line)

    return {
        "text": "\n".join(lines),
        "raw_text": " ".join(raw_parts),
        "segments": segments,
        "language": language,
        "duration": duration,
    }


class FasterWhisperTranscriptionProvider:
    name = "faster-whisper"

    def __init__(self, model_size: Optional[str] = None):
        self.model_size = model_size or settings.faster_whisper_model

    def transcribe(self, audio_path: Path) -> Dict[str, Any]:
        model = _get_whisper_model(
            self.model_size,
            settings.faster_whisper_device,
            settings.faster_whisper_compute_type,
        )
        lines: List[str] = []
        raw_parts: List[str] = []
        segments: List[Dict[str, Any]] = []
        with LOCAL_MODEL_SEMAPHORE:
            segments_generator, info = model.transcribe(
                str(audio_path),
                beam_size=5,
                word_timestamps=False,
            )
            for segment in segments_generator:
                segment_text = segment.text.strip()
                if not segment_text:
                    continue
                start = float(segment.start)
                end = float(segment.end)
                lines.append(f"[{format_seconds(start)}] {segment_text}")
                raw_parts.append(segment_text)
                segments.append(
                    {"start": start, "end": end, "text": segment_text}
                )

        return {
            "text": "\n".join(lines),
            "raw_text": " ".join(raw_parts),
            "segments": segments,
            "language": getattr(info, "language", None),
            "duration": getattr(info, "duration", None),
        }


def transcribe_audio(
    audio_path: str,
    model_size: Optional[str] = None,
    providers: Optional[List[TranscriptionProvider]] = None,
) -> Dict[str, Any]:
    """Transcribe with the configured provider and fall back to local Whisper."""
    path = _resolve_audio_path(audio_path)
    validate_audio_file(path)

    if providers is None:
        primary_provider = settings.transcription_provider.strip().lower()
        fallback_provider = settings.transcription_fallback_provider.strip().lower()
        if not primary_provider:
            raise TranscriptionError("No primary transcription provider is configured.")
        provider_names = [primary_provider]
        if fallback_provider and fallback_provider not in provider_names:
            provider_names.append(fallback_provider)

        provider_factories = {
            "gemini": GeminiTranscriptionProvider,
            "faster-whisper": lambda: FasterWhisperTranscriptionProvider(model_size),
        }
        providers = []
        for provider_name in provider_names:
            factory = provider_factories.get(provider_name)
            if factory is None:
                raise TranscriptionError(
                    f"Unsupported transcription provider: {provider_name}"
                )
            providers.append(factory())

    last_error: Optional[Exception] = None
    with _TRANSCRIPTION_SEMAPHORE:
        for provider in providers:
            try:
                result = provider.transcribe(path)
                if not result.get("text", "").strip():
                    raise TranscriptionError("Transcription provider returned no speech.")
                logger.info(
                    "Audio transcription completed with provider=%s",
                    provider.name,
                )
                return result
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Audio transcription provider=%s failed with %s",
                    provider.name,
                    type(exc).__name__,
                )

    raise TranscriptionError(
        "Transcription failed for all configured providers."
    ) from last_error
