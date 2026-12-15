from __future__ import annotations

from adapters.analytics_rest_adapter.config import AnalyticsConfig
from adapters.analytics_rest_adapter.rest_adapter import (
    RestAnalyticsAdapter,
    _monte_carlo_run_from_payload,
)


def test_monte_carlo_run_from_payload_maps_fields() -> None:
    run = _monte_carlo_run_from_payload(
        {
            "index": 3,
            "behavioural": True,
            "parameters": {"A": 1.0},
            "outputs": {"output": 2.5},
        }
    )

    assert run.index == 3
    assert run.behavioural is True
    assert run.parameters == {"A": 1.0}
    assert run.outputs == {"output": 2.5}


def test_monte_carlo_run_from_payload_defaults_to_empty() -> None:
    run = _monte_carlo_run_from_payload({"index": 0})

    assert run.behavioural is False
    assert run.parameters == {}
    assert run.outputs == {}


def test_monte_carlo_response_uses_internal_field_defaults(monkeypatch) -> None:
    adapter = RestAnalyticsAdapter(AnalyticsConfig(base_url="http://analytics"))
    request = {}
    response = {
        "output_column": "output",
        "threshold": 2.0,
        "direction": "greater",
        "aggregation": None,
        "behavioural_count": 2,
        "non_behavioural_count": 1,
        "runs": [
            {
                "index": 0,
                "behavioural": True,
                "parameters": {"A": 0.1},
                "outputs": {"output": 1.0},
            }
        ],
        "parameters": [],
    }

    def request_json(**kwargs):
        request.update(kwargs)
        return response

    monkeypatch.setattr(adapter, "_request_json", request_json)

    result = adapter.analyze_monte_carlo_filtering(
        csv_data="A;output\n0.1;1\n0.2;2\n0.9;3\n",
        problem={"names": ["A"]},
        output_column="output",
        threshold=2.0,
        direction="greater",
        output_aggregations={"output": "max"},
        run_output_columns=["output"],
    )

    assert request["payload"]["output_aggregations"] == {"output": "max"}
    assert request["payload"]["run_output_columns"] == ["output"]
    assert result.runs[0].index == 0
    assert result.runs[0].behavioural is True
    assert result.runs[0].outputs == {"output": 1.0}


def test_sensitivity_analysis_sends_the_repetition_settings(monkeypatch) -> None:
    adapter = RestAnalyticsAdapter(AnalyticsConfig(base_url="http://analytics"))
    request = {}
    response = {
        "mean_data_csv": "seed;A;output\n1;0.1;1.0\n",
        "aggregated_data_csv": "seed;A;output\n1;0.1;2.0\n",
        "important_parameters": ["A"],
        "deterministic_indices_csv": "A,S1\nA,0.5\n",
        "stochastic_indices_csv": "A,S1\nA,0.2\n",
    }

    def request_json(**kwargs):
        request.update(kwargs)
        return response

    monkeypatch.setattr(adapter, "_request_json", request_json)

    result = adapter.analyze_sensitivity(
        csv_data="A;output\n0.1;1\n",
        problem={"names": ["A"]},
        n_real=10,
        output_names=["output"],
        aggregation="mean",
        repetition_aggregation="percentile",
        repetition_percentile=90,
    )

    assert request["payload"]["repetition_aggregation"] == "percentile"
    assert request["payload"]["repetition_percentile"] == 90
    assert result.aggregated_data_csv == "seed;A;output\n1;0.1;2.0\n"


def test_sensitivity_analysis_falls_back_to_the_mean_data(monkeypatch) -> None:
    adapter = RestAnalyticsAdapter(AnalyticsConfig(base_url="http://analytics"))
    response = {
        "mean_data_csv": "seed;A;output\n1;0.1;1.0\n",
        "important_parameters": ["A"],
        "deterministic_indices_csv": "A,S1\nA,0.5\n",
        "stochastic_indices_csv": "A,S1\nA,0.2\n",
    }

    monkeypatch.setattr(adapter, "_request_json", lambda **kwargs: response)

    result = adapter.analyze_sensitivity()

    assert result.aggregated_data_csv == result.mean_data_csv
