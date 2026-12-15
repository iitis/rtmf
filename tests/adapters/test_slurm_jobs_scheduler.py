from __future__ import annotations

from typing import Any

from adapters.slurm_adapter.slurm_job_submit_request_builder import (
    SlurmJobSubmitDefaults,
    SlurmJobSubmitRequestBuilder,
)
from adapters.slurm_adapter.slurm_jobs_scheduler import SlurmJobsScheduler
from adapters.slurm_adapter.slurm_request_info import SlurmRequestInfo


class _FakeRestClient:
    def __init__(
        self,
        *,
        submit_response: dict[str, Any] | None = None,
        job_response: Any = None,
    ) -> None:
        self.submitted: list[dict[str, Any]] = []
        self.requested_job_ids: list[str] = []
        self._submit_response = submit_response or {"job_id": "42"}
        self._job_response = job_response

    def submit_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.submitted.append(payload)
        return self._submit_response

    def get_slurm_job(self, job_id: str) -> Any:
        self.requested_job_ids.append(job_id)
        return self._job_response


def _request_info() -> SlurmRequestInfo:
    return SlurmRequestInfo(
        docker_username="docker-user",
        docker_password="docker-password",
        minio_endpoint="http://minio",
        minio_user="minio-user",
        minio_password="minio-password",
        job_executor_user="executor",
        job_executor_group="executor",
        postgres_dsn="postgresql://jobs",
    )


def _scheduler(rest_client: _FakeRestClient) -> SlurmJobsScheduler:
    builder = SlurmJobSubmitRequestBuilder(
        rest_client,  # type: ignore[arg-type]
        defaults=SlurmJobSubmitDefaults(working_directory="/tmp/workspace"),
    )
    return SlurmJobsScheduler(
        request_info=_request_info(),
        builder=builder,
        rest_client=rest_client,  # type: ignore[arg-type]
        working_directory="/tmp/workspace",
    )


def test_single_combination_submits_zero_to_zero_array() -> None:
    rest_client = _FakeRestClient()
    scheduler = _scheduler(rest_client)

    batch = scheduler.submit_simulation_batch(
        simulator_uri="docker://simulator",
        matrix_uri="s3://matrices/one.csv",
        combinations=1,
    )

    assert rest_client.submitted[0]["job"]["array"] == "0-0"
    assert batch.job_id == "42"
    assert batch.sub_job_ids == ["0"]


def test_multiple_combinations_submit_full_array_range() -> None:
    rest_client = _FakeRestClient()
    scheduler = _scheduler(rest_client)

    batch = scheduler.submit_simulation_batch(
        simulator_uri="docker://simulator",
        matrix_uri="s3://matrices/three.csv",
        combinations=3,
    )

    assert rest_client.submitted[0]["job"]["array"] == "0-2"
    assert batch.sub_job_ids == ["0", "1", "2"]


def test_get_job_sub_jobs_returns_zero_for_single_array_task() -> None:
    rest_client = _FakeRestClient(
        job_response={
            "jobs": [
                {
                    "job_id": "42",
                    "array_job_id": "42",
                    "job_state": "RUNNING",
                },
                {
                    "job_id": "43",
                    "array_job_id": "42",
                    "array_task_id": 0,
                    "job_state": "COMPLETED",
                },
            ]
        }
    )
    scheduler = _scheduler(rest_client)

    sub_jobs = scheduler.get_job_sub_jobs("42")

    assert [
        (sub_job.sub_job_id, sub_job.job_id, sub_job.status) for sub_job in sub_jobs
    ] == [("0", "42", "successful")]
