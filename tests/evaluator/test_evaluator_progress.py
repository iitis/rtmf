from __future__ import annotations

import tempfile
import threading
import time
from typing import Any

import pytest

from services.evaluator.core.errors import EvaluationNotFound, ValidationError
from services.evaluator.core.evaluator_service import EvaluatorService
from use_case_contracts.dtos import (
    MonteCarloFilteringResult,
    MonteCarloFilteringStatistic,
)


class _FakeStore:
    """In-memory stand-in for the PostgreSQL evaluations store."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.saves: list[dict[str, Any]] = []
        self.progress_updates: list[dict[str, Any]] = []
        self.jobs: list[tuple[str, str, str, int | None]] = []
        self.job_counts_result: dict[str, int] = {}
        self.fail_progress = False

    def load_all(self) -> dict[str, dict[str, Any]]:
        return {key: dict(value) for key, value in self.rows.items()}

    def load(self, evaluation_id: str) -> dict[str, Any] | None:
        row = self.rows.get(evaluation_id)
        return dict(row) if row is not None else None

    def save(self, evaluation_id: str, data: dict[str, Any]) -> None:
        merged = self.rows.get(evaluation_id, {})
        merged.update(data)
        merged.setdefault("created_at", 0.0)
        self.rows[evaluation_id] = merged
        # Keep the history of writes: the status the evaluation had at each
        # point in time is only visible here.
        self.saves.append(dict(merged))

    def update_progress(
        self,
        evaluation_id: str,
        *,
        status: str,
        stage: str | None,
        iteration: int,
        best_value: float | None,
        ssbo_history: list[dict],
    ) -> None:
        self.progress_updates.append(
            {
                "evaluation_id": evaluation_id,
                "status": status,
                "stage": stage,
                "iteration": iteration,
                "best_value": best_value,
                "history_length": len(ssbo_history),
            }
        )
        if self.fail_progress:
            raise RuntimeError("database is down")
        row = self.rows.setdefault(evaluation_id, {})
        row["status"] = status
        row["stage"] = stage
        row["iteration"] = iteration
        row["best_value"] = best_value
        row["ssbo_history"] = list(ssbo_history)

    def record_job(
        self,
        evaluation_id: str,
        job_id: str,
        *,
        stage: str,
        iteration: int = 0,
    ) -> None:
        self.jobs.append((evaluation_id, job_id, stage, iteration))

    def job_counts(self, evaluation_id: str) -> dict[str, int]:
        return dict(self.job_counts_result)


def _service(
    store: _FakeStore | None, simulator_repository: Any | None = None
) -> EvaluatorService:
    return EvaluatorService(
        jobs_scheduler=None,  # type: ignore[arg-type]
        simulator_repository=simulator_repository,  # type: ignore[arg-type]
        jobs_repository=None,  # type: ignore[arg-type]
        results_repository=None,  # type: ignore[arg-type]
        analytics=None,  # type: ignore[arg-type]
        parser=None,  # type: ignore[arg-type]
        matrix_generator=None,  # type: ignore[arg-type]
        state_store=store,  # type: ignore[arg-type]
    )


def _running_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "status": "optimizing",
        "simulator_id": "7",
        "created_at": 1000.0,
        "stage": "optimizing",
        "iteration": 2,
        "kmax": 30,
        "best_value": 0.25,
        "best_params": {"x": 1.5},
        "important_parameters": ["x"],
        "importance_method": "monte_carlo_filtering",
        "output_column": "out",
        "aggregation": "mean",
        "config": {
            "kmax": 30,
            "number_of_repetitions": 128,
            "importance_method": "monte_carlo_filtering",
            "mcf_threshold": 1.5,
        },
        "problem": {
            "names": ["x"],
            "bounds": [[0.0, 1.0]],
            "output": "out",
        },
        "ssbo_history": [
            {"iteration": 1, "best_value": 0.5, "new_point": [0.1], "new_value": 0.5},
            {"iteration": 2, "best_value": 0.25, "new_point": [0.2], "new_value": 0.25},
        ],
        "final_result": None,
        "error": None,
    }
    row.update(overrides)
    return row


class TestEvaluationStartup:
    def test_interrupted_evaluations_are_marked_failed_on_load(self) -> None:
        store = _FakeStore()
        store.rows["eval-1"] = _running_row()

        _service(store)

        row = store.rows["eval-1"]
        assert row["status"] == "failed"
        assert row["stage"] == "failed"
        assert row["error"] == "Interrupted by restart"
        assert row["final_result"]["details"]["error"] == "Interrupted by restart"
        # Progress recorded before the interruption is preserved.
        assert len(row["ssbo_history"]) == 2
        assert row["iteration"] == 2

    def test_successful_evaluations_are_left_untouched(self) -> None:
        store = _FakeStore()
        store.rows["eval-1"] = _running_row(
            status="success",
            final_result={"evaluation_id": "eval-1", "status": "success"},
        )

        _service(store)

        assert store.rows["eval-1"]["status"] == "success"
        assert store.rows["eval-1"]["error"] is None
        # Reconciliation must not overwrite a stage a finished run already set.
        assert store.rows["eval-1"]["stage"] == "optimizing"

    def test_failed_evaluations_are_not_reprocessed(self) -> None:
        store = _FakeStore()
        store.rows["eval-1"] = _running_row(status="failed", error="boom")

        _service(store)

        assert store.rows["eval-1"]["final_result"] is None


class TestEvaluationProgress:
    def test_progress_reports_live_state_from_store(self) -> None:
        store = _FakeStore()
        service = _service(store)
        store.rows["eval-1"] = _running_row()

        progress = service.get_evaluation_progress("eval-1")

        assert progress.evaluation_id == "eval-1"
        assert progress.status == "optimizing"
        assert progress.stage == "optimizing"
        assert progress.iteration == 2
        assert progress.kmax == 30
        assert progress.best_value == 0.25
        assert progress.important_parameters == ["x"]
        assert progress.importance_method == "monte_carlo_filtering"
        assert progress.output_column == "out"
        assert progress.aggregation == "mean"
        assert progress.config["number_of_repetitions"] == 128
        assert progress.problem["bounds"] == [[0.0, 1.0]]
        assert len(progress.ssbo_history) == 2

    def test_progress_includes_job_counts(self) -> None:
        store = _FakeStore()
        service = _service(store)
        store.rows["eval-1"] = _running_row()
        store.job_counts_result = {"sensitivity": 1, "ssbo": 12}

        progress = service.get_evaluation_progress("eval-1")

        assert progress.jobs_submitted == 13
        assert progress.jobs_by_stage == {"sensitivity": 1, "ssbo": 12}

    def test_progress_survives_failing_job_count_lookup(self) -> None:
        store = _FakeStore()
        service = _service(store)
        store.rows["eval-1"] = _running_row()

        def _boom(evaluation_id: str) -> dict[str, int]:
            raise RuntimeError("count query failed")

        store.job_counts = _boom  # type: ignore[assignment]

        progress = service.get_evaluation_progress("eval-1")

        assert progress.jobs_submitted == 0
        assert progress.iteration == 2

    def test_progress_for_early_stage_reports_no_iterations(self) -> None:
        store = _FakeStore()
        service = _service(store)
        store.rows["eval-1"] = {
            "status": "simulating",
            "simulator_id": "7",
            "created_at": 1.0,
            "stage": "simulating",
            "iteration": 0,
            "kmax": 30,
            "ssbo_history": [],
        }

        progress = service.get_evaluation_progress("eval-1")

        assert progress.status == "simulating"
        assert progress.iteration == 0
        assert progress.best_value is None
        assert progress.ssbo_history == []

    def test_progress_for_unknown_evaluation_raises(self) -> None:
        service = _service(_FakeStore())

        with pytest.raises(EvaluationNotFound):
            service.get_evaluation_progress("missing")

    def test_progress_falls_back_to_memory_without_store(self) -> None:
        # evaluate() runs the pipeline on a background thread, so hold it in
        # the simulator lookup: otherwise it can fail over to "failed" before
        # the assertion below reads the freshly queued state.
        release = threading.Event()
        service = _service(None, _BlockingSimulatorRepo(release))
        evaluation_id = service.evaluate("7", kmax=5)

        progress = service.get_evaluation_progress(evaluation_id)

        assert progress.status == "queued"
        assert progress.kmax == 5
        assert progress.iteration == 0
        assert progress.ssbo_history == []

        release.set()
        _await_terminal(service, evaluation_id)


class TestPublishProgress:
    def test_publish_progress_updates_store_and_derives_best_value(
        self,
    ) -> None:
        store = _FakeStore()
        service = _service(store)
        evaluation_id = service.evaluate("7", kmax=3)

        service._publish_progress(  # noqa: SLF001 - exercising the hot path
            evaluation_id,
            [
                {"iteration": 0, "best_value": 0.9},
                {"iteration": 1, "best_value": 0.4},
                {"iteration": 2, "best_value": 0.6},
            ],
        )

        update = store.progress_updates[-1]
        assert update["evaluation_id"] == evaluation_id
        assert update["iteration"] == 3
        # Best value is the minimum seen so far, not the latest one.
        assert update["best_value"] == 0.4
        assert update["history_length"] == 3
        assert store.rows[evaluation_id]["ssbo_history"][-1]["iteration"] == 2

    def test_publish_progress_survives_store_failure(self) -> None:
        store = _FakeStore()
        service = _service(store)
        evaluation_id = service.evaluate("7", kmax=3)
        store.fail_progress = True

        # A database hiccup must not abort the optimization.
        service._publish_progress(  # noqa: SLF001
            evaluation_id, [{"iteration": 0, "best_value": 0.5}]
        )
        assert store.progress_updates  # the attempt was made

        # Once the store recovers, the next flush persists the full history.
        store.fail_progress = False
        service._publish_progress(  # noqa: SLF001
            evaluation_id,
            [
                {"iteration": 0, "best_value": 0.5},
                {"iteration": 1, "best_value": 0.25},
            ],
        )
        progress = service.get_evaluation_progress(evaluation_id)
        assert len(progress.ssbo_history) == 2
        assert progress.iteration == 2
        assert progress.best_value == 0.25

    def test_publish_progress_ignores_unknown_evaluation(self) -> None:
        store = _FakeStore()
        service = _service(store)

        service._publish_progress("nope", [{"iteration": 0}])  # noqa: SLF001

        assert store.progress_updates == []

    def test_publish_progress_uses_store_state_when_not_owned(self) -> None:
        store = _FakeStore()
        service = _service(store)
        # A persisted row this instance does not hold in memory, e.g. an
        # evaluation whose pipeline outlived the owning process.
        store.rows["eval-1"] = _running_row()

        service._publish_progress(  # noqa: SLF001
            "eval-1",
            [
                {"iteration": 0, "best_value": 0.5},
                {"iteration": 1, "best_value": 0.25},
            ],
        )

        update = store.progress_updates[-1]
        assert update["status"] == "optimizing"
        assert update["stage"] == "optimizing"
        assert update["iteration"] == 2
        assert update["best_value"] == 0.25


class TestRecordJob:
    def test_record_job_is_never_fatal(self) -> None:
        store = _FakeStore()

        def _boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("cannot insert job link")

        store.record_job = _boom  # type: ignore[assignment]
        service = _service(store)

        service._record_job("eval-1", "42", stage="ssbo", iteration=3)  # noqa: SLF001

    def test_record_job_without_store_is_a_noop(self) -> None:
        service = _service(None)

        service._record_job("eval-1", "42", stage="ssbo")  # noqa: SLF001


class _JobInfo:
    def __init__(self, status: str) -> None:
        self.status = status


class _FakeScheduler:
    def __init__(self, statuses: list[object]) -> None:
        self._statuses = list(statuses)
        self.calls = 0

    def get_job(self, job_id: str) -> object:
        self.calls += 1
        value = self._statuses.pop(0) if self._statuses else "successful"
        if isinstance(value, Exception):
            raise value
        return _JobInfo(str(value))


class TestAwaitJob:
    def _service_with_scheduler(self, statuses: list[object]):
        scheduler = _FakeScheduler(statuses)
        service = EvaluatorService(
            jobs_scheduler=scheduler,  # type: ignore[arg-type]
            simulator_repository=None,  # type: ignore[arg-type]
            jobs_repository=None,  # type: ignore[arg-type]
            results_repository=None,  # type: ignore[arg-type]
            analytics=None,  # type: ignore[arg-type]
            parser=None,  # type: ignore[arg-type]
            matrix_generator=None,  # type: ignore[arg-type]
            state_store=None,
        )
        return service, scheduler

    def test_returns_immediately_when_job_is_already_finished(self) -> None:
        service, scheduler = self._service_with_scheduler(["successful"])

        job_info = service._await_job("eval-1", "42", poll_interval=0)  # noqa: SLF001

        assert job_info.status == "successful"
        assert scheduler.calls == 1

    def test_polls_until_the_job_finishes(self) -> None:
        service, scheduler = self._service_with_scheduler(
            ["running", "pending", "success"]
        )

        job_info = service._await_job("eval-1", "42", poll_interval=0)  # noqa: SLF001

        assert job_info.status == "success"
        assert scheduler.calls == 3

    def test_transient_scheduler_error_is_retried(self) -> None:
        service, scheduler = self._service_with_scheduler(
            [RuntimeError("scheduler restarting"), "running", "successful"]
        )

        job_info = service._await_job("eval-1", "42", poll_interval=0)  # noqa: SLF001

        assert job_info.status == "successful"
        assert scheduler.calls == 3

    def test_failed_job_status_is_reported(self) -> None:
        service, _scheduler = self._service_with_scheduler(["failed"])

        job_info = service._await_job("eval-1", "42", poll_interval=0)  # noqa: SLF001

        assert job_info.status == "failed"


class TestTerminalStage:
    """`stage` must stop reporting an active phase once a run ends.

    Otherwise the detail page renders "optimizing" next to a finished or
    failed outcome badge, which reads as if work is still in flight.
    """

    def test_pipeline_failure_marks_stage_failed(self) -> None:
        store = _FakeStore()
        service = _service(store)

        # simulator_repository is None, so _run_pipeline raises on its first
        # statement and lands in the failure branch.
        evaluation_id = service.evaluate("7")

        _await_terminal(service, evaluation_id)
        row = store.rows[evaluation_id]

        assert row["status"] == "failed"
        assert row["stage"] == "failed"
        assert row["error"]

    def test_success_marks_stage_finished(self) -> None:
        store = _FakeStore()
        service = _pipeline_service(store)

        evaluation_id = service.evaluate("7", kmax=1)

        _await_terminal(service, evaluation_id)
        row = store.rows[evaluation_id]

        assert row["status"] == "success"
        # Not "optimizing": the run is over.
        assert row["stage"] == "finished"
        assert row["final_result"]["status"] == "success"

    def test_terminal_stage_never_regresses_to_a_running_phase(self) -> None:
        store = _FakeStore()
        service = _pipeline_service(store)

        evaluation_id = service.evaluate("7", kmax=1)
        _await_terminal(service, evaluation_id)

        # No later write may put the stage back to an in-flight value.
        assert store.rows[evaluation_id]["stage"] == "finished"


class TestJobIterations:
    """`evaluation_job.iteration` must be a real, zero-based optimizer iteration."""

    def test_ssbo_jobs_record_the_iteration_they_belong_to(self) -> None:
        store = _FakeStore()
        service = _pipeline_service(store)

        evaluation_id = service.evaluate("7", kmax=1)
        _await_terminal(service, evaluation_id)

        ssbo = [entry for entry in store.jobs if entry[2] == "ssbo"]
        sensitivity = [entry for entry in store.jobs if entry[2] == "sensitivity"]

        # The sensitivity phase has no iteration, so it records the neutral 0.
        assert sensitivity
        assert all(entry[3] == 0 for entry in sensitivity)

        iterations = [entry[3] for entry in ssbo]
        assert iterations, "no ssbo jobs recorded"
        # No -1 sentinel, within the optimizer's range, monotonically
        # non-decreasing, and the first batch is the real iteration 0.
        assert -1 not in iterations
        assert iterations == sorted(iterations)
        assert min(iterations) == 0
        assert max(iterations) <= 1


def _await_terminal(
    service: EvaluatorService, evaluation_id: str, timeout: float = 10.0
) -> str:
    """Poll until the background pipeline reaches a terminal status."""

    deadline = time.time() + timeout
    while time.time() < deadline:
        status = service.get_evaluation_status(evaluation_id)
        if status in {"success", "failed"}:
            return status
        time.sleep(0.01)
    raise AssertionError(
        f"Evaluation '{evaluation_id}' did not reach a terminal status; "
        f"last was '{service.get_evaluation_status(evaluation_id)}'"
    )


# --- Fakes for driving a whole evaluation to the success branch ----------


class _BlockingSimulatorRepo:
    """Holds the pipeline inside its first statement until released."""

    def __init__(self, release: threading.Event) -> None:
        self._release = release

    def get(self, simulator_id: str):
        self._release.wait(timeout=10)
        raise RuntimeError("released")


class _FakeSimulatorRepo:
    def get(self, simulator_id: str):
        from use_case_contracts.dtos import ParameterSpec, ParamType, SimulatorDetails

        return SimulatorDetails(
            model_name="Model A",
            version="v1",
            created_at="2026-01-01T00:00:00Z",
            bin_url="registry/model:1",
            input_params=[ParameterSpec(name="x", type=ParamType.INT)],
            output_params=[ParameterSpec(name="out", type=ParamType.FLOAT)],
        )


class _TimeseriesSimulatorRepo(_FakeSimulatorRepo):
    def get(self, simulator_id: str):
        from use_case_contracts.dtos import ParameterSpec, ParamType

        simulator = super().get(simulator_id)
        return simulator.__class__(
            model_name=simulator.model_name,
            version=simulator.version,
            created_at=simulator.created_at,
            bin_url=simulator.bin_url,
            input_params=simulator.input_params,
            output_params=[ParameterSpec(name="out", type=ParamType.FLOAT_TS)],
        )


class _FakeMatrixGenerator:
    matrix_rows = 5

    def generate_satelli_matrix_combinations(self, **kwargs):
        return type(
            "_Matrix",
            (),
            {"matrix_url": "s3://m/satelli.csv", "matrix_rows": self.matrix_rows},
        )()

    def upload_matrix(self, **kwargs):
        return type(
            "_Matrix",
            (),
            {"matrix_url": "s3://m/point.csv", "matrix_rows": 1},
        )()


class _RecordingMatrixGenerator(_FakeMatrixGenerator):
    """Matrix generator that keeps every uploaded matrix text."""

    def __init__(self) -> None:
        self.uploaded: list[str] = []

    def upload_matrix(self, **kwargs):
        self.uploaded.append(kwargs["matrix_text"])
        return super().upload_matrix(**kwargs)


class _SuccessScheduler:
    def __init__(self) -> None:
        self.submitted: list[int] = []
        self.calls: list[dict] = []

    def submit_simulation_batch(self, **kwargs):
        job_id = 1000 + len(self.submitted)
        self.submitted.append(job_id)
        self.calls.append(dict(kwargs))
        return type("_Batch", (), {"job_id": str(job_id)})()

    def get_job(self, job_id: str):
        return type("_Job", (), {"status": "successful", "job_id": job_id})()


class _FakeJobsRepo:
    def list_results(self, job_id: str):
        from use_case_contracts.dtos import ResultRef

        return [ResultRef("0", f"s3://results/{job_id}/0.csv")]


class _FakeResultsRepo:
    def download(self, url: str) -> bytes:
        # A plain numeric cell: _extract_output_value returns it directly
        # without going down the time-series .csv/.zip path.
        return b"out\n0.25\n"


class _RepetitionResultsRepo:
    """Results repository returning one row per realization."""

    def __init__(self, values: list[float]) -> None:
        self.values = list(values)

    def download(self, url: str) -> bytes:
        rows = "".join(f"{value}\n" for value in self.values)
        return f"out\n{rows}".encode()


class _FakeAnalytics:
    def analyze_sensitivity(self, **kwargs):
        mean_data_csv = "x;out\n" + "".join(
            f"{i};{0.5 + i * 0.1}\n" for i in range(5)
        )
        return type(
            "_Sensitivity",
            (),
            {
                "important_parameters": {"out": ["x"]},
                "mean_data_csv": mean_data_csv,
            },
        )()


class _FakeMonteCarloAnalytics(_FakeAnalytics):
    """Analytics fake whose Monte Carlo Filtering selects a fixed set."""

    def __init__(self, important: tuple[str, ...] = ("x",)) -> None:
        self._important = important
        self.sensitivity_calls: list[dict[str, Any]] = []
        self.mcf_calls: list[dict[str, Any]] = []

    def analyze_sensitivity(self, **kwargs):
        self.sensitivity_calls.append(kwargs)
        mean_data_csv = "x;out\n" + "".join(
            f"{i};{0.5 + i * 0.1}\n" for i in range(5)
        )
        return type(
            "_Sensitivity",
            (),
            {
                "important_parameters": {"out": ["x"]},
                "mean_data_csv": mean_data_csv,
                "aggregated_data_csv": mean_data_csv,
            },
        )()

    def analyze_monte_carlo_filtering(self, **kwargs):
        self.mcf_calls.append(kwargs)
        parameters = [
            MonteCarloFilteringStatistic(
                parameter=name,
                d_statistic=0.9 if name in self._important else 0.1,
                p_value=0.001 if name in self._important else 0.9,
                reject_h0=name in self._important,
                behavioural_samples=3,
                non_behavioural_samples=2,
            )
            for name in ("x", "y")
        ]
        return MonteCarloFilteringResult(
            output_column="out",
            threshold=kwargs["threshold"],
            direction=kwargs["direction"],
            aggregation=None,
            behavioural_count=3,
            non_behavioural_count=2,
            parameters=parameters,
        )


def _pipeline_service_with(
    store: _FakeStore, analytics: Any | None = None
) -> tuple[EvaluatorService, _SuccessScheduler]:
    scheduler = _SuccessScheduler()
    service = EvaluatorService(
        jobs_scheduler=scheduler,  # type: ignore[arg-type]
        simulator_repository=_FakeSimulatorRepo(),  # type: ignore[arg-type]
        jobs_repository=_FakeJobsRepo(),  # type: ignore[arg-type]
        results_repository=_FakeResultsRepo(),  # type: ignore[arg-type]
        analytics=analytics or _FakeAnalytics(),  # type: ignore[arg-type]
        parser=None,  # type: ignore[arg-type]
        matrix_generator=_FakeMatrixGenerator(),  # type: ignore[arg-type]
        state_store=store,  # type: ignore[arg-type]
    )
    return service, scheduler


def _pipeline_service_with_parts(
    store: _FakeStore,
    *,
    analytics: Any | None = None,
    results_repository: Any | None = None,
    matrix_generator: Any | None = None,
    jobs_scheduler: Any | None = None,
    simulator_repository: Any | None = None,
) -> EvaluatorService:
    """Build a service whose collaborators can be replaced one by one."""

    return EvaluatorService(
        jobs_scheduler=jobs_scheduler
        or _SuccessScheduler(),  # type: ignore[arg-type]
        simulator_repository=simulator_repository
        or _FakeSimulatorRepo(),  # type: ignore[arg-type]
        jobs_repository=_FakeJobsRepo(),  # type: ignore[arg-type]
        results_repository=results_repository
        or _FakeResultsRepo(),  # type: ignore[arg-type]
        analytics=analytics or _FakeAnalytics(),  # type: ignore[arg-type]
        parser=None,  # type: ignore[arg-type]
        matrix_generator=matrix_generator
        or _FakeMatrixGenerator(),  # type: ignore[arg-type]
        state_store=store,  # type: ignore[arg-type]
    )


class TestImportanceMethod:
    """The important parameters may come from Sobol indices or from MCF."""

    def test_monte_carlo_filtering_selects_the_parameters_that_reject_h0(
        self,
    ) -> None:
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics()
        service, _scheduler = _pipeline_service_with(store, analytics)

        evaluation_id = service.evaluate(
            "7",
            kmax=1,
            importance_method="monte_carlo_filtering",
            mcf_threshold=1.0,
            mcf_direction="greater",
        )

        _await_terminal(service, evaluation_id)
        row = store.rows[evaluation_id]

        assert row["status"] == "success"
        assert row["important_parameters"] == ["x"]
        details = row["final_result"]["details"]
        assert details["importance_method"] == "monte_carlo_filtering"
        mcf_details = details["monte_carlo_filtering"]
        assert mcf_details["threshold"] == 1.0
        assert mcf_details["direction"] == "greater"
        assert mcf_details["behavioural_count"] == 3
        assert mcf_details["non_behavioural_count"] == 2

        assert len(analytics.mcf_calls) == 1
        call = analytics.mcf_calls[0]
        assert call["threshold"] == 1.0
        assert call["direction"] == "greater"
        assert call["alpha"] == 0.05
        assert call["problem"] == {"names": ["x"]}
        # The filtering runs on the aggregated configurations, not on the raw
        # realizations.
        assert "x;out" in call["csv_data"]

    def test_monte_carlo_filtering_keeps_the_status_inside_the_schema(
        self,
    ) -> None:
        # The status column carries a CHECK constraint in the database, so a
        # status outside that list fails the evaluation when the row is
        # written. The Monte Carlo Filtering phase travels in the stage
        # column, which is not constrained.
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics()
        service, _scheduler = _pipeline_service_with(store, analytics)

        evaluation_id = service.evaluate(
            "7",
            kmax=1,
            importance_method="monte_carlo_filtering",
            mcf_threshold=1.0,
            mcf_direction="greater",
        )

        _await_terminal(service, evaluation_id)

        allowed = {
            "queued",
            "running",
            "simulating",
            "sensitivity_analysis",
            "optimizing",
            "success",
            "failed",
        }
        statuses = {str(row.get("status")) for row in store.saves}
        assert statuses <= allowed, (
            f"statuses rejected by the schema: {statuses - allowed}"
        )

        filtering = [row for row in store.saves if row.get("stage") == "mcf_filtering"]
        assert filtering, "the Monte Carlo Filtering phase was never persisted"
        assert all(row.get("status") == "sensitivity_analysis" for row in filtering)

    def test_monte_carlo_filtering_without_any_important_parameter_fails(
        self,
    ) -> None:
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics(important=())
        service, _scheduler = _pipeline_service_with(store, analytics)

        evaluation_id = service.evaluate(
            "7",
            kmax=1,
            importance_method="monte_carlo_filtering",
            mcf_threshold=1.0,
        )

        _await_terminal(service, evaluation_id)
        row = store.rows[evaluation_id]

        assert row["status"] == "failed"
        assert "no important parameter" in row["error"]

    def test_sensitivity_method_does_not_run_monte_carlo_filtering(self) -> None:
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics()
        service, _scheduler = _pipeline_service_with(store, analytics)

        evaluation_id = service.evaluate("7", kmax=1)

        _await_terminal(service, evaluation_id)

        assert store.rows[evaluation_id]["status"] == "success"
        assert analytics.mcf_calls == []

    def test_repetition_aggregation_is_forwarded_to_the_sensitivity_analysis(
        self,
    ) -> None:
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics()
        service, _scheduler = _pipeline_service_with(store, analytics)

        evaluation_id = service.evaluate(
            "7",
            kmax=1,
            repetition_aggregation="percentile",
            repetition_percentile=95,
        )

        _await_terminal(service, evaluation_id)

        call = analytics.sensitivity_calls[0]
        assert call["repetition_aggregation"] == "percentile"
        assert call["repetition_percentile"] == 95

    def test_unknown_importance_method_is_rejected_before_any_job(
        self,
    ) -> None:
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics()
        service, scheduler = _pipeline_service_with(store, analytics)

        with pytest.raises(ValidationError):
            service.evaluate("7", importance_method="magic")

        assert scheduler.submitted == []
        assert store.rows == {}

    def test_missing_threshold_is_rejected_before_any_job(self) -> None:
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics()
        service, scheduler = _pipeline_service_with(store, analytics)

        with pytest.raises(ValidationError):
            service.evaluate("7", importance_method="monte_carlo_filtering")

        assert scheduler.submitted == []
        assert store.rows == {}

    def test_invalid_repetition_aggregation_is_rejected_before_any_job(
        self,
    ) -> None:
        store = _FakeStore()
        analytics = _FakeMonteCarloAnalytics()
        service, scheduler = _pipeline_service_with(store, analytics)

        with pytest.raises(ValidationError):
            service.evaluate("7", repetition_aggregation="p90")

        assert scheduler.submitted == []
        assert store.rows == {}


class TestOutputMetadata:
    """The output type decides whether aggregation is applicable."""

    def test_aggregation_is_ignored_for_a_scalar_output(self) -> None:
        store = _FakeStore()
        service = _pipeline_service_with_parts(store)

        evaluation_id = service.evaluate("7", kmax=1, aggregation="mean")
        _await_terminal(service, evaluation_id)

        row = store.rows[evaluation_id]
        assert row["aggregation"] is None
        assert row["config"]["output_type"] == "float"
        assert row["config"]["output_is_timeseries"] is False

    def test_aggregation_is_kept_for_a_timeseries_output(self) -> None:
        store = _FakeStore()
        service = _pipeline_service_with_parts(
            store, simulator_repository=_TimeseriesSimulatorRepo()
        )

        evaluation_id = service.evaluate("7", kmax=1, aggregation="max")
        _await_terminal(service, evaluation_id)

        row = store.rows[evaluation_id]
        assert row["aggregation"] == "max"
        assert row["config"]["output_type"] == "float_ts"
        assert row["config"]["output_is_timeseries"] is True


class _IncompleteAnalytics:
    """Analytics fake whose data lacks the output column.

    The preprocessing of the optimizer input fails on it, which happens after
    the temporary directory has already been populated.
    """

    def analyze_sensitivity(self, **kwargs):
        csv_data = "x\n" + "".join(f"{index}\n" for index in range(5))
        return type(
            "_Sensitivity",
            (),
            {
                "important_parameters": {"out": ["x"]},
                "mean_data_csv": csv_data,
                "aggregated_data_csv": csv_data,
            },
        )()


class TestTemporaryFiles:
    """The optimizer input files must not outlive the evaluation."""

    def test_the_optimizer_input_files_are_removed_after_a_successful_run(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        store = _FakeStore()
        service, _scheduler = _pipeline_service_with(store)

        evaluation_id = service.evaluate("7", kmax=1)
        _await_terminal(service, evaluation_id)

        assert store.rows[evaluation_id]["status"] == "success"
        assert list(tmp_path.iterdir()) == []

    def test_the_optimizer_input_files_are_removed_after_a_failed_run(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        store = _FakeStore()
        service, _scheduler = _pipeline_service_with(store, _IncompleteAnalytics())

        evaluation_id = service.evaluate("7", kmax=1)
        _await_terminal(service, evaluation_id)

        assert store.rows[evaluation_id]["status"] == "failed"
        assert list(tmp_path.iterdir()) == []


def _pipeline_service(store: _FakeStore) -> EvaluatorService:
    return EvaluatorService(
        jobs_scheduler=_SuccessScheduler(),  # type: ignore[arg-type]
        simulator_repository=_FakeSimulatorRepo(),  # type: ignore[arg-type]
        jobs_repository=_FakeJobsRepo(),  # type: ignore[arg-type]
        results_repository=_FakeResultsRepo(),  # type: ignore[arg-type]
        analytics=_FakeAnalytics(),  # type: ignore[arg-type]
        parser=None,  # type: ignore[arg-type]
        matrix_generator=_FakeMatrixGenerator(),  # type: ignore[arg-type]
        state_store=store,  # type: ignore[arg-type]
    )


class TestOptimThreshold:
    """The optimization target stops the run and is reported afterwards."""

    def test_a_reached_target_stops_the_run_and_is_reported(self) -> None:
        store = _FakeStore()
        service = _pipeline_service_with_parts(store)

        evaluation_id = service.evaluate("7", kmax=3, optim_threshold=0.5)
        _await_terminal(service, evaluation_id)
        row = store.rows[evaluation_id]

        assert row["status"] == "success"
        details = row["final_result"]["details"]
        assert details["optim_threshold"] == 0.5
        assert details["stopped_early"] is True
        # The design of experiments already met the target, so no optimizer
        # iteration was executed.
        assert details["stop_iteration"] == 0
        assert details["iterations"] == 0
        assert details["kmax"] == 3

    def test_without_a_target_the_run_uses_every_iteration(self) -> None:
        store = _FakeStore()
        service = _pipeline_service_with_parts(store)

        evaluation_id = service.evaluate("7", kmax=2)
        _await_terminal(service, evaluation_id)
        details = store.rows[evaluation_id]["final_result"]["details"]

        assert details["optim_threshold"] is None
        assert details["stopped_early"] is False
        assert details["stop_iteration"] is None
        # kmax is inclusive, so kmax=2 runs three iterations.
        assert details["iterations"] == 3
        assert details["kmax"] == 2

    def test_the_threshold_is_persisted_in_the_configuration(self) -> None:
        store = _FakeStore()
        service = _pipeline_service_with_parts(store)

        evaluation_id = service.evaluate("7", kmax=1, optim_threshold=0.25)
        _await_terminal(service, evaluation_id)

        assert store.rows[evaluation_id]["config"]["optim_threshold"] == 0.25

    @pytest.mark.parametrize("threshold", [float("nan"), float("inf")])
    def test_a_non_finite_threshold_is_rejected_before_any_job(
        self, threshold: float
    ) -> None:
        store = _FakeStore()
        service, scheduler = _pipeline_service_with(store)

        with pytest.raises(ValidationError):
            service.evaluate("7", optim_threshold=threshold)

        assert scheduler.submitted == []
        assert store.rows == {}

    def test_a_threshold_that_is_not_a_number_is_rejected(self) -> None:
        store = _FakeStore()
        service, scheduler = _pipeline_service_with(store)

        with pytest.raises(ValidationError):
            service.evaluate("7", optim_threshold="0.5")  # type: ignore[arg-type]

        assert scheduler.submitted == []
        assert store.rows == {}


class TestRepetitionAwareObjective:
    """The optimizer objective uses the same statistic as the design of
    experiments: the aggregation of the repetitions of a configuration."""

    def test_the_objective_is_the_aggregate_of_the_repetitions(self) -> None:
        store = _FakeStore()
        service = _pipeline_service_with_parts(
            store,
            results_repository=_RepetitionResultsRepo([0.1, 0.2, 0.3, 0.4]),
        )

        evaluation_id = service.evaluate("7", kmax=1, number_of_repetitions=4)
        _await_terminal(service, evaluation_id)
        details = store.rows[evaluation_id]["final_result"]["details"]

        # The mean of the four realizations, not the first row alone.
        assert details["best_value"] == pytest.approx(0.25)

    def test_the_percentile_aggregation_is_used_for_the_objective(self) -> None:
        store = _FakeStore()
        service = _pipeline_service_with_parts(
            store,
            results_repository=_RepetitionResultsRepo([0.1, 0.2, 0.3, 0.4]),
        )

        evaluation_id = service.evaluate(
            "7",
            kmax=1,
            number_of_repetitions=4,
            repetition_aggregation="percentile",
            repetition_percentile=90,
        )
        _await_terminal(service, evaluation_id)
        details = store.rows[evaluation_id]["final_result"]["details"]

        assert details["best_value"] == pytest.approx(0.37)

    def test_the_matrix_header_carries_the_number_of_repetitions(self) -> None:
        store = _FakeStore()
        matrix_generator = _RecordingMatrixGenerator()
        service = _pipeline_service_with_parts(
            store, matrix_generator=matrix_generator
        )

        evaluation_id = service.evaluate("7", kmax=1, number_of_repetitions=7)
        _await_terminal(service, evaluation_id)

        assert matrix_generator.uploaded, "no matrix was uploaded"
        for matrix_text in matrix_generator.uploaded:
            lines = matrix_text.splitlines()
            # The repetition count is carried by the matrix header: the
            # simulator runs that many realizations of the row in one task.
            assert lines[0] == "7"
            assert len(lines) == 2

    def test_the_design_matrix_row_count_is_the_combination_count(self) -> None:
        store = _FakeStore()
        scheduler = _SuccessScheduler()
        matrix_generator = _FakeMatrixGenerator()
        service = _pipeline_service_with_parts(
            store,
            jobs_scheduler=scheduler,
            matrix_generator=matrix_generator,
        )

        evaluation_id = service.evaluate("7", kmax=1, number_of_repetitions=4)
        _await_terminal(service, evaluation_id)

        design_call, point_call = scheduler.calls[0], scheduler.calls[1]
        # The array size is the real number of matrix rows, not an estimate
        # of repetitions times parameters.
        assert design_call["combinations"] == matrix_generator.matrix_rows
        assert "repetitions" not in design_call
        assert point_call["combinations"] == 1
        assert "repetitions" not in point_call
