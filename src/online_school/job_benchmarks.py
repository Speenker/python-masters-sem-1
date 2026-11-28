"""Сравнение моделей исполнения лабораторной 3."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from online_school.analysis import AnalysisReport, RubricFeedback
from online_school.experiments import load_corpus
from online_school.jobs import AnalysisExecutor, SlowAnalysisAdapter
from online_school.models import Submission


async def _run_delayed_jobs(
    submissions: list[Submission],
    *,
    concurrency: int,
) -> tuple[float, float, int]:
    adapter = SlowAnalysisAdapter(
        AnalysisReport("benchmark", "1", RubricFeedback(None, "benchmark")),
        delay_seconds=0.005,
    )
    started = time.perf_counter()
    async with AnalysisExecutor(
        adapter,
        concurrency_limit=concurrency,
        queue_limit=len(submissions),
        timeout_seconds=2,
    ) as executor:
        jobs = [
            await executor.submit(submission, analyzer_id="benchmark")
            for submission in submissions
        ]
        results = await asyncio.gather(
            *(executor.wait(job.job_id) for job in jobs)
        )
    elapsed = time.perf_counter() - started
    errors = sum(result.status.value != "succeeded" for result in results)
    throughput = len(results) / elapsed if elapsed else 0.0
    return elapsed, throughput, errors


def _cpu_workload(parameters: tuple[int, int]) -> int:
    seed, iterations = parameters
    return sum((index ^ seed) % 97 for index in range(iterations))


def benchmark_execution(submissions: list[Submission]) -> dict[str, object]:
    sequential = asyncio.run(_run_delayed_jobs(submissions, concurrency=1))
    threaded = asyncio.run(_run_delayed_jobs(submissions, concurrency=3))

    cpu_inputs = [(index, 200_000) for index in range(8)]
    started = time.perf_counter()
    sequential_results = [_cpu_workload(parameters) for parameters in cpu_inputs]
    sequential_cpu_seconds = time.perf_counter() - started

    started = time.perf_counter()
    with ProcessPoolExecutor(max_workers=3) as executor:
        process_results = list(executor.map(_cpu_workload, cpu_inputs))
    process_cpu_seconds = time.perf_counter() - started

    return {
        "delayed_jobs": {
            "job_count": len(submissions),
            "delay_seconds_per_job": 0.005,
            "sequential": {
                "wall_seconds": sequential[0],
                "throughput_jobs_per_second": sequential[1],
                "errors": sequential[2],
            },
            "threads": {
                "wall_seconds": threaded[0],
                "throughput_jobs_per_second": threaded[1],
                "errors": threaded[2],
                "concurrency_limit": 3,
            },
        },
        "cpu_jobs": {
            "job_count": len(cpu_inputs),
            "iterations_per_job": 200_000,
            "process_workers": 3,
            "sequential_wall_seconds": sequential_cpu_seconds,
            "process_wall_seconds": process_cpu_seconds,
            "sequential_errors": 0,
            "process_errors": sum(
                left != right
                for left, right in zip(sequential_results, process_results)
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сравнить исполнения для лабораторной 3.")
    parser.add_argument(
        "--corpus",
        type=Path,
        default=Path("examples/similarity_corpus.jsonl"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("reports/lab-3-stage-a-measurements.json"),
    )
    args = parser.parse_args(argv)
    corpus = load_corpus(args.corpus)
    report = benchmark_execution(list(corpus.values())[:20])
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
