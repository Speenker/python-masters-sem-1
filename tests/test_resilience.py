from __future__ import annotations

import asyncio
import json
import logging
import math

import pytest

from online_school.resilience import (
    DiagnosticEvent,
    PermanentAnalysisError,
    RetryPolicy,
    TransientAnalysisError,
    emit_diagnostic,
    execute_with_retries,
    summarize_diagnostics,
)


def test_retry_policy_uses_capped_exponential_backoff_and_deterministic_jitter() -> None:
    policy = RetryPolicy(
        max_attempts=4,
        base_delay_seconds=1,
        max_delay_seconds=3,
        jitter_fraction=0.25,
        random_value=lambda: 1.0,
    )

    assert [policy.delay_seconds(index) for index in range(1, 5)] == [
        1.25,
        2.5,
        3,
        3,
    ]


@pytest.mark.parametrize(
    "field",
    ["base_delay_seconds", "max_delay_seconds", "jitter_fraction"],
)
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_retry_policy_rejects_non_finite_values(field: str, value: float) -> None:
    with pytest.raises(ValueError, match="конечным числом"):
        RetryPolicy(**{field: value})


def test_permanent_failure_is_not_retried() -> None:
    async def scenario() -> None:
        calls = 0

        def operation(_attempt_no: int) -> str:
            nonlocal calls
            calls += 1
            raise PermanentAnalysisError("invalid_input", "bad input")

        with pytest.raises(PermanentAnalysisError):
            await execute_with_retries(
                operation,
                RetryPolicy(max_attempts=5),
            )
        assert calls == 1

    asyncio.run(scenario())


def test_transient_dependency_failure_retries_then_succeeds() -> None:
    async def scenario() -> None:
        calls = 0
        delays: list[float] = []

        def operation(_attempt_no: int) -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise TransientAnalysisError(
                    "dependency_unavailable",
                    "temporary outage",
                )
            return "ok"

        async def fake_sleep(delay: float) -> None:
            delays.append(delay)

        result = await execute_with_retries(
            operation,
            RetryPolicy(
                max_attempts=3,
                base_delay_seconds=0.1,
                max_delay_seconds=1,
                jitter_fraction=0,
            ),
            sleep=fake_sleep,
        )

        assert result == "ok"
        assert calls == 3
        assert delays == [0.1, 0.2]

    asyncio.run(scenario())


def test_transient_failure_stops_at_max_attempts() -> None:
    async def scenario() -> None:
        calls = 0

        def operation(_attempt_no: int) -> None:
            nonlocal calls
            calls += 1
            raise TransientAnalysisError(
                "dependency_unavailable",
                "temporary outage",
            )

        with pytest.raises(TransientAnalysisError):
            await execute_with_retries(
                operation,
                RetryPolicy(max_attempts=2, base_delay_seconds=0),
            )
        assert calls == 2

    asyncio.run(scenario())


def test_structured_diagnostic_log_omits_untrusted_payload(caplog) -> None:
    event = DiagnosticEvent(
        correlation_id="correlation-1",
        job_id="job-1",
        attempt_no=2,
        status="failed",
        duration_ms=15,
        error_code="plugin_error",
        analyzer_version="1.0",
    )
    secret_payload = "student code TOKEN=do-not-log"

    with caplog.at_level(logging.INFO, logger="online_school.diagnostics"):
        emit_diagnostic(event)

    logged = caplog.records[-1].message
    data = json.loads(logged)
    assert set(data) == {
        "correlation_id",
        "job_id",
        "attempt_no",
        "status",
        "duration_ms",
        "error_code",
        "analyzer_version",
    }
    assert secret_payload not in logged


def test_diagnostic_log_sanitizes_plugin_controlled_labels(caplog) -> None:
    event = DiagnosticEvent(
        correlation_id="correlation-1",
        job_id="job-1",
        attempt_no=1,
        status="failed",
        duration_ms=1,
        error_code="secret=provider-token",
        analyzer_version="student code and secret",
    )

    with caplog.at_level(logging.INFO, logger="online_school.diagnostics"):
        emit_diagnostic(event)

    logged = caplog.records[-1].message
    data = json.loads(logged)
    assert data["error_code"] == "unknown_error"
    assert data["analyzer_version"] == "unknown"
    assert "secret=provider-token" not in logged


def test_diagnostic_summary_counts_status_duration_and_retries() -> None:
    events = [
        DiagnosticEvent("c1", "j1", 2, "failed", 10, "temporary", "1.0"),
        DiagnosticEvent("c1", "j1", 3, "succeeded", 20, None, "1.0"),
    ]

    result = summarize_diagnostics(events).to_dict()

    assert result == {
        "jobs_by_status": {"failed": 1, "succeeded": 1},
        "total_duration_ms": 30,
        "retry_count": 1,
    }
