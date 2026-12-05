"""Ограниченный исполнитель анализов для лабораторной 3."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from time import monotonic
from typing import Callable, Protocol
from uuid import uuid4

from online_school.analysis import AnalysisReport
from online_school.models import Submission


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class AnalysisJob:
    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    status: JobStatus
    attempt_no: int
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    report: AnalysisReport | None = None
    idempotency_key: str | None = None
    retryable: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "submission_id": self.submission_id,
            "submission_hash": self.submission_hash,
            "analyzer_id": self.analyzer_id,
            "config_hash": self.config_hash,
            "status": self.status.value,
            "attempt_no": self.attempt_no,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "report": self.report.to_dict() if self.report is not None else None,
            "idempotency_key": self.idempotency_key,
            "retryable": self.retryable,
        }


def new_analysis_job(
    submission: Submission,
    analyzer_id: str,
    config: object,
    *,
    idempotency_key: str,
    job_id: str | None = None,
) -> AnalysisJob:
    """Создать новую запись постановки до передачи её репозиторию."""

    if not idempotency_key.strip():
        raise ValueError("idempotency_key не может быть пустым.")
    return AnalysisJob(
        job_id=job_id or str(uuid4()),
        submission_id=submission.submission_id,
        submission_hash=submission.content_hash,
        analyzer_id=analyzer_id,
        config_hash=_config_hash(config),
        status=JobStatus.QUEUED,
        attempt_no=1,
        created_at=_now(),
        idempotency_key=idempotency_key,
    )


class JobRejected(Exception):
    """Постановка задания отклонена до создания job."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class AnalysisAdapter(Protocol):
    def analyze(
        self,
        _submission: Submission,
        _analyzer_id: str,
        cancellation: threading.Event,
    ) -> AnalysisReport:
        """Синхронно выполнить анализ и кооперативно реагировать на отмену."""


class SyncAnalysisAdapter:
    """Адаптер синхронного analyzer к контракту исполнителя."""

    def __init__(
        self,
        analyze: Callable[[Submission, str, threading.Event], AnalysisReport],
    ) -> None:
        self._analyze = analyze

    def analyze(
        self,
        submission: Submission,
        analyzer_id: str,
        cancellation: threading.Event,
    ) -> AnalysisReport:
        return self._analyze(submission, analyzer_id, cancellation)


class SlowAnalysisAdapter:
    """Управляемый адаптер для тестов задержки, ошибки и зависания."""

    def __init__(
        self,
        result: AnalysisReport,
        *,
        delay_seconds: float = 0.0,
        error: Exception | None = None,
        started: threading.Event | None = None,
        release: threading.Event | None = None,
        cancellation_observed: threading.Event | None = None,
    ) -> None:
        self._result = result
        self._delay_seconds = delay_seconds
        self._error = error
        self.started = started
        self._release = release
        self._cancellation_observed = cancellation_observed

    def analyze(
        self,
        submission: Submission,
        analyzer_id: str,
        cancellation: threading.Event,
    ) -> AnalysisReport:
        if self.started is not None:
            self.started.set()
        if self._release is not None:
            while not self._release.wait(0.02):
                if cancellation.is_set():
                    if self._cancellation_observed is not None:
                        self._cancellation_observed.set()
                    break
        elif self._delay_seconds:
            deadline = monotonic() + self._delay_seconds
            while not cancellation.wait(max(0.0, deadline - monotonic())):
                if monotonic() >= deadline:
                    break
            if cancellation.is_set() and self._cancellation_observed is not None:
                self._cancellation_observed.set()
        if self._error is not None:
            raise self._error
        return self._result


class AnalysisExecutor:
    """Исполнитель с bounded queue и thread executor для sync-анализаторов."""

    def __init__(
        self,
        adapter: AnalysisAdapter,
        *,
        concurrency_limit: int,
        queue_limit: int,
        timeout_seconds: float,
        max_workers: int | None = None,
    ) -> None:
        if concurrency_limit < 1:
            raise ValueError("concurrency_limit должен быть положительным.")
        if queue_limit < 1:
            raise ValueError("queue_limit должен быть положительным.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds должен быть положительным.")
        self._adapter = adapter
        self._concurrency_limit = concurrency_limit
        self._concurrency = asyncio.Semaphore(concurrency_limit)
        self._queue_limit = queue_limit
        self._timeout_seconds = timeout_seconds
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers or concurrency_limit,
            thread_name_prefix="online-school-analysis",
        )
        self._jobs: dict[str, AnalysisJob] = {}
        self._submissions: dict[str, Submission] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._job_futures: dict[str, Future[AnalysisReport]] = {}
        self._cancellations: dict[str, threading.Event] = {}
        self._running_futures: set[Future[AnalysisReport]] = set()
        self._reservations: set[str] = set()
        self._reservation_lock = threading.Lock()
        self._closed = False

    async def submit(
        self,
        submission: Submission,
        *,
        analyzer_id: str,
        config: object = None,
        job_id: str | None = None,
        attempt_no: int = 1,
        idempotency_key: str | None = None,
    ) -> AnalysisJob:
        """Поставить задание или явно отказать при переполнении очереди."""

        if self._closed:
            raise JobRejected("executor_closed", "Исполнитель уже остановлен.")
        selected_job_id = job_id or str(uuid4())
        if selected_job_id in self._jobs:
            raise JobRejected("job_id_conflict", "Такой job_id уже существует.")
        with self._reservation_lock:
            capacity = self._concurrency_limit + self._queue_limit
            if len(self._reservations) >= capacity:
                raise JobRejected("queue_full", "Очередь анализа переполнена.")
            self._reservations.add(selected_job_id)
        created_at = _now()
        job = AnalysisJob(
            job_id=selected_job_id,
            submission_id=submission.submission_id,
            submission_hash=submission.content_hash,
            analyzer_id=analyzer_id,
            config_hash=_config_hash(config),
            status=JobStatus.QUEUED,
            attempt_no=attempt_no,
            created_at=created_at,
            idempotency_key=idempotency_key,
        )
        self._jobs[job.job_id] = job
        self._submissions[job.job_id] = submission
        self._cancellations[job.job_id] = threading.Event()
        self._tasks[job.job_id] = asyncio.create_task(self._run(job))
        self._tasks[job.job_id].add_done_callback(
            lambda _, selected_job_id=job.job_id: self._release_if_idle(selected_job_id)
        )
        return job

    async def wait(self, job_id: str) -> AnalysisJob:
        task = self._tasks.get(job_id)
        if task is None:
            raise KeyError(f"Неизвестный job_id: {job_id}")
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        return self._jobs[job_id]

    def get(self, job_id: str) -> AnalysisJob:
        try:
            return self._jobs[job_id]
        except KeyError as exc:
            raise KeyError(f"Неизвестный job_id: {job_id}") from exc

    async def cancel(self, job_id: str) -> AnalysisJob:
        job = self.get(job_id)
        task = self._tasks[job_id]
        if not task.done() and job.status in {JobStatus.QUEUED, JobStatus.RUNNING}:
            self._cancellations[job_id].set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return job

    async def shutdown(self) -> None:
        """Остановить задания и дождаться уже запущенных sync-вызовов."""

        if self._closed:
            return
        self._closed = True
        for cancellation in self._cancellations.values():
            cancellation.set()
        for task in tuple(self._tasks.values()):
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        if self._running_futures:
            await asyncio.gather(
                *(asyncio.wrap_future(future) for future in self._running_futures),
                return_exceptions=True,
            )
        self._executor.shutdown(wait=True)

    async def __aenter__(self) -> AnalysisExecutor:
        return self

    async def __aexit__(
        self,
        _exc_type: object,
        _exc: object,
        _traceback: object,
    ) -> None:
        await self.shutdown()

    async def _run(self, job: AnalysisJob) -> None:
        try:
            async with self._concurrency:
                job.status = JobStatus.RUNNING
                job.started_at = _now()
                future = self._executor.submit(
                    self._adapter.analyze,
                    self._submissions[job.job_id],
                    job.analyzer_id,
                    self._cancellations[job.job_id],
                )
                self._job_futures[job.job_id] = future
                self._running_futures.add(future)
                loop = asyncio.get_running_loop()
                future.add_done_callback(
                    lambda completed, selected_job_id=job.job_id: loop.call_soon_threadsafe(
                        self._future_done, selected_job_id, completed
                    )
                )
                try:
                    job.report = await asyncio.wait_for(
                        asyncio.wrap_future(future),
                        timeout=self._timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    self._cancellations[job.job_id].set()
                    job.status = JobStatus.TIMED_OUT
                    job.error_code = "timeout"
                    job.error_message = "Анализ превысил установленный тайм-аут."
                    job.retryable = True
                except Exception as exc:
                    job.status = JobStatus.FAILED
                    job.error_code = _safe_error_code(
                        getattr(exc, "error_code", "adapter_error")
                    )
                    job.error_message = "Адаптер завершил анализ с ошибкой."
                    job.retryable = bool(getattr(exc, "retryable", False))
                if job.status is JobStatus.RUNNING:
                    job.status = JobStatus.SUCCEEDED
        except asyncio.CancelledError:
            self._cancellations[job.job_id].set()
            job.status = JobStatus.CANCELLED
            job.error_code = "cancelled"
            job.error_message = "Задание отменено."
            raise
        finally:
            job.finished_at = _now()
            self._release_if_idle(job.job_id)

    def _future_done(
        self,
        job_id: str,
        future: Future[AnalysisReport],
    ) -> None:
        self._running_futures.discard(future)
        self._job_futures.pop(job_id, None)
        self._release_reservation(job_id)

    def _release_if_idle(self, job_id: str) -> None:
        future = self._job_futures.get(job_id)
        if future is None or future.done():
            self._release_reservation(job_id)

    def _release_reservation(self, job_id: str) -> None:
        with self._reservation_lock:
            self._reservations.discard(job_id)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _config_hash(config: object) -> str:
    payload = json.dumps(config, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_error_code(value: object) -> str:
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", value):
        return value
    return "adapter_error"
