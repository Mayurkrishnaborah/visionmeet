import abc
import json
import logging
import os
import re
import time
from typing import Any, Dict, Optional

import httpx
from pydantic import ValidationError

from app.config import settings
from app.local_resources import LOCAL_MODEL_SEMAPHORE
from app.retries import call_with_retries, provider_error_status
from app.schemas import ExtractionResult

logger = logging.getLogger(__name__)
EXTRACTION_SYSTEM_PROMPT = """You are a strict, objective meeting-intelligence analyst.
Extract a concise meeting summary, important discussion points, decisions, and actionable tasks.

Guidelines:
1. Every task must be concrete and actionable.
2. Assigner is the speaker giving or requesting the task.
3. Assignee is the person or role addressed to do the task.
4. Always provide the exact or closest quote as evidence_quote.
5. Provide the exact timestamp if available in the transcript (e.g. 00:12:40).
6. Set confidence score between 0.0 and 1.0. If ambiguous, set lower confidence (< 0.7).
7. If a verbal deadline was mentioned, copy its exact wording into deadline_suggestion. Never add a date or time that is not spoken.
8. Do not invent tasks that were not discussed.
9. Return null for assigner, assignee, deadline, or timestamp when the transcript does not support a clear value.
10. Do not infer participant identities or convert relative deadlines into calendar dates.
11. Include only decisions and discussion points directly supported by the transcript.
12. Return pure JSON without markdown code fences or conversational text.
"""

EXTRACTION_USER_PROMPT_TEMPLATE = """Analyze the following meeting transcript and return a JSON object with this exact structure:
{{
  "summary": "Concise overview of the meeting",
  "key_points": ["Important discussion point"],
  "decisions": ["Key decision 1", "Key decision 2"],
  "tasks": [
    {{
      "description": "Clear actionable task description",
      "assigner": "Person who assigned the task or null",
      "assignee": "Person tasked with doing it or null",
      "evidence_quote": "Direct quote from transcript",
      "evidence_timestamp": "MM:SS or HH:MM:SS timestamp from transcript",
      "confidence": 0.95,
      "deadline_suggestion": "by Friday or null"
    }}
  ]
}}

TRANSCRIPT:
{transcript}
"""


class LLMClient(abc.ABC):
    """Abstract interface for LLM providers."""

    @abc.abstractmethod
    def generate_json(
        self, prompt: str, system_instruction: Optional[str] = None
    ) -> Dict[str, Any]:
        """Generate a response from the LLM parsed as a dictionary."""
        pass


class GeminiClient(LLMClient):
    """Gemini API implementation of LLMClient."""

    name = "gemini"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = next(
            (
                candidate.strip()
                for candidate in (
                    api_key,
                    os.environ.get("GEMINI_API_KEY"),
                    settings.gemini_api_key,
                )
                if candidate and candidate.strip()
            ),
            "",
        )
        self._client = None

    def _get_client(self):
        if self._client is not None:
            return self._client

        if not self.api_key:
            raise ValueError(
                "GEMINI_API_KEY is not configured in the environment."
            )

        from google import genai
        from google.genai import types

        self._client = genai.Client(
            api_key=self.api_key,
            http_options=types.HttpOptions(
                timeout=settings.gemini_request_timeout_seconds * 1000
            ),
        )
        return self._client

    def generate_json(
        self, prompt: str, system_instruction: Optional[str] = None
    ) -> Dict[str, Any]:
        """Call Gemini and parse JSON output."""
        full_prompt = prompt
        if system_instruction:
            full_prompt = f"{system_instruction}\n\n{prompt}"

        from google.genai import types

        client = self._get_client()
        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=full_prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            ),
        )
        text = (response.text or "").strip()
        if not text:
            raise ValueError("Gemini returned an empty extraction response.")

        # Clean markdown fences if present
        if text.startswith("```json"):
            text = text[7:]
        elif text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

        return json.loads(text)


class OllamaUnavailableError(RuntimeError):
    """Raised when the configured local Ollama service cannot be used."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class MeetingAnalysisError(RuntimeError):
    """Raised when every configured meeting-analysis provider fails."""


class OllamaClient(LLMClient):
    """Local Ollama implementation using the same structured result schema."""

    name = "ollama"

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
    ):
        self.base_url = (base_url or settings.ollama_base_url).rstrip("/")
        self.model = model or settings.ollama_model

    def generate_json(
        self, prompt: str, system_instruction: Optional[str] = None
    ) -> Dict[str, Any]:
        payload = {
            "model": self.model,
            "stream": False,
            "keep_alive": "5m",
            "format": ExtractionResult.model_json_schema(),
            "options": {
                "temperature": 0.1,
                "num_ctx": settings.ollama_num_ctx,
                "num_predict": 2048,
            },
            "messages": [
                {
                    "role": "system",
                    "content": system_instruction or EXTRACTION_SYSTEM_PROMPT,
                },
                {"role": "user", "content": prompt},
            ],
        }

        def send_request():
            try:
                with LOCAL_MODEL_SEMAPHORE:
                    result = httpx.post(
                        f"{self.base_url}/api/chat",
                        json=payload,
                        timeout=httpx.Timeout(
                            settings.ollama_timeout_seconds,
                            connect=5.0,
                        ),
                    )
            except httpx.ConnectError as exc:
                raise OllamaUnavailableError(
                    "Ollama is not reachable at OLLAMA_BASE_URL. Start Ollama and "
                    f"make sure model '{self.model}' is installed.",
                    status_code=503,
                ) from exc
            except httpx.TimeoutException as exc:
                raise OllamaUnavailableError(
                    f"Ollama did not finish within {settings.ollama_timeout_seconds} "
                    "seconds. The transcript is saved and can be re-analyzed.",
                    status_code=504,
                ) from exc

            if result.status_code == 404:
                raise OllamaUnavailableError(
                    f"Ollama model '{self.model}' is unavailable. Run "
                    f"`ollama pull {self.model}` and retry."
                )
            if result.status_code in {408, 429, 500, 502, 503, 504}:
                raise OllamaUnavailableError(
                    f"Ollama is temporarily unavailable (HTTP {result.status_code}).",
                    status_code=result.status_code,
                )
            return result

        response = call_with_retries(
            operation=send_request,
            attempts=settings.ollama_retry_attempts,
            delay_seconds=settings.provider_retry_base_delay_seconds,
            sleep=time.sleep,
        )
        try:
            response.raise_for_status()
            response_data = response.json()
            content = response_data["message"]["content"]
        except httpx.HTTPStatusError as exc:
            raise OllamaUnavailableError(
                f"Ollama returned HTTP {response.status_code}."
            ) from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(
                "Ollama returned an invalid structured response."
            ) from exc

        if not isinstance(content, str) or not content.strip():
            raise ValueError("Ollama returned an empty analysis response.")
        return json.loads(content)


class MockLLMClient(LLMClient):
    """Deterministic mock client for offline development and testing."""

    name = "mock"

    def __init__(self, stub_response: Optional[Dict[str, Any]] = None):
        self.stub_response = stub_response or {
            "summary": "Team sync discussing Q3 roadmap and infrastructure deployment.",
            "key_points": ["The team reviewed the Q3 roadmap."],
            "decisions": [
                "Approved backend tech stack: FastAPI and SQLite.",
                "Agreed to finish Milestone 1 before moving to frontend.",
            ],
            "tasks": [
                {
                    "description": "Review the design guide and tokens",
                    "assigner": "Lead",
                    "assignee": "Alex",
                    "evidence_quote": "Alex, please review the design guide by tomorrow morning.",
                    "evidence_timestamp": "00:01:15",
                    "confidence": 0.95,
                    "deadline_suggestion": "tomorrow morning",
                },
                {
                    "description": "Deploy backend staging services",
                    "assigner": "Alex",
                    "assignee": "Sam",
                    "evidence_quote": "Sam, can you take care of the staging deployment by Friday?",
                    "evidence_timestamp": "00:04:30",
                    "confidence": 0.9,
                    "deadline_suggestion": "by Friday",
                },
            ],
        }

    def generate_json(
        self, prompt: str, system_instruction: Optional[str] = None
    ) -> Dict[str, Any]:
        return self.stub_response


def get_default_llm_client() -> LLMClient:
    """Return the first configured real analysis provider."""
    return get_analysis_clients()[0]


def get_analysis_clients() -> list[LLMClient]:
    """Build the configured provider chain, skipping Gemini when no key exists."""
    api_key = next(
        (
            candidate.strip()
            for candidate in (
                os.environ.get("GEMINI_API_KEY"),
                settings.gemini_api_key,
            )
            if candidate and candidate.strip()
        ),
        "",
    )
    has_api_key = bool(api_key and api_key.lower() not in {
        "your-gemini-api-key",
        "replace-me",
        "placeholder",
    })
    providers: list[LLMClient] = []
    provider_names = [
        settings.analysis_primary_provider.strip().lower(),
        settings.analysis_fallback_provider.strip().lower(),
    ]
    for provider_name in dict.fromkeys(name for name in provider_names if name):
        if provider_name == "gemini":
            if has_api_key:
                providers.append(GeminiClient(api_key=api_key))
        elif provider_name == "ollama":
            providers.append(OllamaClient())
        else:
            raise RuntimeError(
                f"Unsupported meeting analysis provider: {provider_name}"
            )
    if not providers:
        raise RuntimeError(
            "No meeting analysis provider is configured. Configure Gemini or "
            "start Ollama with the selected model."
        )
    return providers


def _split_transcript(transcript: str, max_chars: int) -> list[str]:
    """Split long local-model inputs at line/word boundaries without dropping text."""
    if max_chars < 1:
        raise ValueError("OLLAMA_MAX_TRANSCRIPT_CHARS must be a positive integer.")
    if len(transcript) <= max_chars:
        return [transcript]

    chunks: list[str] = []
    current: list[str] = []
    current_length = 0

    for source_line in transcript.splitlines():
        line_parts = [source_line]
        if len(source_line) > max_chars:
            line_parts = []
            remainder = source_line
            while len(remainder) > max_chars:
                split_at = remainder.rfind(" ", 0, max_chars + 1)
                if split_at <= 0:
                    split_at = max_chars
                line_parts.append(remainder[:split_at])
                remainder = remainder[split_at:].lstrip()
            if remainder:
                line_parts.append(remainder)

        for line in line_parts:
            additional_length = len(line) + (1 if current else 0)
            if current and current_length + additional_length > max_chars:
                chunks.append("\n".join(current))
                current = []
                current_length = 0
                additional_length = len(line)
            current.append(line)
            current_length += additional_length

    if current:
        chunks.append("\n".join(current))
    return chunks


def _merge_chunk_results(results: list[ExtractionResult]) -> ExtractionResult:
    """Combine chunk analyses while dropping repeated points/tasks from overlaps."""
    summary = " ".join(result.summary.strip() for result in results if result.summary)

    def unique_strings(values: list[str]) -> list[str]:
        seen: set[str] = set()
        unique: list[str] = []
        for value in values:
            key = " ".join(value.casefold().split())
            if key and key not in seen:
                seen.add(key)
                unique.append(value)
        return unique

    decisions = unique_strings(
        [decision for result in results for decision in result.decisions]
    )
    key_points = unique_strings(
        [point for result in results for point in result.key_points]
    )
    tasks = []
    seen_tasks: set[tuple[str, str]] = set()
    for result in results:
        for task in result.tasks:
            description_key = " ".join(task.description.casefold().split())
            quote_key = " ".join((task.evidence_quote or "").casefold().split())
            key = (description_key, quote_key)
            if key in seen_tasks:
                continue
            seen_tasks.add(key)
            tasks.append(task)

    return ExtractionResult(
        summary=summary,
        key_points=key_points,
        decisions=decisions,
        tasks=tasks,
    )


def _normalize_evidence_text(text: str) -> str:
    return " ".join(text.casefold().split())


def _contains_supported_phrase(phrase: str, normalized_transcript: str) -> bool:
    pattern = rf"(?<!\w){re.escape(_normalize_evidence_text(phrase))}(?!\w)"
    return re.search(pattern, normalized_transcript) is not None


def _clear_unsupported_task_details(
    result: ExtractionResult, transcript: str
) -> ExtractionResult:
    """Prevent unsupported identities, deadlines, and quotes reaching the database."""
    normalized_transcript = _normalize_evidence_text(transcript)
    for task in result.tasks:
        unsupported_detail = False
        if (
            task.assignee
            and not _contains_supported_phrase(task.assignee, normalized_transcript)
        ):
            task.assignee = None
            unsupported_detail = True
        if (
            task.assigner
            and not _contains_supported_phrase(task.assigner, normalized_transcript)
        ):
            task.assigner = None
            unsupported_detail = True
        if (
            task.deadline_suggestion
            and not _contains_supported_phrase(
                task.deadline_suggestion, normalized_transcript
            )
        ):
            task.deadline_suggestion = None
            unsupported_detail = True
        if (
            task.evidence_quote
            and _normalize_evidence_text(task.evidence_quote)
            not in normalized_transcript
        ):
            task.evidence_quote = None
            unsupported_detail = True
        if unsupported_detail:
            task.confidence = min(task.confidence, 0.6)
    return result


def _extract_with_provider(
    transcript: str, client: LLMClient
) -> ExtractionResult:
    chunks = (
        _split_transcript(transcript, settings.ollama_max_transcript_chars)
        if getattr(client, "name", "") == "ollama"
        else [transcript]
    )
    results: list[ExtractionResult] = []

    for chunk in chunks:
        prompt = EXTRACTION_USER_PROMPT_TEMPLATE.format(transcript=chunk)
        last_error: Optional[Exception] = None
        for validation_attempt in range(2):
            try:
                operation = lambda: client.generate_json(
                    prompt=prompt,
                    system_instruction=EXTRACTION_SYSTEM_PROMPT,
                )
                if getattr(client, "name", "") == "gemini":
                    raw_data = call_with_retries(
                        operation=operation,
                        attempts=settings.gemini_retry_attempts,
                        delay_seconds=settings.provider_retry_base_delay_seconds,
                        sleep=time.sleep,
                    )
                else:
                    raw_data = operation()
                results.append(ExtractionResult.model_validate(raw_data))
                break
            except (json.JSONDecodeError, ValidationError) as err:
                last_error = err
                logger.warning(
                    "Task extraction response validation failed provider=%s attempt=%s",
                    getattr(client, "name", type(client).__name__),
                    validation_attempt + 1,
                )
                if validation_attempt == 0:
                    prompt = (
                        f"{prompt}\n\nIMPORTANT: Return valid JSON matching the "
                        "specified schema. Use null when the transcript is insufficient."
                    )
            except Exception:
                raise
        else:
            raise RuntimeError(
                "Analysis provider returned invalid structured data."
            ) from last_error

    return _merge_chunk_results(results) if len(results) > 1 else results[0]


def extract_tasks(
    transcript: str, client: Optional[LLMClient] = None
) -> ExtractionResult:
    """Analyze the transcript with the configured provider chain."""
    if not transcript.strip():
        raise ValueError("Cannot analyze an empty transcript.")
    clients = [client] if client is not None else get_analysis_clients()
    last_error: Optional[Exception] = None
    for provider in clients:
        try:
            result = _extract_with_provider(transcript, provider)
            result = _clear_unsupported_task_details(result, transcript)
            logger.info(
                "Meeting analysis completed with provider=%s",
                getattr(provider, "name", type(provider).__name__),
            )
            return result
        except Exception as err:
            last_error = err
            logger.warning(
                "Meeting analysis provider=%s failed error=%s provider_status=%s",
                getattr(provider, "name", type(provider).__name__),
                type(err).__name__,
                provider_error_status(err),
            )
    if isinstance(last_error, OllamaUnavailableError):
        message = str(last_error)
    elif provider_error_status(last_error) is not None:
        message = (
            "Meeting analysis providers are unavailable. The transcript is saved; "
            "retry analysis when a provider is available."
        )
    else:
        message = (
            "Meeting analysis failed for all configured providers. The transcript "
            "is saved and can be re-analyzed."
        )
    raise MeetingAnalysisError(message) from last_error
