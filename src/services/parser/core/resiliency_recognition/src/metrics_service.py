import pandas as pd
import numpy as np
import config

_trapezoid = getattr(np, "trapezoid", None) or getattr(np, "trapz")

_PLAN_LABELS = ("Plan", "Normal")
_ABSORB_LABELS = ("Absorb", "Shock")
_RECOVER_LABELS = ("Recover", "Recovery")

class MetricsService:
    def calculate_metrics(self, df: pd.DataFrame, phases: list, baseline: float = None) -> dict:
        """
        Calculates resilience metrics based on identified phases.
        Returns only the requested metrics.
        """
        if not phases:
            return {}

        metric_values = df[config.METRIC_COLUMN].values
        metrics = {}
        
        # 1. Recovery Time (Longest recovery phase duration)
        metrics["recovery_time_in_steps"] = self._calculate_recovery_time(phases)
        
        # 2. Shock Duration (Longest shock phase duration)
        metrics["shock_time_in_steps"] = self._calculate_shock_time(phases)
        
        # 3. Shock drop and stage metrics for the longest Shock phase
        shock_metrics = self._calculate_shock_metrics(metric_values, phases, baseline)
        metrics.update(shock_metrics)

        # 4. Lambda (mean of Normal measurements minus mean of Shock measurements)
        metrics["Lambda"] = self._calculate_lambda(metric_values, phases)

        # 5. RL (time-integrated resilience loss across Shock and Recovery phases)
        metrics["RL"] = self._calculate_rl(df, metric_values, phases, baseline)

        # 6. Rt (time-integrated resilience ratio across Shock and Recovery phases)
        metrics["Rt"] = self._calculate_rt(df, metric_values, phases, baseline)
        
        return metrics

    def _calculate_recovery_time(self, phases: list) -> int:
        """
        Calculates recovery_time as the duration of the longest Recover phase.
        This serves as a noise-resistant filter.
        """
        recovery_durations = [p[1] - p[0] + 1 for p in phases if p[2] in _RECOVER_LABELS]
        if not recovery_durations:
            return 0
        return int(max(recovery_durations))

    def _calculate_shock_time(self, phases: list) -> int:
        """
        Calculates time_of_shock as the duration of the longest Absorb phase.
        This serves as a noise-resistant filter.
        """
        shock_durations = [p[1] - p[0] + 1 for p in phases if p[2] in _ABSORB_LABELS]
        if not shock_durations:
            return 0
        return int(max(shock_durations))

    def _calculate_shock_metrics(self, metric_values: np.ndarray, phases: list, baseline: float = None) -> dict:
        """
        Calculates metrics for the longest Absorb phase:
        - Average metric value during the phase.
        - Standard deviation of metric value during the phase.
        - Drop percentage relative to the immediately preceding Plan phase.
        - Drop percentage relative to the provided baseline (if any).
        """
        metrics = {}
        
        # Find all Absorb phases and their indices
        shock_indices = [i for i, p in enumerate(phases) if p[2] in _ABSORB_LABELS]
        if not shock_indices:
            return metrics
            
        # Find the longest Absorb phase
        longest_shock_idx = -1
        max_duration = -1
        
        for idx in shock_indices:
            duration = phases[idx][1] - phases[idx][0] + 1
            if duration > max_duration:
                max_duration = duration
                longest_shock_idx = idx
        
        if longest_shock_idx == -1:
            return metrics
            
        shock_phase = phases[longest_shock_idx]
        shock_values = metric_values[shock_phase[0]:shock_phase[1]+1]
        
        avg_shock_val = np.mean(shock_values)
        std_shock_val = np.std(shock_values)
        
        # 1. Drop relative to preceding Plan phase
        if longest_shock_idx > 0:
            prev_phase = phases[longest_shock_idx - 1]
            if prev_phase[2] in _PLAN_LABELS:
                normal_values = metric_values[prev_phase[0]:prev_phase[1]+1]
                avg_normal = np.mean(normal_values)
                if avg_normal > 0:
                    drop_pct = ((avg_normal - avg_shock_val) / avg_normal) * 100
                    metrics["shock_drop_pct_ref_normal"] = float(drop_pct)
        
        # 2. Drop relative to baseline
        if baseline is not None and baseline > 0:
            drop_pct_baseline = ((baseline - avg_shock_val) / baseline) * 100
            metrics["shock_drop_pct_ref_baseline"] = float(drop_pct_baseline)
        else:
            metrics["shock_drop_pct_ref_baseline"] = None
            
        metrics["shock_stage_avg"] = float(avg_shock_val)
        metrics["shock_stage_std"] = float(std_shock_val)
            
        return metrics

    def _calculate_normal_mean(self, metric_values: np.ndarray, phases: list) -> float | None:
        normal_slices = [
            metric_values[start:end + 1]
            for start, end, label in phases
            if label in _PLAN_LABELS
        ]
        if not normal_slices:
            return None
        normal_values = np.concatenate(normal_slices)
        if normal_values.size == 0:
            return None
        return float(np.mean(normal_values))

    def _extract_time_axis(self, df: pd.DataFrame, length: int) -> np.ndarray:
        time_cols = [c for c in df.columns if c.lower() == "time"]
        if time_cols:
            time_series = pd.to_numeric(df[time_cols[0]], errors="coerce")
            if not time_series.isna().any() and len(time_series) == length:
                return time_series.to_numpy(dtype=float)
        return np.arange(length, dtype=float)

    def _collect_affected_segments(self, phases: list) -> list[tuple[int, int]]:
        """
        Merges adjacent Absorb (class 2) and Recover (class 3) phases into
        continuous [start, end] index segments so phase boundaries are preserved.
        """
        segments: list[tuple[int, int]] = []
        for start, end, label in phases:
            if label not in (*_ABSORB_LABELS, *_RECOVER_LABELS):
                continue
            if segments and start <= segments[-1][1] + 1:
                segments[-1] = (segments[-1][0], max(segments[-1][1], int(end)))
            else:
                segments.append((int(start), int(end)))
        return segments

    def _calculate_lambda(self, metric_values: np.ndarray, phases: list) -> float | None:
        """
        Calculates Lambda as the difference between the mean of measurements
        in Plan phases (class 1) and the mean of measurements in Absorb phases (class 2).
        """
        normal_mean = self._calculate_normal_mean(metric_values, phases)
        shock_slices = [
            metric_values[start:end + 1]
            for start, end, label in phases
            if label in _ABSORB_LABELS
        ]

        if normal_mean is None or not shock_slices:
            return None

        shock_values = np.concatenate(shock_slices)
        if shock_values.size == 0:
            return None

        return round(float(normal_mean - np.mean(shock_values)), 2)

    def _resolve_baseline(
        self,
        metric_values: np.ndarray,
        phases: list,
        baseline: float | None = None,
    ) -> float | None:
        if baseline is not None:
            return float(baseline)
        return self._calculate_normal_mean(metric_values, phases)

    def _calculate_rl(
        self,
        df: pd.DataFrame,
        metric_values: np.ndarray,
        phases: list,
        baseline: float | None = None,
    ) -> float | None:
        """
        Calculates RL (resilience loss area) between baseline and the metric curve
        across Shock (class 2) and Recovery (class 3) phases using trapezoidal
        integration over the time axis.
        """
        effective_baseline = self._resolve_baseline(metric_values, phases, baseline)
        if effective_baseline is None:
            return None

        segments = self._collect_affected_segments(phases)
        if not segments:
            return None

        time_axis = self._extract_time_axis(df, len(metric_values))
        total_loss_area = 0.0
        total_duration = 0.0

        for start, end in segments:
            t_seg = time_axis[start:end + 1]
            y_seg = np.asarray(metric_values[start:end + 1], dtype=float)
            if len(t_seg) < 2:
                continue
            seg_duration = float(t_seg[-1] - t_seg[0])
            if seg_duration <= 0.0:
                continue
            total_duration += seg_duration
            total_loss_area += float(_trapezoid(np.maximum(0.0, effective_baseline - y_seg), t_seg))

        if total_duration <= 0.0:
            return None

        return round(float(total_loss_area), 2)

    def _calculate_rt(
        self,
        df: pd.DataFrame,
        metric_values: np.ndarray,
        phases: list,
        baseline: float | None = None,
    ) -> float | None:
        """
        Calculates Rt as the ratio of the area under the metric curve across
        Shock (class 2) and Recovery (class 3) phases to the baseline rectangle
        area over the same time span using trapezoidal integration.
        """
        effective_baseline = self._resolve_baseline(metric_values, phases, baseline)
        if effective_baseline is None:
            return None

        segments = self._collect_affected_segments(phases)
        if not segments:
            return None

        time_axis = self._extract_time_axis(df, len(metric_values))
        total_curve_area = 0.0
        total_duration = 0.0

        for start, end in segments:
            t_seg = time_axis[start:end + 1]
            y_seg = np.asarray(metric_values[start:end + 1], dtype=float)
            if len(t_seg) < 2:
                continue
            seg_duration = float(t_seg[-1] - t_seg[0])
            if seg_duration <= 0.0:
                continue
            total_duration += seg_duration
            total_curve_area += float(_trapezoid(y_seg, t_seg))

        if total_duration <= 0.0:
            return None

        rectangle_area = effective_baseline * total_duration
        if rectangle_area <= 0.0:
            return None

        return round(float(total_curve_area / rectangle_area), 2)

    # Helper methods kept for potential future use but not currently in main output
    def _calculate_durations(self, phases: list) -> dict:
        durations = {}
        total_duration = 0
        for start, end, label in phases:
            duration = end - start + 1
            total_duration += duration
            key = f"{label.lower()}_duration"
            durations[key] = durations.get(key, 0) + int(duration)
        durations["total_duration"] = int(total_duration)
        return durations

    def _calculate_baseline_value(self, metric_values: np.ndarray, phases: list) -> float:
        normal_phases = [p for p in phases if p[2] in _PLAN_LABELS]
        if normal_phases:
            first_normal = normal_phases[0]
            return float(np.mean(metric_values[first_normal[0]:first_normal[1]+1]))
        return None

    def _calculate_min_value_during_shock(self, metric_values: np.ndarray, phases: list) -> float:
        shock_phases = [p for p in phases if p[2] in _ABSORB_LABELS]
        if shock_phases:
            all_shock_values = []
            for start, end, _ in shock_phases:
                all_shock_values.extend(metric_values[start:end+1])
            return float(np.min(all_shock_values))
        return None

    def _calculate_average_recovery_speed(self, metric_values: np.ndarray, phases: list) -> float:
        recovery_phases = [p for p in phases if p[2] in _RECOVER_LABELS]
        speeds = []
        for start, end, _ in recovery_phases:
            s_val = metric_values[start]
            e_val = metric_values[end]
            dur = end - start + 1
            if dur > 1:
                speeds.append((e_val - s_val) / dur)
        return float(np.mean(speeds)) if speeds else None

    def _calculate_resilience_loss(self, metric_values: np.ndarray, phases: list, baseline_val: float) -> dict:
        if baseline_val is None:
            return {}
        shock_indices = [i for i, p in enumerate(phases) if p[2] in _ABSORB_LABELS]
        if not shock_indices:
            return {}
        first_shock_phase_idx = shock_indices[0]
        start_affected = phases[first_shock_phase_idx][0]
        end_affected = phases[-1][1]
        for i in range(first_shock_phase_idx + 1, len(phases)):
            if phases[i][2] in _PLAN_LABELS:
                end_affected = phases[i][0] - 1
                break
        affected_values = metric_values[start_affected:end_affected+1]
        loss_area = np.sum(np.maximum(0, baseline_val - affected_values))
        res_metrics = {"resilience_loss_area": float(loss_area)}
        total_potential_area = baseline_val * (end_affected - start_affected + 1)
        if total_potential_area > 0:
            res_metrics["robustness_index"] = float(1 - (loss_area / total_potential_area))
        return res_metrics
