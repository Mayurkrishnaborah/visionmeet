import wave

import pytest

from app.config import settings
from app.transcription import (
    GeminiTranscriptionProvider,
    TranscriptionError,
    transcribe_audio,
)


def _write_wav(path) -> None:
    with wave.open(str(path), "wb") as audio_file:
        audio_file.setnchannels(1)
        audio_file.setsampwidth(2)
        audio_file.setframerate(16000)
        audio_file.writeframes(b"\x00\x00" * 16000)


class FakeProvider:
    def __init__(self, name, result=None, error=None):
        self.name = name
        self.result = result
        self.error = error
        self.calls = 0

    def transcribe(self, audio_path):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result


def test_transcription_uses_local_fallback_after_primary_failure(tmp_path) -> None:
    audio_path = tmp_path / "meeting.wav"
    _write_wav(audio_path)
    primary = FakeProvider("gemini", error=RuntimeError("provider unavailable"))
    fallback = FakeProvider(
        "faster-whisper",
        result={
            "text": "[00:01] Hello",
            "raw_text": "Hello",
            "segments": [{"start": 1.0, "end": 2.0, "text": "Hello"}],
            "language": "en",
            "duration": 2.0,
        },
    )

    result = transcribe_audio(str(audio_path), providers=[primary, fallback])

    assert primary.calls == 1
    assert fallback.calls == 1
    assert result["text"] == "[00:01] Hello"


def test_transcription_raises_instead_of_returning_fabricated_text(tmp_path) -> None:
    audio_path = tmp_path / "meeting.wav"
    _write_wav(audio_path)
    providers = [
        FakeProvider("gemini", error=RuntimeError("provider unavailable")),
        FakeProvider("faster-whisper", error=RuntimeError("decoder unavailable")),
    ]

    with pytest.raises(TranscriptionError):
        transcribe_audio(str(audio_path), providers=providers)


def test_transcription_rejects_unreadable_audio(tmp_path) -> None:
    audio_path = tmp_path / "broken.wav"
    audio_path.write_bytes(b"not an audio recording")

    with pytest.raises(ValueError, match="readable audio"):
        transcribe_audio(str(audio_path), providers=[])


def test_transcription_rejects_empty_audio(tmp_path) -> None:
    audio_path = tmp_path / "empty.wav"
    audio_path.write_bytes(b"")

    with pytest.raises(TranscriptionError, match="empty"):
        transcribe_audio(str(audio_path), providers=[])


def test_gemini_provider_sends_audio_with_timeout(
    tmp_path, monkeypatch
) -> None:
    from google import genai

    audio_path = tmp_path / "meeting.wav"
    _write_wav(audio_path)
    monkeypatch.setattr(settings, "gemini_api_key", "test-api-key")
    monkeypatch.setattr(settings, "gemini_retry_attempts", 1)

    class FakeFiles:
        def __init__(self):
            self.deleted = []

        def upload(self, *, file, config):
            assert file == str(audio_path)
            assert config.mime_type == "audio/wav"
            return type(
                "UploadedFile",
                (),
                {
                    "name": "files/test-audio",
                    "uri": "https://example.invalid/audio",
                },
            )()

        def delete(self, *, name):
            self.deleted.append(name)

    class FakeInteractions:
        def create(self, *, model, input):
            assert model == settings.gemini_transcription_model
            assert input == [
                {
                    "type": "audio",
                    "uri": "https://example.invalid/audio",
                    "mime_type": "audio/wav",
                }
            ]
            return type(
                "Response", (), {"output_text": "[00:02] Test transcript"}
            )()

    class FakeClient:
        def __init__(self):
            self.files = FakeFiles()
            self.interactions = FakeInteractions()

    fake_instance = None

    def fake_client(*, api_key, http_options):
        nonlocal fake_instance
        assert api_key == "test-api-key"
        assert http_options.timeout == settings.gemini_request_timeout_seconds * 1000
        assert http_options.api_version == "v1beta"
        fake_instance = FakeClient()
        return fake_instance

    monkeypatch.setattr(genai, "Client", fake_client)

    result = GeminiTranscriptionProvider().transcribe(audio_path)

    assert result["text"] == "[00:02] Test transcript"
    assert result["segments"][0]["start"] == 2.0
    assert fake_instance.files.deleted == ["files/test-audio"]


@pytest.mark.parametrize("status_code", [429, 503])
def test_gemini_transcription_retries_rate_limit_and_server_error(
    tmp_path, monkeypatch, status_code
) -> None:
    from google import genai

    audio_path = tmp_path / "meeting.wav"
    _write_wav(audio_path)
    monkeypatch.setattr(settings, "gemini_api_key", "test-api-key")
    monkeypatch.setattr(settings, "gemini_retry_attempts", 2)
    delays = []
    monkeypatch.setattr("app.transcription.time.sleep", delays.append)

    class ApiFailure(Exception):
        code = status_code

    class Files:
        def upload(self, **_kwargs):
            return type(
                "UploadedFile",
                (),
                {"name": "files/test-audio", "uri": "https://example.invalid/audio"},
            )()

        def delete(self, **_kwargs):
            return None

    class Interactions:
        calls = 0

        def create(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ApiFailure()
            return type("Response", (), {"output_text": "Recovered transcript"})()

    class FakeClient:
        def __init__(self):
            self.files = Files()
            self.interactions = Interactions()

    fake_client = FakeClient()
    monkeypatch.setattr(genai, "Client", lambda **_kwargs: fake_client)

    result = GeminiTranscriptionProvider().transcribe(audio_path)

    assert result["raw_text"] == "Recovered transcript"
    assert fake_client.interactions.calls == 2
    assert delays == [settings.provider_retry_base_delay_seconds]


def test_default_provider_configuration_is_explicit() -> None:
    assert settings.transcription_provider
    assert settings.transcription_fallback_provider == "faster-whisper"
