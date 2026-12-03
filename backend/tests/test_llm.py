import httpx
import pytest

from app.config import settings
from app.llm import (
    GeminiClient,
    LLMClient,
    MeetingAnalysisError,
    MockLLMClient,
    OllamaClient,
    _split_transcript,
    extract_tasks,
    get_default_llm_client,
)
from app.retries import call_with_retries, is_retryable_provider_error
from app.schemas import ExtractionResult


class TestLLMExtraction:
    """Tests for LLMClient and extract_tasks functionality."""

    def test_mock_client_extraction(self) -> None:
        client = MockLLMClient()
        transcript = "[00:01:00] Alice will check the deployment pipeline."
        result = extract_tasks(transcript, client=client)

        assert isinstance(result, ExtractionResult)
        assert len(result.tasks) >= 1
        assert result.tasks[0].description
        assert result.summary

    def test_extraction_retry_on_initial_failure(self) -> None:
        class FlakyClient(LLMClient):
            name = "gemini"
            attempts = 0

            def generate_json(self, prompt: str, system_instruction=None):
                self.attempts += 1
                if self.attempts == 1:
                    # Return invalid structure
                    return {"invalid": "data"}
                # Second attempt succeeds
                return {
                    "summary": "Recovered summary",
                    "decisions": [],
                    "tasks": [
                        {
                            "description": "Recovered task",
                            "confidence": 0.9,
                        }
                    ],
                }

        flaky = FlakyClient()
        result = extract_tasks("Dummy transcript", client=flaky)
        assert flaky.attempts == 2
        assert result.summary == "Recovered summary"
        assert len(result.tasks) == 1

    def test_extraction_raises_after_two_failures(self) -> None:
        class FailingClient(LLMClient):
            def generate_json(self, prompt: str, system_instruction=None):
                raise ValueError("Permanent LLM error")

        with pytest.raises(RuntimeError):
            extract_tasks("Dummy transcript", client=FailingClient())

    def test_missing_api_key_selects_local_analysis_provider(
        self, monkeypatch
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setattr(settings, "gemini_api_key", "")
        monkeypatch.setattr(settings, "analysis_primary_provider", "gemini")
        monkeypatch.setattr(settings, "analysis_fallback_provider", "ollama")

        assert isinstance(get_default_llm_client(), OllamaClient)

    def test_provider_retries_transient_errors_with_backoff(self) -> None:
        class ResourceExhausted(Exception):
            pass

        calls = 0
        delays = []

        def request():
            nonlocal calls
            calls += 1
            if calls < 3:
                raise ResourceExhausted()
            return "ok"

        result = call_with_retries(
            request,
            attempts=3,
            delay_seconds=0.25,
            sleep=delays.append,
        )

        assert result == "ok"
        assert calls == 3
        assert delays == [0.25, 0.5]

    @pytest.mark.parametrize("status_code", [429, 503])
    def test_provider_retries_rate_limit_and_server_unavailable(
        self, status_code
    ) -> None:
        class ApiFailure(Exception):
            code = status_code

        assert is_retryable_provider_error(ApiFailure())

    def test_extraction_retries_503_before_returning_failure(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(settings, "gemini_retry_attempts", 5)
        delays = []
        monkeypatch.setattr("app.llm.time.sleep", delays.append)

        class ServiceUnavailable(Exception):
            code = 503

        class FlakyClient(LLMClient):
            name = "gemini"
            attempts = 0

            def generate_json(self, prompt: str, system_instruction=None):
                self.attempts += 1
                if self.attempts < 5:
                    raise ServiceUnavailable()
                return {"summary": "Recovered", "decisions": [], "tasks": []}

        client = FlakyClient()

        result = extract_tasks("Transcript", client=client)

        assert result.summary == "Recovered"
        assert client.attempts == 5
        assert delays == [1, 2, 4, 8]

    def test_gemini_failure_falls_back_to_ollama(self, monkeypatch) -> None:
        monkeypatch.setattr(settings, "gemini_retry_attempts", 1)

        class ServiceUnavailable(Exception):
            code = 503

        class FailedGemini(LLMClient):
            name = "gemini"

            def generate_json(self, prompt: str, system_instruction=None):
                raise ServiceUnavailable()

        class LocalOllama(LLMClient):
            name = "ollama"

            def generate_json(self, prompt: str, system_instruction=None):
                return {
                    "summary": "Recovered locally",
                    "key_points": ["Local fallback worked"],
                    "decisions": [],
                    "tasks": [],
                }

        monkeypatch.setattr(
            "app.llm.get_analysis_clients",
            lambda: [FailedGemini(), LocalOllama()],
        )

        result = extract_tasks("Transcript")

        assert result.summary == "Recovered locally"
        assert result.key_points == ["Local fallback worked"]

    def test_gemini_client_parses_structured_response(self, monkeypatch) -> None:
        from google import genai

        class FakeModels:
            def generate_content(self, *, model, contents, config):
                assert model == settings.gemini_model
                assert "Transcript" in contents
                assert config.response_mime_type == "application/json"
                return type(
                    "Response",
                    (),
                    {
                        "text": (
                            '{"summary":"Gemini summary","key_points":[],'
                            '"decisions":[],"tasks":[]}'
                        )
                    },
                )()

        class FakeClient:
            def __init__(self):
                self.models = FakeModels()

        monkeypatch.setattr(genai, "Client", lambda **_: FakeClient())
        response = GeminiClient(api_key="test-key").generate_json("Transcript")

        assert response["summary"] == "Gemini summary"

    def test_ollama_uses_schema_constrained_chat_request(self, monkeypatch) -> None:
        request = {}

        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "message": {
                        "content": '{"summary":"Local","key_points":[],"decisions":[],"tasks":[]}'
                    }
                }

        def fake_post(url, *, json, timeout):
            request.update({"url": url, "payload": json, "timeout": timeout})
            return Response()

        monkeypatch.setattr("app.llm.httpx.post", fake_post)
        client = OllamaClient(base_url="http://localhost:11434", model="qwen2.5:3b")

        result = client.generate_json("Analyze this.", "Use the schema.")

        assert result["summary"] == "Local"
        assert request["url"] == "http://localhost:11434/api/chat"
        assert request["payload"]["stream"] is False
        assert request["payload"]["format"]["properties"]["key_points"]
        assert request["payload"]["messages"][0]["content"] == "Use the schema."

    def test_ollama_retries_temporary_server_error(self, monkeypatch) -> None:
        monkeypatch.setattr(settings, "ollama_retry_attempts", 2)
        delays = []
        monkeypatch.setattr("app.llm.time.sleep", delays.append)
        calls = 0

        class Response:
            def __init__(self, status_code):
                self.status_code = status_code

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        "server error",
                        request=httpx.Request("POST", "http://localhost:11434/api/chat"),
                        response=httpx.Response(self.status_code),
                    )

            def json(self):
                return {
                    "message": {
                        "content": '{"summary":"Recovered","key_points":[],"decisions":[],"tasks":[]}'
                    }
                }

        def fake_post(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            return Response(503 if calls == 1 else 200)

        monkeypatch.setattr("app.llm.httpx.post", fake_post)
        result = OllamaClient().generate_json("Transcript")

        assert result["summary"] == "Recovered"
        assert calls == 2
        assert delays == [settings.provider_retry_base_delay_seconds]

    def test_ollama_connection_failure_has_actionable_error(self, monkeypatch) -> None:
        def fail_to_connect(*_args, **_kwargs):
            raise httpx.ConnectError("connection refused")

        monkeypatch.setattr("app.llm.httpx.post", fail_to_connect)
        monkeypatch.setattr(settings, "ollama_retry_attempts", 1)

        with pytest.raises(MeetingAnalysisError, match="Ollama is not reachable"):
            extract_tasks("Transcript", client=OllamaClient())

    def test_ollama_missing_model_has_pull_instructions(self, monkeypatch) -> None:
        class Response:
            status_code = 404

        monkeypatch.setattr("app.llm.httpx.post", lambda *_args, **_kwargs: Response())
        monkeypatch.setattr(settings, "ollama_retry_attempts", 1)

        with pytest.raises(MeetingAnalysisError, match="ollama pull qwen2.5:3b"):
            extract_tasks("Transcript", client=OllamaClient())

    @pytest.mark.parametrize(
        "invalid_content",
        [
            "not JSON",
            '{"tasks":[]}',
        ],
    )
    def test_ollama_invalid_or_incomplete_output_is_rejected(
        self, monkeypatch, invalid_content
    ) -> None:
        calls = 0

        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"message": {"content": invalid_content}}

        def fake_post(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            return Response()

        monkeypatch.setattr("app.llm.httpx.post", fake_post)
        monkeypatch.setattr(
            "app.llm.get_analysis_clients",
            lambda: [OllamaClient()],
        )

        with pytest.raises(MeetingAnalysisError):
            extract_tasks("Transcript")

        assert calls == 2

    def test_long_transcript_chunking_preserves_all_words(self) -> None:
        transcript = (
            "[00:01] This is a long recording line with additional words.\n"
            "[00:15] The second section includes a decision and a task.\n"
            "[00:30] The final section contains the deadline by Friday."
        )

        chunks = _split_transcript(transcript, max_chars=35)

        assert len(chunks) > 1
        assert " ".join("\n".join(chunks).split()) == " ".join(transcript.split())

    def test_unassigned_task_and_deadline_remain_null(self) -> None:
        client = MockLLMClient(
            {
                "summary": "A discussion with no clear assignments.",
                "key_points": [],
                "decisions": [],
                "tasks": [
                    {
                        "description": "Review the proposal",
                        "evidence_quote": "We should review the proposal.",
                    }
                ],
            }
        )

        task = extract_tasks("We should review the proposal.", client=client).tasks[0]

        assert task.assignee is None
        assert task.assigner is None
        assert task.deadline_suggestion is None

    def test_unsupported_assignee_deadline_and_quote_are_removed(self) -> None:
        client = MockLLMClient(
            {
                "summary": "A task was discussed.",
                "key_points": [],
                "decisions": [],
                "tasks": [
                    {
                        "description": "Send the notes",
                        "assigner": "Morgan",
                        "assignee": "Taylor",
                        "evidence_quote": "Taylor, send the notes by Friday.",
                        "deadline_suggestion": "by Friday",
                        "confidence": 0.95,
                    }
                ],
            }
        )

        task = extract_tasks(
            "We need to send the notes.", client=client
        ).tasks[0]

        assert task.assigner is None
        assert task.assignee is None
        assert task.evidence_quote is None
        assert task.deadline_suggestion is None
        assert task.confidence == 0.6

    def test_provider_does_not_retry_invalid_requests(self) -> None:
        calls = 0

        def request():
            nonlocal calls
            calls += 1
            raise ValueError("invalid request")

        with pytest.raises(ValueError):
            call_with_retries(
                request,
                attempts=3,
                delay_seconds=0,
                sleep=lambda _: None,
            )
        assert calls == 1
