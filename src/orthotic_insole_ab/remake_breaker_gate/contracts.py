"""Data contracts for blister/remake risk calibration, OOD rejection, and circuit breaker."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BreakerPolicyConfig:
    """Threshold policy governing blister/remake circuit-breaker tripping and OOD gating."""

    blister_rate_limit: float = 0.06
    remake_rate_limit: float = 0.08
    blister_z_limit: float = 2.5
    calibration_temperature: float = 1.35
    ood_energy_threshold: float = -2.15
    ood_z_threshold: float = 4.2
    severe_risk_prob_limit: float = 0.35
    baseline_arm_id: str = "baseline_eva_support"

    def validate(self) -> None:
        if self.calibration_temperature <= 0.0:
            raise ValueError("INVALID_PAYLOAD: calibration_temperature must be > 0")
        if self.blister_rate_limit <= 0.0 or self.remake_rate_limit <= 0.0:
            raise ValueError("INVALID_PAYLOAD: rate limits must be positive")
        if self.ood_z_threshold <= 0.0:
            raise ValueError("INVALID_PAYLOAD: ood_z_threshold must be positive")


@dataclass(frozen=True)
class RiskInferenceResult:
    """Calibrated orthotic risk prediction with Helmholtz free energy and OOD verdict."""

    session_id: str
    calibrated_probs: tuple[float, ...]
    logsumexp_value: float
    helmholtz_energy: float
    biomech_z_norm: float
    severe_risk_prob: float
    ood_rejected: bool
    fallback_to_baseline: bool
    reason_code: str


@dataclass(frozen=True)
class CalibrationMetrics:
    """Expected Calibration Error comparison before vs after temperature scaling."""

    raw_ece: float
    calibrated_ece: float
    temperature: float
    sample_count: int


@dataclass(frozen=True)
class TripVoucher:
    """Cryptographic revert credential issued when circuit breaker trips to baseline."""

    voucher_id: str
    layer_id: str
    experiment_id: str
    reverted_to_arm: str
    trigger_reasons: tuple[str, ...]
    blister_rate: float
    remake_rate: float
    srm_alert: bool
    ood_rejection_count: int
    config_hash: str
    issued_at_utc: str


@dataclass(frozen=True)
class BreakerDecision:
    """Overall circuit-breaker evaluation result for a gait experiment batch."""

    state: str
    tripped: bool
    reverted_to_arm: str
    trigger_reasons: tuple[str, ...]
    blister_rate: float
    remake_rate: float
    mean_severe_risk_prob: float
    ood_rejected_sessions: tuple[str, ...]
    voucher: TripVoucher | None = None
    config_hash: str = ""
    session_assessments: tuple[RiskInferenceResult, ...] = field(default_factory=tuple)
