"""CLI для постоянной истории анализов лабораторной 3."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from online_school.analysis import (
    AnalysisReport,
    AnalysisService,
    DefaultAnalysisContext,
    default_analyzer_registry,
)
from online_school.analysis_repository import (
    IdempotencyConflict,
    SQLiteAnalysisRepository,
)
from online_school.catalog import CatalogError, load_assignments
from online_school.errors import IntakeRejected
from online_school.jobs import (
    AnalysisExecutor,
    AnalysisJob,
    SyncAnalysisAdapter,
    new_analysis_job,
)
from online_school.models import Submission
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
    analyze.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    status = commands.add_parser("status", help="Показать сохранённое состояние job.")
    status.add_argument("job_id")
    status.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))

    report = commands.add_parser("report", help="Прочитать сохранённый отчёт.")
    report.add_argument("job_id")
    report.add_argument("--database", "-d", type=Path, default=Path("data/analysis.sqlite3"))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if str(args.database) != ":memory:":
            args.database.parent.mkdir(parents=True, exist_ok=True)
        with SQLiteAnalysisRepository(args.database) as repository:
            repository.recover_interrupted()
            if args.command == "submit":
                return _submit(args, repository)
            if args.command == "analyze":
                return _analyze(args, repository)
            if args.command == "status":
                return _status(args, repository)
            return _report(args, repository)
    except (OSError, sqlite3.Error) as exc:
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

    repository.mark_running(job.job_id, _now())
    analysis = AnalysisService(default_analyzer_registry())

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
            args.timeout,
        )
    )
    repository.finish_job(result)
    stored = repository.get_job(result.job_id)
    if stored is None:
        raise RuntimeError(f"Сохранённый job «{result.job_id}» исчез.")
    _print_json({"created": True, "job": stored.to_dict()})
    return 0


async def _execute_job(
    adapter: SyncAnalysisAdapter,
    submission: Submission,
    persisted_job: AnalysisJob,
    config: object,
    timeout_seconds: float,
) -> AnalysisJob:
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
            attempt_no=persisted_job.attempt_no,
            idempotency_key=persisted_job.idempotency_key,
        )
        return await executor.wait(persisted_job.job_id)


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


def _print_json(data: dict[str, object]) -> None:
    json.dump(data, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


if __name__ == "__main__":
    raise SystemExit(main())
