from __future__ import annotations

import io

import numpy as np
import pandas as pd
import pytest

from services.analytics.core.details.analytics_service_controller import (
    AnalyticsServiceController,
)
from services.analytics.core.details.sensitivity_analysis import (
    run_sobol_analysis,
)

_RESULTS_URL = "s3://rtmf/jobs/1097/subjobs/0/results.csv.zip"
_TIMESERIES_URL = "s3://rtmf/jobs/1097/subjobs/0/ts_0.csv.zip"


def _results_csv() -> str:
    rows = ["A;Queue"]
    for index in range(12):
        value = f"{0.1 * (index + 1):.1f}"
        if index < 3:
            rows.append(f"{value};ts_0.csv")
        else:
            rows.append(f"{value};{0.5 + 0.1 * index:.1f}")
    return "\n".join(rows) + "\n"


def test_sensitivity_aggregates_timeseries_output_from_s3_results(
    fake_results_repository,
) -> None:
    repository = fake_results_repository(
        {
            _RESULTS_URL: _results_csv(),
            _TIMESERIES_URL: "time;Queue\n0;0.4\n1;0.9\n2;0.6\n",
        }
    )
    controller = AnalyticsServiceController(results_repository=repository)

    result = controller.analyze_sensitivity(
        problem={
            "names": ["A"],
            "bounds": [[0.0, 2.0]],
        },
        n_real=4,
        output_names=["Queue"],
        results_urls=[_RESULTS_URL],
        aggregation="mean",
    )

    assert repository.downloads == [_RESULTS_URL, _TIMESERIES_URL]
    assert "Queue" in result.mean_data_csv
    assert "ts_0.csv" not in result.mean_data_csv


def _repeated_results_csv(n_real: int = 4) -> str:
    """Three configurations of one parameter, each with `n_real` realizations.

    Every configuration has the same mean but a different spread, so the
    variance of the configurations varies and the Sobol normalization stays
    well defined.
    """

    offsets = (
        (0.0, 1.0, 2.0, 3.0),
        (-1.5, 0.5, 1.5, 5.5),
        (0.0, 0.0, 3.0, 3.0),
    )
    rows = ["x;out"]
    for config, spread in enumerate(offsets):
        assert len(spread) == n_real
        for offset in spread:
            rows.append(f"{config};{10 * config + offset}")
    return "\n".join(rows) + "\n"


def _out_values(csv_text: str) -> list[float]:
    frame = pd.read_csv(io.StringIO(csv_text), sep=";")
    return [float(value) for value in frame["out"]]


def _analyze(**kwargs):
    return run_sobol_analysis(
        csv_data=_repeated_results_csv(),
        problem={"names": ["x"], "bounds": [[0.0, 2.0]]},
        n_real=4,
        output_names=["out"],
        **kwargs,
    )


def test_repetition_aggregation_defaults_to_the_mean() -> None:
    result = _analyze()

    # The mean path must stay byte for byte identical to the previous output.
    assert result.aggregated_data_csv == result.mean_data_csv
    assert _out_values(result.aggregated_data_csv) == [1.5, 11.5, 21.5]


def test_percentile_repetition_aggregation_merges_the_repetitions() -> None:
    result = _analyze(
        repetition_aggregation="percentile", repetition_percentile=90
    )

    # np.percentile with linear interpolation: 2 + 0.7 * (3 - 2) = 2.7
    assert _out_values(result.aggregated_data_csv) == [2.7, 14.3, 23.0]
    # The mean based Sobol indices are untouched by the repetition aggregation.
    assert _out_values(result.mean_data_csv) == [1.5, 11.5, 21.5]


def test_min_and_max_repetition_aggregations() -> None:
    minimum = _analyze(repetition_aggregation="min")
    maximum = _analyze(repetition_aggregation="max")
    median = _analyze(repetition_aggregation="median")

    assert _out_values(minimum.aggregated_data_csv) == [0.0, 8.5, 20.0]
    assert _out_values(maximum.aggregated_data_csv) == [3.0, 15.5, 23.0]
    assert _out_values(median.aggregated_data_csv) == [1.5, 11.0, 21.5]


def test_unsupported_repetition_aggregation_is_rejected() -> None:
    with pytest.raises(ValueError):
        _analyze(repetition_aggregation="p90")


def test_percentile_outside_the_unit_interval_is_rejected() -> None:
    with pytest.raises(ValueError):
        _analyze(repetition_aggregation="percentile", repetition_percentile=150)
    with pytest.raises(ValueError):
        _analyze(repetition_aggregation="percentile", repetition_percentile=-1)


def test_the_repetition_aggregation_helper_lives_in_use_case_contracts() -> None:
    # The evaluator needs the same helper, so it lives in the shared layer.
    from use_case_contracts.repetition_aggregation import (
        aggregate_repetitions,
        resolve_repetition_aggregation,
    )

    spec = resolve_repetition_aggregation("percentile", 90)

    assert aggregate_repetitions(np.array([1.0, 2.0, 3.0, 4.0]), spec) == pytest.approx(
        3.7
    )
