"""Contracts for store-level anti-disturbance monitoring and boundary adjudication."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class SpikeRun:
    """A maximal consecutive run of confirmed pressure-probe spike points."""

    clinic_id: str
    start_index: int
    end_index: int  # inclusive, index within the clinic-ordered session list
    length: int
    session_ids: tuple[str, ...]
    peak_index: int
    peak_heel_kpa: float
    max_robust_z: float
    robust_center_kpa: float
    robust_scale_kpa: float


@dataclass(frozen=True)
class ClinicReadingWeight:
    """Localized reading-weight decision for one clinic."""

    clinic_id: str
    session_count: int
    confirmed_spike_run_count: int
    confirmed_spike_point_count: int
    isolated_outlier_count: int
    robust_center_kpa: float
    robust_scale_kpa: float
    max_robust_z: float
    clinic_weight: float
    session_weights: Mapping[str, float]
    weight_reason_code: str
    spike_runs: tuple[SpikeRun, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ClinicContribution:
    """Raw vs weighted contribution of one clinic to the cross-store monitor."""

    clinic_id: str
    clinic_weight: float
    session_weight_sum: float
    raw_heel_mean_kpa: float
    weighted_heel_mean_kpa: float
    raw_blister_rate: float
    weighted_blister_rate: float
    raw_remake_rate: float
    weighted_remake_rate: float
    contribution_digest: str


@dataclass(frozen=True)
class ClinicVerdictFingerprint:
    """Deterministic fingerprint of the existing-engine verdict for one clinic slice."""

    clinic_id: str
    session_count: int
    digest: str
    engine_state: str
    engine_tripped: bool
    trigger_reasons: tuple[str, ...]
    remake_rate: float
    blister_rate: float
    mean_severe_risk_prob: float
    ood_session_ids: tuple[str, ...]
    remake_welford_status: str
    remake_mean: float
    remake_variance: float
    heel_welford_status: str
    heel_mean: float
    heel_variance: float


@dataclass(frozen=True)
class ZeroVarianceCheckpoint:
    n: int
    mean: float
    population_variance: float
    sample_variance: float
    safe_std: float
    status: str


@dataclass(frozen=True)
class ZeroVarianceReport:
    scope_id: str
    metric_name: str
    checkpoints: tuple[ZeroVarianceCheckpoint, ...]
    final_status: str
    final_mean: float
    final_variance: float
    stable_across_repeats: bool
    repeat_digests: tuple[str, ...]
    convergence_digest: str
    guard_slice_status: str | None = None


@dataclass(frozen=True)
class DriftPolicyScore:
    policy_id: str
    label: str
    pressure_gate_z: float | None
    event_channel_action: str
    spike_suppression_rate: float
    spike_points_total: int
    spike_points_suppressed: int
    false_alarms_on_controls: int
    drift_ground_truth_onset: int | None
    drift_detected_at: int | None
    collapse_index: int | None
    detection_delay_sessions: int | None
    detected_before_collapse: bool
    drift_alarm_session_id: str | None
    feasible: bool
    feasibility_reasons: tuple[str, ...]


@dataclass(frozen=True)
class BoundaryDecision:
    scenario_id: str
    grid: tuple[DriftPolicyScore, ...]
    selected_policy_id: str
    selection_rule: str
    decision_id: str
    rationale: str
    evidence_digest: str


@dataclass(frozen=True)
class DispositionRecord:
    """Auditable disposition basis emitted by the anti-disturbance adjudicator."""

    disposition_id: str
    code: str
    scope_clinic_id: str
    severity: str
    title: str
    evidence: Mapping[str, Any]
    action: str
    evidence_digest: str


@dataclass(frozen=True)
class ScenarioAnalysis:
    scenario_id: str
    title: str
    input_sha256: str
    engine_entry: Mapping[str, Any]
    clinic_weights: tuple[ClinicReadingWeight, ...]
    clinic_contributions_raw: tuple[ClinicContribution, ...]
    clinic_contributions_weighted: tuple[ClinicContribution, ...]
    verdict_fingerprints: tuple[ClinicVerdictFingerprint, ...]
    invariance_checks: Mapping[str, Any]
    zero_variance: ZeroVarianceReport | None
    boundary: BoundaryDecision | None
    dispositions: tuple[DispositionRecord, ...]
    replay_digest: str
