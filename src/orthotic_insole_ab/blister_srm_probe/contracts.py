"""Data contracts for SRM chi-square probes and Welford blister/remake variance."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ArmTrafficSample:
    """Observed traffic count and target ratio for a single experiment arm."""

    arm_id: str
    observed_count: int
    expected_ratio: float


@dataclass(frozen=True)
class SrmProbeResult:
    """Pearson chi-square Sample Ratio Mismatch diagnostic result."""

    total_observed: int
    chi_square_stat: float
    degrees_of_freedom: int
    p_value: float
    alpha: float
    srm_alert: bool
    status: str
    expected_counts: dict[str, float] = field(default_factory=dict)
    deviations: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class WelfordSummary:
    """Single-pass Welford online reduction summary with zero-variance protection."""

    metric_name: str
    count: int
    mean: float
    m2: float
    population_variance: float
    sample_variance: float
    safe_std: float
    eps: float
    is_constant_slice: bool
    status: str


@dataclass(frozen=True)
class BlisterTelemetryReport:
    """Combined SRM ratio probe and Welford blister/remake variance telemetry."""

    srm: SrmProbeResult
    blister_stats: WelfordSummary
    remake_stats: WelfordSummary
    heel_kpa_stats: WelfordSummary
    blister_z_against_baseline: float
    remake_z_against_baseline: float
