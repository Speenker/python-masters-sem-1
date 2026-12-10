"""CLI для постоянной истории анализов лабораторной 3."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
import logging
import sqlite3
import sys
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

from online_school.analysis import (
    AnalysisReport,
    AnalysisService,
    DefaultAnalysisContext,
    default_analyzer_registry,
)
from online_school.analysis_repository import (
    IdempotencyConflict,
    RepositoryIntegrityError,
    SQLiteAnalysisRepository,
    TeacherOutcome,
)
from online_school.catalog import AssignmentCatalog, CatalogError, load_assignments
from online_school.errors import IntakeRejected
from online_school.jobs import (
    AnalysisExecutor,
    AnalysisJob,
    JobStatus,
    SyncAnalysisAdapter,
    new_analysis_job,
)
from online_school.models import Submission
from online_school.resilience import (
    DiagnosticEvent,
    RetryPolicy,
    elapsed_milliseconds,
    emit_diagnostic,
    new_correlation_id,
)
from online_school.service import IntakeService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="analysis-state",
        description="Сохранённая история сдач и анализов.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    submit = commands.add_parser("submit", help="Сохранить одну сдачу из JSON.")
    submit.add_argument("file", type=Path)
    submit.add_argument("--assignments", required=True, type=Path)
    submit.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    analyze = commands.add_parser("analyze", help="Запустить или повторить анализ.")
    analyze.add_argument("submission_id")
    analyze.add_argument("--assignments", required=True, type=Path)
    analyze.add_argument("--analyzer", default="length")
    analyze.add_argument("--config", default="{}")
    analyze.add_argument("--idempotency-key", required=True)
    analyze.add_argument("--timeout", type=float, default=10.0)
    _add_retry_options(analyze)
    analyze.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    resume = commands.add_parser(
        "resume",
        help="Повторно запустить прерванное задание.",
    )
    resume.add_argument("job_id")
    resume.add_argument("--assignments", required=True, type=Path)
    resume.add_argument("--config", default="{}")
    resume.add_argument("--timeout", type=float, default=10.0)
    _add_retry_options(resume)
    resume.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    status = commands.add_parser("status", help="Показать сохранённое состояние job.")
    status.add_argument("job_id")
    status.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    report = commands.add_parser("report", help="Прочитать сохранённый отчёт.")
    report.add_argument("job_id")
    report.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    student_report = commands.add_parser(
        "student-report",
        help="Показать отчёты только указанного студента.",
    )
    student_report.add_argument("submission_id")
    student_report.add_argument("--student-id", required=True)
    student_report.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    teacher_decision = commands.add_parser(
        "teacher-decision",
        help="Сохранить отдельное решение преподавателя по отчёту.",
    )
    teacher_decision.add_argument("report_id")
    teacher_decision.add_argument("--teacher-id", required=True)
    teacher_decision.add_argument(
        "--outcome",
        required=True,
        choices=[outcome.value for outcome in TeacherOutcome],
    )
    teacher_decision.add_argument("--rationale", default="")
    teacher_decision.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    teacher_decisions = commands.add_parser(
        "teacher-decisions",
        help="Показать историю решений преподавателей по отчёту.",
    )
    teacher_decisions.add_argument("report_id")
    teacher_decisions.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    diagnostics = commands.add_parser(
        "diagnostics",
        help="Показать безопасный диагностический отчёт.",
    )
    diagnostics.add_argument("--job-id")
    diagnostics.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    backup = commands.add_parser(
        "backup",
        help="Создать проверенную резервную копию базы SQLite.",
    )
    backup.add_argument("destination", type=Path)
    backup.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    restore = commands.add_parser(
        "restore",
        help="Восстановить базу SQLite из резервной копии.",
    )
    restore.add_argument("source", type=Path)
    restore.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))
    return parser


def _add_retry_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--base-delay", type=float, default=0.1)
    parser.add_argument("--max-delay", type=float, default=2.0)
    parser.add_argument("--jitter", type=float, default=0.2)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if str(args.database) != ":memory:":
            args.database.parent.mkdir(parents=True, exist_ok=True)
        with SQLiteAnalysisRepository(args.database) as repository:
            if args.command == "restore":
                source = repository.restore_from(args.source)
                recovered = repository.recover_interrupted()
                _print_json(
                    {
                        "status": "restored",
                        "source": str(source),
                        "database": str(args.database),
                        "recovered_jobs": recovered,
                    }
                )
                return 0
            repository.recover_interrupted()
            if args.command == "backup":
                destination = repository.backup_to(args.destination)
                _print_json(
                    {
                        "status": "backed_up",
                        "database": str(args.database),
                        "backup": str(destination),
                    }
                )
                return 0
            if args.command == "submit":
                return _submit(args, repository)
            if args.command == "analyze":
                return _analyze(args, repository)
            if args.command == "resume":
                return _resume(args, repository)
            if args.command == "status":
                return _status(args, repository)
            if args.command == "report":
                return _report(args, repository)
            if args.command == "student-report":
                return _student_report(args, repository)
            if args.command == "teacher-decision":
                return _teacher_decision(args, repository)
            if args.command == "teacher-decisions":
                return _teacher_decisions(args, repository)
            return _diagnostics(args, repository)
    except (OSError, sqlite3.Error, RepositoryIntegrityError, ValueError) as exc:
        print(f"Ошибка хранилища: {exc}", file=sys.stderr)
        return 2


def _submit(args: argparse.Namespace, repository: SQLiteAnalysisRepository) -> int:
    try:
        catalog = load_assignments(args.assignments)
        payload = json.loads(args.file.read_text(encoding="utf-8"))
    except CatalogError as exc:
        print(f"Не удалось прочитать каталог заданий: {exc.message}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Не удалось прочитать сдачу: {exc}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        _print_json(
            {"status": "rejected", "error_code": "format_error", "error": str(exc)}
        )
        return 1
    if not isinstance(payload, dict):
        _print_json(
            {
                "status": "rejected",
                "error_code": "schema_violation",
                "error": "Сдача должна быть JSON-объектом.",
            }
        )
        return 1
    try:
        outcome = IntakeService(repository, catalog).accept(payload)
    except IntakeRejected as exc:
        _print_json(
            {
                "status": "rejected",
                "errors": [detail.to_dict() for detail in exc.errors],
            }
        )
        return 1
    _print_json({"status": outcome.kind, "submission": outcome.submission.to_dict()})
    return 0


def _analyze(args: argparse.Namespace, repository: SQLiteAnalysisRepository) -> int:
    if not args.idempotency_key.strip():
        _print_json(
            {
                "status": "rejected",
                "error_code": "invalid_idempotency_key",
                "error": "Ключ идемпотентности не может быть пустым.",
            }
        )
        return 1
    try:
        catalog = load_assignments(args.assignments)
    except CatalogError as exc:
        print(f"Не удалось прочитать каталог заданий: {exc.message}", file=sys.stderr)
        return 2
    submission = repository.get(args.submission_id)
    if submission is None:
        _print_json(
            {
                "status": "not_found",
                "error_code": "submission_not_found",
                "submission_id": args.submission_id,
            }
        )
        return 2
    assignment = catalog.get(submission.assignment_id)
    if assignment is None:
        _print_json(
            {
                "status": "rejected",
                "error_code": "assignment_not_found",
                "assignment_id": submission.assignment_id,
            }
        )
        return 1
    try:
        config: Any = json.loads(args.config)
    except json.JSONDecodeError as exc:
        _print_json(
            {
                "status": "rejected",
                "error_code": "invalid_config",
                "error": str(exc),
            }
        )
        return 1
    if args.timeout <= 0:
        _print_json(
            {
                "status": "rejected",
                "error_code": "invalid_timeout",
                "error": "Тайм-аут должен быть положительным.",
            }
        )
        return 1
    try:
        retry_policy = _retry_policy(args)
    except ValueError as exc:
        _print_json(
            {
                "status": "rejected",
                "error_code": "invalid_retry_policy",
                "error": str(exc),
            }
        )
        return 1

    candidate = new_analysis_job(
        submission,
        args.analyzer,
        config,
        idempotency_key=args.idempotency_key,
    )
    try:
        job, created = repository.create_job(candidate)
    except IdempotencyConflict as exc:
        _print_json(
            {
                "status": "conflict",
                "error_code": "idempotency_conflict",
                "error": str(exc),
            }
        )
        return 1
    if not created:
        _print_json({"created": False, "job": job.to_dict()})
        return 0

    return _process_job(
        job,
        submission,
        catalog,
        repository,
        args.timeout,
        retry_policy,
        config,
        created=True,
    )


def _resume(args: argparse.Namespace, repository: SQLiteAnalysisRepository) -> int:
    if args.timeout <= 0:
        _print_json(
            {
                "status": "rejected",
                "error_code": "invalid_timeout",
                "error": "Тайм-аут должен быть положительным.",
            }
        )
        return 1
    try:
        retry_policy = _retry_policy(args)
        catalog = load_assignments(args.assignments)
        config: Any = json.loads(args.config)
    except (ValueError, CatalogError, json.JSONDecodeError) as exc:
        message = exc.message if isinstance(exc, CatalogError) else str(exc)
        _print_json(
            {
                "status": "rejected",
                "error_code": "invalid_resume_options",
                "error": message,
            }
        )
        return 1
    job = repository.get_job(args.job_id)
    if job is None:
        _print_json({"status": "not_found", "error_code": "job_not_found"})
        return 2
    if job.status is JobStatus.SUCCEEDED:
        _print_json({"created": False, "job": job.to_dict()})
        return 0
    if job.status is not JobStatus.FAILED or job.error_code != "interrupted":
        _print_json(
            {
                "status": "rejected",
                "error_code": "job_not_interrupted",
                "job": job.to_dict(),
            }
        )
        return 1
    submission = repository.get(job.submission_id)
    if submission is None:
        _print_json({"status": "not_found", "error_code": "submission_not_found"})
        return 2
    requested_job = new_analysis_job(
        submission,
        job.analyzer_id,
        config,
        idempotency_key=job.idempotency_key or "",
        job_id=job.job_id,
    )
    if requested_job.config_hash != job.config_hash:
        _print_json(
            {
                "status": "conflict",
                "error_code": "config_mismatch",
                "error": "Для resume нужна исходная конфигурация анализа.",
            }
        )
        return 1
    if len(repository.get_attempts(job.job_id)) >= retry_policy.max_attempts:
        _print_json(
            {
                "status": "failed",
                "error_code": "max_attempts_exhausted",
                "job": job.to_dict(),
            }
        )
        return 1
    job = repository.resume_interrupted(job.job_id)
    return _process_job(
        job,
        submission,
        catalog,
        repository,
        args.timeout,
        retry_policy,
        config,
        created=False,
    )


def _process_job(
    job: AnalysisJob,
    submission: Submission,
    catalog: AssignmentCatalog,
    repository: SQLiteAnalysisRepository,
    timeout_seconds: float,
    retry_policy: RetryPolicy,
    config: object,
    *,
    created: bool,
) -> int:
    assignment = catalog.get(submission.assignment_id)
    if assignment is None:
        _print_json(
            {
                "status": "rejected",
                "error_code": "assignment_not_found",
                "assignment_id": submission.assignment_id,
            }
        )
        return 1
    registry = default_analyzer_registry()
    registry.load_entry_points()
    analysis = AnalysisService(registry)
    try:
        analyzer_version = registry.create(job.analyzer_id).analyzer_version
    except LookupError:
        analyzer_version = "unknown"

    def run_analysis(
        selected_submission: Submission,
        analyzer_id: str,
        _cancellation: threading.Event,
    ) -> AnalysisReport:
        return analysis.analyze(
            selected_submission,
            analyzer_id,
            DefaultAnalysisContext(assignment),
        )

    adapter = SyncAnalysisAdapter(run_analysis)
    result = asyncio.run(
        _execute_job(
            adapter,
            submission,
            job,
            config,
            timeout_seconds,
            retry_policy,
            analyzer_version,
            repository,
        )
    )
    stored = repository.get_job(result.job_id)
    if stored is None:
        raise RuntimeError(f"Сохранённый job «{result.job_id}» исчез.")
    _print_json({"created": created, "job": stored.to_dict()})
    return 0


async def _execute_job(
    adapter: SyncAnalysisAdapter,
    submission: Submission,
    persisted_job: AnalysisJob,
    config: object,
    timeout_seconds: float,
    retry_policy: RetryPolicy,
    analyzer_version: str,
    repository: SQLiteAnalysisRepository,
) -> AnalysisJob:
    correlation_id = new_correlation_id()
    existing_attempts = len(repository.get_attempts(persisted_job.job_id))
    for attempt_index in range(
        existing_attempts + 1,
        retry_policy.max_attempts + 1,
    ):
        attempt_no = repository.mark_running(
            persisted_job.job_id,
            _now(),
            correlation_id=correlation_id,
            analyzer_version=analyzer_version,
        )
        started = perf_counter()
        async with AnalysisExecutor(
            adapter,
            concurrency_limit=1,
            queue_limit=1,
            timeout_seconds=timeout_seconds,
        ) as executor:
            await executor.submit(
                submission,
                analyzer_id=persisted_job.analyzer_id,
                config=config,
                job_id=persisted_job.job_id,
                attempt_no=attempt_no,
                idempotency_key=persisted_job.idempotency_key,
            )
            result = await executor.wait(persisted_job.job_id)
        duration_ms = elapsed_milliseconds(started)
        event = DiagnosticEvent(
            correlation_id=correlation_id,
            job_id=result.job_id,
            attempt_no=attempt_no,
            status=result.status.value,
            duration_ms=duration_ms,
            error_code=result.error_code,
            analyzer_version=analyzer_version,
        )
        emit_diagnostic(event)
        if result.retryable and attempt_index < retry_policy.max_attempts:
            repository.finish_retryable_attempt(result, _now(), duration_ms)
            await asyncio.sleep(retry_policy.delay_seconds(attempt_index))
            continue
        repository.finish_job(result, duration_ms=duration_ms)
        stored = repository.get_job(result.job_id)
        if stored is None:
            raise RuntimeError(f"Сохранённый job «{result.job_id}» исчез.")
        return stored
    raise RuntimeError("Попытки завершились без сохранённого состояния.")


def _retry_policy(args: argparse.Namespace) -> RetryPolicy:
    return RetryPolicy(
        max_attempts=args.max_attempts,
        base_delay_seconds=args.base_delay,
        max_delay_seconds=args.max_delay,
        jitter_fraction=args.jitter,
    )


def _diagnostics(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> int:
    jobs = repository.list_jobs()
    if args.job_id is not None:
        jobs = tuple(job for job in jobs if job.job_id == args.job_id)
        if not jobs:
            _print_json({"status": "not_found", "error_code": "job_not_found"})
            return 2
    status_counts = Counter(job.status.value for job in jobs)
    events: list[DiagnosticEvent] = []
    retry_count = 0
    total_duration_ms = 0
    for job in jobs:
        attempts = repository.get_attempts(job.job_id)
        retry_count += max(0, len(attempts) - 1)
        for attempt in attempts:
            duration_ms = attempt.duration_ms or 0
            total_duration_ms += duration_ms
            events.append(
                DiagnosticEvent(
                    correlation_id=attempt.correlation_id,
                    job_id=attempt.job_id,
                    attempt_no=attempt.attempt_no,
                    status=attempt.status.value,
                    duration_ms=duration_ms,
                    error_code=attempt.error_code,
                    analyzer_version=attempt.analyzer_version,
                )
            )
    _print_json(
        {
            "summary": {
                "jobs_by_status": dict(sorted(status_counts.items())),
                "total_duration_ms": total_duration_ms,
                "retry_count": retry_count,
            },
            "events": [event.to_dict() for event in events],
        }
    )
    return 0


def _status(args: argparse.Namespace, repository: SQLiteAnalysisRepository) -> int:
    job = repository.get_job(args.job_id)
    if job is None:
        _print_json({"status": "not_found", "error_code": "job_not_found"})
        return 2
    _print_json(job.to_dict())
    return 0


def _report(args: argparse.Namespace, repository: SQLiteAnalysisRepository) -> int:
    job = repository.get_job(args.job_id)
    if job is None:
        _print_json({"status": "not_found", "error_code": "job_not_found"})
        return 2
    report = repository.get_report(args.job_id)
    if report is None:
        _print_json(
            {
                "status": "unavailable",
                "job_status": job.status.value,
                "error_code": job.error_code,
                "error_message": job.error_message,
            }
        )
        return 1
    _print_json(report.to_dict())
    return 0


def _student_report(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> int:
    submission = repository.get(args.submission_id)
    if submission is None or submission.student_id != args.student_id:
        _print_json({"status": "not_found", "error_code": "submission_not_found"})
        return 2
    reports = []
    for job in repository.list_jobs():
        if job.submission_id != submission.submission_id:
            continue
        report = repository.get_report(job.job_id)
        if report is not None:
            reports.append({"report_id": job.job_id, "report": report.to_dict()})
    _print_json(
        {
            "status": "available" if reports else "unavailable",
            "submission_id": submission.submission_id,
            "reports": reports,
        }
    )
    return 0 if reports else 1


def _teacher_decision(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> int:
    try:
        decision = repository.add_teacher_decision(
            args.report_id,
            args.teacher_id,
            TeacherOutcome(args.outcome),
            args.rationale,
        )
    except KeyError:
        _print_json({"status": "not_found", "error_code": "report_not_found"})
        return 2
    except ValueError as exc:
        _print_json(
            {
                "status": "rejected",
                "error_code": "invalid_teacher_decision",
                "error": str(exc),
            }
        )
        return 1
    _print_json({"status": "saved", "decision": decision.to_dict()})
    return 0


def _teacher_decisions(
    args: argparse.Namespace,
    repository: SQLiteAnalysisRepository,
) -> int:
    if repository.get_report(args.report_id) is None:
        _print_json({"status": "not_found", "error_code": "report_not_found"})
        return 2
    decisions = repository.get_teacher_decisions(args.report_id)
    _print_json(
        {
            "report_id": args.report_id,
            "decisions": [decision.to_dict() for decision in decisions],
        }
    )
    return 0


def _print_json(data: dict[str, object]) -> None:
    json.dump(data, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


if __name__ == "__main__":
    raise SystemExit(main())
