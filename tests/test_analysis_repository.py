from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from online_school.analysis import AnalysisReport, RubricFeedback
from online_school.analysis_repository import (
    IdempotencyConflict,
    InMemoryAnalysisRepository,
    InvalidJobTransition,
    SQLiteAnalysisRepository,
    TeacherOutcome,
)
from online_school.jobs import JobStatus, new_analysis_job
from online_school.validation import validate_submission
from tests.conftest import valid_payload


def _report() -> AnalysisReport:
    return AnalysisReport("length", "1.0", RubricFeedback(None, "ok"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture(params=["memory", "sqlite"])
def repository(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "memory":
        repo = InMemoryAnalysisRepository()
    else:
        repo = SQLiteAnalysisRepository(tmp_path / "analysis.sqlite3")
    yield repo
    close = getattr(repo, "close", None)
    if close is not None:
        close()


def test_repository_contract_saves_immutable_submission_and_report(
    repository,
    catalog,
) -> None:
    submission = validate_submission(valid_payload(), catalog)
    repository.add(submission)
    with pytest.raises(ValueError, match="уже есть"):
        repository.add(submission)
    changed_submission = validate_submission(
        valid_payload(code="def add(a, b):\n    return 0\n"),
        catalog,
    )
    with pytest.raises(ValueError, match="уже есть"):
        repository.add(changed_submission)
    assert repository.get(submission.submission_id) == submission
    job = new_analysis_job(
        submission,
        "length",
        {},
        idempotency_key="analysis-1",
    )
    saved_job, created = repository.create_job(job)
    assert created
    repository.mark_running(saved_job.job_id, _now())
    completed = replace(
        saved_job,
        status=JobStatus.SUCCEEDED,
        started_at=_now(),
        finished_at=_now(),
        report=_report(),
    )
    repository.finish_job(completed)
    repository.finish_job(
        replace(completed, finished_at="2026-12-05T00:00:00+00:00")
    )
    with pytest.raises(InvalidJobTransition):
        repository.finish_job(
            replace(
                completed,
                report=AnalysisReport(
                    "different",
                    "1.0",
                    RubricFeedback(None, "different"),
                ),
            )
        )

    assert repository.get(submission.submission_id) == submission
    assert repository.get_job(saved_job.job_id).status is JobStatus.SUCCEEDED
    assert repository.get_report(saved_job.job_id) == _report()
    attempts = repository.get_attempts(saved_job.job_id)
    assert len(attempts) == 1
    assert attempts[0].status is JobStatus.SUCCEEDED


def test_teacher_decisions_are_validated_and_append_only(repository, catalog) -> None:
    submission = validate_submission(valid_payload(), catalog)
    repository.add(submission)
    job, _ = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="teacher-review",
        )
    )
    repository.mark_running(job.job_id, _now())
    repository.finish_job(
        replace(
            job,
            status=JobStatus.SUCCEEDED,
            started_at=_now(),
            finished_at=_now(),
            report=_report(),
        )
    )

    with pytest.raises(ValueError, match="непустое rationale"):
        repository.add_teacher_decision(
            job.job_id,
            "teacher-1",
            TeacherOutcome.POLICY_VIOLATION,
            "  ",
        )

    first = repository.add_teacher_decision(
        job.job_id,
        "teacher-1",
        TeacherOutcome.NEEDS_CLARIFICATION,
        "Попросить пояснить использование шаблона.",
    )
    second = repository.add_teacher_decision(
        job.job_id,
        "teacher-2",
        TeacherOutcome.POLICY_VIOLATION,
        "Не указано происхождение части решения.",
    )

    assert first.decision_id != second.decision_id
    assert first.report_id == second.report_id == job.job_id
    assert repository.get_teacher_decisions(job.job_id) == (first, second)


def test_same_idempotency_key_returns_same_job_or_conflicts(repository, catalog) -> None:
    submission = validate_submission(valid_payload(), catalog)
    repository.add(submission)
    first = new_analysis_job(
        submission,
        "length",
        {},
        idempotency_key="same-key",
    )
    created_job, created = repository.create_job(first)
    repeated_job, repeated_created = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="same-key",
        )
    )

    assert created
    assert not repeated_created
    assert repeated_job.job_id == created_job.job_id

    changed_submission = validate_submission(
        valid_payload(
            submission_id="sub-002",
            student_id="student-2",
            code="def add(a, b):\n    return 0\n",
        ),
        catalog,
    )
    repository.add(changed_submission)
    with pytest.raises(IdempotencyConflict):
        repository.create_job(
            new_analysis_job(
                changed_submission,
                "template",
                {},
                idempotency_key="same-key",
            )
        )


def test_retry_after_failure_uses_new_key_and_increments_attempt(repository, catalog) -> None:
    submission = validate_submission(valid_payload(), catalog)
    repository.add(submission)
    first, _ = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="attempt-1",
        )
    )
    repository.mark_running(first.job_id, _now())
    repository.finish_job(
        replace(
            first,
            status=JobStatus.FAILED,
            finished_at=_now(),
            error_code="adapter_error",
            error_message="failed",
        )
    )

    retry, created = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="attempt-2",
        )
    )
    assert created
    assert retry.attempt_no == 2
    assert retry.job_id != first.job_id
    assert repository.get_job(first.job_id).status is JobStatus.FAILED


def test_sqlite_success_and_report_rollback_together(tmp_path: Path, catalog) -> None:
    database = tmp_path / "rollback.sqlite3"
    submission = validate_submission(valid_payload(), catalog)
    repository = SQLiteAnalysisRepository(database)
    repository.add(submission)
    job, _ = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="rollback-key",
        )
    )
    repository.mark_running(job.job_id, _now())
    repository._connection.execute(
        """
        CREATE TRIGGER reject_success
        BEFORE UPDATE OF status ON jobs
        WHEN NEW.status = 'succeeded'
        BEGIN
            SELECT RAISE(ABORT, 'forced completion failure');
        END
        """
    )

    with pytest.raises(sqlite3.IntegrityError, match="forced completion failure"):
        repository.finish_job(
            replace(
                job,
                status=JobStatus.SUCCEEDED,
                finished_at=_now(),
                report=_report(),
            )
        )

    assert repository.get_job(job.job_id).status is JobStatus.RUNNING
    assert repository.get_report(job.job_id) is None
    repository.close()


def test_sqlite_recovers_interrupted_job_and_persists_history(
    tmp_path: Path,
    catalog,
) -> None:
    database = tmp_path / "restart.sqlite3"
    submission = validate_submission(valid_payload(), catalog)
    repository = SQLiteAnalysisRepository(database)
    repository.add(submission)
    job, _ = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="interrupted-key",
        )
    )
    repository.mark_running(job.job_id, _now())
    assert repository.recover_interrupted() == 0
    assert repository.get_job(job.job_id).status is JobStatus.RUNNING
    repository._connection.execute(
        "UPDATE jobs SET owner_pid = 2147483647 WHERE job_id = ?",
        (job.job_id,),
    )
    repository.close()

    reopened = SQLiteAnalysisRepository(database)
    assert reopened.recover_interrupted() == 1
    recovered = reopened.get_job(job.job_id)
    assert recovered.status is JobStatus.FAILED
    assert recovered.error_code == "interrupted"
    assert reopened.get_report(job.job_id) is None
    assert reopened.get_attempts(job.job_id)[0].error_code == "interrupted"
    recovered = reopened.resume_interrupted(job.job_id)
    attempt_no = reopened.mark_running(job.job_id, _now())
    assert attempt_no == 2
    completed = replace(
        recovered,
        status=JobStatus.SUCCEEDED,
        attempt_no=attempt_no,
        started_at=_now(),
        finished_at=_now(),
        report=_report(),
    )
    reopened.finish_job(completed)
    assert reopened.get_job(job.job_id).status is JobStatus.SUCCEEDED
    assert [attempt.status for attempt in reopened.get_attempts(job.job_id)] == [
        JobStatus.FAILED,
        JobStatus.SUCCEEDED,
    ]
    reopened.close()


def test_computed_result_before_save_can_be_recomputed_without_duplicate_report(
    tmp_path: Path,
    catalog,
) -> None:
    database = tmp_path / "compute-before-save.sqlite3"
    submission = validate_submission(valid_payload(), catalog)
    repository = SQLiteAnalysisRepository(database)
    repository.add(submission)
    job, _ = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="compute-crash",
        )
    )
    repository.mark_running(job.job_id, _now())

    computed_but_not_saved = _report()
    assert computed_but_not_saved == _report()
    repository._connection.execute(
        "UPDATE jobs SET owner_pid = 2147483647 WHERE job_id = ?",
        (job.job_id,),
    )
    repository.close()

    recovered_repository = SQLiteAnalysisRepository(database)
    assert recovered_repository.recover_interrupted() == 1
    interrupted = recovered_repository.get_job(job.job_id)
    assert interrupted.status is JobStatus.FAILED
    assert recovered_repository.get_report(job.job_id) is None

    queued = recovered_repository.resume_interrupted(job.job_id)
    next_attempt = recovered_repository.mark_running(job.job_id, _now())
    recomputed = _report()
    recovered_repository.finish_job(
        replace(
            queued,
            status=JobStatus.SUCCEEDED,
            attempt_no=next_attempt,
            started_at=_now(),
            finished_at=_now(),
            report=recomputed,
        )
    )
    assert recovered_repository.get_report(job.job_id) == recomputed
    assert len(recovered_repository.get_attempts(job.job_id)) == 2
    recovered_repository.close()


def test_saved_result_before_acknowledgement_is_idempotent(
    tmp_path: Path,
    catalog,
) -> None:
    database = tmp_path / "save-before-ack.sqlite3"
    submission = validate_submission(valid_payload(), catalog)
    repository = SQLiteAnalysisRepository(database)
    repository.add(submission)
    job, _ = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="saved-before-ack",
        )
    )
    repository.mark_running(job.job_id, _now())
    completed = replace(
        job,
        status=JobStatus.SUCCEEDED,
        started_at=_now(),
        finished_at=_now(),
        report=_report(),
    )

    repository.finish_job(completed)
    repository.finish_job(
        replace(completed, finished_at="2026-12-05T00:00:00+00:00")
    )
    duplicate, created = repository.create_job(
        new_analysis_job(
            submission,
            "length",
            {},
            idempotency_key="saved-before-ack",
        )
    )

    assert not created
    assert duplicate.job_id == job.job_id
    assert repository.get_report(job.job_id) == _report()
    assert len(repository.get_attempts(job.job_id)) == 1
    assert repository._connection.execute(
        "SELECT COUNT(*) FROM reports WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()[0] == 1
    repository.close()


def test_sqlite_backup_and_restore_preserve_history_and_replace_target(
    tmp_path: Path,
    catalog,
) -> None:
    source_database = tmp_path / "source.sqlite3"
    backup_file = tmp_path / "backups" / "analysis.sqlite3"
    target_database = tmp_path / "target.sqlite3"
    submission = validate_submission(valid_payload(), catalog)

    with SQLiteAnalysisRepository(source_database) as source:
        source.add(submission)
        job, _ = source.create_job(
            new_analysis_job(
                submission,
                "length",
                {},
                idempotency_key="backup-job",
            )
        )
        source.mark_running(job.job_id, _now())
        source.finish_job(
            replace(
                job,
                status=JobStatus.SUCCEEDED,
                started_at=_now(),
                finished_at=_now(),
                report=_report(),
            )
        )
        decision = source.add_teacher_decision(
            job.job_id,
            "teacher-1",
            TeacherOutcome.NEEDS_CLARIFICATION,
            "Уточнить использование шаблона.",
        )
        source.backup_to(backup_file)

    target_only = validate_submission(
        valid_payload(submission_id="target-only", student_id="target-student"),
        catalog,
    )
    with SQLiteAnalysisRepository(target_database) as target:
        target.add(target_only)
        restored_from = target.restore_from(backup_file)

        assert restored_from == backup_file.resolve()
        assert target.get(submission.submission_id) == submission
        assert target.get(target_only.submission_id) is None
        assert target.get_job(job.job_id).status is JobStatus.SUCCEEDED
        assert target.get_report(job.job_id) == _report()
        attempts = target.get_attempts(job.job_id)
        assert len(attempts) == 1
        assert attempts[0].status is JobStatus.SUCCEEDED
        assert target.get_teacher_decisions(job.job_id) == (decision,)


def test_sqlite_restore_rejects_invalid_backup_without_changing_database(
    tmp_path: Path,
    catalog,
) -> None:
    invalid_backup = tmp_path / "invalid.sqlite3"
    invalid_backup.write_text("not a SQLite database", encoding="utf-8")
    submission = validate_submission(valid_payload(), catalog)

    with SQLiteAnalysisRepository(tmp_path / "target.sqlite3") as repository:
        repository.add(submission)
        with pytest.raises(sqlite3.DatabaseError):
            repository.restore_from(invalid_backup)
        assert repository.get(submission.submission_id) == submission
