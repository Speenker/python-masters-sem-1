"""Политика повторов и безопасная диагностика для анализа."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import random
import re
from dataclasses import dataclass
from enum import StrEnum
from time import perf_counter
from typing import Awaitable, Callable, TypeVar, cast
from uuid import uuid4

T = TypeVar("T")
Sleep = Callable[[float], Awaitable[None]]
RandomValue = Callable[[], float]


class FailureKind(StrEnum):
    PERMANENT = "permanent"
    TRANSIENT = "transient"


class AnalysisExecutionError(Exception):
    """Безопасная ошибка адаптера с явной политикой повтора."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        kind: FailureKind,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.failure_kind = kind
        self.retryable = kind is FailureKind.TRANSIENT


class PermanentAnalysisError(AnalysisExecutionError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(error_code, message, kind=FailureKind.PERMANENT)


class TransientAnalysisError(AnalysisExecutionError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(error_code, message, kind=FailureKind.TRANSIENT)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_seconds: float = 0.1
    max_delay_seconds: float = 2.0
    jitter_fraction: float = 0.2
    random_value: RandomValue = random.random

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts должен быть не меньше 1.")
        for name, value in (
            ("base_delay_seconds", self.base_delay_seconds),
            ("max_delay_seconds", self.max_delay_seconds),
            ("jitter_fraction", self.jitter_fraction),
        ):
            if not math.isfinite(value):
                raise ValueError(f"{name} должен быть конечным числом.")
        if self.base_delay_seconds < 0:
            raise ValueError("base_delay_seconds не может быть отрицательным.")
        if self.max_delay_seconds < 0:
            raise ValueError("max_delay_seconds не может быть отрицательным.")
        if not 0 <= self.jitter_fraction <= 1:
            raise ValueError("jitter_fraction должен быть между 0 и 1.")

    def delay_seconds(self, failed_attempt: int) -> float:
        if failed_attempt < 1:
            raise ValueError("Номер неудачной попытки начинается с 1.")
        raw_delay = self.base_delay_seconds * (2 ** (failed_attempt - 1))
        jitter_sample = self.random_value()
        if not 0 <= jitter_sample <= 1:
            raise ValueError("Генератор jitter должен возвращать значение от 0 до 1.")
        multiplier = 1 - self.jitter_fraction + (
            2 * self.jitter_fraction * jitter_sample
        )
        return min(self.max_delay_seconds, raw_delay * multiplier)


@dataclass(frozen=True, slots=True)
class DiagnosticEvent:
    correlation_id: str
    job_id: str
    attempt_no: int
    status: str
    duration_ms: int
    error_code: str | None
    analyzer_version: str

    def to_dict(self) -> dict[str, object]:
        safe_error_code = self.error_code
        if safe_error_code is not None and not re.fullmatch(
            r"[a-z][a-z0-9_.-]{0,63}",
            safe_error_code,
        ):
            safe_error_code = "unknown_error"
        safe_analyzer_version = self.analyzer_version
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}",
            safe_analyzer_version,
        ):
            safe_analyzer_version = "unknown"
        return {
            "correlation_id": self.correlation_id,
            "job_id": self.job_id,
            "attempt_no": self.attempt_no,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "error_code": safe_error_code,
            "analyzer_version": safe_analyzer_version,
        }


@dataclass(frozen=True, slots=True)
class DiagnosticSummary:
    jobs_by_status: dict[str, int]
    total_duration_ms: int
    retry_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "jobs_by_status": dict(sorted(self.jobs_by_status.items())),
            "total_duration_ms": self.total_duration_ms,
            "retry_count": self.retry_count,
        }


def new_correlation_id() -> str:
    return str(uuid4())


def emit_diagnostic(
    event: DiagnosticEvent,
    logger: logging.Logger | None = None,
) -> None:
    selected_logger = logger or logging.getLogger("online_school.diagnostics")
    selected_logger.info(
        json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True)
    )


def summarize_diagnostics(events: list[DiagnosticEvent]) -> DiagnosticSummary:
    statuses: dict[str, int] = {}
    events_per_job: dict[str, int] = {}
    for event in events:
        statuses[event.status] = statuses.get(event.status, 0) + 1
        events_per_job[event.job_id] = events_per_job.get(event.job_id, 0) + 1
    return DiagnosticSummary(
        jobs_by_status=statuses,
        total_duration_ms=sum(event.duration_ms for event in events),
        retry_count=sum(max(0, count - 1) for count in events_per_job.values()),
    )


async def execute_with_retries(
    operation: Callable[[int], T | Awaitable[T]],
    policy: RetryPolicy,
    *,
    sleep: Sleep = asyncio.sleep,
    on_retry: Callable[[int, AnalysisExecutionError, float], None] | None = None,
) -> T:
    """Повторять только явно классифицированные временные ошибки."""

    for attempt_no in range(1, policy.max_attempts + 1):
        try:
            result = operation(attempt_no)
            if inspect.isawaitable(result):
                return await cast(Awaitable[T], result)
            return result
        except AnalysisExecutionError as exc:
            if (
                exc.failure_kind is FailureKind.PERMANENT
                or attempt_no >= policy.max_attempts
            ):
                raise
            delay = policy.delay_seconds(attempt_no)
            if on_retry is not None:
                on_retry(attempt_no, exc, delay)
            await sleep(delay)
    raise RuntimeError("Цикл повторов завершился без результата.")


def elapsed_milliseconds(started_at: float) -> int:
    return max(0, int((perf_counter() - started_at) * 1000))
