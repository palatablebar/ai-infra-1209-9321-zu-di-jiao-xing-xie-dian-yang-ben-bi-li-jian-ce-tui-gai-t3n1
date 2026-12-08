"""Public contracts for deterministic gait session bucketing and layer routing."""

from orthotic_insole_ab.gait_req_router.contracts import (
    ArmAllocationSpec,
    ArmAssignment,
    BucketInterval,
    GaitRoutingRequest,
    LayerRouteConfig,
    RoutingDecision,
    VALID_ARCH_TYPES,
)
from orthotic_insole_ab.gait_req_router.service import (
    GaitRequestRouter,
    allocate_arm_quotas,
    salted_bucket_index,
)

__all__ = [
    "ArmAllocationSpec",
    "ArmAssignment",
    "BucketInterval",
    "GaitRequestRouter",
    "GaitRoutingRequest",
    "LayerRouteConfig",
    "RoutingDecision",
    "VALID_ARCH_TYPES",
    "allocate_arm_quotas",
    "salted_bucket_index",
]
