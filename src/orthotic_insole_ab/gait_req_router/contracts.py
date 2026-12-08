"""Data contracts for deterministic orthotic gait request routing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_ARCH_TYPES: frozenset[str] = frozenset(
    {
        "flat_pes_planus",
        "overpronated_medial",
        "neutral_arch",
        "high_cavus",
    }
)


@dataclass(frozen=True)
class ArmAllocationSpec:
    """Traffic weight allocation specification for an experiment arm."""

    arm_id: str
    weight: float
    is_baseline: bool = False

    def validate(self) -> None:
        if not self.arm_id or not self.arm_id.strip():
            raise ValueError("INVALID_PAYLOAD: arm_id must be non-empty")
        if self.weight < 0.0:
            raise ValueError(f"INVALID_PAYLOAD: negative weight for arm {self.arm_id}")


@dataclass(frozen=True)
class BucketInterval:
    """Half-open bucket interval [start_bucket, end_bucket) assigned to an arm."""

    arm_id: str
    start_bucket: int
    end_bucket: int
    is_baseline: bool

    @property
    def width(self) -> int:
        return self.end_bucket - self.start_bucket

    def contains(self, bucket_id: int) -> bool:
        return self.start_bucket <= bucket_id < self.end_bucket


@dataclass(frozen=True)
class LayerRouteConfig:
    """Layer routing parameters including salt and bucket bounds."""

    experiment_id: str
    layer_id: str
    domain_id: str
    salt: str
    bucket_start: int
    bucket_end: int
    arms: tuple[ArmAllocationSpec, ...]
    total_buckets: int = 10000
    tripped_to_baseline: bool = False
    baseline_arm_id: str = "baseline_eva_support"

    def validate(self) -> None:
        if not self.layer_id or not self.salt:
            raise ValueError("INVALID_PAYLOAD: layer_id and salt must be non-empty")
        if self.total_buckets <= 0:
            raise ValueError("INVALID_PAYLOAD: total_buckets must be positive")
        if not (0 <= self.bucket_start < self.bucket_end <= self.total_buckets):
            raise ValueError(
                f"INVALID_PAYLOAD: invalid bucket range [{self.bucket_start}, {self.bucket_end}) "
                f"for total_buckets={self.total_buckets}"
            )
        if not self.arms:
            raise ValueError("INVALID_PAYLOAD: arms list cannot be empty")
        for arm in self.arms:
            arm.validate()


@dataclass(frozen=True)
class GaitRoutingRequest:
    """Incoming orthotic fitting session request for A/B layer assignment."""

    session_id: str
    patient_key: str
    clinic_id: str
    foot_arch_type: str
    pronation_deg: float
    heel_peak_kpa: float
    metatarsal_peak_kpa: float
    navicular_drop_mm: float
    requested_at_utc: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.session_id or not self.session_id.strip():
            raise ValueError("INVALID_PAYLOAD: session_id is required")
        if not self.patient_key or not self.patient_key.strip():
            raise ValueError("INVALID_PAYLOAD: patient_key is required")
        if not self.clinic_id or not self.clinic_id.strip():
            raise ValueError("INVALID_PAYLOAD: clinic_id is required")
        if self.foot_arch_type not in VALID_ARCH_TYPES:
            raise ValueError(
                f"INVALID_PAYLOAD: unsupported foot_arch_type={self.foot_arch_type!r}"
            )
        if self.heel_peak_kpa <= 0.0 or self.metatarsal_peak_kpa <= 0.0:
            raise ValueError("INVALID_PAYLOAD: plantar pressure kPa must be positive")
        if self.navicular_drop_mm < 0.0:
            raise ValueError("INVALID_PAYLOAD: navicular_drop_mm cannot be negative")


@dataclass(frozen=True)
class ArmAssignment:
    """Single layer routing assignment outcome."""

    experiment_id: str
    layer_id: str
    domain_id: str
    bucket_id: int
    arm_id: str
    is_baseline: bool
    in_traffic_range: bool
    reverted_by_breaker: bool
    intervals: tuple[BucketInterval, ...]


@dataclass(frozen=True)
class RoutingDecision:
    """Complete deterministic routing decision across all evaluated layers."""

    session_id: str
    patient_key: str
    foot_arch_type: str
    assignments: tuple[ArmAssignment, ...]
    routing_digest: str
    quota_conserved: bool
