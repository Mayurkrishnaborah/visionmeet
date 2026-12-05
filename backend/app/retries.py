from typing import Callable, Optional, TypeVar

T = TypeVar("T")

RETRYABLE_ERROR_NAMES = {
    "deadlineexceeded",
    "gatewaytimeout",
    "internalservererror",
    "resourceexhausted",
    "serviceunavailable",
    "toomanyrequests",
}
RETRYABLE_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}


def is_retryable_provider_error(error: Exception) -> bool:
    """Classify transient provider failures without retrying invalid requests."""
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True

    if type(error).__name__.replace("_", "").lower() in RETRYABLE_ERROR_NAMES:
        return True

    status_code = provider_error_status(error)
    if status_code in RETRYABLE_HTTP_STATUSES:
        return True

    code = getattr(error, "code", None)
    if callable(code):
        try:
            code = code()
        except Exception:
            return False
    return str(code).upper() in {
        "UNAVAILABLE",
        "DEADLINE_EXCEEDED",
        "RESOURCE_EXHAUSTED",
        "INTERNAL",
    }


def provider_error_status(error: Exception) -> Optional[int]:
    """Return an HTTP status code when the provider SDK exposes one."""
    for candidate in (
        getattr(error, "status_code", None),
        getattr(getattr(error, "response", None), "status_code", None),
        getattr(error, "code", None),
    ):
        if callable(candidate):
            continue
        try:
            return int(candidate)
        except (TypeError, ValueError):
            continue

    return None


def call_with_retries(
    operation: Callable[[], T],
    attempts: int,
    delay_seconds: float,
    sleep: Callable[[float], None],
) -> T:
    """Run a provider request with capped exponential backoff."""
    total_attempts = max(1, attempts)
    for attempt in range(total_attempts):
        try:
            return operation()
        except Exception as exc:
            if (
                attempt + 1 >= total_attempts
                or not is_retryable_provider_error(exc)
            ):
                raise
            sleep(delay_seconds * (2**attempt))

    raise RuntimeError("Retry loop exited without a provider response.")
