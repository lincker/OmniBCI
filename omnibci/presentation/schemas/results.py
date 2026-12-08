"""Live decoded results for the current engine generation."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class TrialResponse(BaseModel):
    generation: str
    trial_number: int
    target_id: int
    event_id: int
    confidence: float | None = None
    forced: bool
    produced_at: datetime
    processing_revision: str | None = None
    acquisition_revision: str | None = None


class ResultsResponse(BaseModel):
    generation: str | None
    trials: list[TrialResponse]


class EpochResult(BaseModel):
    target_id: int
    confidence: float | None = None
    forced: bool


class EpochSummary(BaseModel):
    generation: str
    epoch_number: int
    event_id: int | None
    processing_revision: str | None
    acquisition_revision: str | None
    status: Literal["decoded", "no_result", "interrupted", "error"]
    reason: Literal["prediction", "end_marker", "next_start", "decoder_abstained", "stream_stop",
                    "processor_stop", "processing_detached", "source_unavailable", "error"]
    sample_rate: float | None
    channel_count: int
    sample_count: int
    pre_trigger_samples: int
    started_at: datetime
    completed_at: datetime
    trial_number: int | None
    result: EpochResult | None
    detail: str | None = None
    error: str | None


class EpochListResponse(BaseModel):
    generation: str | None
    total: int = Field(description="Number of closed epochs currently retained in memory (up to 2,000).")
    offset: int
    limit: int
    epochs: list[EpochSummary]
