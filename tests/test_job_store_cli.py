from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.conftest import EXAMPLES, ROOT, valid_payload


def _run_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "online_school.job_store_cli", *arguments],
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )


def test_cli_persists_submission_analysis_and_report_across_processes(
    tmp_path: Path,
) -> None:
    submission_file = tmp_path / "submission.json"
    submission_file.write_text(
        json.dumps(valid_payload(), ensure_ascii=False),
        encoding="utf-8",
    )
    database = tmp_path / "state.sqlite3"
    assignments = EXAMPLES / "assignments.json"

    submitted = _run_cli(
        "submit",
        str(submission_file),
        "--assignments",
        str(assignments),
        "--database",
        str(database),
    )
    assert submitted.returncode == 0, submitted.stderr
    assert json.loads(submitted.stdout)["status"] == "accepted"

    analyzed = _run_cli(
        "analyze",
        "sub-001",
        "--assignments",
        str(assignments),
        "--database",
        str(database),
        "--idempotency-key",
        "cli-analysis-key",
    )
    assert analyzed.returncode == 0, analyzed.stderr
    first_result = json.loads(analyzed.stdout)
    assert first_result["created"] is True
    job_id = first_result["job"]["job_id"]
    assert first_result["job"]["status"] == "succeeded"

    repeated = _run_cli(
        "analyze",
        "sub-001",
        "--assignments",
        str(assignments),
        "--database",
        str(database),
        "--idempotency-key",
        "cli-analysis-key",
    )
    assert repeated.returncode == 0, repeated.stderr
    repeated_result = json.loads(repeated.stdout)
    assert repeated_result["created"] is False
    assert repeated_result["job"]["job_id"] == job_id

    status = _run_cli("status", job_id, "--database", str(database))
    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["status"] == "succeeded"

    report = _run_cli("report", job_id, "--database", str(database))
    assert report.returncode == 0, report.stderr
    assert json.loads(report.stdout)["analyzer_id"] == "length"

    failed = _run_cli(
        "analyze",
        "sub-001",
        "--assignments",
        str(assignments),
        "--analyzer",
        "missing",
        "--database",
        str(database),
        "--idempotency-key",
        "failed-attempt-1",
    )
    assert failed.returncode == 0, failed.stderr
    failed_job = json.loads(failed.stdout)["job"]
    assert failed_job["status"] == "failed"
    assert failed_job["attempt_no"] == 1

    retry = _run_cli(
        "analyze",
        "sub-001",
        "--assignments",
        str(assignments),
        "--analyzer",
        "missing",
        "--database",
        str(database),
        "--idempotency-key",
        "failed-attempt-2",
    )
    assert retry.returncode == 0, retry.stderr
    retry_job = json.loads(retry.stdout)["job"]
    assert retry_job["status"] == "failed"
    assert retry_job["attempt_no"] == 2
    assert retry_job["job_id"] != failed_job["job_id"]
