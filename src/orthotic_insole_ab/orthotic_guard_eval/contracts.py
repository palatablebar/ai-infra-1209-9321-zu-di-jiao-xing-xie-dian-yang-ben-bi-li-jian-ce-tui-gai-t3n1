"""Data contracts for offline guardrail slice replay and empty/all-negative evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SliceEvalRecord:
    """Single offline replay sample for blister/remake guardrail detection."""

    session_id: str
    y_true: int
    y_score: float
    baseline_remake: float = 0.0
    treated_remake: float = 0.0


@dataclass(frozen=True)
class GuardSliceReport:
    """Guardrail classification & counterfactual replay metrics for one slice."""

    slice_id: str
    sample_count: int
    positive_count: int
    negative_count: int
    predicted_positive_count: int
    tp: int
    fp: int
    tn: int
    fn: int
    precision: float | None
    recall: float | None
    f1: float | None
    pr_auc: float | None
    roc_auc: float | None
    raw_accuracy: float | None
    false_alarm_rate: float | None
    remake_delta: float | None
    accuracy_misleading: bool
    slice_status: str


@dataclass(frozen=True)
class GuardBenchSummary:
    """Aggregated offline benchmark evaluation across all arch/clinic slices."""

    bench_id: str
    threshold: float
    total_samples: int
    total_positives: int
    micro_precision: float | None
    micro_recall: float | None
    micro_f1: float | None
    macro_f1_valid_slices: float | None
    empty_slice_ids: tuple[str, ...]
    all_negative_slice_ids: tuple[str, ...]
    no_alarm_slice_ids: tuple[str, ...]
    slice_reports: tuple[GuardSliceReport, ...] = field(default_factory=tuple)
