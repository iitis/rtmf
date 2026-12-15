from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any, Dict, List

from flask import (
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from use_case_contracts.constants import (
    DEFAULT_MCF_ALPHA,
    DEFAULT_MCF_DIRECTION,
    DEFAULT_REPETITION_AGGREGATION,
    DEFAULT_REPETITION_PERCENTILE,
    IMPORTANCE_METHOD_MONTE_CARLO_FILTERING,
    IMPORTANCE_METHOD_SENSITIVITY,
    SUPPORTED_MCF_DIRECTIONS,
)
from use_case_contracts.dtos import EvaluationSummary
from use_case_contracts.errors import (
    AuthenticationError,
    ExternalServiceError,
    NotFoundError,
    ValidationError,
)
from use_case_contracts.messages import (
    GetEvaluationDetails,
    GetEvaluationJobs,
    GetSimulatorDetails,
    ListEvaluations,
    ListSimulators,
    OpenEvaluationRunForm,
    RunEvaluation,
)
from services.front.pagination import (
    build_page_items,
    parse_per_page,
    parse_positive_int,
    total_pages as _compute_total_pages,
)

_STATUS_LABELS = {
    "queued": "Queued",
    "running": "Running",
    "simulating": "Simulating",
    "sensitivity_analysis": "Sensitivity analysis",
    "optimizing": "Optimizing",
    "success": "Success",
    "failed": "Failed",
}

_STATUS_BADGES = {
    "queued": "secondary",
    "running": "warning",
    "simulating": "info",
    "sensitivity_analysis": "info",
    "optimizing": "info",
    "success": "success",
    "failed": "danger",
}

# The stage column is free-form and carries the phase the evaluation is in.
# The Monte Carlo Filtering phase shares its status with the other sensitivity
# analysis runs, so it is only visible here.
_STAGE_LABELS = {
    "running": "Running",
    "simulating": "Simulating",
    "sensitivity_analysis": "Sensitivity analysis",
    "mcf_filtering": "Monte Carlo Filtering",
    "optimizing": "Optimizing",
    "failed": "Failed",
}

_JOB_STAGE_LABELS = {
    "sensitivity": "Sensitivity",
    "ssbo": "SSBO",
}

_JOB_STATUS_LABELS = {
    "waiting": "Waiting",
    "running": "Running",
    "started": "Started",
    "successful": "Successful",
    "failed": "Failed",
    "unknown": "Unknown",
}

_JOB_STATUS_BADGES = {
    "waiting": "secondary",
    "running": "warning",
    "started": "warning",
    "successful": "success",
    "failed": "danger",
    "unknown": "secondary",
}

_IMPORTANCE_METHOD_LABELS = {
    IMPORTANCE_METHOD_SENSITIVITY: "Sensitivity analysis (Sobol indices)",
    IMPORTANCE_METHOD_MONTE_CARLO_FILTERING: "Monte Carlo Filtering",
}

_REPETITION_AGGREGATION_LABELS = {
    "mean": "Mean",
    "min": "Minimum",
    "max": "Maximum",
    "median": "Median",
    "percentile": "Percentile",
}

_AGGREGATION_LABELS = {
    "mean": "Mean",
    "min": "Minimum",
    "max": "Maximum",
    "median": "Median",
    "p95": "95th percentile",
}

_MCF_DIRECTION_LABELS = {
    "greater": "Greater than threshold",
    "less": "Less than threshold",
}

_TERMINAL_STATUSES = frozenset({"success", "failed"})

_NUMERIC_TYPES = frozenset({"int", "float", "number"})


def evaluation_run():
    usecases = current_app.extensions.get("usecases")
    if usecases is not None:
        usecases.handle(OpenEvaluationRunForm())
    models = _load_models()
    return render_template(
        "evaluation_run.html",
        models=models,
        active_page="evaluation_run",
        error_message=None,
    )


def evaluation_params(model_id: str):
    usecases = current_app.extensions.get("usecases")
    if usecases is None:
        return jsonify({"input_params": [], "output_params": []})
    details = usecases.handle(GetSimulatorDetails(simulator_id=model_id))
    return jsonify(
        {
            "input_params": _extract_params(details.input_params or []),
            "output_params": _extract_params(details.output_params or []),
        }
    )


def evaluation_submit():
    usecases = current_app.extensions.get("usecases")
    if usecases is None:
        return render_template(
            "evaluation_run.html",
            models=_load_models(),
            active_page="evaluation_run",
            error_message="Use-case adapter is not configured.",
        )
    try:
        message = _parse_run_evaluation()
        summary = usecases.handle(message)
        return redirect(
            url_for("onEvaluationDetails", evaluation_id=summary.evaluation_id)
        )
    except (ValidationError, NotFoundError, AuthenticationError, ExternalServiceError) as exc:
        return render_template(
            "evaluation_run.html",
            models=_load_models(),
            active_page="evaluation_run",
            error_message=str(exc),
        )


def evaluation_queue():
    usecases = current_app.extensions.get("usecases")
    page = parse_positive_int(request.args.get("page"), default=1)
    per_page = parse_per_page(request.args.get("per_page"), default=20)
    items: list[EvaluationSummary] = []
    total = 0
    if usecases is not None:
        try:
            result = usecases.handle(ListEvaluations(page=page, per_page=per_page))
            items = result.evaluations
            total = result.total
        except (AuthenticationError, ExternalServiceError) as exc:
            flash(str(exc), "warning")
    rows = [_summary_to_row(item) for item in items]
    total_pages = _compute_total_pages(total, per_page)
    return render_template(
        "evaluation_queue.html",
        evaluations=rows,
        active_page="evaluation_queue",
        page=page,
        per_page=per_page,
        total=total,
        total_pages=total_pages,
        page_items=build_page_items(total_pages, page),
    )


def evaluation_details(evaluation_id: str):
    usecases = current_app.extensions.get("usecases")
    context: Dict[str, Any] = {
        "active_page": "evaluation_queue",
        "evaluation_id": evaluation_id,
        "simulator_id": "",
        "status": "",
        "status_label": "",
        "badge_class": "",
        "created_at": None,
        "result": None,
        "convergence_state": "not_ready",
        "convergence_html": None,
        "convergence_message": "",
        "exploration_state": "not_ready",
        "exploration_html": None,
        "exploration_message": "",
        "progress": None,
        "is_running": False,
        "error_message": None,
        "importance_method_labels": _IMPORTANCE_METHOD_LABELS,
    }
    if usecases is None:
        context["error_message"] = "Use-case adapter is not configured."
        return render_template("evaluation_detail.html", **context), 503
    try:
        details = usecases.handle(GetEvaluationDetails(evaluation_id=evaluation_id))
        convergence = details.convergence_visualization
        exploration = details.exploration_visualization
        context.update(
            {
                "simulator_id": details.simulator_id,
                "status": details.status,
                "status_label": _status_label(details.status),
                "badge_class": _badge_class(details.status),
                "created_at": _format_datetime(details.created_at),
                "result": details.result,
                "convergence_state": _plot_state(convergence),
                "convergence_html": (
                    convergence.plot_html if convergence is not None else None
                ),
                "convergence_message": _plot_message(convergence),
                "exploration_state": _plot_state(exploration),
                "exploration_html": (
                    exploration.plot_html if exploration is not None else None
                ),
                "exploration_message": _plot_message(exploration),
                "progress": _progress_view(details.progress),
                "is_running": details.status not in _TERMINAL_STATUSES,
            }
        )
        return render_template("evaluation_detail.html", **context)
    except NotFoundError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_detail.html", **context), 404
    except ValidationError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_detail.html", **context), 400
    except AuthenticationError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_detail.html", **context), 502
    except ExternalServiceError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_detail.html", **context), 502


def evaluation_monitor(evaluation_id: str):
    usecases = current_app.extensions.get("usecases")
    context: Dict[str, Any] = {
        "active_page": "sim_monitor",
        "evaluation_id": evaluation_id,
        "status": "",
        "status_label": "",
        "badge_class": "",
        "waiting_jobs": [],
        "running_jobs": [],
        "finished_jobs": [],
        "waiting_total": 0,
        "running_total": 0,
        "finished_total": 0,
        "is_running": False,
        "error_message": None,
    }
    if usecases is None:
        context["error_message"] = "Use-case adapter is not configured."
        return render_template("evaluation_monitor.html", **context), 503
    try:
        result = usecases.handle(GetEvaluationJobs(evaluation_id=evaluation_id))
        jobs = [_evaluation_job_card(job) for job in result.jobs]
        waiting_jobs = [job for job in jobs if job["column"] == "waiting"]
        running_jobs = [job for job in jobs if job["column"] == "running"]
        finished_jobs = [job for job in jobs if job["column"] == "finished"]
        context.update(
            {
                "status": result.status,
                "status_label": _status_label(result.status),
                "badge_class": _badge_class(result.status),
                "waiting_jobs": waiting_jobs,
                "running_jobs": running_jobs,
                "finished_jobs": finished_jobs,
                "waiting_total": len(waiting_jobs),
                "running_total": len(running_jobs),
                "finished_total": len(finished_jobs),
                "is_running": (
                    result.status not in _TERMINAL_STATUSES
                    or bool(waiting_jobs)
                    or bool(running_jobs)
                ),
            }
        )
        return render_template("evaluation_monitor.html", **context)
    except NotFoundError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_monitor.html", **context), 404
    except ValidationError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_monitor.html", **context), 400
    except AuthenticationError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_monitor.html", **context), 502
    except ExternalServiceError as exc:
        context["error_message"] = str(exc)
        return render_template("evaluation_monitor.html", **context), 502


def _evaluation_job_card(job) -> Dict[str, Any]:
    status = str(job.status or "unknown").lower()
    if status == "waiting":
        column = "waiting"
    elif status in {"running", "started"}:
        column = "running"
    else:
        column = "finished"

    stage = str(job.stage or "")
    stage_label = _JOB_STAGE_LABELS.get(stage, stage or "Job")
    if stage == "ssbo" and job.iteration:
        name = f"SSBO iteration {job.iteration} - job {job.job_id}"
    else:
        name = f"{stage_label} job {job.job_id}"

    return {
        "uuid": job.job_id,
        "job_id": job.job_id,
        "name": name,
        "stage": stage,
        "stage_label": stage_label,
        "iteration": job.iteration,
        "status": status,
        "status_label": _JOB_STATUS_LABELS.get(status, status),
        "badge_class": _JOB_STATUS_BADGES.get(status, "secondary"),
        "success": (
            True if status == "successful" else False if status == "failed" else None
        ),
        "created_at": _format_datetime(job.created_at),
        "link": url_for("onSimulationGroupDetails", group_id=job.job_id),
        "column": column,
    }


def _plot_state(visualization) -> str:
    if visualization is None:
        return "not_ready"
    return visualization.state.value


def _plot_message(visualization) -> str:
    if visualization is None or not visualization.waiting_message:
        return "Waiting for visualization."
    return visualization.waiting_message


def _progress_view(progress) -> Dict[str, Any] | None:
    if progress is None:
        return None
    config = dict(getattr(progress, "config", None) or {})
    problem = getattr(progress, "problem", None)
    importance_method = progress.importance_method or config.get("importance_method")
    if progress.kmax and "kmax" not in config:
        config["kmax"] = progress.kmax
    input_bounds = _input_bounds_view(problem)
    return {
        "stage": progress.stage or "-",
        "stage_label": _STAGE_LABELS.get(progress.stage or "", ""),
        "iteration": progress.iteration,
        "kmax": progress.kmax,
        "best_value": progress.best_value,
        "important_parameters": progress.important_parameters or [],
        "importance_method": importance_method or "",
        "importance_method_label": _label_or_dash(
            _IMPORTANCE_METHOD_LABELS, importance_method
        ),
        "jobs_submitted": progress.jobs_submitted,
        "jobs_by_stage": progress.jobs_by_stage or {},
        "settings": _settings_view(
            progress=progress,
            config=config,
            importance_method=importance_method,
            output_column=getattr(progress, "output_column", None),
            aggregation=getattr(progress, "aggregation", None),
        ),
        "input_bounds": input_bounds,
        "has_input_bounds": bool(input_bounds),
    }


def _settings_view(
    *,
    progress,
    config: Dict[str, Any],
    importance_method: str | None,
    output_column: str | None,
    aggregation: str | None,
) -> List[Dict[str, str]]:
    problem = getattr(progress, "problem", None) or {}
    output = output_column or problem.get("output") or "-"
    rows: List[tuple[str, Any]] = [
        ("Output parameter", output),
    ]
    if aggregation and config.get("output_is_timeseries") is True:
        rows.append(
            ("Output aggregation", _AGGREGATION_LABELS.get(aggregation, aggregation))
        )
    rows.append(
        (
            "Important parameter selection",
            _label_or_dash(_IMPORTANCE_METHOD_LABELS, importance_method),
        )
    )

    repetition_aggregation = config.get("repetition_aggregation")
    if repetition_aggregation:
        repetition_label = _REPETITION_AGGREGATION_LABELS.get(
            repetition_aggregation, repetition_aggregation
        )
        if repetition_aggregation == "percentile":
            percentile = config.get("repetition_percentile")
            if percentile is not None:
                repetition_label = f"{repetition_label} ({percentile:g})"
        rows.append(("Repetition aggregation", repetition_label))

    for key, label in (
        ("number_of_repetitions", "Repetitions"),
        ("sample_size", "Sample size (Saltelli)"),
        ("kmax", "kmax"),
        ("epsilon", "epsilon"),
        ("batch_size", "Batch size"),
        ("lhs_candidates", "LHS candidates"),
        ("random_state", "Random state"),
    ):
        rows.append((label, config.get(key)))

    optim_threshold = config.get("optim_threshold")
    rows.append(
        (
            "Optimization target",
            "not set" if optim_threshold is None else optim_threshold,
        )
    )

    if importance_method == IMPORTANCE_METHOD_MONTE_CARLO_FILTERING:
        rows.append(("MCF threshold", config.get("mcf_threshold")))
        direction = config.get("mcf_direction")
        rows.append(
            ("MCF direction", _label_or_dash(_MCF_DIRECTION_LABELS, direction))
        )
        rows.append(("MCF significance level", config.get("mcf_alpha")))

    return [
        {"label": label, "value": "-" if value is None or value == "" else str(value)}
        for label, value in rows
    ]


def _input_bounds_view(problem: Dict[str, Any] | None) -> List[Dict[str, Any]]:
    if not isinstance(problem, dict):
        return []
    names = problem.get("names")
    bounds = problem.get("bounds")
    if not isinstance(names, list) or not isinstance(bounds, list):
        return []
    rows: List[Dict[str, Any]] = []
    for name, bound in zip(names, bounds):
        if not isinstance(bound, (list, tuple)) or len(bound) < 2:
            continue
        rows.append({"name": str(name), "min": bound[0], "max": bound[1]})
    return rows


def _label_or_dash(labels: Dict[str, str], value: str | None) -> str:
    if not value:
        return "-"
    return labels.get(value, value)


def _load_models() -> List[Dict[str, str]]:
    usecases = current_app.extensions.get("usecases")
    if usecases is None:
        return []
    items = usecases.handle(ListSimulators(query=None)).simulators
    return [{"id": item.simulator_id, "display": _display_name(item)} for item in items]


def _display_name(item) -> str:
    version = getattr(item, "version", "") or ""
    if version and version != "unknown":
        return f"{item.model_name} ({version})"
    return item.model_name


def _extract_params(raw: List | None) -> List[Dict[str, str]]:
    params = []
    for item in raw or []:
        if isinstance(item, dict):
            name = item.get("name")
            p_type = item.get("type")
        else:
            name = getattr(item, "name", None)
            p_type = getattr(item, "type", None)
        if name and p_type:
            params.append({"name": name, "type": str(p_type)})
    return params


def _parse_run_evaluation() -> RunEvaluation:
    form = request.form
    simulator_id = (form.get("model") or "").strip()
    output = (form.get("output") or "").strip()
    aggregation = (form.get("aggregation") or "").strip() or None
    importance_method = (
        (form.get("importance_method") or "").strip() or IMPORTANCE_METHOD_SENSITIVITY
    )
    repetition_aggregation = (
        (form.get("repetition_aggregation") or "").strip()
        or DEFAULT_REPETITION_AGGREGATION
    )
    repetition_percentile = _parse_float_field(
        form.get("repetition_percentile"), DEFAULT_REPETITION_PERCENTILE
    )
    mcf_direction = (
        (form.get("mcf_direction") or "").strip() or DEFAULT_MCF_DIRECTION
    )
    mcf_alpha = _parse_float_field(form.get("mcf_alpha"), DEFAULT_MCF_ALPHA)
    mcf_threshold = _parse_float_field(form.get("mcf_threshold"), None)
    optim_threshold = _parse_float_field(form.get("optim_threshold"), None)

    if importance_method == IMPORTANCE_METHOD_MONTE_CARLO_FILTERING:
        if mcf_threshold is None:
            raise ValidationError(
                "A threshold is required to select the important parameters with "
                "Monte Carlo Filtering."
            )
        if mcf_direction not in SUPPORTED_MCF_DIRECTIONS:
            raise ValidationError(
                f"Unknown Monte Carlo Filtering direction '{mcf_direction}'."
            )

    names: List[str] = []
    bounds: List[List[float]] = []
    for key, value in form.items():
        if not key.startswith("params["):
            continue
        if not key.endswith("][min]"):
            continue
        name = key.split("[", 1)[1].split("]")[0]
        min_val = value.strip()
        max_val = (form.get(f"params[{name}][max]") or "").strip()
        if min_val and max_val:
            names.append(name)
            bounds.append([float(min_val), float(max_val)])

    problem: Dict[str, Any] | None = None
    if names and output:
        problem = {"names": names, "bounds": bounds, "output": output}

    return RunEvaluation(
        simulator_id=simulator_id,
        number_of_repetitions=int(form.get("repetitions") or 128),
        sample_size=int(form.get("sample_size") or 128),
        kmax=int(form.get("kmax") or 30),
        epsilon=float(form.get("epsilon") or 1e-3),
        batch_size=int(form.get("batch_size") or 1),
        lhs_candidates=int(form.get("lhs_candidates") or 1500),
        random_state=int(form.get("random_state") or 42),
        problem=problem,
        aggregation=aggregation,
        importance_method=importance_method,
        repetition_aggregation=repetition_aggregation,
        repetition_percentile=repetition_percentile,
        mcf_threshold=mcf_threshold,
        mcf_direction=mcf_direction,
        mcf_alpha=mcf_alpha,
        optim_threshold=optim_threshold,
    )


def _parse_float_field(raw: str | None, default: float | None) -> float | None:
    """Read a numeric form field, falling back to a default when it is empty."""

    value = (raw or "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        raise ValidationError(f"'{value}' is not a valid number.") from None


def _summary_to_row(summary: EvaluationSummary) -> Dict[str, Any]:
    return {
        "evaluation_id": summary.evaluation_id,
        "simulator_id": summary.simulator_id,
        "status": summary.status,
        "status_label": _status_label(summary.status),
        "badge_class": _badge_class(summary.status),
        "created_at": _format_datetime(summary.created_at),
        "detail_url": url_for(
            "onEvaluationDetails", evaluation_id=summary.evaluation_id
        ),
    }


def _status_label(status: str) -> str:
    return _STATUS_LABELS.get(status, status)


def _badge_class(status: str) -> str:
    return _STATUS_BADGES.get(status, "secondary")


def _format_datetime(value: datetime | None) -> str:
    if value is None:
        return "-"
    utc_value = value.astimezone(timezone.utc)
    return utc_value.strftime("%Y-%m-%dT%H:%M:%SZ")
