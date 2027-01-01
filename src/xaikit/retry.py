"""Retry / timeout policy for XaiKit provider calls.

Lightweight (no tenacity dependency). Retries transient SDK / network failures;
does not retry validation or JSON-parse errors raised after a successful sample.
A call that may have reached the model is not sent again: xAI can bill a request
whose answer never arrived, so a second send could pay twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

_RETRYABLE_NAMES = frozenset(
    {
        "ConnectionError",
        "APIConnectionError",
        "ServiceUnavailable",
        "InternalServerError",
        "RateLimitError",
        "TooManyRequests",
    }
)

# The request never left, so sending it again cannot be billed twice.
_NOT_SENT_NAMES = frozenset({"ConnectError", "ConnectTimeout", "PoolTimeout"})
# The request may be running, or finished, on the server.
_MAYBE_BILLED_NAMES = frozenset(
    {
        "ReadTimeout",
        "WriteTimeout",
        "ReadError",
        "WriteError",
        "RemoteProtocolError",
        "APITimeoutError",
    }
)
_MAYBE_BILLED_MARKERS = ("timeout", "timed out", "deadline exceeded", "deadline_exceeded")
# The kit's REST chat errors read "xAI chat failed (<status>): <detail>".
_HTTP_STATUS = re.compile(r"xai chat failed \((\d{3})\)")
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503})
# The gRPC matches for those statuses.
_RETRYABLE_GRPC = frozenset({"RESOURCE_EXHAUSTED", "INTERNAL", "UNAVAILABLE"})
# gRPC also reports a connection lost after sending as UNAVAILABLE or INTERNAL.
_GRPC_LOST_MARKERS = (
    "stream removed",
    "socket closed",
    "connection reset",
    "broken pipe",
    "goaway",
    "rst_stream",
    "ping timeout",
    "keepalive",
)
_GRPC_NOT_SENT = ("failed to connect", "dns resolution failed")

# xai-sdk resends every UNAVAILABLE call up to five times on its own. Calls that
# can be billed are left to RetryPolicy; the rest keep the SDK's retry.
SDK_CHANNEL_OPTIONS: tuple[tuple[str, str], ...] = (
    (
        "grpc.service_config",
        json.dumps(
            {
                "methodConfig": [
                    {
                        "name": [
                            {"service": "xai_api.Chat"},
                            {"service": "xai_api.BatchMgmt", "method": "CreateBatch"},
                            {"service": "xai_api.BatchMgmt", "method": "AddBatchRequests"},
                        ]
                    },
                    {
                        "name": [{}],
                        "retryPolicy": {
                            "maxAttempts": 5,
                            "initialBackoff": "0.1s",
                            "maxBackoff": "1s",
                            "backoffMultiplier": 2,
                            "retryableStatusCodes": ["UNAVAILABLE"],
                        },
                    },
                ]
            }
        ),
    ),
)


def _grpc_code(exc: BaseException) -> str | None:
    """Status name of a gRPC error, or None for any other error."""
    code = getattr(exc, "code", None)
    if not callable(code):
        return None
    try:
        return getattr(code(), "name", None)
    except Exception:
        return None


def _grpc_lost_after_send(exc: BaseException) -> bool:
    """True when a gRPC error says the connection dropped mid-call."""
    details = getattr(exc, "details", None)
    if _grpc_code(exc) is None or not callable(details):
        return False
    text = str(details() or "").lower()
    if text.startswith(_GRPC_NOT_SENT):
        return False
    return any(m in text for m in _GRPC_LOST_MARKERS)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How many attempts and how long to wait between them."""

    max_attempts: int = 3
    backoff_seconds: float = 0.5
    backoff_multiplier: float = 2.0
    max_backoff_seconds: float = 8.0
    timeout_seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            object.__setattr__(self, "max_attempts", 1)


def default_retry_policy(
    *,
    max_attempts: int = 3,
    backoff_seconds: float = 0.5,
    backoff_multiplier: float = 2.0,
    max_backoff_seconds: float = 8.0,
    timeout_seconds: float = 0.0,
) -> RetryPolicy:
    """Build policy from kwargs only (no settings import)."""
    return RetryPolicy(
        max_attempts=max(1, int(max_attempts)),
        backoff_seconds=max(0.0, float(backoff_seconds)),
        backoff_multiplier=max(1.0, float(backoff_multiplier)),
        max_backoff_seconds=max(0.0, float(max_backoff_seconds)),
        timeout_seconds=max(0.0, float(timeout_seconds)),
    )


def is_retryable(exc: BaseException) -> bool:
    """True for transient failures that are safe to send again.

    False for ValueError/parse errors, a rejected request (4xx other than 429),
    and a timeout or dropped connection after the request was sent.
    """
    if isinstance(exc, (ValueError, TypeError, json.JSONDecodeError)):
        return False
    msg = str(exc).lower()
    status = _HTTP_STATUS.match(msg)
    if status:
        return int(status.group(1)) in _RETRYABLE_STATUS
    if msg.startswith("xai chat unauthorized"):
        return False
    # The kit wraps httpx errors in RuntimeError, so look at the cause too.
    link: BaseException | None = exc
    while link is not None:
        kind = type(link).__name__
        if kind in _NOT_SENT_NAMES:
            return True
        if isinstance(link, TimeoutError) or kind in _MAYBE_BILLED_NAMES:
            return False
        if _grpc_lost_after_send(link):
            return False
        link = link.__cause__
    # A definite status wins over timeout words in its text.
    if type(exc).__name__ in _RETRYABLE_NAMES or _grpc_code(exc) in _RETRYABLE_GRPC:
        return True
    if any(m in msg for m in _MAYBE_BILLED_MARKERS):
        return False
    name = type(exc).__name__
    transient_markers = (
        "connection",
        "temporarily",
        "unavailable",
        "rate limit",
        "too many requests",
        "503",
        "502",
        "429",
        "transient",
        "network",
    )
    if any(m in msg for m in transient_markers):
        return True
    if name == "RuntimeError" and "invalid json" not in msg and "not an object" not in msg:
        if "xai request failed" in msg or "mock provider" in msg or "network" in msg:
            return True
        if "json" not in msg and "schema" not in msg:
            return True
    return False


def call_with_retry(
    fn: Callable[[], T],
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
    is_retryable_fn: Callable[[BaseException], bool] = is_retryable,
    label: str = "xai",
) -> T:
    """Invoke *fn* with retries on transient failures."""
    pol = policy or default_retry_policy()
    started = time.monotonic()
    last_exc: BaseException | None = None
    delay = pol.backoff_seconds

    for attempt in range(1, pol.max_attempts + 1):
        if pol.timeout_seconds > 0:
            elapsed = time.monotonic() - started
            if elapsed >= pol.timeout_seconds:
                if last_exc is not None:
                    raise TimeoutError(
                        f"{label}: overall timeout {pol.timeout_seconds}s exceeded"
                    ) from last_exc
                raise TimeoutError(
                    f"{label}: overall timeout {pol.timeout_seconds}s exceeded"
                )
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            retryable = is_retryable_fn(exc)
            if not retryable or attempt >= pol.max_attempts:
                raise
            if pol.timeout_seconds > 0:
                remaining = pol.timeout_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError(
                        f"{label}: overall timeout {pol.timeout_seconds}s exceeded"
                    ) from exc
                sleep_for = min(delay, remaining, pol.max_backoff_seconds)
            else:
                sleep_for = min(delay, pol.max_backoff_seconds)
            logger.warning(
                "%s attempt %d/%d failed (%s); retry in %.2fs",
                label,
                attempt,
                pol.max_attempts,
                type(exc).__name__,
                sleep_for,
            )
            if sleep_for > 0:
                sleep(sleep_for)
            delay = min(delay * pol.backoff_multiplier, pol.max_backoff_seconds)

    assert last_exc is not None
    raise last_exc


async def async_call_with_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    is_retryable_fn: Callable[[BaseException], bool] = is_retryable,
    label: str = "xai",
) -> T:
    """Invoke async *fn* with retries on transient failures (``asyncio.sleep``)."""

    async def _default_sleep(seconds: float) -> None:
        await asyncio.sleep(seconds)

    sleeper = sleep if sleep is not None else _default_sleep
    pol = policy or default_retry_policy()
    started = time.monotonic()
    last_exc: BaseException | None = None
    delay = pol.backoff_seconds

    for attempt in range(1, pol.max_attempts + 1):
        if pol.timeout_seconds > 0:
            elapsed = time.monotonic() - started
            if elapsed >= pol.timeout_seconds:
                if last_exc is not None:
                    raise TimeoutError(
                        f"{label}: overall timeout {pol.timeout_seconds}s exceeded"
                    ) from last_exc
                raise TimeoutError(
                    f"{label}: overall timeout {pol.timeout_seconds}s exceeded"
                )
        try:
            return await fn()
        except Exception as exc:
            last_exc = exc
            retryable = is_retryable_fn(exc)
            if not retryable or attempt >= pol.max_attempts:
                raise
            if pol.timeout_seconds > 0:
                remaining = pol.timeout_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError(
                        f"{label}: overall timeout {pol.timeout_seconds}s exceeded"
                    ) from exc
                sleep_for = min(delay, remaining, pol.max_backoff_seconds)
            else:
                sleep_for = min(delay, pol.max_backoff_seconds)
            logger.warning(
                "%s attempt %d/%d failed (%s); retry in %.2fs",
                label,
                attempt,
                pol.max_attempts,
                type(exc).__name__,
                sleep_for,
            )
            if sleep_for > 0:
                await sleeper(sleep_for)
            delay = min(delay * pol.backoff_multiplier, pol.max_backoff_seconds)

    assert last_exc is not None
    raise last_exc
