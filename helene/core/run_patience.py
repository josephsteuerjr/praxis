from __future__ import annotations

import time
from dataclasses import dataclass

import frame_language
import work_loop


ROAD_RETRY_LIMIT = 10
ROAD_WAIT_BASE_SECONDS = 15
ROAD_WAIT_CAP_SECONDS = 1800
MAX_TOKENS_RETRY_LIMIT = 10
MAX_TOKENS_CONTINUATION_CAP = 131072

_TRANSIENT_NAMES = frozenset({
    "APIConnectionError", "APITimeoutError", "TimeoutError", "ConnectionError",
    "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
    "RemoteProtocolError", "NetworkError", "ProxyError", "RateLimitError",
    "InternalServerError", "ServiceUnavailableError", "EmptyResponseError",
    "TornStreamError",
})
_PERMANENT_NAMES = frozenset({
    "AuthenticationError", "PermissionDeniedError", "NotFoundError",
    "BadRequestError", "UnprocessableEntityError",
})
_TRANSIENT_STATUSES = frozenset({408, 425, 429})


@dataclass(frozen=True)
class ModelFailure:
    disposition: str
    family: str
    error: str
    status_code: int = 0


def _status_code(error: BaseException) -> int:
    value = getattr(error, "status_code", 0)
    if not value:
        value = getattr(getattr(error, "response", None), "status_code", 0)
    if isinstance(value, bool):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def classify_model_error(error: BaseException) -> ModelFailure:
    name = type(error).__name__
    status = _status_code(error)
    if (getattr(error, 'generation_started', False) is True
            or getattr(error, '_primary_generation_started', False) is True):
        # A road-wait replays the original checkpoint, including its tools.
        # Do not turn evidence of generation back into a transport retry.
        disposition = 'unknown'
    elif status >= 500 or status in _TRANSIENT_STATUSES or name in _TRANSIENT_NAMES:
        disposition = "transient"
    elif name in _PERMANENT_NAMES or 400 <= status < 500:
        disposition = "permanent"
    else:
        disposition = "unknown"
    family = (f"http_{status}" if status else
              "empty_response" if name == "EmptyResponseError" else
              "torn_stream" if name == "TornStreamError" else
              "rate_limit" if status == 429 or name == "RateLimitError" else
              "connection")
    label = name + (f" HTTP {status}" if status else "")
    return ModelFailure(disposition=disposition, family=family, error=label, status_code=status)


def next_road_attempt(events) -> int:
    for row in reversed(list(events)):
        kind = row.get("kind")
        if kind == "model_output":
            break
        if kind != "status_changed" or row.get("to_status") != "paused":
            continue
        details = row.get("details") if isinstance(row.get("details"), dict) else {}
        wait = details.get("road_wait") if isinstance(details.get("road_wait"), dict) else {}
        if details.get(work_loop.PAUSE_KIND_KEY) == work_loop.PAUSE_ROAD_WAIT:
            return max(0, int(wait.get("attempt") or 0)) + 1
    return 1


def road_delay_seconds(attempt: int) -> int:
    number = max(1, int(attempt))
    return min(ROAD_WAIT_BASE_SECONDS * (2 ** (number - 1)), ROAD_WAIT_CAP_SECONDS)


def road_wait_state(error: BaseException, events, checkpoint: dict, *,
                    now: float | None = None) -> tuple[ModelFailure, int, dict]:
    failure = classify_model_error(error)
    attempt = next_road_attempt(events)
    moment = time.time() if now is None else float(now)
    delay = road_delay_seconds(attempt)
    details = {
        work_loop.PAUSE_KIND_KEY: work_loop.PAUSE_ROAD_WAIT,
        "road_wait": {
            "attempt": attempt,
            "limit": ROAD_RETRY_LIMIT,
            "not_before": work_loop.iso_utc(moment + delay),
            "delay_seconds": delay,
            "family": failure.family,
            "error": failure.error,
        },
        "checkpoint": dict(checkpoint or {}),
    }
    return failure, attempt, details


@frame_language.pinned
def wait_reason(failure: ModelFailure, details: dict) -> str:
    wait = details["road_wait"]
    return frame_language.text(
        "helper.run_patience.wait", p0=failure.error, p1=str(wait["attempt"]),
        p2=str(wait["limit"]), p3=str(wait["not_before"]))


@frame_language.pinned
def exhausted_reason(failure: ModelFailure) -> str:
    return frame_language.text(
        "helper.run_patience.exhausted", p0=str(ROAD_RETRY_LIMIT), p1=failure.error)


def next_truncation_attempt(events) -> int:
    count = 0
    for row in reversed(list(events)):
        kind = row.get("kind")
        if kind == "model_truncated":
            count += 1
        elif kind == "model_completed" and row.get("stop_reason") != "max_tokens":
            break
    return count + 1


def continuation_max_tokens(current: int) -> int:
    value = max(1, int(current))
    return min(MAX_TOKENS_CONTINUATION_CAP, max(value + 1, value * 2))


@frame_language.pinned
def truncation_exhausted_reason(attempt: int, text_chars: int) -> str:
    return frame_language.text(
        "helper.run_patience.max_tokens_exhausted",
        p0=str(attempt), p1=str(text_chars))
