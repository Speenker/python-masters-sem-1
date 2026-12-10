from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from online_school.analysis import (
    AnalysisReport,
    AnalyzerRegistry,
    RubricFeedback,
)
from online_school.analysis_repository import SQLiteAnalysisRepository
from online_school.catalog import Assignment, AssignmentCatalog
from online_school.jobs import JobStatus, new_analysis_job
from online_school.resilience import TransientAnalysisError
from online_school import job_store_cli
from online_school.validation import validate_submission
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
    assert '"correlation_id"' in analyzed.stderr
    assert "def add" not in analyzed.stderr

    diagnostics = _run_cli(
        "diagnostics",
        "--job-id",
        job_id,
        "--database",
        str(database),
    )
    assert diagnostics.returncode == 0, diagnostics.stderr
    diagnostic_report = json.loads(diagnostics.stdout)
    assert diagnostic_report["summary"]["jobs_by_status"] == {"succeeded": 1}
    assert diagnostic_report["summary"]["retry_count"] == 0
    assert diagnostic_report["events"][0]["analyzer_version"] == "1.0"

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
    with SQLiteAnalysisRepository(database) as repository:
        assert len(repository.get_attempts(failed_job["job_id"])) == 1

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


def test_cli_retries_transient_plugin_and_reports_attempt_history(
    tmp_path: Path,
    capsys,
    monkeypatch,
) -> None:
    class FlakyPlugin:
        analyzer_id = "flaky"
        analyzer_version = "2.1"

        def __init__(self) -> None:
            self.calls = 0

        def analyze(self, submission, context):
            self.calls += 1
            if self.calls < 3:
                raise TransientAnalysisError(
                    "dependency_unavailable",
                    "do not log the provider response",
                )
            return AnalysisReport(
                self.analyzer_id,
                self.analyzer_version,
                RubricFeedback(None, "completed"),
            )

    registry = AnalyzerRegistry()
    plugin = FlakyPlugin()
    registry.register(plugin.analyzer_id, lambda: plugin)
    monkeypatch.setattr(job_store_cli, "default_analyzer_registry", lambda: registry)

    submission_file = tmp_path / "submission.json"
    submission_file.write_text(
        json.dumps(valid_payload(), ensure_ascii=False),
        encoding="utf-8",
    )
    database = tmp_path / "retry.sqlite3"
    assignments = EXAMPLES / "assignments.json"
    assert job_store_cli.main(
        [
            "submit",
            str(submission_file),
            "--assignments",
            str(assignments),
            "--database",
            str(database),
        ]
    ) == 0
    capsys.readouterr()

    assert job_store_cli.main(
        [
            "analyze",
            "sub-001",
            "--assignments",
            str(assignments),
            "--analyzer",
            "flaky",
            "--idempotency-key",
            "flaky-retry",
            "--max-attempts",
            "3",
            "--base-delay",
            "0",
            "--jitter",
            "0",
            "--database",
            str(database),
        ]
    ) == 0
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["job"]["status"] == "succeeded"
    assert result["job"]["attempt_no"] == 3
    assert "do not log" not in output.err

    with SQLiteAnalysisRepository(database) as repository:
        job_id = result["job"]["job_id"]
        attempts = repository.get_attempts(job_id)
        assert [attempt.status.value for attempt in attempts] == [
            "failed",
            "failed",
            "succeeded",
        ]
        assert all(attempt.error_code == "dependency_unavailable" for attempt in attempts[:2])
        assert len({attempt.correlation_id for attempt in attempts}) == 1
        assert all(attempt.analyzer_version == "2.1" for attempt in attempts)

    assert job_store_cli.main(
        [
            "diagnostics",
            "--job-id",
            job_id,
            "--database",
            str(database),
        ]
    ) == 0
    diagnostic_output = capsys.readouterr()
    diagnostic = json.loads(diagnostic_output.out)
    assert diagnostic["summary"]["retry_count"] == 2
    assert diagnostic["summary"]["jobs_by_status"] == {"succeeded": 1}


def test_cli_resume_recovers_interrupted_sqlite_job(
    tmp_path: Path,
) -> None:
    database = tmp_path / "resume.sqlite3"
    assignments = EXAMPLES / "assignments.json"
    catalog = AssignmentCatalog((Assignment("py-intro-1", "test"),))
    submission = validate_submission(valid_payload(), catalog)

    with SQLiteAnalysisRepository(database) as repository:
        repository.add(submission)
        job, _ = repository.create_job(
            new_analysis_job(
                submission,
                "length",
                {},
                idempotency_key="resume-key",
            )
        )
        repository.mark_running(job.job_id, "2026-12-04T08:00:00+00:00")
        repository._connection.execute(
            "UPDATE jobs SET owner_pid = 2147483647 WHERE job_id = ?",
            (job.job_id,),
        )

    resumed = _run_cli(
        "resume",
        job.job_id,
        "--assignments",
        str(assignments),
        "--base-delay",
        "0",
        "--database",
        str(database),
    )
    assert resumed.returncode == 0, resumed.stderr
    result = json.loads(resumed.stdout)
    assert result["job"]["status"] == "succeeded"
    assert result["job"]["attempt_no"] == 2
    with SQLiteAnalysisRepository(database) as repository:
        assert [attempt.status for attempt in repository.get_attempts(job.job_id)] == [
            JobStatus.FAILED,
            JobStatus.SUCCEEDED,
        ]


def test_cli_backup_and_restore_preserve_submission_job_and_report(
    tmp_path: Path,
) -> None:
    assignments = EXAMPLES / "assignments.json"
    source_database = tmp_path / "source.sqlite3"
    backup_file = tmp_path / "backups" / "analysis.sqlite3"
    target_database = tmp_path / "target.sqlite3"

    source_submission_file = tmp_path / "source-submission.json"
    source_submission_file.write_text(
        json.dumps(valid_payload(), ensure_ascii=False),
        encoding="utf-8",
    )
    submitted = _run_cli(
        "submit",
        str(source_submission_file),
        "--assignments",
        str(assignments),
        "--database",
        str(source_database),
    )
    assert submitted.returncode == 0, submitted.stderr
    analyzed = _run_cli(
        "analyze",
        "sub-001",
        "--assignments",
        str(assignments),
        "--idempotency-key",
        "backup-analysis",
        "--database",
        str(source_database),
    )
    assert analyzed.returncode == 0, analyzed.stderr
    job_id = json.loads(analyzed.stdout)["job"]["job_id"]

    backed_up = _run_cli(
        "backup",
        str(backup_file),
        "--database",
        str(source_database),
    )
    assert backed_up.returncode == 0, backed_up.stderr
    assert json.loads(backed_up.stdout)["status"] == "backed_up"
    assert backup_file.is_file()

    target_submission_file = tmp_path / "target-submission.json"
    target_submission_file.write_text(
        json.dumps(
            valid_payload(
                submission_id="target-only",
                student_id="target-student",
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    target_submitted = _run_cli(
        "submit",
        str(target_submission_file),
        "--assignments",
        str(assignments),
        "--database",
        str(target_database),
    )
    assert target_submitted.returncode == 0, target_submitted.stderr

    restored = _run_cli(
        "restore",
        str(backup_file),
        "--database",
        str(target_database),
    )
    assert restored.returncode == 0, restored.stderr
    assert json.loads(restored.stdout)["status"] == "restored"
    with SQLiteAnalysisRepository(target_database) as repository:
        assert repository.get("sub-001") is not None
        assert repository.get("target-only") is None
        assert repository.get_job(job_id).status is JobStatus.SUCCEEDED
        assert repository.get_report(job_id) is not None

    restored_status = _run_cli("status", job_id, "--database", str(target_database))
    assert restored_status.returncode == 0, restored_status.stderr
    assert json.loads(restored_status.stdout)["status"] == "succeeded"


def test_cli_manual_teacher_decision_history_and_student_report(
    tmp_path: Path,
) -> None:
    assignments = EXAMPLES / "assignments.json"
    database = tmp_path / "teacher-review.sqlite3"
    submission_file = tmp_path / "submission.json"
    submission_file.write_text(
        json.dumps(
            valid_payload(
                ai_declaration={
                    "used": True,
                    "description": "Использовал помощника для пояснения условий.",
                },
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    submitted = _run_cli(
        "submit",
        str(submission_file),
        "--assignments",
        str(assignments),
        "--database",
        str(database),
    )
    assert submitted.returncode == 0, submitted.stderr
    with SQLiteAnalysisRepository(database) as repository:
        saved_submission = repository.get("sub-001")
        assert saved_submission is not None
        assert saved_submission.ai_declaration.used is True
    analyzed = _run_cli(
        "analyze",
        "sub-001",
        "--assignments",
        str(assignments),
        "--idempotency-key",
        "teacher-review-analysis",
        "--database",
        str(database),
    )
    assert analyzed.returncode == 0, analyzed.stderr
    job_id = json.loads(analyzed.stdout)["job"]["job_id"]

    teacher_report = _run_cli("report", job_id, "--database", str(database))
    assert teacher_report.returncode == 0, teacher_report.stderr
    assert json.loads(teacher_report.stdout)["analyzer_id"] == "length"

    before_review = _run_cli(
        "teacher-decisions",
        job_id,
        "--database",
        str(database),
    )
    assert before_review.returncode == 0, before_review.stderr
    assert json.loads(before_review.stdout)["decisions"] == []

    rejected_decision = _run_cli(
        "teacher-decision",
        job_id,
        "--teacher-id",
        "teacher-1",
        "--outcome",
        "policy_violation",
        "--database",
        str(database),
    )
    assert rejected_decision.returncode == 1
    assert json.loads(rejected_decision.stdout)["error_code"] == (
        "invalid_teacher_decision"
    )

    for teacher_id, outcome, rationale in (
        ("teacher-1", "needs_clarification", "Попросить пояснение."),
        ("teacher-2", "no_issue", ""),
    ):
        saved = _run_cli(
            "teacher-decision",
            job_id,
            "--teacher-id",
            teacher_id,
            "--outcome",
            outcome,
            "--rationale",
            rationale,
            "--database",
            str(database),
        )
        assert saved.returncode == 0, saved.stderr

    history = _run_cli(
        "teacher-decisions",
        job_id,
        "--database",
        str(database),
    )
    assert history.returncode == 0, history.stderr
    decisions = json.loads(history.stdout)["decisions"]
    assert [decision["outcome"] for decision in decisions] == [
        "needs_clarification",
        "no_issue",
    ]

    own_report = _run_cli(
        "student-report",
        "sub-001",
        "--student-id",
        "student-1",
        "--database",
        str(database),
    )
    assert own_report.returncode == 0, own_report.stderr
    student_data = json.loads(own_report.stdout)
    assert student_data["status"] == "available"
    assert student_data["reports"][0]["report_id"] == job_id
    assert "decision" not in student_data
    assert "code" not in student_data

    another_student = _run_cli(
        "student-report",
        "sub-001",
        "--student-id",
        "student-other",
        "--database",
        str(database),
    )
    assert another_student.returncode == 2
    assert json.loads(another_student.stdout)["error_code"] == (
        "submission_not_found"
    )
