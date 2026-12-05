from __future__ import annotations

import asyncio
import threading

import pytest

from online_school import (
    AnalysisService,
    AnalyzerRegistry,
    AnalysisExecutor,
    AnalysisReport,
    DefaultAnalysisContext,
    JobRejected,
    JobStatus,
    LengthAnalyzer,
    RubricFeedback,
    SlowAnalysisAdapter,
    SyncAnalysisAdapter,
)
from online_school.resilience import PermanentAnalysisError
from tests.conftest import valid_payload
from online_school.validation import validate_submission


def report() -> AnalysisReport:
    return AnalysisReport("test", "1", RubricFeedback(None, "ok"))


@pytest.mark.parametrize("count", [20])
def test_executor_respects_concurrency_limit(count, catalog) -> None:
    async def scenario() -> None:
        three_started = threading.Event()
        release = threading.Event()

        class TrackingAdapter:
            def __init__(self) -> None:
                self.lock = threading.Lock()
                self.active = 0
                self.max_active = 0

            def analyze(self, submission, analyzer_id, cancellation):
                with self.lock:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                    if self.active == 3:
                        three_started.set()
                try:
                    while not release.wait(0.02):
                        if cancellation.is_set():
                            break
                    return report()
                finally:
                    with self.lock:
                        self.active -= 1

        adapter = TrackingAdapter()
        async with AnalysisExecutor(
            adapter,
            concurrency_limit=3,
            queue_limit=count,
            timeout_seconds=2,
        ) as executor:
            jobs = [
                await executor.submit(
                    validate_submission(
                        valid_payload(
                            submission_id=f"job-{index}",
                            student_id=f"student-{index}",
                        ),
                        catalog,
                    ),
                    analyzer_id="test",
                )
                for index in range(count)
            ]
            assert await asyncio.to_thread(three_started.wait, 1)
            assert adapter.max_active == 3
            assert adapter.active == 3
            release.set()
            results = await asyncio.gather(
                *(executor.wait(job.job_id) for job in jobs)
            )
            assert all(job.status is JobStatus.SUCCEEDED for job in results)

    asyncio.run(scenario())


def test_queue_overflow_is_explicit(catalog) -> None:
    async def scenario() -> None:
        release = threading.Event()
        adapter = SlowAnalysisAdapter(report(), release=release)
        async with AnalysisExecutor(
            adapter,
            concurrency_limit=3,
            queue_limit=1,
            timeout_seconds=2,
        ) as executor:
            accepted = [
                await executor.submit(
                    validate_submission(
                        valid_payload(
                            submission_id=f"queued-{index}",
                            student_id=f"student-{index}",
                        ),
                        catalog,
                    ),
                    analyzer_id="test",
                )
                for index in range(4)
            ]
            with pytest.raises(JobRejected, match="переполнена"):
                await executor.submit(
                    validate_submission(
                        valid_payload(submission_id="third", student_id="third"),
                        catalog,
                    ),
                    analyzer_id="test",
                )
            release.set()
            await asyncio.gather(
                *(executor.wait(job.job_id) for job in accepted)
            )

    asyncio.run(scenario())


def test_timeout_and_adapter_error_have_distinct_statuses(catalog) -> None:
    async def scenario() -> None:
        submission = validate_submission(valid_payload(), catalog)
        cancellation_observed = threading.Event()
        async with AnalysisExecutor(
            SlowAnalysisAdapter(
                report(),
                release=threading.Event(),
                cancellation_observed=cancellation_observed,
            ),
            concurrency_limit=1,
            queue_limit=2,
            timeout_seconds=0.01,
        ) as executor:
            job = await executor.submit(submission, analyzer_id="test")
            result = await executor.wait(job.job_id)
            assert result.status is JobStatus.TIMED_OUT
            assert result.error_code == "timeout"
            assert await asyncio.to_thread(cancellation_observed.wait, 1)

        async with AnalysisExecutor(
            SlowAnalysisAdapter(report(), error=ValueError("broken")),
            concurrency_limit=1,
            queue_limit=1,
            timeout_seconds=1,
        ) as executor:
            job = await executor.submit(submission, analyzer_id="test")
            result = await executor.wait(job.job_id)
            assert result.status is JobStatus.FAILED
            assert result.error_code == "adapter_error"

    asyncio.run(scenario())


def test_one_adapter_failure_does_not_cancel_other_jobs(catalog) -> None:
    async def scenario() -> None:
        class FailOnceAdapter:
            def __init__(self) -> None:
                self.calls = 0

            def analyze(self, submission, analyzer_id, cancellation):
                self.calls += 1
                if self.calls == 1:
                    raise ValueError("broken")
                return report()

        submission = validate_submission(valid_payload(), catalog)
        async with AnalysisExecutor(
            FailOnceAdapter(),
            concurrency_limit=2,
            queue_limit=2,
            timeout_seconds=1,
        ) as executor:
            failed = await executor.submit(submission, analyzer_id="test")
            succeeded = await executor.submit(
                validate_submission(
                    valid_payload(submission_id="second", student_id="second"),
                    catalog,
                ),
                analyzer_id="test",
            )
            failed_result, succeeded_result = await asyncio.gather(
                executor.wait(failed.job_id),
                executor.wait(succeeded.job_id),
            )
            assert failed_result.status is JobStatus.FAILED
            assert succeeded_result.status is JobStatus.SUCCEEDED

    asyncio.run(scenario())


def test_cancel_before_start_and_during_execution(catalog) -> None:
    async def scenario() -> None:
        started = threading.Event()
        cancellation_observed = threading.Event()
        release = threading.Event()
        adapter = SlowAnalysisAdapter(
            report(),
            started=started,
            release=release,
            cancellation_observed=cancellation_observed,
        )
        async with AnalysisExecutor(
            adapter,
            concurrency_limit=1,
            queue_limit=2,
            timeout_seconds=2,
        ) as executor:
            first = await executor.submit(
                validate_submission(valid_payload(), catalog),
                analyzer_id="test",
            )
            second = await executor.submit(
                validate_submission(
                    valid_payload(submission_id="second", student_id="second"),
                    catalog,
                ),
                analyzer_id="test",
            )
            assert await asyncio.to_thread(started.wait, 1)
            cancelled_queued = await executor.cancel(second.job_id)
            assert cancelled_queued.status is JobStatus.CANCELLED
            cancelled_running = await executor.cancel(first.job_id)
            assert cancelled_running.status is JobStatus.CANCELLED
            assert await asyncio.to_thread(cancellation_observed.wait, 1)

    asyncio.run(scenario())


def test_shutdown_cooperatively_stops_running_adapter(catalog) -> None:
    async def scenario() -> None:
        started = threading.Event()
        cancellation_observed = threading.Event()
        adapter = SlowAnalysisAdapter(
            report(),
            started=started,
            release=threading.Event(),
            cancellation_observed=cancellation_observed,
        )
        executor = AnalysisExecutor(
            adapter,
            concurrency_limit=1,
            queue_limit=1,
            timeout_seconds=2,
        )
        job = await executor.submit(
            validate_submission(valid_payload(), catalog),
            analyzer_id="test",
        )
        assert await asyncio.to_thread(started.wait, 1)
        await executor.shutdown()
        assert job.status is JobStatus.CANCELLED
        assert cancellation_observed.is_set()

    asyncio.run(scenario())


def test_cancelling_waiter_does_not_cancel_analysis(catalog) -> None:
    async def scenario() -> None:
        started = threading.Event()
        release = threading.Event()
        adapter = SlowAnalysisAdapter(report(), started=started, release=release)
        async with AnalysisExecutor(
            adapter,
            concurrency_limit=1,
            queue_limit=1,
            timeout_seconds=2,
        ) as executor:
            job = await executor.submit(
                validate_submission(valid_payload(), catalog),
                analyzer_id="test",
            )
            assert await asyncio.to_thread(started.wait, 1)
            waiter = asyncio.create_task(executor.wait(job.job_id))
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert job.status is JobStatus.RUNNING
            release.set()
            assert (await executor.wait(job.job_id)).status is JobStatus.SUCCEEDED

    asyncio.run(scenario())


def test_failing_plugin_does_not_corrupt_other_submission(catalog) -> None:
    class BrokenPlugin:
        analyzer_id = "broken-plugin"
        analyzer_version = "1.0"

        def analyze(self, submission, context):
            raise PermanentAnalysisError(
                "plugin_invalid_input",
                "private-token-must-not-be-persisted",
            )

    registry = AnalyzerRegistry()
    registry.register("length", LengthAnalyzer)
    registry.register("broken-plugin", BrokenPlugin)
    service = AnalysisService(registry)

    def analyze(submission, analyzer_id, cancellation):
        assignment = catalog.get(submission.assignment_id)
        assert assignment is not None
        return service.analyze(
            submission,
            analyzer_id,
            DefaultAnalysisContext(assignment),
        )

    async def scenario() -> None:
        submission = validate_submission(valid_payload(), catalog)
        async with AnalysisExecutor(
            SyncAnalysisAdapter(analyze),
            concurrency_limit=2,
            queue_limit=2,
            timeout_seconds=1,
        ) as executor:
            broken = await executor.submit(
                submission,
                analyzer_id="broken-plugin",
            )
            healthy = await executor.submit(
                validate_submission(
                    valid_payload(submission_id="healthy", student_id="healthy"),
                    catalog,
                ),
                analyzer_id="length",
            )
            broken_result, healthy_result = await asyncio.gather(
                executor.wait(broken.job_id),
                executor.wait(healthy.job_id),
            )
            assert broken_result.status is JobStatus.FAILED
            assert broken_result.retryable is False
            assert "private-token" not in (broken_result.error_message or "")
            assert healthy_result.status is JobStatus.SUCCEEDED

    asyncio.run(scenario())
