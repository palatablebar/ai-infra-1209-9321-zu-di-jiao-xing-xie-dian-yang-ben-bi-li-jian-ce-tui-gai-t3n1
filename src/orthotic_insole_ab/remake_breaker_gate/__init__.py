"""Public contracts and circuit-breaker gate for blister/remake surges and OOD gating."""

from orthotic_insole_ab.remake_breaker_gate.contracts import (
    BreakerDecision,
    BreakerPolicyConfig,
    CalibrationMetrics,
    RiskInferenceResult,
    TripVoucher,
)
from orthotic_insole_ab.remake_breaker_gate.service import (
    RemakeBreakerGateService,
    compute_ece,
    decimal_reference_softmax,
    helmholtz_free_energy,
    shifted_logsumexp,
    shifted_softmax,
)

__all__ = [
    "BreakerDecision",
    "BreakerPolicyConfig",
    "CalibrationMetrics",
    "RemakeBreakerGateService",
    "RiskInferenceResult",
    "TripVoucher",
    "compute_ece",
    "decimal_reference_softmax",
    "helmholtz_free_energy",
    "shifted_logsumexp",
    "shifted_softmax",
]
