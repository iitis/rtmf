from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

_RECOGNITION_SRC = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "services"
    / "parser"
    / "core"
    / "resiliency_recognition"
    / "src"
)
if str(_RECOGNITION_SRC) not in sys.path:
    sys.path.insert(0, str(_RECOGNITION_SRC))

from metrics_service import MetricsService  # noqa: E402
from services.parser.rest_api.schemas import Metrics, PhasesResponse  # noqa: E402


def test_calculate_metrics_computes_lambda_rl_and_rt_with_normal_baseline() -> None:
    # time step dt = 0.5
    # Normal: indices 0..1 (values 10, 10) -> mean = 10.0
    # Shock:  indices 2..4 (t = 1.0, 1.5, 2.0; values 6, 6, 6)
    # Recovery: indices 5..6 (t = 2.5, 3.0; values 8, 10)
    # Merged affected segment [2..6]: t from 1.0 to 3.0 (duration = 2.0)
    # Curve area (trapezoid):
    #   [1.0,1.5]: (6+6)/2 * 0.5 = 3.0
    #   [1.5,2.0]: (6+6)/2 * 0.5 = 3.0
    #   [2.0,2.5]: (6+8)/2 * 0.5 = 3.5
    #   [2.5,3.0]: (8+10)/2 * 0.5 = 4.5
    #   total curve area = 14.0
    # Rectangle area = 10.0 * 2.0 = 20.0
    # RL = 20.0 - 14.0 = 6.0
    # Rt = 14.0 / 20.0 = 0.7
    # Lambda = 10.0 - 6.0 = 4.0
    df = pd.DataFrame(
        {
            "time": [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0],
            "metric": [10.0, 10.0, 6.0, 6.0, 6.0, 8.0, 10.0],
        }
    )
    phases = [
        [0, 1, "Normal"],
        [2, 4, "Shock"],
        [5, 6, "Recovery"],
    ]

    result = MetricsService().calculate_metrics(df, phases)

    assert result["Lambda"] == pytest.approx(4.0)
    assert result["RL"] == pytest.approx(6.0)
    assert result["Rt"] == pytest.approx(0.7)
    # Existing metrics remain intact
    assert result["shock_time_in_steps"] == 3
    assert result["recovery_time_in_steps"] == 2
    assert result["shock_stage_avg"] == pytest.approx(6.0)


def test_calculate_metrics_uses_explicit_baseline_for_rl_and_rt() -> None:
    df = pd.DataFrame(
        {
            "time": [0.0, 1.0, 2.0, 3.0],
            "metric": [10.0, 5.0, 5.0, 10.0],
        }
    )
    phases = [
        [0, 0, "Normal"],
        [1, 2, "Shock"],
        [3, 3, "Normal"],
    ]

    # Segment [1..2]: t in [1.0, 2.0], duration = 1.0, curve area = 5.0
    # Explicit baseline = 20.0 -> rectangle = 20.0, RL = 15.0, Rt = 5.0 / 20.0 = 0.25
    # Lambda still compares Normal mean (10.0) - Shock mean (5.0) = 5.0
    result = MetricsService().calculate_metrics(df, phases, baseline=20.0)

    assert result["Lambda"] == pytest.approx(5.0)
    assert result["RL"] == pytest.approx(15.0)
    assert result["Rt"] == pytest.approx(0.25)


def test_calculate_metrics_handles_multiple_affected_segments() -> None:
    df = pd.DataFrame(
        {
            "time": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0],
            "metric": [10.0, 4.0, 4.0, 10.0, 6.0, 6.0],
        }
    )
    phases = [
        [0, 0, "Normal"],
        [1, 2, "Shock"],
        [3, 3, "Normal"],
        [4, 5, "Shock"],
    ]

    # Normal mean = 10.0, Shock mean = (4+4+6+6)/4 = 5.0 -> Lambda = 5.0
    # Seg 1 [1..2]: dur=1.0, curve=4.0, loss=6.0
    # Seg 2 [4..5]: dur=1.0, curve=6.0, loss=4.0
    # Total: dur=2.0, rect=20.0, curve=10.0, RL=10.0, Rt=0.5
    result = MetricsService().calculate_metrics(df, phases)

    assert result["Lambda"] == pytest.approx(5.0)
    assert result["RL"] == pytest.approx(10.0)
    assert result["Rt"] == pytest.approx(0.5)


def test_calculate_metrics_returns_none_when_required_phases_missing() -> None:
    df = pd.DataFrame({"time": [0.0, 1.0, 2.0], "metric": [1.0, 1.0, 1.0]})
    phases = [[0, 2, "Normal"]]

    result = MetricsService().calculate_metrics(df, phases)

    assert result["Lambda"] is None
    assert result["RL"] is None
    assert result["Rt"] is None


def test_calculate_metrics_rounds_lambda_rl_and_rt_to_two_decimals() -> None:
    df = pd.DataFrame(
        {
            "time": [0.0, 1.0, 2.0, 3.0],
            "metric": [1.0, 0.3333, 0.3333, 1.0],
        }
    )
    phases = [
        [0, 0, "Normal"],
        [1, 2, "Shock"],
        [3, 3, "Normal"],
    ]

    result = MetricsService().calculate_metrics(df, phases)

    assert result["Lambda"] == 0.67
    assert result["RL"] == 0.67
    assert result["Rt"] == 0.33


def test_parser_response_schema_preserves_lambda_rl_and_rt() -> None:
    response = PhasesResponse(
        phases=[(0, 1, "Normal"), (2, 4, "Shock"), (5, 6, "Recovery")],
        metrics=Metrics(
            recovery_time_in_steps=2,
            shock_time_in_steps=3,
            shock_drop_pct_ref_normal=40.0,
            shock_drop_pct_ref_baseline=None,
            shock_stage_avg=6.0,
            shock_stage_std=0.0,
            Lambda=4.0,
            RL=6.0,
            Rt=0.7,
        ),
    )

    dumped = response.model_dump()
    assert dumped["metrics"]["Lambda"] == pytest.approx(4.0)
    assert dumped["metrics"]["RL"] == pytest.approx(6.0)
    assert dumped["metrics"]["Rt"] == pytest.approx(0.7)
