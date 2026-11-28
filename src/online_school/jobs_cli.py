"""CLI пакетного запуска анализов с ограниченным исполнителем."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from online_school.analysis import AnalysisService, DefaultAnalysisContext, default_analyzer_registry
from online_school.catalog import load_assignments
from online_school.errors import IntakeRejected
from online_school.jobs import AnalysisExecutor, AnalysisJob, JobRejected, SyncAnalysisAdapter
from online_school.sources import JsonlSubmissionSource
from online_school.validation import validate_submission


async def run_batch(
    input_path: Path,
    assignments_path: Path,
    analyzer_id: str,
    concurrency_limit: int,
    queue_limit: int,
    timeout_seconds: float,
) -> list[dict[str, object]]:
    catalog = load_assignments(assignments_path)
    analysis = AnalysisService(default_analyzer_registry())

    def analyze(submission, selected_analyzer, _cancellation):
        assignment = catalog.get(submission.assignment_id)
        if assignment is None:
            raise ValueError(f"Задание «{submission.assignment_id}» не найдено.")
        return analysis.analyze(
            submission,
            selected_analyzer,
            DefaultAnalysisContext(assignment),
        )

    adapter = SyncAnalysisAdapter(analyze)
    async with AnalysisExecutor(
        adapter,
        concurrency_limit=concurrency_limit,
        queue_limit=queue_limit,
        timeout_seconds=timeout_seconds,
    ) as executor:
        results: list[dict[str, object]] = []
        pending: list[tuple[int, AnalysisJob]] = []

        async def collect_oldest() -> None:
            index, job = pending.pop(0)
            result = await executor.wait(job.job_id)
            results[index] = result.to_dict()

        with JsonlSubmissionSource(input_path) as source:
            for record in source.records():
                result_index = len(results)
                results.append({})
                if record.format_error is not None:
                    results[result_index] = {
                        "line": record.line,
                        "status": "failed",
                        "error_code": "format_error",
                        "error_message": record.format_error,
                    }
                    continue
                if not isinstance(record.payload, dict):
                    results[result_index] = {
                        "line": record.line,
                        "status": "failed",
                        "error_code": "schema_violation",
                        "error_message": "Запись JSONL должна быть объектом.",
                    }
                    continue
                try:
                    submission = validate_submission(record.payload, catalog)
                except IntakeRejected as exc:
                    results[result_index] = {
                        "line": record.line,
                        "status": "failed",
                        "error_code": "schema_violation",
                        "errors": [detail.to_dict() for detail in exc.errors],
                    }
                    continue
                while True:
                    try:
                        job = await executor.submit(
                            submission,
                            analyzer_id=analyzer_id,
                        )
                        break
                    except JobRejected as exc:
                        if exc.code != "queue_full" or not pending:
                            raise
                        await collect_oldest()
                pending.append((result_index, job))
        while pending:
            await collect_oldest()
        return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Запустить пакет анализов.")
    parser.add_argument("file", type=Path)
    parser.add_argument("--assignments", required=True, type=Path)
    parser.add_argument("--analyzer", default="length")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--queue-limit", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    result = asyncio.run(
        run_batch(
            args.file,
            args.assignments,
            args.analyzer,
            args.concurrency,
            args.queue_limit,
            args.timeout,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
