"""Deterministic SHA-256 salted hash bucketing and quota-conserving arm router."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Iterable, Sequence

from orthotic_insole_ab.gait_req_router.contracts import (
    ArmAllocationSpec,
    ArmAssignment,
    BucketInterval,
    GaitRoutingRequest,
    LayerRouteConfig,
    RoutingDecision,
)


def salted_bucket_index(
    routing_key: str,
    layer_id: str,
    salt: str,
    total_buckets: int = 10000,
) -> int:
    """Map (salt, layer_id, routing_key) deterministically to [0, total_buckets)."""
    if not routing_key or not layer_id or not salt:
        raise ValueError("INVALID_PAYLOAD: routing_key, layer_id, and salt are required")
    if total_buckets <= 0:
        raise ValueError("INVALID_PAYLOAD: total_buckets must be positive")
    material = f"{salt}:{layer_id}:{routing_key}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    numeric = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return numeric % total_buckets


def allocate_arm_quotas(
    arms: Sequence[ArmAllocationSpec],
    layer_bucket_start: int,
    layer_bucket_end: int,
) -> tuple[BucketInterval, ...]:
    """Allocate integer bucket intervals via Hamilton largest-remainder method.

    Guarantees exact conservation: sum(interval.width) == layer_bucket_end - layer_bucket_start.
    """
    if layer_bucket_start >= layer_bucket_end:
        raise ValueError("INVALID_PAYLOAD: layer_bucket_start must be < layer_bucket_end")
    if not arms:
        raise ValueError("INVALID_PAYLOAD: arms cannot be empty")
    for arm in arms:
        arm.validate()

    span = layer_bucket_end - layer_bucket_start
    total_weight = sum(arm.weight for arm in arms)
    if total_weight <= 0.0:
        raise ValueError("INVALID_PAYLOAD: total arm weight must be positive")

    exact_shares = [(arm.weight / total_weight) * span for arm in arms]
    floors = [int(math.floor(val)) for val in exact_shares]
    remainders = [
        (exact_shares[idx] - floors[idx], -idx, idx) for idx in range(len(arms))
    ]
    deficit = span - sum(floors)
    remainders.sort(reverse=True)
    for step in range(deficit):
        _, _, target_idx = remainders[step]
        floors[target_idx] += 1

    intervals: list[BucketInterval] = []
    cursor = layer_bucket_start
    for arm, width in zip(arms, floors):
        next_cursor = cursor + width
        intervals.append(
            BucketInterval(
                arm_id=arm.arm_id,
                start_bucket=cursor,
                end_bucket=next_cursor,
                is_baseline=arm.is_baseline,
            )
        )
        cursor = next_cursor

    if cursor != layer_bucket_end:
        raise RuntimeError("Bucket quota conservation invariant violated")
    return tuple(intervals)


def compute_routing_digest(
    session_id: str,
    patient_key: str,
    assignments: Sequence[ArmAssignment],
) -> str:
    """Compute canonical SHA-256 routing proof over session and arm assignments."""
    payload = {
        "session_id": session_id,
        "patient_key": patient_key,
        "assignments": [
            {
                "experiment_id": item.experiment_id,
                "layer_id": item.layer_id,
                "domain_id": item.domain_id,
                "bucket_id": item.bucket_id,
                "arm_id": item.arm_id,
                "in_traffic_range": item.in_traffic_range,
                "reverted_by_breaker": item.reverted_by_breaker,
            }
            for item in assignments
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class GaitRequestRouter:
    """Orthogonal salted hash router for orthotic insole A/B experiment layers."""

    def __init__(self, default_total_buckets: int = 10000) -> None:
        if default_total_buckets <= 0:
            raise ValueError("default_total_buckets must be positive")
        self.default_total_buckets = default_total_buckets

    def build_request(self, raw: dict) -> GaitRoutingRequest:
        """Parse and validate a raw dictionary into a typed GaitRoutingRequest."""
        try:
            req = GaitRoutingRequest(
                session_id=str(raw["session_id"]),
                patient_key=str(raw["patient_key"]),
                clinic_id=str(raw["clinic_id"]),
                foot_arch_type=str(raw["foot_arch_type"]),
                pronation_deg=float(raw["pronation_deg"]),
                heel_peak_kpa=float(raw["heel_peak_kpa"]),
                metatarsal_peak_kpa=float(raw["metatarsal_peak_kpa"]),
                navicular_drop_mm=float(raw["navicular_drop_mm"]),
                requested_at_utc=str(raw.get("requested_at_utc", "2026-12-07T00:00:00Z")),
                metadata=dict(raw.get("metadata", {})),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"INVALID_PAYLOAD: malformed gait session payload: {exc}") from exc
        req.validate()
        return req

    def route_layer(
        self,
        request: GaitRoutingRequest,
        layer_cfg: LayerRouteConfig,
    ) -> ArmAssignment:
        """Deterministically route a single gait session within one experiment layer."""
        request.validate()
        layer_cfg.validate()
        bucket_id = salted_bucket_index(
            routing_key=request.patient_key,
            layer_id=layer_cfg.layer_id,
            salt=layer_cfg.salt,
            total_buckets=layer_cfg.total_buckets,
        )
        intervals = allocate_arm_quotas(
            arms=layer_cfg.arms,
            layer_bucket_start=layer_cfg.bucket_start,
            layer_bucket_end=layer_cfg.bucket_end,
        )
        in_range = layer_cfg.bucket_start <= bucket_id < layer_cfg.bucket_end
        if layer_cfg.tripped_to_baseline:
            return ArmAssignment(
                experiment_id=layer_cfg.experiment_id,
                layer_id=layer_cfg.layer_id,
                domain_id=layer_cfg.domain_id,
                bucket_id=bucket_id,
                arm_id=layer_cfg.baseline_arm_id,
                is_baseline=True,
                in_traffic_range=in_range,
                reverted_by_breaker=True,
                intervals=intervals,
            )
        if not in_range:
            return ArmAssignment(
                experiment_id=layer_cfg.experiment_id,
                layer_id=layer_cfg.layer_id,
                domain_id=layer_cfg.domain_id,
                bucket_id=bucket_id,
                arm_id=layer_cfg.baseline_arm_id,
                is_baseline=True,
                in_traffic_range=False,
                reverted_by_breaker=False,
                intervals=intervals,
            )

        selected_arm = layer_cfg.baseline_arm_id
        selected_baseline = True
        for interval in intervals:
            if interval.contains(bucket_id):
                selected_arm = interval.arm_id
                selected_baseline = interval.is_baseline
                break

        return ArmAssignment(
            experiment_id=layer_cfg.experiment_id,
            layer_id=layer_cfg.layer_id,
            domain_id=layer_cfg.domain_id,
            bucket_id=bucket_id,
            arm_id=selected_arm,
            is_baseline=selected_baseline,
            in_traffic_range=True,
            reverted_by_breaker=False,
            intervals=intervals,
        )

    def route_batch_layers(
        self,
        request: GaitRoutingRequest,
        layers: Iterable[LayerRouteConfig],
    ) -> RoutingDecision:
        """Route a gait request across multiple orthogonal layers with conservation verification."""
        request.validate()
        assignments: list[ArmAssignment] = []
        conserved = True
        for layer_cfg in layers:
            assignment = self.route_layer(request, layer_cfg)
            expected_span = layer_cfg.bucket_end - layer_cfg.bucket_start
            actual_span = sum(iv.width for iv in assignment.intervals)
            if actual_span != expected_span:
                conserved = False
            assignments.append(assignment)

        ordered = tuple(assignments)
        digest = compute_routing_digest(request.session_id, request.patient_key, ordered)
        return RoutingDecision(
            session_id=request.session_id,
            patient_key=request.patient_key,
            foot_arch_type=request.foot_arch_type,
            assignments=ordered,
            routing_digest=digest,
            quota_conserved=conserved,
        )

    def check_orthogonality(
        self,
        patient_keys: Sequence[str],
        layer_a: LayerRouteConfig,
        layer_b: LayerRouteConfig,
    ) -> dict[str, float]:
        """Compute empirical bucket collision / arm cross-tabulation independence check."""
        if not patient_keys:
            return {"sample_count": 0.0, "max_cell_deviation": 0.0}
        iv_a = allocate_arm_quotas(layer_a.arms, layer_a.bucket_start, layer_a.bucket_end)
        iv_b = allocate_arm_quotas(layer_b.arms, layer_b.bucket_start, layer_b.bucket_end)
        counts: dict[tuple[str, str], int] = {}
        for key in patient_keys:
            ba = salted_bucket_index(key, layer_a.layer_id, layer_a.salt, layer_a.total_buckets)
            bb = salted_bucket_index(key, layer_b.layer_id, layer_b.salt, layer_b.total_buckets)
            arm_a = next((iv.arm_id for iv in iv_a if iv.contains(ba)), layer_a.baseline_arm_id)
            arm_b = next((iv.arm_id for iv in iv_b if iv.contains(bb)), layer_b.baseline_arm_id)
            counts[(arm_a, arm_b)] = counts.get((arm_a, arm_b), 0) + 1
        total = float(len(patient_keys))
        span_a = float(layer_a.bucket_end - layer_a.bucket_start)
        span_b = float(layer_b.bucket_end - layer_b.bucket_start)
        max_dev = 0.0
        for ia in iv_a:
            pa = ia.width / span_a
            for ib in iv_b:
                pb = ib.width / span_b
                observed = counts.get((ia.arm_id, ib.arm_id), 0) / total
                max_dev = max(max_dev, abs(observed - pa * pb))
        return {"sample_count": total, "max_cell_deviation": round(max_dev, 6)}
