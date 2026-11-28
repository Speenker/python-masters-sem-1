from __future__ import annotations

import asyncio
import json
from pathlib import Path

from online_school.jobs_cli import run_batch
from tests.conftest import valid_payload


def test_batch_cli_drains_bounded_queue_and_reports_bad_lines(tmp_path: Path) -> None:
    assignments = tmp_path / "assignments.json"
    assignments.write_text(
        json.dumps(
            {"assignments": [{"assignment_id": "py-intro-1", "title": "test"}]}
        ),
        encoding="utf-8",
    )
    submissions = tmp_path / "submissions.jsonl"
    rows = [
        json.dumps(
            valid_payload(
                submission_id=f"sub-{index}",
                student_id=f"student-{index}",
            )
        )
        for index in range(5)
    ]
    rows.insert(2, "{")
    submissions.write_text("\n".join(rows), encoding="utf-8")

    results = asyncio.run(
        run_batch(
            submissions,
            assignments,
            "length",
            concurrency_limit=1,
            queue_limit=1,
            timeout_seconds=2,
        )
    )

    assert len(results) == 6
    assert [item["status"] for item in results] == [
        "succeeded",
        "succeeded",
        "failed",
        "succeeded",
        "succeeded",
        "succeeded",
    ]
    assert results[2]["error_code"] == "format_error"
