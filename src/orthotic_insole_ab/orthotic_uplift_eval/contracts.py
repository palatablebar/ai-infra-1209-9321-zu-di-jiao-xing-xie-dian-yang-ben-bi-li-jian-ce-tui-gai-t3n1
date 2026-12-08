"""Data contracts for Welch two-sample uplift inference and IPS debiasing."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ArmOutcomeSeries:
    """Observed clinical alignment or comfort outcomes for one experiment arm."""

    arm_id: str
    values: tuple[float, ...]


@dataclass(frozen=True)
class IpsObservation:
    """Single session observation carrying treatment indicator and logging propensity."""

    session_id: str
    is_treatment: bool
    outcome: float
    propensity: float


@dataclass(frozen=True)
class WelchUpliftResult:
    """Welch two-sample t-test uplift and confidence interval with safe edge isolation."""

    control_arm_id: str
    treatment_arm_id: str
    control_count: int
    treatment_count: int
    control_mean: float
    treatment_mean: float
    absolute_uplift: float
    relative_uplift: float | None
    t_statistic: float
    degrees_of_freedom: float
    p_value: float
    ci_lower: float
    ci_upper: float
    alpha: float
    statistically_significant: bool
    status: str


@dataclass(frozen=True)
class IpsUpliftEstimate:
    """Hajek-normalized Inverse Propensity Score (IPS) debiased uplift estimate."""

    control_weighted_mean: float
    treatment_weighted_mean: float
    ips_uplift: float
    effective_sample_size_control: float
    effective_sample_size_treatment: float
    clipped_count: int
    status: str
    arm_summaries: dict[str, float] = field(default_factory=dict)
