from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

from services.front.main import app
from use_case_contracts.dtos import (
    CurrentSessionContext,
    EvaluationJobEntry,
    EvaluationProgress,
    EvaluationResult,
    EvaluationSummary,
    EvaluationVisualization,
    EvaluationVisualizationState,
    GetEvaluationDetailsResult,
    GetEvaluationJobsResult,
    ListEvaluationsResult,
    ListSimulatorsResult,
    ParameterSpec,
    SimulatorDetails,
    SimulatorSummary,
)
from use_case_contracts.errors import AuthorizationDeniedError, UnauthenticatedError
from use_case_contracts.messages import (
    GetCurrentSessionContext,
    GetEvaluationDetails,
    GetEvaluationJobs,
    GetSimulatorDetails,
    ListEvaluations,
    ListSimulators,
    OpenEvaluationRunForm,
    RequireAuthenticatedSession,
    RunEvaluation,
)
from use_case_contracts.permissions import (
    JOB_CREATE,
    JOB_READ,
    SIMULATOR_READ,
)


def test_evaluation_page_routes_render_successfully() -> None:
    with _installed(_FakeUseCases()):
        client = app.test_client()
        for route in (
            "/evaluation/run",
            "/evaluations",
            f"/evaluations/{'a' * 16}",
            f"/evaluations/{'a' * 16}/monitor",
        ):
            response = client.get(route)
            assert response.status_code == 200, route


def test_run_evaluation_form_lists_models() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get("/evaluation/run").get_data(as_text=True)

    assert "Run Evaluation" in body
    assert "model-1" in body
    assert "My Model (v1)" in body
    assert 'name="kmax"' in body
    assert 'name="output"' in body
    assert 'name="repetitions"' in body


def test_run_evaluation_form_accepts_prefill_query_params() -> None:
    with _installed(_FakeUseCases()):
        response = app.test_client().get(
            "/evaluation/run",
            query_string={
                "model": "model-1",
                "output": "output-1",
                "aggregation": "mean",
                "bounds": '{"x": [0.0, 1.0]}',
            },
        )

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "applyPrefill" in body
    assert "prefill.get('bounds')" in body


def test_evaluation_queue_lists_evaluations_with_statuses() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get("/evaluations").get_data(as_text=True)

    assert "Evaluation Queue" in body
    assert f"/evaluations/{'a' * 16}" in body
    assert "Running" in body
    assert "Success" in body
    assert "2026-01-01T12:00:00Z" in body


def test_evaluation_monitor_shows_jobs_and_links_to_sub_jobs() -> None:
    evaluation_id = "a" * 16
    with _installed(_FakeUseCases()):
        response = app.test_client().get(f"/evaluations/{evaluation_id}/monitor")

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Evaluation Monitor" in body
    assert "Sensitivity job 101" in body
    assert "SSBO iteration 1 - job 102" in body
    assert "SSBO iteration 2 - job 103" in body
    assert 'href="/simulation-groups/101"' in body
    assert 'href="/simulation-groups/102"' in body
    assert f'href="/evaluations/{evaluation_id}"' in body
    assert "Summary" in body
    assert "Back to Monitor" in body
    assert 'http-equiv="refresh"' in body
    assert "Successful" in body
    assert "Failed" in body


def test_evaluation_submit_redirects_to_details() -> None:
    with _installed(_FakeUseCases()):
        response = app.test_client().post(
            "/evaluation/run/submit",
            data={
                "model": "model-1",
                "output": "output-1",
                "repetitions": "64",
                "kmax": "20",
                "epsilon": "0.01",
                "batch_size": "2",
                "lhs_candidates": "1000",
                "random_state": "7",
                "params[x][min]": "0.0",
                "params[x][max]": "1.0",
            },
        )

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/evaluations/{'a' * 16}")


def test_run_evaluation_form_offers_the_importance_settings() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get("/evaluation/run").get_data(as_text=True)

    assert 'name="importance_method"' in body
    assert 'value="monte_carlo_filtering"' in body
    assert 'name="repetition_aggregation"' in body
    assert 'name="repetition_percentile"' in body
    assert 'name="mcf_threshold"' in body
    assert 'name="mcf_direction"' in body
    assert 'name="mcf_alpha"' in body
    assert 'name="optim_threshold"' in body


def test_evaluation_submit_passes_the_optimization_target() -> None:
    usecases = _FakeUseCases()
    with _installed(usecases):
        response = app.test_client().post(
            "/evaluation/run/submit",
            data={
                "model": "model-1",
                "output": "output-1",
                "repetitions": "64",
                "kmax": "20",
                "epsilon": "0.01",
                "batch_size": "2",
                "lhs_candidates": "1000",
                "random_state": "7",
                "optim_threshold": "0.125",
            },
        )

    assert response.status_code == 302
    message = usecases.run_evaluations[-1]
    assert message.optim_threshold == 0.125


def test_evaluation_submit_without_an_optimization_target_leaves_it_unset() -> None:
    usecases = _FakeUseCases()
    with _installed(usecases):
        response = app.test_client().post(
            "/evaluation/run/submit",
            data={
                "model": "model-1",
                "output": "output-1",
                "repetitions": "64",
                "kmax": "20",
                "epsilon": "0.01",
                "batch_size": "2",
                "lhs_candidates": "1000",
                "random_state": "7",
            },
        )

    assert response.status_code == 302
    message = usecases.run_evaluations[-1]
    assert message.optim_threshold is None


def test_evaluation_details_shows_the_early_stop_notice() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'g' * 16}").get_data(
            as_text=True
        )

    assert "stopped early" in body
    assert "Optimization target" in body
    assert "0.125" in body


def test_evaluation_submit_passes_the_importance_settings() -> None:
    usecases = _FakeUseCases()
    with _installed(usecases):
        response = app.test_client().post(
            "/evaluation/run/submit",
            data={
                "model": "model-1",
                "output": "output-1",
                "repetitions": "64",
                "kmax": "20",
                "epsilon": "0.01",
                "batch_size": "2",
                "lhs_candidates": "1000",
                "random_state": "7",
                "importance_method": "monte_carlo_filtering",
                "repetition_aggregation": "percentile",
                "repetition_percentile": "95",
                "mcf_threshold": "1.5",
                "mcf_direction": "less",
                "mcf_alpha": "0.01",
            },
        )

    assert response.status_code == 302
    message = usecases.run_evaluations[-1]
    assert message.importance_method == "monte_carlo_filtering"
    assert message.repetition_aggregation == "percentile"
    assert message.repetition_percentile == 95
    assert message.mcf_threshold == 1.5
    assert message.mcf_direction == "less"
    assert message.mcf_alpha == 0.01


def test_evaluation_submit_without_a_threshold_is_rejected() -> None:
    with _installed(_FakeUseCases()):
        response = app.test_client().post(
            "/evaluation/run/submit",
            data={
                "model": "model-1",
                "output": "output-1",
                "importance_method": "monte_carlo_filtering",
            },
        )

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "threshold is required" in body


def test_evaluation_details_shows_success_result_and_visualization() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'a' * 16}").get_data(
            as_text=True
        )

    assert "Evaluation Details" in body
    assert "Success" in body
    assert "Best value" in body
    assert "0.25" in body
    assert "important-param" in body
    assert '<div id="plot">convergence</div>' in body
    assert 'http-equiv="refresh"' not in body


def test_evaluation_details_shows_running_status_with_live_progress() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'b' * 16}").get_data(
            as_text=True
        )

    assert "Running" in body
    assert "Evaluation is still running" in body
    # The finished-result card stays hidden while the evaluation is running.
    assert "Optimization Result" not in body
    # ...but progress and both live plots are already on the page.
    assert "Progress" in body
    assert "3 / 30" in body
    assert "Jobs submitted" in body
    assert "sensitivity: 1" in body
    assert "ssbo: 12" in body
    assert '<div id="plot">live-convergence</div>' in body
    assert '<div id="plot">live-exploration</div>' in body
    assert "SSBO convergence" in body
    assert "Explored points" in body
    assert 'http-equiv="refresh"' in body


def test_evaluation_details_shows_run_settings_and_input_ranges() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'b' * 16}").get_data(
            as_text=True
        )

    assert "Run settings" in body
    assert "Output aggregation" in body
    assert "Mean" in body
    assert "Important parameter selection" in body
    assert "Monte Carlo Filtering" in body
    assert "Percentile (95)" in body
    assert "Less than threshold" in body
    assert "LHS candidates" in body
    assert "1000" in body
    assert "Optimization target" in body
    assert "0.125" in body
    assert "Input ranges" in body
    assert "0.0" in body
    assert "1.0" in body
    assert "-2.0" in body
    assert "2.0" in body


def test_evaluation_details_hides_aggregation_for_scalar_output() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'h' * 16}").get_data(
            as_text=True
        )

    assert "Run settings" in body
    assert "Output aggregation" not in body
    assert "Mean" not in body


def test_evaluation_details_shows_friendly_importance_method_label() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'e' * 16}").get_data(
            as_text=True
        )

    assert "Monte Carlo Filtering" in body
    assert "monte_carlo_filtering</dd>" not in body


def test_evaluation_details_shows_both_plots_when_successful() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'a' * 16}").get_data(
            as_text=True
        )

    assert "SSBO convergence" in body
    assert "Explored points" in body
    assert 'http-equiv="refresh"' not in body


def test_evaluation_details_refreshes_while_plot_pending() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'c' * 16}").get_data(
            as_text=True
        )

    assert "Success" in body
    assert "Waiting for visualization" in body
    assert 'http-equiv="refresh"' in body
    assert 'content="5"' in body


def test_sidebar_shows_evaluation_entries_with_permissions() -> None:
    permissions = {SIMULATOR_READ, JOB_CREATE, JOB_READ}
    with _installed(_FakeUseCases(permissions)):
        body = app.test_client().get("/").get_data(as_text=True)

    assert 'href="/evaluation/run"' in body
    assert 'href="/evaluations"' in body
    assert "Run Evaluation" in body
    assert "Evaluation Queue" in body
    assert "Evaluation</span>" in body


def test_sidebar_hides_evaluation_entries_without_permissions() -> None:
    with _installed(_FakeUseCases({SIMULATOR_READ})):
        body = app.test_client().get("/").get_data(as_text=True)

    assert 'href="/evaluation/run"' not in body
    assert 'href="/evaluations"' not in body
    assert "Evaluation</span>" not in body


def test_manually_entered_evaluation_routes_are_denied_without_permission() -> None:
    with _installed(_FakeUseCases({SIMULATOR_READ})):
        run_response = app.test_client().get("/evaluation/run")
        queue_response = app.test_client().get("/evaluations")

    assert run_response.status_code == 403
    assert queue_response.status_code == 403


@contextmanager
def _installed(usecases):
    previous_usecases = app.extensions.get("usecases")
    previous_auth_enforced = app.config.get("AUTH_ENFORCED")
    app.extensions["usecases"] = usecases
    app.config["AUTH_ENFORCED"] = True
    try:
        yield
    finally:
        if previous_usecases is None:
            app.extensions.pop("usecases", None)
        else:
            app.extensions["usecases"] = previous_usecases
        if previous_auth_enforced is None:
            app.config.pop("AUTH_ENFORCED", None)
        else:
            app.config["AUTH_ENFORCED"] = previous_auth_enforced


class _FakeUseCases:
    def __init__(self, permissions: set[str] | None = None) -> None:
        self.permissions = frozenset(
            permissions if permissions is not None else {SIMULATOR_READ, JOB_CREATE, JOB_READ}
        )
        self.run_evaluations: list[RunEvaluation] = []

    def handle(self, message):
        if isinstance(message, RequireAuthenticatedSession):
            return None
        if isinstance(message, GetCurrentSessionContext):
            return CurrentSessionContext(
                subject_id="subject-1",
                permissions=self.permissions,
            )
        if isinstance(message, OpenEvaluationRunForm):
            if JOB_CREATE in self.permissions:
                return None
            raise AuthorizationDeniedError("Not authorized.")
        if isinstance(message, ListSimulators):
            if SIMULATOR_READ not in self.permissions:
                raise AuthorizationDeniedError("Not authorized.")
            simulators = [_simulator()]
            return ListSimulatorsResult(
                simulators=simulators,
                page=message.page,
                per_page=message.per_page,
                total=len(simulators),
            )
        if isinstance(message, GetSimulatorDetails):
            return SimulatorDetails(
                model_name="My Model",
                version="v1",
                created_at="2026-01-01T00:00:00Z",
                bin_url="docker://model-1",
                input_params=[ParameterSpec("x", "float")],
                output_params=[ParameterSpec("output-1", "float")],
            )
        if isinstance(message, ListEvaluations):
            if JOB_READ not in self.permissions:
                raise AuthorizationDeniedError("Not authorized.")
            return ListEvaluationsResult(evaluations=[_queued_summary(), _success_summary()])
        if isinstance(message, GetEvaluationDetails):
            if JOB_READ not in self.permissions:
                raise AuthorizationDeniedError("Not authorized.")
            return _details(message.evaluation_id)
        if isinstance(message, GetEvaluationJobs):
            if JOB_READ not in self.permissions:
                raise AuthorizationDeniedError("Not authorized.")
            return _evaluation_jobs(message.evaluation_id)
        if isinstance(message, RunEvaluation):
            if JOB_CREATE not in self.permissions:
                raise AuthorizationDeniedError("Not authorized.")
            self.run_evaluations.append(message)
            return _success_summary()
        raise AssertionError(f"Unexpected message: {message!r}")


def _simulator() -> SimulatorSummary:
    return SimulatorSummary(
        model_name="My Model",
        version="v1",
        created_at="2026-01-01T00:00:00Z",
        simulator_id="model-1",
    )


def _queued_summary() -> EvaluationSummary:
    return EvaluationSummary(
        evaluation_id="b" * 16,
        simulator_id="model-1",
        status="running",
        created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
    )


def _success_summary() -> EvaluationSummary:
    return EvaluationSummary(
        evaluation_id="a" * 16,
        simulator_id="model-1",
        status="success",
        created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
    )


def _details(evaluation_id: str) -> GetEvaluationDetailsResult:
    if evaluation_id == "b" * 16:
        return GetEvaluationDetailsResult(
            evaluation_id=evaluation_id,
            simulator_id="model-1",
            status="running",
            created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
            result=None,
            convergence_visualization=EvaluationVisualization(
                state=EvaluationVisualizationState.READY,
                plot_html='<div id="plot">live-convergence</div>',
            ),
            exploration_visualization=EvaluationVisualization(
                state=EvaluationVisualizationState.READY,
                plot_html='<div id="plot">live-exploration</div>',
            ),
            progress=EvaluationProgress(
                evaluation_id=evaluation_id,
                status="optimizing",
                stage="optimizing",
                iteration=3,
                kmax=30,
                best_value=0.25,
                important_parameters=["important-param"],
                importance_method="monte_carlo_filtering",
                output_column="output-1",
                aggregation="mean",
                config={
                    "output_type": "float_ts",
                    "output_is_timeseries": True,
                    "kmax": 30,
                    "epsilon": 0.01,
                    "batch_size": 2,
                    "lhs_candidates": 1000,
                    "random_state": 7,
                    "number_of_repetitions": 64,
                    "importance_method": "monte_carlo_filtering",
                    "repetition_aggregation": "percentile",
                    "repetition_percentile": 95.0,
                    "mcf_threshold": 1.5,
                    "mcf_direction": "less",
                    "mcf_alpha": 0.01,
                    "optim_threshold": 0.125,
                },
                problem={
                    "names": ["x", "y"],
                    "bounds": [[0.0, 1.0], [-2.0, 2.0]],
                    "output": "output-1",
                },
                ssbo_history=[{"iteration": 0, "best_value": 0.9}],
                jobs_submitted=13,
                jobs_by_stage={"sensitivity": 1, "ssbo": 12},
            ),
        )
    if evaluation_id == "d" * 16:
        # A finished evaluation that still reports its progress card: the
        # stage must read "finished", never the phase it ran in.
        return GetEvaluationDetailsResult(
            evaluation_id=evaluation_id,
            simulator_id="model-1",
            status="success",
            created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
            result=None,
            progress=EvaluationProgress(
                evaluation_id=evaluation_id,
                status="success",
                stage="finished",
                iteration=30,
                kmax=30,
                best_value=0.25,
                important_parameters=["x"],
                ssbo_history=[{"iteration": 29, "best_value": 0.25}],
                jobs_submitted=13,
                jobs_by_stage={"sensitivity": 1, "ssbo": 12},
            ),
        )
    if evaluation_id == "c" * 16:
        return GetEvaluationDetailsResult(
            evaluation_id=evaluation_id,
            simulator_id="model-1",
            status="success",
            created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
            result=EvaluationResult(
                evaluation_id=evaluation_id,
                status="success",
                details={
                    "best_params": {"x": 1.5},
                    "best_value": 0.25,
                    "important_parameters": ["important-param"],
                    "iterations": 30,
                    "history": [
                        {"iteration": 1, "best_value": 0.5, "skipped": False},
                        {"iteration": 2, "best_value": 0.25, "skipped": False},
                    ],
                },
            ),
            convergence_visualization=EvaluationVisualization(
                state=EvaluationVisualizationState.PENDING,
                waiting_message="Waiting for visualization.",
            ),
        )
    if evaluation_id == "e" * 16:
        # A run that selected its important parameters with Monte Carlo
        # Filtering: the diagnostics must be visible on the detail page.
        return GetEvaluationDetailsResult(
            evaluation_id=evaluation_id,
            simulator_id="model-1",
            status="success",
            created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
            result=EvaluationResult(
                evaluation_id=evaluation_id,
                status="success",
                details={
                    "best_params": {"x": 1.5},
                    "best_value": 0.25,
                    "important_parameters": ["x"],
                    "importance_method": "monte_carlo_filtering",
                    "iterations": 30,
                    "history": [],
                    "monte_carlo_filtering": {
                        "output_column": "out",
                        "threshold": 1.5,
                        "direction": "greater",
                        "alpha": 0.05,
                        "behavioural_count": 12,
                        "non_behavioural_count": 20,
                        "parameters": [
                            {
                                "parameter": "x",
                                "d_statistic": 0.9,
                                "p_value": 0.001,
                                "reject_h0": True,
                            },
                            {
                                "parameter": "y",
                                "d_statistic": 0.1,
                                "p_value": 0.8,
                                "reject_h0": False,
                            },
                        ],
                    },
                },
            ),
            convergence_visualization=EvaluationVisualization(
                state=EvaluationVisualizationState.READY,
                plot_html='<div id="plot">convergence</div>',
            ),
        )
    if evaluation_id == "f" * 16:
        # A run in the Monte Carlo Filtering phase: the stage names the phase,
        # the status is shared with the other sensitivity analysis runs.
        return GetEvaluationDetailsResult(
            evaluation_id=evaluation_id,
            simulator_id="model-1",
            status="sensitivity_analysis",
            created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
            result=None,
            progress=EvaluationProgress(
                evaluation_id=evaluation_id,
                status="sensitivity_analysis",
                stage="mcf_filtering",
                iteration=0,
                kmax=0,
                important_parameters=[],
                ssbo_history=[],
                jobs_submitted=1,
                jobs_by_stage={"sensitivity": 1},
                importance_method="monte_carlo_filtering",
            ),
        )
    if evaluation_id == "h" * 16:
        # A scalar-output run must not show an output aggregation, even when a
        # legacy client submitted one.
        return GetEvaluationDetailsResult(
            evaluation_id=evaluation_id,
            simulator_id="model-1",
            status="running",
            created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
            result=None,
            progress=EvaluationProgress(
                evaluation_id=evaluation_id,
                status="optimizing",
                stage="optimizing",
                iteration=1,
                kmax=30,
                important_parameters=["x"],
                importance_method="sensitivity",
                output_column="output-1",
                aggregation="mean",
                config={
                    "output_type": "float",
                    "output_is_timeseries": False,
                    "kmax": 30,
                    "number_of_repetitions": 64,
                },
                problem={
                    "names": ["x"],
                    "bounds": [[0.0, 1.0]],
                    "output": "output-1",
                },
                ssbo_history=[],
                jobs_submitted=1,
                jobs_by_stage={"sensitivity": 1},
            ),
        )
    if evaluation_id == "g" * 16:
        # A run that reached its optimization target and stopped early.
        return GetEvaluationDetailsResult(
            evaluation_id=evaluation_id,
            simulator_id="model-1",
            status="success",
            created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
            result=EvaluationResult(
                evaluation_id=evaluation_id,
                status="success",
                details={
                    "best_params": {"x": 1.5},
                    "best_value": 0.125,
                    "important_parameters": ["x"],
                    "iterations": 4,
                    "kmax": 30,
                    "optim_threshold": 0.125,
                    "stopped_early": True,
                    "stop_iteration": 4,
                    "history": [],
                },
            ),
            convergence_visualization=EvaluationVisualization(
                state=EvaluationVisualizationState.READY,
                plot_html='<div id="plot">convergence</div>',
            ),
        )
    return GetEvaluationDetailsResult(
        evaluation_id=evaluation_id,
        simulator_id="model-1",
        status="success",
        created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        result=EvaluationResult(
            evaluation_id=evaluation_id,
            status="success",
            details={
                "best_params": {"x": 1.5},
                "best_value": 0.25,
                "important_parameters": ["important-param"],
                "iterations": 30,
                "history": [
                    {"iteration": 1, "best_value": 0.5, "skipped": False},
                    {"iteration": 2, "best_value": 0.25, "skipped": False},
                ],
            },
        ),
        convergence_visualization=EvaluationVisualization(
            state=EvaluationVisualizationState.READY,
            plot_html='<div id="plot">convergence</div>',
        ),
    )


def _evaluation_jobs(evaluation_id: str) -> GetEvaluationJobsResult:
    created_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    return GetEvaluationJobsResult(
        evaluation_id=evaluation_id,
        status="running",
        jobs=[
            EvaluationJobEntry(
                job_id="101",
                stage="sensitivity",
                iteration=0,
                status="successful",
                created_at=created_at,
            ),
            EvaluationJobEntry(
                job_id="102",
                stage="ssbo",
                iteration=1,
                status="running",
                created_at=created_at,
            ),
            EvaluationJobEntry(
                job_id="103",
                stage="ssbo",
                iteration=2,
                status="failed",
                created_at=created_at,
            ),
        ],
    )


def test_evaluation_details_shows_the_monte_carlo_filtering_diagnostics() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'e' * 16}").get_data(
            as_text=True
        )

    assert "Monte Carlo Filtering" in body
    assert "1.5" in body
    assert "0.9" in body


def test_evaluation_details_shows_the_monte_carlo_filtering_stage() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'f' * 16}").get_data(
            as_text=True
        )

    assert "mcf_filtering" in body
    assert "(Monte Carlo Filtering)" in body


def test_evaluation_details_shows_finished_stage_for_a_completed_run() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'d' * 16}").get_data(
            as_text=True
        )

    assert "Progress" in body
    assert "finished" in body
    # The phase it ran in must not survive as the reported stage.
    assert "optimizing" not in body
    # Progress details are still shown once the run is over.
    assert "30 / 30" in body


def test_completed_evaluation_is_not_treated_as_running() -> None:
    with _installed(_FakeUseCases()):
        body = app.test_client().get(f"/evaluations/{'d' * 16}").get_data(
            as_text=True
        )

    assert "Evaluation is still running" not in body
    assert 'http-equiv="refresh"' not in body
