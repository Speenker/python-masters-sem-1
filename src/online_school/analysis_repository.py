"""Хранилища истории анализов для лабораторной 3."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Generator, Protocol
from uuid import uuid4

from online_school.analysis import AnalysisReport, Evidence, RubricFeedback
from online_school.jobs import AnalysisJob, JobStatus
from online_school.models import AiDeclaration, Submission
from online_school.repository import InMemorySubmissionRepository


class IdempotencyConflict(Exception):
    """Ключ повторно использован для другой нагрузки."""


class InvalidJobTransition(Exception):
    """Запрошен переход статуса, который не разрешён контрактом."""


class RepositoryIntegrityError(Exception):
    """Сохранённые данные противоречат инвариантам хранилища."""


@dataclass(frozen=True, slots=True)
class JobAttempt:
    job_id: str
    attempt_no: int
    status: JobStatus
    started_at: str
    finished_at: str | None
    duration_ms: int | None
    error_code: str | None
    diagnostic_report: AnalysisReport | None
    correlation_id: str
    analyzer_version: str


class TeacherOutcome(StrEnum):
    NO_ISSUE = "no_issue"
    NEEDS_CLARIFICATION = "needs_clarification"
    POLICY_VIOLATION = "policy_violation"


@dataclass(frozen=True, slots=True)
class TeacherDecision:
    decision_id: str
    report_id: str
    teacher_id: str
    outcome: TeacherOutcome
    rationale: str
    created_at: str

    def to_dict(self) -> dict[str, str]:
        return {
            "decision_id": self.decision_id,
            "report_id": self.report_id,
            "teacher_id": self.teacher_id,
            "outcome": self.outcome.value,
            "rationale": self.rationale,
            "created_at": self.created_at,
        }


class AnalysisRepository(Protocol):
    def get(self, submission_id: str) -> Submission | None: ...

    def add(self, submission: Submission) -> None: ...

    def __len__(self) -> int: ...

    def create_job(self, job: AnalysisJob) -> tuple[AnalysisJob, bool]: ...

    def mark_running(
        self,
        job_id: str,
        started_at: str,
        *,
        correlation_id: str = "",
        analyzer_version: str = "unknown",
    ) -> int: ...

    def finish_retryable_attempt(
        self,
        job: AnalysisJob,
        finished_at: str,
        duration_ms: int,
    ) -> None: ...

    def finish_job(
        self,
        job: AnalysisJob,
        *,
        duration_ms: int | None = None,
    ) -> None: ...

    def get_job(self, job_id: str) -> AnalysisJob | None: ...

    def list_jobs(self) -> tuple[AnalysisJob, ...]: ...

    def get_report(self, job_id: str) -> AnalysisReport | None: ...

    def add_teacher_decision(
        self,
        report_id: str,
        teacher_id: str,
        outcome: TeacherOutcome,
        rationale: str,
    ) -> TeacherDecision: ...

    def get_teacher_decisions(self, report_id: str) -> tuple[TeacherDecision, ...]: ...

    def get_attempts(self, job_id: str) -> tuple[JobAttempt, ...]: ...

    def recover_interrupted(self) -> int: ...

    def resume_interrupted(self, job_id: str) -> AnalysisJob: ...


class InMemoryAnalysisRepository(InMemorySubmissionRepository):
    """Хранилище истории в памяти с тем же контрактом, что и SQLite."""

    def __init__(self) -> None:
        super().__init__()
        self._jobs: dict[str, AnalysisJob] = {}
        self._idempotency_keys: dict[str, str] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._teacher_decisions: dict[str, list[TeacherDecision]] = {}
        self._attempts: dict[str, list[JobAttempt]] = {}
        self._lock = threading.RLock()

    def create_job(self, job: AnalysisJob) -> tuple[AnalysisJob, bool]:
        key = _required_idempotency_key(job)
        with self._lock:
            if self.get(job.submission_id) is None:
                raise KeyError(f"Неизвестная submission_id: {job.submission_id}")
            existing_id = self._idempotency_keys.get(key)
            if existing_id is not None:
                existing = self._jobs[existing_id]
                _ensure_same_request(existing, job)
                return self._copy_job(existing_id), False
            attempt_no = self._next_attempt(job)
            stored = replace(job, attempt_no=attempt_no, report=None)
            if stored.job_id in self._jobs:
                raise ValueError(f"job_id «{stored.job_id}» уже существует.")
            self._jobs[stored.job_id] = stored
            self._idempotency_keys[key] = stored.job_id
            return self._copy_job(stored.job_id), True

    def mark_running(
        self,
        job_id: str,
        started_at: str,
        *,
        correlation_id: str = "",
        analyzer_version: str = "unknown",
    ) -> int:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"Неизвестный job_id: {job_id}")
            if job.status is not JobStatus.QUEUED:
                raise InvalidJobTransition(f"{job.status.value} -> running")
            attempt_no = max(
                job.attempt_no,
                max((item.attempt_no for item in self._attempts.get(job_id, [])), default=0) + 1,
            )
            job.attempt_no = attempt_no
            job.status = JobStatus.RUNNING
            job.started_at = started_at
            job.finished_at = None
            self._attempts.setdefault(job_id, []).append(
                JobAttempt(
                    job_id,
                    attempt_no,
                    JobStatus.RUNNING,
                    started_at,
                    None,
                    None,
                    None,
                    None,
                    correlation_id,
                    analyzer_version,
                )
            )
            return attempt_no

    def finish_retryable_attempt(
        self,
        job: AnalysisJob,
        finished_at: str,
        duration_ms: int,
    ) -> None:
        with self._lock:
            stored = self._jobs.get(job.job_id)
            if stored is None:
                raise KeyError(f"Неизвестный job_id: {job.job_id}")
            if (
                stored.status is not JobStatus.RUNNING
                or not job.retryable
                or job.status not in {JobStatus.FAILED, JobStatus.TIMED_OUT}
            ):
                raise InvalidJobTransition("Повтор разрешён только после retryable ошибки.")
            _finish_memory_attempt(
                self._attempts[job.job_id],
                job.attempt_no,
                job.status,
                finished_at,
                duration_ms,
                job.error_code,
                None,
            )
            stored.status = JobStatus.QUEUED
            stored.error_code = job.error_code
            stored.error_message = job.error_message
            stored.finished_at = None

    def finish_job(
        self,
        job: AnalysisJob,
        *,
        duration_ms: int | None = None,
    ) -> None:
        _validate_finished_job(job)
        with self._lock:
            stored = self._jobs.get(job.job_id)
            if stored is None:
                raise KeyError(f"Неизвестный job_id: {job.job_id}")
            if stored.status is job.status and stored.status not in {
                JobStatus.QUEUED,
                JobStatus.RUNNING,
            }:
                if (
                    self._reports.get(job.job_id) == job.report
                    and stored.error_code == job.error_code
                ):
                    return
                raise InvalidJobTransition(
                    f"Повторная запись расходится с итогом job «{job.job_id}»."
                )
            if stored.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                raise InvalidJobTransition(f"{stored.status.value} -> {job.status.value}")
            _ensure_allowed_transition(stored.status, job.status)
            attempts = self._attempts.get(job.job_id, [])
            if attempts:
                _finish_memory_attempt(
                    attempts,
                    job.attempt_no,
                    job.status,
                    job.finished_at,
                    duration_ms
                    if duration_ms is not None
                    else _duration_between(job.started_at, job.finished_at),
                    job.error_code,
                    job.report,
                )
            self._jobs[job.job_id] = replace(job)
            if job.report is not None:
                self._reports[job.job_id] = job.report

    def get_job(self, job_id: str) -> AnalysisJob | None:
        with self._lock:
            if job_id not in self._jobs:
                return None
            return self._copy_job(job_id)

    def get_report(self, job_id: str) -> AnalysisReport | None:
        with self._lock:
            return self._reports.get(job_id)

    def add_teacher_decision(
        self,
        report_id: str,
        teacher_id: str,
        outcome: TeacherOutcome,
        rationale: str,
    ) -> TeacherDecision:
        decision = _new_teacher_decision(
            report_id,
            teacher_id,
            outcome,
            rationale,
        )
        with self._lock:
            if report_id not in self._reports:
                raise KeyError(f"Неизвестный report_id: {report_id}")
            self._teacher_decisions.setdefault(report_id, []).append(decision)
        return decision

    def get_teacher_decisions(
        self,
        report_id: str,
    ) -> tuple[TeacherDecision, ...]:
        with self._lock:
            return tuple(self._teacher_decisions.get(report_id, ()))

    def get_attempts(self, job_id: str) -> tuple[JobAttempt, ...]:
        with self._lock:
            return tuple(self._attempts.get(job_id, ()))

    def list_jobs(self) -> tuple[AnalysisJob, ...]:
        with self._lock:
            return tuple(self._copy_job(job_id) for job_id in self._jobs)

    def recover_interrupted(self) -> int:
        recovered = 0
        with self._lock:
            for job in self._jobs.values():
                if job.status in {JobStatus.QUEUED, JobStatus.RUNNING}:
                    job.status = JobStatus.FAILED
                    job.finished_at = _now()
                    job.error_code = "interrupted"
                    job.error_message = "Процесс завершился до окончания анализа."
                    attempts = self._attempts.get(job.job_id, [])
                    if attempts and attempts[-1].status is JobStatus.RUNNING:
                        _finish_memory_attempt(
                            attempts,
                            attempts[-1].attempt_no,
                            JobStatus.FAILED,
                            job.finished_at,
                            _duration_between(attempts[-1].started_at, job.finished_at),
                            "interrupted",
                            None,
                        )
                    recovered += 1
        return recovered

    def resume_interrupted(self, job_id: str) -> AnalysisJob:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"Неизвестный job_id: {job_id}")
            if job.status is not JobStatus.FAILED or job.error_code != "interrupted":
                raise InvalidJobTransition("Повторно поставить можно только interrupted job.")
            job.status = JobStatus.QUEUED
            job.finished_at = None
            job.error_code = None
            job.error_message = None
            return self._copy_job(job_id)

    def _next_attempt(self, candidate: AnalysisJob) -> int:
        previous = [
            job.attempt_no
            for job in self._jobs.values()
            if _same_workload(job, candidate)
        ]
        return max(previous, default=0) + 1

    def _copy_job(self, job_id: str) -> AnalysisJob:
        job = self._jobs[job_id]
        return replace(job, report=self._reports.get(job_id))


class SQLiteAnalysisRepository:
    """SQLite-репозиторий сдач, заданий и отчётов."""

    def __init__(self, database: str | Path) -> None:
        self._database_path = (
            None if str(database) == ":memory:" else Path(database).resolve()
        )
        self._connection = sqlite3.connect(
            str(database),
            timeout=5.0,
            isolation_level=None,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._lock = threading.RLock()
        self._create_schema()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def backup_to(self, destination: str | Path) -> Path:
        target = Path(destination).absolute()
        if _same_database_path(target, self._database_path):
            raise ValueError("Путь резервной копии совпадает с текущей базой.")
        target.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_name = tempfile.mkstemp(
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        os.close(file_descriptor)
        temporary_path = Path(temporary_name)
        try:
            backup_connection = sqlite3.connect(str(temporary_path), timeout=5.0)
            try:
                with self._lock:
                    self._connection.backup(backup_connection)
                _validate_database_integrity(backup_connection)
            finally:
                backup_connection.close()
            os.replace(temporary_path, target)
        finally:
            temporary_path.unlink(missing_ok=True)
        return target

    def restore_from(self, source: str | Path) -> Path:
        source_path = Path(source).resolve(strict=True)
        if not source_path.is_file():
            raise ValueError("Резервная копия должна быть файлом SQLite.")
        if _same_database_path(source_path, self._database_path):
            raise ValueError("Источник совпадает с текущей базой данных.")

        source_connection = sqlite3.connect(
            f"{source_path.as_uri()}?mode=ro",
            uri=True,
            timeout=5.0,
        )
        try:
            _validate_database_integrity(source_connection)
            with self._lock:
                source_connection.backup(self._connection)
                _validate_database_integrity(self._connection)
        finally:
            source_connection.close()
        return source_path

    def __enter__(self) -> SQLiteAnalysisRepository:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.close()

    def get(self, submission_id: str) -> Submission | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM submissions WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()
            return _submission_from_row(row) if row is not None else None

    def add(self, submission: Submission) -> None:
        with self._lock:
            try:
                self._connection.execute(
                    """
                    INSERT INTO submissions (
                        submission_id, student_id, assignment_id, timestamp,
                        text, code, ai_used, ai_description, content_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        submission.submission_id,
                        submission.student_id,
                        submission.assignment_id,
                        submission.timestamp,
                        submission.text,
                        submission.code,
                        int(submission.ai_declaration.used),
                        submission.ai_declaration.description,
                        submission.content_hash,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if self.get(submission.submission_id) is not None:
                    raise ValueError(
                        f"submission_id «{submission.submission_id}» уже есть в репозитории"
                    ) from exc
                raise

    def __len__(self) -> int:
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS count FROM submissions"
            ).fetchone()
            return int(row["count"])

    def create_job(self, job: AnalysisJob) -> tuple[AnalysisJob, bool]:
        key = _required_idempotency_key(job)
        with self._transaction() as connection:
            submission_row = connection.execute(
                "SELECT 1 FROM submissions WHERE submission_id = ?",
                (job.submission_id,),
            ).fetchone()
            if submission_row is None:
                raise KeyError(f"Неизвестная submission_id: {job.submission_id}")
            existing_row = connection.execute(
                "SELECT job_id FROM jobs WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            if existing_row is not None:
                existing = self._load_job(str(existing_row["job_id"]))
                _ensure_same_request(existing, job)
                return existing, False

            attempt_row = connection.execute(
                """
                SELECT COALESCE(MAX(attempt_no), 0) AS previous_attempt
                FROM jobs
                WHERE submission_hash = ? AND analyzer_id = ? AND config_hash = ?
                """,
                (job.submission_hash, job.analyzer_id, job.config_hash),
            ).fetchone()
            attempt_no = int(attempt_row["previous_attempt"]) + 1
            stored = replace(job, attempt_no=attempt_no, report=None)
            connection.execute(
                """
                INSERT INTO jobs (
                    job_id, submission_id, submission_hash, analyzer_id,
                    config_hash, status, attempt_no, created_at, started_at,
                    finished_at, error_code, error_message, idempotency_key,
                    owner_pid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.job_id,
                    stored.submission_id,
                    stored.submission_hash,
                    stored.analyzer_id,
                    stored.config_hash,
                    stored.status.value,
                    stored.attempt_no,
                    stored.created_at,
                    stored.started_at,
                    stored.finished_at,
                    stored.error_code,
                    stored.error_message,
                    key,
                    os.getpid(),
                ),
            )
            return stored, True

    def mark_running(
        self,
        job_id: str,
        started_at: str,
        *,
        correlation_id: str = "",
        analyzer_version: str = "unknown",
    ) -> int:
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT status, attempt_no FROM jobs WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Неизвестный job_id: {job_id}")
            if row["status"] != JobStatus.QUEUED.value:
                raise InvalidJobTransition(f"{row['status']} -> running")
            previous = connection.execute(
                """
                SELECT COALESCE(MAX(attempt_no), 0) AS previous_attempt
                FROM job_attempts WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            attempt_no = max(
                int(row["attempt_no"]),
                int(previous["previous_attempt"]) + 1,
            )
            cursor = connection.execute(
                """
                UPDATE jobs SET status = ?, started_at = ?, owner_pid = ?,
                    attempt_no = ?, error_code = NULL, error_message = NULL,
                    finished_at = NULL
                WHERE job_id = ? AND status = ?
                """,
                (
                    JobStatus.RUNNING.value,
                    started_at,
                    os.getpid(),
                    attempt_no,
                    job_id,
                    JobStatus.QUEUED.value,
                ),
            )
            if cursor.rowcount != 1:
                self._raise_transition_error(job_id, JobStatus.RUNNING)
            connection.execute(
                """
                INSERT INTO job_attempts (
                    job_id, attempt_no, status, started_at,
                    correlation_id, analyzer_version
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    attempt_no,
                    JobStatus.RUNNING.value,
                    started_at,
                    correlation_id,
                    analyzer_version,
                ),
            )
            return attempt_no

    def finish_retryable_attempt(
        self,
        job: AnalysisJob,
        finished_at: str,
        duration_ms: int,
    ) -> None:
        if not job.retryable or job.status not in {
            JobStatus.FAILED,
            JobStatus.TIMED_OUT,
        }:
            raise InvalidJobTransition("Ошибка этой попытки не допускает повтора.")
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT status, attempt_no FROM jobs WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Неизвестный job_id: {job.job_id}")
            if row["status"] != JobStatus.RUNNING.value:
                raise InvalidJobTransition(f"{row['status']} -> queued")
            if int(row["attempt_no"]) != job.attempt_no:
                raise InvalidJobTransition("Номер попытки не совпадает с текущим job.")
            cursor = connection.execute(
                """
                UPDATE job_attempts
                SET status = ?, finished_at = ?, duration_ms = ?, error_code = ?
                WHERE job_id = ? AND attempt_no = ? AND status = ?
                """,
                (
                    job.status.value,
                    finished_at,
                    duration_ms,
                    job.error_code,
                    job.job_id,
                    job.attempt_no,
                    JobStatus.RUNNING.value,
                ),
            )
            if cursor.rowcount != 1:
                raise InvalidJobTransition("Текущая попытка не найдена или уже завершена.")
            connection.execute(
                """
                UPDATE jobs SET status = ?, error_code = ?, error_message = ?,
                    owner_pid = NULL, finished_at = NULL
                WHERE job_id = ?
                """,
                (
                    JobStatus.QUEUED.value,
                    job.error_code,
                    job.error_message,
                    job.job_id,
                ),
            )

    def finish_job(
        self,
        job: AnalysisJob,
        *,
        duration_ms: int | None = None,
    ) -> None:
        _validate_finished_job(job)
        report_json = (
            json.dumps(
                job.report.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            )
            if job.report is not None
            else None
        )
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT status, attempt_no FROM jobs WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Неизвестный job_id: {job.job_id}")
            current_status = JobStatus(str(row["status"]))
            if current_status is job.status and current_status not in {
                JobStatus.QUEUED,
                JobStatus.RUNNING,
            }:
                existing = self._load_job(job.job_id)
                if (
                    existing.report == job.report
                    and existing.error_code == job.error_code
                ):
                    return
                raise InvalidJobTransition(
                    f"Повторная запись расходится с итогом job «{job.job_id}»."
                )
            if current_status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                raise InvalidJobTransition(
                    f"{current_status.value} -> {job.status.value}"
                )
            _ensure_allowed_transition(current_status, job.status)
            attempt_no = int(row["attempt_no"])
            if attempt_no != job.attempt_no:
                raise InvalidJobTransition("Номер попытки не совпадает с текущим job.")
            attempt_cursor = connection.execute(
                """
                UPDATE job_attempts SET status = ?, finished_at = ?,
                    duration_ms = ?, error_code = ?, diagnostic_report_json = ?
                WHERE job_id = ? AND attempt_no = ? AND status = ?
                """,
                (
                    job.status.value,
                    job.finished_at,
                    duration_ms
                    if duration_ms is not None
                    else _duration_between(job.started_at, job.finished_at),
                    job.error_code,
                    report_json,
                    job.job_id,
                    attempt_no,
                    JobStatus.RUNNING.value,
                ),
            )
            if attempt_cursor.rowcount != 1:
                raise InvalidJobTransition("Текущая попытка не найдена или уже завершена.")
            if report_json is not None:
                connection.execute(
                    "INSERT INTO reports (job_id, report_json) VALUES (?, ?)",
                    (job.job_id, report_json),
                )
            connection.execute(
                """
                UPDATE jobs SET status = ?, finished_at = ?, error_code = ?,
                    error_message = ?, owner_pid = NULL
                WHERE job_id = ?
                """,
                (
                    job.status.value,
                    job.finished_at,
                    job.error_code,
                    job.error_message,
                    job.job_id,
                ),
            )

    def get_job(self, job_id: str) -> AnalysisJob | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT jobs.*, reports.report_json
                FROM jobs LEFT JOIN reports USING (job_id)
                WHERE jobs.job_id = ?
                """,
                (job_id,),
            ).fetchone()
            return self._job_from_row(row) if row is not None else None

    def get_report(self, job_id: str) -> AnalysisReport | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT report_json FROM reports WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return _report_from_json(str(row["report_json"])) if row is not None else None

    def add_teacher_decision(
        self,
        report_id: str,
        teacher_id: str,
        outcome: TeacherOutcome,
        rationale: str,
    ) -> TeacherDecision:
        decision = _new_teacher_decision(
            report_id,
            teacher_id,
            outcome,
            rationale,
        )
        with self._transaction() as connection:
            report = connection.execute(
                "SELECT 1 FROM reports WHERE job_id = ?",
                (report_id,),
            ).fetchone()
            if report is None:
                raise KeyError(f"Неизвестный report_id: {report_id}")
            connection.execute(
                """
                INSERT INTO teacher_decisions (
                    decision_id, report_id, teacher_id, outcome, rationale,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.decision_id,
                    decision.report_id,
                    decision.teacher_id,
                    decision.outcome.value,
                    decision.rationale,
                    decision.created_at,
                ),
            )
        return decision

    def get_teacher_decisions(
        self,
        report_id: str,
    ) -> tuple[TeacherDecision, ...]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT decision_id, report_id, teacher_id, outcome,
                    rationale, created_at
                FROM teacher_decisions
                WHERE report_id = ?
                ORDER BY created_at, decision_id
                """,
                (report_id,),
            ).fetchall()
            return tuple(
                TeacherDecision(
                    decision_id=str(row["decision_id"]),
                    report_id=str(row["report_id"]),
                    teacher_id=str(row["teacher_id"]),
                    outcome=TeacherOutcome(str(row["outcome"])),
                    rationale=str(row["rationale"]),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            )

    def get_attempts(self, job_id: str) -> tuple[JobAttempt, ...]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM job_attempts
                WHERE job_id = ? ORDER BY attempt_no
                """,
                (job_id,),
            ).fetchall()
            return tuple(
                JobAttempt(
                    job_id=str(row["job_id"]),
                    attempt_no=int(row["attempt_no"]),
                    status=JobStatus(str(row["status"])),
                    started_at=str(row["started_at"]),
                    finished_at=row["finished_at"],
                    duration_ms=row["duration_ms"],
                    error_code=row["error_code"],
                    diagnostic_report=(
                        _report_from_json(str(row["diagnostic_report_json"]))
                        if row["diagnostic_report_json"] is not None
                        else None
                    ),
                    correlation_id=str(row["correlation_id"]),
                    analyzer_version=str(row["analyzer_version"]),
                )
                for row in rows
            )

    def list_jobs(self) -> tuple[AnalysisJob, ...]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT jobs.*, reports.report_json
                FROM jobs LEFT JOIN reports USING (job_id)
                ORDER BY jobs.created_at, jobs.job_id
                """
            ).fetchall()
            return tuple(self._job_from_row(row) for row in rows)

    def recover_interrupted(self) -> int:
        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT job_id, owner_pid FROM jobs
                WHERE status IN (?, ?)
                """,
                (JobStatus.QUEUED.value, JobStatus.RUNNING.value),
            ).fetchall()
            interrupted = [
                str(row["job_id"])
                for row in rows
                if not _process_is_alive(row["owner_pid"])
            ]
            if not interrupted:
                return 0
            now = _now()
            for job_id in interrupted:
                attempt = connection.execute(
                    """
                    SELECT attempt_no, started_at FROM job_attempts
                    WHERE job_id = ? AND status = ?
                    """,
                    (job_id, JobStatus.RUNNING.value),
                ).fetchone()
                if attempt is not None:
                    connection.execute(
                        """
                        UPDATE job_attempts SET status = ?, finished_at = ?,
                            duration_ms = ?, error_code = ?
                        WHERE job_id = ? AND attempt_no = ?
                        """,
                        (
                            JobStatus.FAILED.value,
                            now,
                            _duration_between(str(attempt["started_at"]), now),
                            "interrupted",
                            job_id,
                            int(attempt["attempt_no"]),
                        ),
                    )
            connection.executemany(
                """
                UPDATE jobs SET status = ?, finished_at = ?, error_code = ?,
                    error_message = ?, owner_pid = NULL
                WHERE job_id = ? AND status IN (?, ?)
                """,
                [
                    (
                        JobStatus.FAILED.value,
                        now,
                        "interrupted",
                        "Процесс завершился до окончания анализа.",
                        job_id,
                        JobStatus.QUEUED.value,
                        JobStatus.RUNNING.value,
                    )
                    for job_id in interrupted
                ],
            )
            return len(interrupted)

    def resume_interrupted(self, job_id: str) -> AnalysisJob:
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET status = ?, finished_at = NULL,
                    error_code = NULL, error_message = NULL
                WHERE job_id = ? AND status = ? AND error_code = ?
                """,
                (
                    JobStatus.QUEUED.value,
                    job_id,
                    JobStatus.FAILED.value,
                    "interrupted",
                ),
            )
            if cursor.rowcount != 1:
                self._raise_transition_error(job_id, JobStatus.QUEUED)
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"Неизвестный job_id: {job_id}")
        return job

    def _create_schema(self) -> None:
        with self._lock:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS submissions (
                    submission_id TEXT PRIMARY KEY,
                    student_id TEXT NOT NULL,
                    assignment_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    text TEXT NOT NULL,
                    code TEXT NOT NULL,
                    ai_used INTEGER NOT NULL CHECK (ai_used IN (0, 1)),
                    ai_description TEXT NOT NULL,
                    content_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
                    submission_hash TEXT NOT NULL,
                    analyzer_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN ('queued', 'running', 'succeeded', 'failed',
                                   'timed_out', 'cancelled')
                    ),
                    attempt_no INTEGER NOT NULL CHECK (attempt_no > 0),
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    owner_pid INTEGER
                );
                CREATE INDEX IF NOT EXISTS jobs_workload_attempt
                    ON jobs (submission_hash, analyzer_id, config_hash, attempt_no);
                CREATE TABLE IF NOT EXISTS reports (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    report_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS teacher_decisions (
                    decision_id TEXT PRIMARY KEY,
                    report_id TEXT NOT NULL REFERENCES reports(job_id),
                    teacher_id TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK (
                        outcome IN (
                            'no_issue',
                            'needs_clarification',
                            'policy_violation'
                        )
                    ),
                    rationale TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    CHECK (
                        outcome != 'policy_violation'
                        OR length(trim(rationale)) > 0
                    )
                );
                CREATE INDEX IF NOT EXISTS teacher_decisions_report
                    ON teacher_decisions (report_id, created_at, decision_id);
                CREATE TABLE IF NOT EXISTS job_attempts (
                    job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    attempt_no INTEGER NOT NULL CHECK (attempt_no > 0),
                    status TEXT NOT NULL CHECK (
                        status IN ('running', 'succeeded', 'failed',
                                   'timed_out', 'cancelled')
                    ),
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_ms INTEGER,
                    error_code TEXT,
                    diagnostic_report_json TEXT,
                    correlation_id TEXT NOT NULL DEFAULT '',
                    analyzer_version TEXT NOT NULL DEFAULT 'unknown',
                    PRIMARY KEY (job_id, attempt_no)
                );
                CREATE TRIGGER IF NOT EXISTS succeeded_job_requires_report
                BEFORE UPDATE OF status ON jobs
                WHEN NEW.status = 'succeeded'
                     AND NOT EXISTS (
                         SELECT 1 FROM reports WHERE job_id = NEW.job_id
                     )
                BEGIN
                    SELECT RAISE(ABORT, 'succeeded job requires its report');
                END;
                """
            )

    @contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection, None, None]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise

    def _load_job(self, job_id: str) -> AnalysisJob:
        row = self._connection.execute(
            """
            SELECT jobs.*, reports.report_json
            FROM jobs LEFT JOIN reports USING (job_id)
            WHERE jobs.job_id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise RepositoryIntegrityError(f"Не найдена запись job «{job_id}».")
        return self._job_from_row(row)

    def _job_from_row(self, row: sqlite3.Row) -> AnalysisJob:
        report_payload = row["report_json"]
        report = (
            _report_from_json(str(report_payload))
            if report_payload is not None
            else None
        )
        status = JobStatus(str(row["status"]))
        if status is JobStatus.SUCCEEDED and report is None:
            raise RepositoryIntegrityError(
                f"У успешного job «{row['job_id']}» отсутствует отчёт."
            )
        if status is not JobStatus.SUCCEEDED and report is not None:
            raise RepositoryIntegrityError(
                f"У незавершённого или неуспешного job «{row['job_id']}» есть отчёт."
            )
        return AnalysisJob(
            job_id=str(row["job_id"]),
            submission_id=str(row["submission_id"]),
            submission_hash=str(row["submission_hash"]),
            analyzer_id=str(row["analyzer_id"]),
            config_hash=str(row["config_hash"]),
            status=status,
            attempt_no=int(row["attempt_no"]),
            created_at=str(row["created_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            report=report,
            idempotency_key=str(row["idempotency_key"]),
        )

    def _raise_transition_error(self, job_id: str, target: JobStatus) -> None:
        row = self._connection.execute(
            "SELECT status FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Неизвестный job_id: {job_id}")
        raise InvalidJobTransition(f"{row['status']} -> {target.value}")


def _required_idempotency_key(job: AnalysisJob) -> str:
    key = job.idempotency_key
    if key is None or not key.strip():
        raise ValueError("Для сохранения job нужен непустой idempotency_key.")
    if job.status is not JobStatus.QUEUED:
        raise InvalidJobTransition("Новый job должен иметь статус queued.")
    return key


def _ensure_same_request(existing: AnalysisJob, candidate: AnalysisJob) -> None:
    if not _same_workload(existing, candidate):
        raise IdempotencyConflict(
            "idempotency_key уже использован для другой нагрузки."
        )


def _same_workload(left: AnalysisJob, right: AnalysisJob) -> bool:
    return (
        left.submission_hash == right.submission_hash
        and left.analyzer_id == right.analyzer_id
        and left.config_hash == right.config_hash
    )


def _validate_finished_job(job: AnalysisJob) -> None:
    if job.status in {JobStatus.QUEUED, JobStatus.RUNNING}:
        raise InvalidJobTransition("Для завершения нужен конечный статус.")
    if job.status is JobStatus.SUCCEEDED and job.report is None:
        raise RepositoryIntegrityError("Успешное задание должно содержать отчёт.")
    if job.status is not JobStatus.SUCCEEDED and job.report is not None:
        raise RepositoryIntegrityError("Неуспешное задание не может содержать отчёт.")
    if job.finished_at is None:
        raise RepositoryIntegrityError("У завершённого задания нужна finished_at.")


def _finish_memory_attempt(
    attempts: list[JobAttempt],
    attempt_no: int,
    status: JobStatus,
    finished_at: str,
    duration_ms: int,
    error_code: str | None,
    diagnostic_report: AnalysisReport | None,
) -> None:
    for index, attempt in enumerate(attempts):
        if attempt.attempt_no == attempt_no:
            if attempt.status is not JobStatus.RUNNING:
                raise InvalidJobTransition("Попытка уже завершена.")
            attempts[index] = replace(
                attempt,
                status=status,
                finished_at=finished_at,
                duration_ms=duration_ms,
                error_code=error_code,
                diagnostic_report=diagnostic_report,
            )
            return
    raise InvalidJobTransition("Текущая попытка не найдена.")


def _duration_between(started_at: str | None, finished_at: str | None) -> int:
    if started_at is None or finished_at is None:
        return 0
    start = datetime.fromisoformat(started_at)
    finish = datetime.fromisoformat(finished_at)
    return max(0, int((finish - start).total_seconds() * 1000))


def _new_teacher_decision(
    report_id: str,
    teacher_id: str,
    outcome: TeacherOutcome,
    rationale: str,
) -> TeacherDecision:
    if not report_id.strip():
        raise ValueError("report_id не может быть пустым.")
    if not teacher_id.strip():
        raise ValueError("teacher_id не может быть пустым.")
    if not isinstance(outcome, TeacherOutcome):
        raise ValueError("Неизвестный outcome преподавательского решения.")
    if not isinstance(rationale, str):
        raise ValueError("rationale должен быть строкой.")
    if outcome is TeacherOutcome.POLICY_VIOLATION and not rationale.strip():
        raise ValueError("Для policy_violation требуется непустое rationale.")
    return TeacherDecision(
        decision_id=str(uuid4()),
        report_id=report_id,
        teacher_id=teacher_id,
        outcome=outcome,
        rationale=rationale,
        created_at=_now(),
    )


def _same_database_path(path: Path, database_path: Path | None) -> bool:
    if database_path is None:
        return False
    try:
        return os.path.samefile(path, database_path)
    except OSError:
        return path.resolve() == database_path.resolve()


def _validate_database_integrity(connection: sqlite3.Connection) -> None:
    integrity = connection.execute("PRAGMA integrity_check").fetchall()
    if len(integrity) != 1 or integrity[0][0] != "ok":
        raise RepositoryIntegrityError("Проверка целостности SQLite не пройдена.")

    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    required_tables = {
        "submissions",
        "jobs",
        "reports",
        "job_attempts",
        "teacher_decisions",
    }
    if not required_tables.issubset(tables):
        raise RepositoryIntegrityError(
            "Резервная копия не содержит полного набора таблиц анализа."
        )
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RepositoryIntegrityError(
            "В резервной копии нарушены связи между записями."
        )


def _ensure_allowed_transition(
    current: JobStatus,
    target: JobStatus,
) -> None:
    allowed = {
        JobStatus.QUEUED: {JobStatus.CANCELLED, JobStatus.FAILED},
        JobStatus.RUNNING: {
            JobStatus.SUCCEEDED,
            JobStatus.FAILED,
            JobStatus.TIMED_OUT,
            JobStatus.CANCELLED,
        },
    }
    if target not in allowed.get(current, set()):
        raise InvalidJobTransition(f"{current.value} -> {target.value}")


def _submission_from_row(row: sqlite3.Row) -> Submission:
    return Submission(
        submission_id=str(row["submission_id"]),
        student_id=str(row["student_id"]),
        assignment_id=str(row["assignment_id"]),
        timestamp=str(row["timestamp"]),
        text=str(row["text"]),
        code=str(row["code"]),
        ai_declaration=AiDeclaration(
            used=bool(row["ai_used"]),
            description=str(row["ai_description"]),
        ),
        content_hash=str(row["content_hash"]),
    )


def _report_from_json(payload: str) -> AnalysisReport:
    data = json.loads(payload)
    feedback = data["rubric_feedback"]
    return AnalysisReport(
        analyzer_id=str(data["analyzer_id"]),
        analyzer_version=str(data["analyzer_version"]),
        rubric_feedback=RubricFeedback(
            score=feedback["score"],
            message=str(feedback["message"]),
        ),
        similarity=data["similarity"],
        evidence=tuple(Evidence(**item) for item in data["evidence"]),
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _process_is_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if getattr(os, "name", None) == "nt":
        return _windows_process_is_alive(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    return True


def _windows_process_is_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    error_access_denied = 5
    error_invalid_parameter = 87
    still_active = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    )
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(
        process_query_limited_information,
        False,
        pid,
    )
    if not handle:
        error_code = ctypes.get_last_error()
        if error_code == error_access_denied:
            return True
        if error_code == error_invalid_parameter:
            return False
        raise ctypes.WinError(error_code)

    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)
