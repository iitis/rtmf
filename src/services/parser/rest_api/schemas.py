from pydantic import BaseModel, Field
from typing import List, Tuple, Optional

class RecognizeResponse(BaseModel):
    recognition_id: str

class Metrics(BaseModel):
    recovery_time_in_steps: Optional[int] = Field(None, description="Duration (number of steps) of the longest identified 'Recover' phase.")
    shock_time_in_steps: Optional[int] = Field(None, description="Duration (number of steps) of the longest identified 'Absorb' phase.")
    shock_drop_pct_ref_normal: Optional[float] = Field(None, description="Percentage drop during the longest 'Absorb' phase relative to the average value of the immediately preceding 'Plan' phase.")
    shock_drop_pct_ref_baseline: Optional[float] = Field(None, description="Percentage drop during the longest 'Absorb' phase relative to the user-provided baseline parameter.")
    shock_stage_avg: Optional[float] = Field(None, description="Average metric value during the longest 'Absorb' phase.")
    shock_stage_std: Optional[float] = Field(None, description="Standard deviation of the metric value during the longest 'Absorb' phase.")
    Lambda: Optional[float] = Field(None, description="Difference between the mean of measurements in 'Plan' (class 1) phases and the mean of measurements in 'Absorb' (class 2) phases.")
    RL: Optional[float] = Field(None, description="Resilience loss area between baseline (provided baseline or mean of 'Plan' phases) and metric values across 'Absorb' (class 2) and 'Recover' (class 3) phases integrated over time.")
    Rt: Optional[float] = Field(None, description="Ratio of the area under the metric curve across 'Absorb' (class 2) and 'Recover' (class 3) phases to the baseline rectangle area over the same time span.")

class PhasesResponse(BaseModel):
    phases: List[Tuple[int, int, str]] = Field(..., description="List of identified phases [start_step, end_step, phase_name]")
    metrics: Metrics = Field(default_factory=Metrics, description="Calculated metrics for the identified phases")

class StatusResponse(BaseModel):
    recognition_id: str
    status: str
