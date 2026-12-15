from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pandas as pd

from use_case_contracts.constants import (
    DEFAULT_REPETITION_AGGREGATION,
    DEFAULT_REPETITION_PERCENTILE,
    REPETITION_AGGREGATION_PERCENTILE,
    SUPPORTED_REPETITION_AGGREGATIONS,
)


@dataclass(frozen=True)
class RepetitionAggregationSpec:
    name: str
    aggregator: Callable[[pd.Series], float]


def _percentile_aggregator(percentile: float) -> Callable[[pd.Series], float]:
    def aggregator(series: pd.Series) -> float:
        return float(series.quantile(percentile / 100.0))

    return aggregator


def resolve_repetition_aggregation(
    method: str | None,
    percentile: float | None = None,
) -> RepetitionAggregationSpec:
    """Look up the aggregation used to merge the repetitions of one configuration."""

    name = (method or DEFAULT_REPETITION_AGGREGATION).strip().lower()
    if name not in SUPPORTED_REPETITION_AGGREGATIONS:
        raise ValueError(
            f"Unsupported repetition aggregation method: {method!r}"
        )

    if name == REPETITION_AGGREGATION_PERCENTILE:
        value = (
            DEFAULT_REPETITION_PERCENTILE
            if percentile is None
            else float(percentile)
        )
        if not 0.0 <= value <= 100.0:
            raise ValueError(
                f"Repetition percentile must be between 0 and 100, got {value}"
            )
        return RepetitionAggregationSpec(
            name=name,
            aggregator=_percentile_aggregator(value),
        )

    return RepetitionAggregationSpec(name=name, aggregator=name)


def aggregate_repetitions(
    values: np.ndarray,
    spec: RepetitionAggregationSpec,
) -> float:
    """Merge the realizations of a single configuration into one value."""

    series = pd.Series(np.asarray(values, dtype=float)).dropna()
    if series.empty:
        raise ValueError(
            "No numeric values available to aggregate the repetitions of a "
            "configuration"
        )
    return float(series.agg(spec.aggregator))


def aggregate_repetitions_frame(
    values: np.ndarray,
    spec: RepetitionAggregationSpec,
) -> np.ndarray:
    """Aggregate a ``(configurations, repetitions, columns)`` block along the repetitions."""

    if values.ndim != 3:
        raise ValueError(
            "Expected a (configurations, repetitions, columns) block, got "
            f"{values.ndim} dimensions"
        )

    aggregated = np.empty((values.shape[0], values.shape[2]), dtype=float)
    for column in range(values.shape[2]):
        aggregated[:, column] = [
            aggregate_repetitions(row, spec) for row in values[:, :, column]
        ]
    return aggregated
