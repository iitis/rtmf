from __future__ import annotations

import csv
import io
import logging
import math
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from use_case_contracts.constants import (
    DEFAULT_MCF_ALPHA,
    DEFAULT_MCF_DIRECTION,
    DEFAULT_REPETITION_AGGREGATION,
    DEFAULT_REPETITION_PERCENTILE,
    IMPORTANCE_METHOD_MONTE_CARLO_FILTERING,
    IMPORTANCE_METHOD_SENSITIVITY,
    REPETITION_AGGREGATION_PERCENTILE,
    SUPPORTED_IMPORTANCE_METHODS,
    SUPPORTED_MCF_DIRECTIONS,
    SUPPORTED_REPETITION_AGGREGATIONS,
)
from use_case_contracts.dtos import (
    MatrixParameterDefinition,
    ParamType,
    ResultRef,
    SimulatorDetails,
    SimulatorSummary,
)
from use_case_contracts.errors import NotFoundError
from use_case_contracts.ports import (
    AnalyticsPort,
    JobsRepositoryReaderPort,
    JobsSchedulerPort,
    MatrixGenerationPort,
    ParserPort,
    ResultsRepositoryPort,
    SimulatorRepository,
)
from use_case_contracts.repetition_aggregation import (
    aggregate_repetitions,
    resolve_repetition_aggregation,
)

from services.evaluator.core.dto import (
    EvaluationProgress,
    EvaluationResultResponse,
    EvaluationSummary,
)
from services.evaluator.core.errors import (
    EvaluationFailed,
    EvaluationNotFound,
    EvaluationNotComplete,
    ValidationError,
)
from services.evaluator.core.ports import EvaluatorPort, EvaluationsStorePort
from services.evaluator.core.ssbo import SSBO

logger = logging.getLogger(__name__)


@dataclass
class _EvaluationState:
    status: str = "queued"
    simulator_id: str = ""
    created_at: float = 0.0
    stage: str | None = None
    iteration: int = 0
    kmax: int = 0
    best_params: dict[str, float | int] | None = None
    best_value: float | None = None
    output_column: str | None = None
    aggregation: str | None = None
    importance_method: str = IMPORTANCE_METHOD_SENSITIVITY
    problem: dict | None = None
    important_parameters: list[str] | None = None
    config: dict | None = None
    ssbo_history: list[dict] = field(default_factory=list)
    final_result: EvaluationResultResponse | None = None
    error: str | None = None


_TERMINAL_STATUSES = frozenset({"success", "failed"})


def _best_value_from_history(history: list[dict]) -> float | None:
    """Lowest best_value recorded so far, or None if no iteration has one."""
    values = [
        float(entry["best_value"])
        for entry in history or []
        if isinstance(entry, dict) and entry.get("best_value") is not None
    ]
    return min(values) if values else None


def _result_from_dict(raw: Any) -> EvaluationResultResponse | None:
    if not isinstance(raw, dict):
        return None
    return EvaluationResultResponse(
        evaluation_id=raw.get("evaluation_id", ""),
        status=raw.get("status", ""),
        details=raw.get("details"),
    )


def _parameter_type_value(param_type: Any) -> str | None:
    if param_type is None:
        return None
    value = getattr(param_type, "value", param_type)
    normalized = str(value).strip().lower()
    return normalized or None


def _is_timeseries_parameter_type(param_type: Any) -> bool:
    value = _parameter_type_value(param_type)
    if value is None:
        return False
    return value.endswith("_ts") or "timeseries" in value.replace(" ", "")


def _serialize_input_value(param: Any, value: object) -> str:
    ptype = getattr(param, "type", None)
    if ptype in {"int", "int_ts"}:
        return str(int(round(float(value))))
    if ptype in {"bool", "bool_ts"}:
        return (
            "true"
            if value in (True, 1, "1", "true", "True", "yes")
            else "false"
        )
    return str(value)


def _aggregate_timeseries_value(
    csv_text: str,
    value_column: str,
    aggregation: str,
) -> float:
    dataframe = pd.read_csv(io.StringIO(csv_text), delimiter=";")
    if value_column not in dataframe.columns:
        raise ValueError(
            f"Timeseries CSV is missing expected column {value_column!r}"
        )
    series = pd.to_numeric(dataframe[value_column], errors="coerce").dropna()
    if series.empty:
        raise ValueError(
            f"No numeric values found in timeseries column {value_column!r}"
        )
    name = aggregation.strip().lower()
    if name == "mean":
        value = series.mean()
    elif name == "min":
        value = series.min()
    elif name == "max":
        value = series.max()
    elif name == "median":
        value = series.median()
    elif name == "p95":
        value = series.quantile(0.95)
    else:
        raise ValueError(f"Unsupported aggregation method: {aggregation!r}")
    return float(value)


class EvaluatorService(EvaluatorPort):
    def __init__(
        self,
        jobs_scheduler: JobsSchedulerPort,
        simulator_repository: SimulatorRepository,
        jobs_repository: JobsRepositoryReaderPort,
        results_repository: ResultsRepositoryPort,
        analytics: AnalyticsPort,
        parser: ParserPort,
        matrix_generator: MatrixGenerationPort,
        state_store: EvaluationsStorePort | None = None,
    ) -> None:
        self.__jobs_scheduler = jobs_scheduler
        self.__simulator_repo = simulator_repository
        self.__jobs_repo = jobs_repository
        self.__results_repo = results_repository
        self.__analytics = analytics
        self.__parser = parser
        self.__matrix_generator = matrix_generator
        self.__lock = threading.Lock()
        self.__state_store = state_store
        # Transient copy of in-flight state only. The store is the source of
        # truth; this dict holds states touched by the running pipeline so
        # concurrent status updates do not each round-trip to the database.
        self.__evaluations: dict[str, _EvaluationState] = {}
        if state_store is not None:
            self._reconcile_interrupted(self._load_states())

    def evaluate(
        self,
        simulator_id: str,
        *,
        kmax: int = 30,
        epsilon: float = 1e-3,
        batch_size: int = 1,
        lhs_candidates: int = 1500,
        random_state: int = 42,
        number_of_repetitions: int = 128,
        sample_size: int = 128,
        problem: dict | None = None,
        aggregation: str | None = None,
        importance_method: str = IMPORTANCE_METHOD_SENSITIVITY,
        repetition_aggregation: str = DEFAULT_REPETITION_AGGREGATION,
        repetition_percentile: float = DEFAULT_REPETITION_PERCENTILE,
        mcf_threshold: float | None = None,
        mcf_direction: str = DEFAULT_MCF_DIRECTION,
        mcf_alpha: float = DEFAULT_MCF_ALPHA,
        optim_threshold: float | None = None,
    ) -> str:
        self._validate_sample_size(sample_size)
        self._validate_importance_settings(
            importance_method=importance_method,
            repetition_aggregation=repetition_aggregation,
            repetition_percentile=repetition_percentile,
            mcf_threshold=mcf_threshold,
            mcf_direction=mcf_direction,
            mcf_alpha=mcf_alpha,
        )
        self._validate_optim_threshold(optim_threshold)
        importance_method = importance_method.strip().lower()
        evaluation_id = uuid.uuid4().hex[:16]
        now = time.time()
        state = _EvaluationState(
            simulator_id=simulator_id,
            created_at=now,
            kmax=kmax,
            output_column=(problem or {}).get("output"),
            aggregation=aggregation,
            importance_method=importance_method,
            problem=problem,
            config={
                "kmax": kmax,
                "epsilon": epsilon,
                "batch_size": batch_size,
                "lhs_candidates": lhs_candidates,
                "random_state": random_state,
                "number_of_repetitions": number_of_repetitions,
                "sample_size": sample_size,
                "importance_method": importance_method,
                "repetition_aggregation": repetition_aggregation,
                "repetition_percentile": repetition_percentile,
                "mcf_threshold": mcf_threshold,
                "mcf_direction": mcf_direction,
                "mcf_alpha": mcf_alpha,
                "optim_threshold": optim_threshold,
            },
        )
        with self.__lock:
            self.__evaluations[evaluation_id] = state
            # Write the row before starting the thread so an evaluation that
            # dies immediately is still visible in the queue.
            self._persist_state(evaluation_id, state)
        thread = threading.Thread(
            target=self._run_pipeline,
            args=(evaluation_id, simulator_id, number_of_repetitions),
            kwargs=dict(
                kmax=kmax,
                epsilon=epsilon,
                batch_size=batch_size,
                lhs_candidates=lhs_candidates,
                random_state=random_state,
                sample_size=sample_size,
                problem=problem,
                aggregation=aggregation,
                importance_method=importance_method,
                repetition_aggregation=repetition_aggregation,
                repetition_percentile=repetition_percentile,
                mcf_threshold=mcf_threshold,
                mcf_direction=mcf_direction,
                mcf_alpha=mcf_alpha,
                optim_threshold=optim_threshold,
            ),
            daemon=True,
        )
        thread.start()
        return evaluation_id

    def get_evaluation_status(self, evaluation_id: str) -> str:
        if self.__state_store is not None:
            raw = self.__state_store.load(evaluation_id)
            if raw is None:
                raise EvaluationNotFound(f"Evaluation '{evaluation_id}' not found")
            return raw.get("status", "queued")
        with self.__lock:
            state = self.__evaluations.get(evaluation_id)
            if state is None:
                raise EvaluationNotFound(f"Evaluation '{evaluation_id}' not found")
            return state.status

    def list_evaluations(self) -> list[EvaluationSummary]:
        if self.__state_store is not None:
            all_raw = self.__state_store.load_all()
            return [
                EvaluationSummary(
                    evaluation_id=evaluation_id,
                    simulator_id=raw.get("simulator_id", ""),
                    status=raw.get("status", "queued"),
                    created_at=datetime.fromtimestamp(raw["created_at"], tz=timezone.utc)
                    if raw.get("created_at")
                    else None,
                )
                for evaluation_id, raw in reversed(tuple(all_raw.items()))
            ]
        with self.__lock:
            return [
                EvaluationSummary(
                    evaluation_id=evaluation_id,
                    simulator_id=state.simulator_id,
                    status=state.status,
                    created_at=datetime.fromtimestamp(state.created_at, tz=timezone.utc)
                    if state.created_at
                    else None,
                )
                for evaluation_id, state in reversed(tuple(self.__evaluations.items()))
            ]

    def get_evaluation_progress(
        self, evaluation_id: str
    ) -> EvaluationProgress:
        """Return live progress for an evaluation.

        Reads through to the store so progress stays correct even when the
        evaluation is owned by another process (e.g. after a restart, or when
        several evaluator replicas share the database).
        """
        raw: dict[str, Any] | None = None
        if self.__state_store is not None:
            raw = self.__state_store.load(evaluation_id)
        else:
            with self.__lock:
                state = self.__evaluations.get(evaluation_id)
                if state is not None:
                    raw = self._state_to_dict(state)
        if raw is None:
            raise EvaluationNotFound(f"Evaluation '{evaluation_id}' not found")

        jobs_by_stage: dict[str, int] = {}
        jobs_submitted = 0
        if self.__state_store is not None:
            try:
                counts = self.__state_store.job_counts(evaluation_id)
            except Exception:
                logger.exception(
                    "Failed to read job counts for evaluation '%s'", evaluation_id
                )
            else:
                jobs_submitted = sum(counts.values())
                jobs_by_stage = counts

        history = raw.get("ssbo_history") or []
        return EvaluationProgress(
            evaluation_id=evaluation_id,
            status=raw.get("status", "queued"),
            stage=raw.get("stage"),
            iteration=int(raw.get("iteration", 0) or 0),
            kmax=int(raw.get("kmax", 0) or 0),
            best_params=raw.get("best_params"),
            best_value=(
                float(raw["best_value"])
                if raw.get("best_value") is not None
                else None
            ),
            important_parameters=raw.get("important_parameters"),
            importance_method=raw.get("importance_method"),
            output_column=raw.get("output_column"),
            aggregation=raw.get("aggregation"),
            config=raw.get("config"),
            problem=raw.get("problem"),
            ssbo_history=history,
            jobs_submitted=jobs_submitted,
            jobs_by_stage=jobs_by_stage,
        )

    def get_evaluation_results(self, evaluation_id: str) -> EvaluationResultResponse:
        if self.__state_store is not None:
            raw = self.__state_store.load(evaluation_id)
            if raw is None:
                raise EvaluationNotFound(f"Evaluation '{evaluation_id}' not found")
            result = _result_from_dict(raw.get("final_result"))
            if result is None:
                raise EvaluationNotComplete(
                    f"Evaluation '{evaluation_id}' not yet complete"
                )
            return result
        with self.__lock:
            state = self.__evaluations.get(evaluation_id)
            if state is None:
                raise EvaluationNotFound(f"Evaluation '{evaluation_id}' not found")
            if state.final_result is None:
                raise EvaluationNotComplete(
                    f"Evaluation '{evaluation_id}' not yet complete"
                )
            return state.final_result

    def _set_status(
        self, evaluation_id: str, status: str, *, stage: str | None = None
    ) -> None:
        with self.__lock:
            state = self.__evaluations.get(evaluation_id)
            if state is None:
                return
            state.status = status
            if stage is not None:
                state.stage = stage
            self._persist_state(evaluation_id, state)

    def _set_output_metadata(
        self,
        evaluation_id: str,
        *,
        output_column: str,
        output_param: Any,
        output_is_timeseries: bool,
        aggregation: str | None,
    ) -> None:
        with self.__lock:
            state = self.__evaluations.get(evaluation_id)
            if state is None:
                return
            state.output_column = output_column
            state.aggregation = aggregation
            config = dict(state.config or {})
            config["output_type"] = _parameter_type_value(
                getattr(output_param, "type", None)
            )
            config["output_is_timeseries"] = output_is_timeseries
            state.config = config
            self._persist_state(evaluation_id, state)

    def _publish_progress(self, evaluation_id: str, history: list[dict]) -> None:
        """Persist one completed SSBO iteration.

        Uses the targeted update rather than a full row rewrite so the hot loop
        does not re-send config/problem/best_params on every iteration. The
        in-memory state is refreshed when we own the evaluation; otherwise the
        persisted row is the source of truth for status and stage.
        """
        if self.__state_store is None:
            return
        with self.__lock:
            state = self.__evaluations.get(evaluation_id)
            if state is not None:
                state.ssbo_history = history
                state.iteration = len(history)
                best_value = _best_value_from_history(history)
                state.best_value = best_value
                status = state.status
                stage = state.stage
                iteration = state.iteration
            else:
                raw = self.__state_store.load(evaluation_id)
                if raw is None:
                    logger.warning(
                        "Ignoring progress for unknown evaluation '%s'",
                        evaluation_id,
                    )
                    return
                status = str(raw.get("status") or "queued")
                stage = raw.get("stage")
                iteration = len(history)
            try:
                self.__state_store.update_progress(
                    evaluation_id,
                    status=status,
                    stage=stage,
                    iteration=iteration,
                    best_value=_best_value_from_history(history),
                    ssbo_history=history,
                )
            except Exception:
                logger.exception(
                    "Failed to persist progress for evaluation '%s'", evaluation_id
                )

    def _load_states(self) -> dict[str, _EvaluationState]:
        assert self.__state_store is not None
        loaded: dict[str, _EvaluationState] = {}
        for evaluation_id, raw in self.__state_store.load_all().items():
            state = self._state_from_dict(raw)
            if state is None:
                continue
            loaded[evaluation_id] = state
        return loaded

    def _reconcile_interrupted(
        self, loaded: dict[str, _EvaluationState]
    ) -> None:
        """Fail any evaluation that was still in flight when we last stopped.

        Progress recorded up to that point is kept, so the detail page can still
        show how far the optimizer got before the interruption.
        """
        for evaluation_id, state in loaded.items():
            if state.status in _TERMINAL_STATUSES:
                continue
            state.status = "failed"
            state.stage = "failed"
            state.error = "Interrupted by restart"
            state.final_result = EvaluationResultResponse(
                evaluation_id=evaluation_id,
                status="failed",
                details={"error": state.error},
            )
            self._persist_state(evaluation_id, state)

    @staticmethod
    def _state_to_dict(state: _EvaluationState) -> dict[str, Any]:
        return asdict(state)

    @staticmethod
    def _state_from_dict(raw: dict[str, Any]) -> _EvaluationState | None:
        try:
            state = _EvaluationState(
                status=raw.get("status", "queued"),
                simulator_id=str(raw.get("simulator_id", "")),
                created_at=float(raw.get("created_at", 0.0)),
                stage=raw.get("stage"),
                iteration=int(raw.get("iteration", 0)),
                kmax=int(raw.get("kmax", 0)),
                best_params=raw.get("best_params"),
                best_value=(
                    float(raw["best_value"])
                    if raw.get("best_value") is not None
                    else None
                ),
                output_column=raw.get("output_column"),
                aggregation=raw.get("aggregation"),
                importance_method=raw.get(
                    "importance_method", IMPORTANCE_METHOD_SENSITIVITY
                ),
                problem=raw.get("problem"),
                important_parameters=raw.get("important_parameters"),
                config=raw.get("config"),
                ssbo_history=raw.get("ssbo_history", []),
                final_result=_result_from_dict(raw.get("final_result")),
                error=raw.get("error"),
            )
            return state
        except (TypeError, ValueError):
            logger.exception("Failed to parse persisted evaluation state")
            return None

    def _persist_state(
        self, evaluation_id: str, state: _EvaluationState
    ) -> None:
        if self.__state_store is None:
            return
        self.__state_store.save(evaluation_id, self._state_to_dict(state))

    def _record_job(
        self,
        evaluation_id: str,
        job_id: str,
        *,
        stage: str,
        iteration: int = 0,
    ) -> None:
        """Link a submitted job to the evaluation. Never fails the pipeline."""
        if self.__state_store is None:
            return
        try:
            self.__state_store.record_job(
                evaluation_id, job_id, stage=stage, iteration=iteration
            )
        except Exception:
            logger.exception(
                "Failed to link job '%s' to evaluation '%s'", job_id, evaluation_id
            )

    def _run_pipeline(
        self,
        evaluation_id: str,
        simulator_id: str,
        number_of_repetitions: int,
        *,
        kmax: int,
        epsilon: float,
        batch_size: int,
        lhs_candidates: int,
        random_state: int,
        sample_size: int = 128,
        problem: dict | None = None,
        aggregation: str | None = None,
        importance_method: str = IMPORTANCE_METHOD_SENSITIVITY,
        repetition_aggregation: str = DEFAULT_REPETITION_AGGREGATION,
        repetition_percentile: float = DEFAULT_REPETITION_PERCENTILE,
        mcf_threshold: float | None = None,
        mcf_direction: str = DEFAULT_MCF_DIRECTION,
        mcf_alpha: float = DEFAULT_MCF_ALPHA,
        optim_threshold: float | None = None,
    ) -> None:
        try:
            simulator = self.__simulator_repo.get(simulator_id)
            if simulator is None:
                raise NotFoundError(f"Simulator '{simulator_id}' not found")
            if not simulator.input_params:
                raise NotFoundError(f"Simulator '{simulator_id}' has no input params")

            output_column = (
                problem["output"]
                if problem is not None and problem.get("output")
                else simulator.output_params[0].name
            )
            output_param = next(
                (p for p in simulator.output_params if p.name == output_column),
                None,
            )
            output_is_timeseries = _is_timeseries_parameter_type(
                getattr(output_param, "type", None)
            )
            if not output_is_timeseries:
                aggregation = None
            self._set_output_metadata(
                evaluation_id,
                output_column=output_column,
                output_param=output_param,
                output_is_timeseries=output_is_timeseries,
                aggregation=aggregation,
            )

            self._set_status(evaluation_id, "running", stage="running")

            if problem is not None:
                sweep_param_names = problem["names"]
                sweep_bounds = problem["bounds"]
                sweep_params = {
                    name: [str(bound[0]), str(bound[1])]
                    for name, bound in zip(sweep_param_names, sweep_bounds)
                }
            else:
                sweep_params = {
                    p.name: ["-2.12", "2.12"] for p in simulator.input_params
                }
            generated_matrix = (
                self.__matrix_generator.generate_satelli_matrix_combinations(
                    matrix_id=uuid.uuid4().hex[:8],
                    repetitions=number_of_repetitions,
                    parameter_definitions=[
                        MatrixParameterDefinition(name=p.name, type=p.type)
                        for p in simulator.input_params
                    ],
                    fixed_params={},
                    sweep_params=sweep_params,
                    sample_size=sample_size,
                    seed=random_state,
                )
            )

            self._set_status(evaluation_id, "simulating", stage="simulating")
            matrix_rows = generated_matrix.matrix_rows
            if matrix_rows <= 0:
                raise EvaluationFailed(
                    "matrix generator did not report the number of matrix rows"
                )

            batch = self.__jobs_scheduler.submit_simulation_batch(
                simulator_uri=f"docker://{simulator.bin_url}",
                matrix_uri=generated_matrix.matrix_url,
                combinations=matrix_rows,
                simulator_id=simulator_id,
            )
            self._record_job(evaluation_id, batch.job_id, stage="sensitivity")
            self._await_job(evaluation_id, batch.job_id, stage="sensitivity")

            result_refs = self.__jobs_repo.list_results(batch.job_id)

            # The persisted status stays inside the set the database CHECK
            # constraint allows; the Monte Carlo Filtering phase is carried by
            # the stage column, which is not constrained.
            analysis_stage = (
                "mcf_filtering"
                if importance_method == IMPORTANCE_METHOD_MONTE_CARLO_FILTERING
                else "sensitivity_analysis"
            )
            self._set_status(
                evaluation_id, "sensitivity_analysis", stage=analysis_stage
            )
            if problem is not None:
                sa_problem = problem
            else:
                sa_sweep_param_names = list(sweep_params.keys())
                sa_problem = {
                    "names": sa_sweep_param_names,
                    "bounds": [[-2.12, 2.12]] * len(sa_sweep_param_names),
                }

            sa_result = self.__analytics.analyze_sensitivity(
                results_urls=[ref.url for ref in result_refs],
                problem=sa_problem,
                n_real=number_of_repetitions,
                output_names=[output_column],
                aggregation=aggregation,
                repetition_aggregation=repetition_aggregation,
                repetition_percentile=repetition_percentile,
            )

            # One row per parameter configuration, holding the value obtained
            # by merging the repetitions of that configuration.
            aggregated_data_csv = (
                getattr(sa_result, "aggregated_data_csv", "")
                or sa_result.mean_data_csv
            )

            mcf_details: dict[str, Any] | None = None
            if importance_method == IMPORTANCE_METHOD_MONTE_CARLO_FILTERING:
                point_columns, mcf_details = self._select_parameters_with_mcf(
                    aggregated_data_csv=aggregated_data_csv,
                    parameter_names=list(sa_problem["names"]),
                    output_column=output_column,
                    threshold=mcf_threshold,
                    direction=mcf_direction,
                    alpha=mcf_alpha,
                )
            else:
                point_columns = sa_result.important_parameters.get(
                    output_column, []
                )

            if not point_columns:
                raise ValueError(f"No important parameters for '{output_column}'.")

            with self.__lock:
                state = self.__evaluations.get(evaluation_id)
                if state is not None:
                    state.important_parameters = list(point_columns)
                    self._persist_state(evaluation_id, state)

            # The optimizer input is a throwaway artefact: keep it inside a
            # temporary directory so it is removed when the run ends.
            with tempfile.TemporaryDirectory(
                prefix="rtmf-evaluator-", ignore_cleanup_errors=True
            ) as temp_dir:
                aggregated_data_path = (
                    Path(temp_dir) / "aggregated_input_for_optimization.csv"
                )
                aggregated_data_path.write_text(
                    aggregated_data_csv, encoding="utf-8"
                )

                optimizer_input_file = self._preprocess_optimization_data(
                    input_filename=aggregated_data_path,
                    point_columns=point_columns,
                    value_column=output_column,
                )

                self._set_status(
                    evaluation_id, "optimizing", stage="optimizing"
                )
                X_init, y_init = self._read_initial_samples(optimizer_input_file)

                bounds = self._extract_bounds(point_columns, problem)

                best_fixed_values = self._best_fixed_param_values(
                    mean_data_path=aggregated_data_path,
                    input_param_names=[p.name for p in simulator.input_params],
                    point_columns=point_columns,
                    value_column=output_column,
                )

                def evaluation_callback(
                    x: np.ndarray,
                ) -> tuple[float, np.ndarray]:
                    # Read the optimizer's live iteration: it is advanced before
                    # each batch is evaluated, so submitted jobs carry the
                    # iteration they actually belong to (0..kmax) instead of a
                    # stale sentinel.
                    return self._evaluate_single_point(
                        x=x,
                        simulator=simulator,
                        simulator_id=simulator_id,
                        point_columns=point_columns,
                        fixed_param_values=best_fixed_values,
                        number_of_repetitions=number_of_repetitions,
                        output_column=output_column,
                        aggregation=aggregation,
                        evaluation_id=evaluation_id,
                        iteration=ssbo.current_iteration,
                        repetition_aggregation=repetition_aggregation,
                        repetition_percentile=repetition_percentile,
                    )

                def progress_callback(
                    iteration: int, history: list[dict]
                ) -> None:
                    self._publish_progress(evaluation_id, history)

                ssbo = SSBO(
                    evaluation_callback=evaluation_callback,
                    bounds=bounds,
                    kmax=kmax,
                    epsilon=epsilon,
                    batch_size=batch_size,
                    lhs_candidates=lhs_candidates,
                    random_state=random_state,
                    progress_callback=progress_callback,
                    optim_threshold=optim_threshold,
                )
                ssbo.set_initial_samples(X_init, y_init)

                best_x, best_y, history = ssbo.optimize()
                self._publish_progress(evaluation_id, history)

            with self.__lock:
                state = self.__evaluations[evaluation_id]
                state.status = "success"
                state.stage = "finished"
                state.ssbo_history = history
                state.best_params = self._full_best_params(
                    input_param_names=[p.name for p in simulator.input_params],
                    point_columns=point_columns,
                    best_x=best_x,
                    fixed_param_values=best_fixed_values,
                )
                state.best_value = float(best_y)
                details: dict[str, Any] = {
                    "best_params": state.best_params,
                    "best_value": float(best_y),
                    "important_parameters": point_columns,
                    "importance_method": importance_method,
                    "iterations": len(history),
                    "kmax": kmax,
                    "optim_threshold": optim_threshold,
                    "stopped_early": bool(ssbo.stopped_early),
                    "stop_iteration": ssbo.stop_iteration,
                    "history": [
                        {
                            "iteration": h["iteration"],
                            "best_value": h["best_value"],
                            "skipped": h.get("skipped", False),
                        }
                        for h in history
                    ],
                }
                if mcf_details is not None:
                    details["monte_carlo_filtering"] = mcf_details
                state.final_result = EvaluationResultResponse(
                    evaluation_id=evaluation_id,
                    status="success",
                    details=details,
                )
                self._persist_state(evaluation_id, state)

        except Exception as e:
            logger.exception("Evaluation '%s' failed", evaluation_id)
            with self.__lock:
                state = self.__evaluations.get(evaluation_id)
                if state is None:
                    return
                state.status = "failed"
                state.stage = "failed"
                state.error = str(e)
                state.final_result = EvaluationResultResponse(
                    evaluation_id=evaluation_id,
                    status="failed",
                    details={"error": str(e)},
                )
                self._persist_state(evaluation_id, state)

    @staticmethod
    def _validate_sample_size(sample_size: int) -> None:
        if isinstance(sample_size, bool) or not isinstance(sample_size, int):
            raise ValidationError("sample_size must be an integer.")
        if sample_size < 1:
            raise ValidationError("sample_size must be greater than or equal to 1.")

    @staticmethod
    def _validate_optim_threshold(optim_threshold: float | None) -> None:
        """Reject an unusable optimization target before any job is submitted.

        ``None`` disables the early stop. NaN would silently disable it as
        well, and an infinite value would stop the run before its first
        simulation, so neither is accepted.
        """

        if optim_threshold is None:
            return

        if isinstance(optim_threshold, bool) or not isinstance(
            optim_threshold, (int, float)
        ):
            raise ValidationError(
                "The optimization target must be a number."
            )

        value = float(optim_threshold)
        if not math.isfinite(value):
            raise ValidationError(
                "The optimization target must be a finite number, got "
                f"{optim_threshold}."
            )

    @staticmethod
    def _validate_importance_settings(
        *,
        importance_method: str,
        repetition_aggregation: str,
        repetition_percentile: float,
        mcf_threshold: float | None,
        mcf_direction: str,
        mcf_alpha: float,
    ) -> None:
        """Reject invalid importance settings before any simulation is submitted."""

        method = (importance_method or "").strip().lower()
        if method not in SUPPORTED_IMPORTANCE_METHODS:
            raise ValidationError(
                f"Unknown importance method '{importance_method}'. Expected one "
                f"of: {', '.join(SUPPORTED_IMPORTANCE_METHODS)}."
            )

        aggregation_name = (repetition_aggregation or "").strip().lower()
        if aggregation_name not in SUPPORTED_REPETITION_AGGREGATIONS:
            raise ValidationError(
                f"Unknown repetition aggregation '{repetition_aggregation}'. "
                f"Expected one of: {', '.join(SUPPORTED_REPETITION_AGGREGATIONS)}."
            )
        if aggregation_name == REPETITION_AGGREGATION_PERCENTILE:
            try:
                percentile = float(repetition_percentile)
            except (TypeError, ValueError):
                raise ValidationError(
                    "The repetition percentile must be a number."
                ) from None
            if not 0.0 <= percentile <= 100.0:
                raise ValidationError(
                    "The repetition percentile must be between 0 and 100, got "
                    f"{percentile}."
                )

        if method != IMPORTANCE_METHOD_MONTE_CARLO_FILTERING:
            return

        if mcf_threshold is None:
            raise ValidationError(
                "A threshold is required to select the important parameters "
                "with Monte Carlo Filtering."
            )
        direction = (mcf_direction or "").strip().lower()
        if direction not in SUPPORTED_MCF_DIRECTIONS:
            raise ValidationError(
                f"Unknown Monte Carlo Filtering direction '{mcf_direction}'. "
                f"Expected one of: {', '.join(SUPPORTED_MCF_DIRECTIONS)}."
            )
        if not 0.0 < float(mcf_alpha) < 1.0:
            raise ValidationError(
                "The Monte Carlo Filtering significance level must be between 0 "
                f"and 1, got {mcf_alpha}."
            )

    def _select_parameters_with_mcf(
        self,
        *,
        aggregated_data_csv: str,
        parameter_names: list[str],
        output_column: str,
        threshold: float | None,
        direction: str,
        alpha: float,
    ) -> tuple[list[str], dict[str, Any]]:
        """Pick the important parameters with Monte Carlo Filtering.

        A parameter is important when the behavioural and the non-behavioural
        configurations differ in that parameter, i.e. when the Smirnov test
        rejects the hypothesis that both groups share the same distribution.
        """

        mcf_result = self.__analytics.analyze_monte_carlo_filtering(
            csv_data=aggregated_data_csv,
            problem={"names": parameter_names},
            output_column=output_column,
            threshold=threshold,
            direction=direction,
            alpha=alpha,
        )

        statistics = [
            {
                "parameter": statistic.parameter,
                "d_statistic": statistic.d_statistic,
                "p_value": statistic.p_value,
                "reject_h0": statistic.reject_h0,
            }
            for statistic in mcf_result.parameters
        ]
        point_columns = [
            statistic.parameter
            for statistic in mcf_result.parameters
            if statistic.reject_h0
        ]

        details: dict[str, Any] = {
            "output_column": mcf_result.output_column,
            "threshold": mcf_result.threshold,
            "direction": mcf_result.direction,
            "alpha": alpha,
            "behavioural_count": mcf_result.behavioural_count,
            "non_behavioural_count": mcf_result.non_behavioural_count,
            "parameters": statistics,
        }

        if not point_columns:
            raise ValidationError(
                f"Monte Carlo Filtering found no important parameter for "
                f"'{output_column}' at threshold {threshold} with direction "
                f"'{direction}'."
            )
        return point_columns, details

    @staticmethod
    def _preprocess_optimization_data(
        input_filename: str | Path,
        point_columns: list[str],
        value_column: str,
        output_filename: str = "optimizer_input.csv",
    ) -> Path:
        input_path = Path(input_filename)
        output_path = input_path.parent / output_filename

        with input_path.open("r", newline="", encoding="utf-8") as fin:
            reader = csv.DictReader(fin, delimiter=";")
            point_values: dict[str, list[float]] = {}
            point_order: list[str] = []

            for row in reader:
                point_string = ",".join(str(row[col]) for col in point_columns)
                value = float(row[value_column])
                if point_string not in point_values:
                    point_values[point_string] = []
                    point_order.append(point_string)
                point_values[point_string].append(value)

        rows_out = []
        for sample_id, point in enumerate(point_order):
            values = point_values[point]
            rows_out.append([sample_id, point, sum(values) / len(values)])

        with output_path.open("w", newline="", encoding="utf-8") as fout:
            writer = csv.writer(fout, delimiter=";")
            writer.writerow(["sample_id", "point", "value"])
            writer.writerows(rows_out)

        return output_path

    def _read_initial_samples(
        self, filepath: str | Path
    ) -> tuple[np.ndarray, np.ndarray]:
        X: list[np.ndarray] = []
        y: list[float] = []

        with open(filepath, "r") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                point = np.array([float(v) for v in row["point"].split(",")])
                value = float(row["value"])
                X.append(point)
                y.append(value)

        return np.array(X), np.array(y)

    def _extract_bounds(
        self, point_columns: list[str], problem: dict | None = None
    ) -> list[tuple[float, float]]:
        if problem is not None and "names" in problem and "bounds" in problem:
            names = problem["names"]
            bounds_map = {name: tuple(b) for name, b in zip(names, problem["bounds"])}
            return [bounds_map[col] for col in point_columns]
        return [(-2.12, 2.12) for _ in point_columns]

    @staticmethod
    def _full_best_params(
        input_param_names: list[str],
        point_columns: list[str],
        best_x: np.ndarray,
        fixed_param_values: dict[str, float],
    ) -> dict[str, float]:
        full: dict[str, float] = {}
        for name in input_param_names:
            if name in point_columns:
                full[name] = float(best_x[point_columns.index(name)])
            else:
                full[name] = fixed_param_values[name]
        return full

    @staticmethod
    def _best_fixed_param_values(
        mean_data_path: str | Path,
        input_param_names: list[str],
        point_columns: list[str],
        value_column: str,
    ) -> dict[str, float]:
        fixed_param_names = [
            name for name in input_param_names if name not in point_columns
        ]
        if not fixed_param_names:
            return {}

        best_row: dict[str, str] | None = None
        with open(mean_data_path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f, delimiter=";")
            best_value: float | None = None
            for row in reader:
                value = float(row[value_column])
                if best_row is None or value < best_value:
                    best_row = row
                    best_value = value

        if best_row is None:
            raise ValueError(
                f"No mean-data rows found to resolve fixed values for {fixed_param_names}."
            )
        return {name: float(best_row[name]) for name in fixed_param_names}

    def _await_job(
        self,
        evaluation_id: str | None,
        job_id: str,
        *,
        stage: str | None = None,
        poll_interval: float = 0.5,
    ):
        """Poll a job until it reaches a terminal state.

        Returns the last observed job info. A transient scheduler failure is
        logged and retried rather than failing the whole evaluation, so a
        short scheduler hiccup does not lose hours of optimization work.
        """
        while True:
            try:
                job_info = self.__jobs_scheduler.get_job(job_id)
            except Exception:
                logger.exception(
                    "Failed to get status of job '%s' (stage=%s, evaluation=%s)",
                    job_id,
                    stage,
                    evaluation_id,
                )
            else:
                if job_info.status in ("successful", "failed", "success"):
                    return job_info
            time.sleep(poll_interval)

    def _evaluate_single_point(
        self,
        x: np.ndarray,
        simulator: SimulatorDetails | None = None,
        simulator_id: str | None = None,
        point_columns: list[str] | None = None,
        fixed_param_values: dict[str, float] | None = None,
        number_of_repetitions: int | None = None,
        output_column: str | None = None,
        aggregation: str | None = None,
        evaluation_id: str | None = None,
        iteration: int = 0,
        repetition_aggregation: str = DEFAULT_REPETITION_AGGREGATION,
        repetition_percentile: float = DEFAULT_REPETITION_PERCENTILE,
    ) -> tuple[float, np.ndarray]:
        point_columns = point_columns or []
        fixed_param_values = fixed_param_values or {}

        full_values: list[str] = []
        for param in simulator.input_params:
            if param.name in point_columns:
                raw_value = x[point_columns.index(param.name)]
            else:
                raw_value = fixed_param_values[param.name]
            full_values.append(_serialize_input_value(param, raw_value))

        repetitions = max(1, int(number_of_repetitions or 1))
        row = " ".join(full_values)
        matrix_text = f"{repetitions}\n{row}\n"
        matrix = self.__matrix_generator.upload_matrix(
            matrix_id=uuid.uuid4().hex[:8],
            matrix_text=matrix_text,
        )
        batch = self.__jobs_scheduler.submit_simulation_batch(
            simulator_uri=f"docker://{simulator.bin_url}",
            matrix_uri=matrix.matrix_url,
            combinations=1,
            simulator_id=simulator_id,
        )
        if evaluation_id is not None:
            self._record_job(
                evaluation_id, batch.job_id, stage="ssbo", iteration=iteration
            )
        job_info = self._await_job(evaluation_id, batch.job_id, stage="ssbo")
        if job_info.status == "failed":
            raise RuntimeError(f"SSBO evaluation job {batch.job_id} failed")
        refs = self.__jobs_repo.list_results(batch.job_id)
        if not refs:
            raise RuntimeError(
                f"SSBO evaluation job {batch.job_id} produced no results"
            )

        values = self._read_repetition_values(
            refs=refs,
            output_column=output_column,
            aggregation=aggregation,
        )
        spec = resolve_repetition_aggregation(
            repetition_aggregation, repetition_percentile
        )
        return aggregate_repetitions(values, spec), np.array([])

    def _read_repetition_values(
        self,
        *,
        refs: list[ResultRef],
        output_column: str | None,
        aggregation: str | None,
    ) -> np.ndarray:
        """Collect the objective value of every realization of a point."""

        values: list[float] = []
        # A time series may be referenced by several realizations; downloading
        # it once per point is enough.
        timeseries_cache: dict[str, float] = {}
        for ref in refs:
            csv_text = self.__results_repo.download(ref.url).decode()
            reader = csv.DictReader(io.StringIO(csv_text), delimiter=";")
            for row in reader:
                cell = (row.get(output_column or "") or "").strip()
                if not cell:
                    continue
                values.append(
                    self._extract_output_value(
                        row=row,
                        result_url=ref.url,
                        output_column=output_column,
                        aggregation=aggregation,
                        cache=timeseries_cache,
                    )
                )
        return np.array(values, dtype=float)

    def _extract_output_value(
        self,
        *,
        row: dict[str, str],
        result_url: str,
        output_column: str,
        aggregation: str | None,
        cache: dict[str, float] | None = None,
    ) -> float:
        cell = (row.get(output_column) or "").strip()
        if not cell.lower().endswith(".csv"):
            return float(cell)
        aggregation_name = (aggregation or "mean").strip().lower()
        base_url = result_url.rsplit("/", 1)[0]
        timeseries_url = f"{base_url}/{cell}.zip"
        if cache is not None and timeseries_url in cache:
            return cache[timeseries_url]
        content = self.__results_repo.download(timeseries_url).decode("utf-8")
        value = _aggregate_timeseries_value(
            csv_text=content,
            value_column=output_column,
            aggregation=aggregation_name,
        )
        if cache is not None:
            cache[timeseries_url] = value
        return value
