from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.use_case.handlers.evaluations import handle_get_evaluation_jobs
from use_case_contracts.dtos import JobInfo, SubJobInfo
from use_case_contracts.errors import ExternalServiceError
from use_case_contracts.messages import GetEvaluationJobs


class _Evaluator:
    def __init__(self, status: str = "optimizing") -> None:
        self.status = status
        self.requested: list[str] = []

    def get_evaluation_status(self, evaluation_id: str) -> str:
        self.requested.append(evaluation_id)
        return self.status


class _Scheduler:
    def __init__(
        self,
        statuses: dict[str, str] | None = None,
        error: Exception | None = None,
        sub_jobs: dict[str, list[SubJobInfo]] | None = None,
        sub_jobs_error: Exception | None = None,
    ) -> None:
        self._statuses = statuses or {}
        self._error = error
        self._sub_jobs = sub_jobs or {}
        self._sub_jobs_error = sub_jobs_error
        self.requested: list[str] = []
        self.requested_sub_jobs: list[str] = []

    def get_job(self, job_id: str) -> JobInfo | None:
        self.requested.append(job_id)
        if self._error is not None:
            raise self._error
        status = self._statuses.get(job_id)
        if status is None:
            return None
        return JobInfo(job_id=job_id, status=status, created_at=None)

    def get_job_sub_jobs(self, job_id: str) -> list[SubJobInfo]:
        self.requested_sub_jobs.append(job_id)
        if self._sub_jobs_error is not None:
            raise self._sub_jobs_error
        return self._sub_jobs.get(job_id, [])


class _Store:
    def __init__(
        self,
        jobs: list[dict] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._jobs = jobs or []
        self._error = error
        self.requested: list[str] = []

    def list_jobs_for_evaluation(self, evaluation_id: str) -> list[dict]:
        self.requested.append(evaluation_id)
        if self._error is not None:
            raise self._error
        return self._jobs


def _job(
    job_id: str = "101",
    *,
    stage: str = "sensitivity",
    iteration: int = 0,
    status: str = "started",
    created_at: datetime | None = None,
) -> dict:
    return {
        "job_id": job_id,
        "stage": stage,
        "iteration": iteration,
        "created_at": created_at,
        "status": status,
    }


def _sub_job(job_id: str, status: str, sub_job_id: str = "0") -> SubJobInfo:
    return SubJobInfo(
        sub_job_id=sub_job_id,
        job_id=job_id,
        status=status,
        params=[],
        repetition=0,
    )


def _handle(evaluator, scheduler, store):
    return handle_get_evaluation_jobs(
        GetEvaluationJobs(evaluation_id="eval-1"),
        evaluator=evaluator,
        scheduler=scheduler,
        evaluations_store=store,
    )


def test_live_status_overrides_started_and_terminal_statuses_skip_scheduler() -> None:
    created_at = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    scheduler = _Scheduler({"101": "running"})
    store = _Store(
        [
            _job("101", status="started", created_at=created_at),
            _job("102", stage="ssbo", iteration=1, status="failed"),
        ]
    )

    result = _handle(_Evaluator(), scheduler, store)

    assert result.evaluation_id == "eval-1"
    assert result.status == "optimizing"
    assert [(job.job_id, job.status) for job in result.jobs] == [
        ("101", "running"),
        ("102", "failed"),
    ]
    assert result.jobs[0].created_at == created_at
    assert scheduler.requested == ["101"]
    assert scheduler.requested_sub_jobs == ["101"]
    assert store.requested == ["eval-1"]


def test_running_sub_job_overrides_waiting_parent_status() -> None:
    scheduler = _Scheduler(
        {"101": "waiting"},
        sub_jobs={
            "101": [
                _sub_job("101", "waiting", "0"),
                _sub_job("101", "running", "1"),
            ]
        },
    )
    store = _Store([_job("101", status="started")])

    result = _handle(_Evaluator(), scheduler, store)

    assert result.jobs[0].status == "running"
    assert scheduler.requested_sub_jobs == ["101"]
    assert scheduler.requested == []


def test_waiting_sub_jobs_keep_job_waiting() -> None:
    scheduler = _Scheduler(
        sub_jobs={
            "101": [
                _sub_job("101", "waiting", "0"),
                _sub_job("101", "waiting", "1"),
            ]
        },
    )
    store = _Store([_job("101", status="started")])

    result = _handle(_Evaluator(), scheduler, store)

    assert result.jobs[0].status == "waiting"


def test_successful_sub_jobs_mark_job_successful() -> None:
    scheduler = _Scheduler(
        sub_jobs={
            "101": [
                _sub_job("101", "successful", "0"),
                _sub_job("101", "successful", "1"),
            ]
        },
    )
    store = _Store([_job("101", status="started")])

    result = _handle(_Evaluator(), scheduler, store)

    assert result.jobs[0].status == "successful"


def test_sub_job_failure_marks_job_failed() -> None:
    scheduler = _Scheduler(
        sub_jobs={
            "101": [
                _sub_job("101", "successful", "0"),
                _sub_job("101", "failed", "1"),
            ]
        },
    )
    store = _Store([_job("101", status="started")])

    result = _handle(_Evaluator(), scheduler, store)

    assert result.jobs[0].status == "failed"


def test_sub_job_lookup_failure_falls_back_to_parent_status() -> None:
    scheduler = _Scheduler(
        {"101": "running"},
        sub_jobs_error=RuntimeError("sub-job endpoint unavailable"),
    )
    store = _Store([_job("101", status="started")])

    result = _handle(_Evaluator(), scheduler, store)

    assert result.jobs[0].status == "running"
    assert scheduler.requested_sub_jobs == ["101"]
    assert scheduler.requested == ["101"]


def test_missing_live_job_maps_started_to_unknown() -> None:
    scheduler = _Scheduler({})
    store = _Store([_job("101", status="started")])

    result = _handle(_Evaluator(), scheduler, store)

    assert result.jobs[0].status == "unknown"


def test_scheduler_failure_falls_back_to_persisted_status() -> None:
    scheduler = _Scheduler(error=RuntimeError("scheduler unavailable"))
    store = _Store([_job("101", status="started")])

    result = _handle(_Evaluator(), scheduler, store)

    assert result.jobs[0].status == "unknown"


def test_store_failure_becomes_external_service_error() -> None:
    evaluator = _Evaluator()
    store = _Store(error=RuntimeError("database unavailable"))

    with pytest.raises(ExternalServiceError, match="Could not read evaluation jobs"):
        _handle(evaluator, _Scheduler(), store)

    assert evaluator.requested == ["eval-1"]
