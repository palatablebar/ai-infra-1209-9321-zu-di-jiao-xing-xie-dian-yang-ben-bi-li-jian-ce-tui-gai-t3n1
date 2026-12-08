"""Unit tests for deterministic salted hashing and quota-conserving gait routing."""

from __future__ import annotations

import unittest

from orthotic_insole_ab.gait_req_router import (
    ArmAllocationSpec,
    GaitRequestRouter,
    GaitRoutingRequest,
    LayerRouteConfig,
    allocate_arm_quotas,
    salted_bucket_index,
)


class TestGaitReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = GaitRequestRouter(default_total_buckets=10000)
        self.arms = (
            ArmAllocationSpec(arm_id="baseline_eva_support", weight=0.333, is_baseline=True),
            ArmAllocationSpec(arm_id="carbon_arch_3d_lattice", weight=0.333, is_baseline=False),
            ArmAllocationSpec(arm_id="dual_density_tpu_wedge", weight=0.334, is_baseline=False),
        )
        self.layer_arch = LayerRouteConfig(
            experiment_id="exp_arch_v1",
            layer_id="arch_contour_mutex_layer",
            domain_id="medial_arch_domain",
            salt="arch_salt_v1",
            bucket_start=0,
            bucket_end=7000,
            arms=self.arms,
            total_buckets=10000,
        )
        self.layer_heel = LayerRouteConfig(
            experiment_id="exp_heel_v1",
            layer_id="heel_cup_mutex_layer",
            domain_id="calcaneal_cup_domain",
            salt="heel_salt_v1",
            bucket_start=0,
            bucket_end=10000,
            arms=(
                ArmAllocationSpec(arm_id="baseline_eva_support", weight=0.5, is_baseline=True),
                ArmAllocationSpec(arm_id="poron_heel_cradle", weight=0.5, is_baseline=False),
            ),
            total_buckets=10000,
        )
        self.sample_req = GaitRoutingRequest(
            session_id="GS-01",
            patient_key="PT-88001",
            clinic_id="CLINIC-SH-01",
            foot_arch_type="flat_pes_planus",
            pronation_deg=9.5,
            heel_peak_kpa=225.0,
            metatarsal_peak_kpa=192.0,
            navicular_drop_mm=8.8,
            requested_at_utc="2026-12-07T08:00:00Z",
        )

    def test_salted_bucket_determinism_and_salt_isolation(self) -> None:
        b1 = salted_bucket_index("PT-88001", "arch_layer", "salt_alpha", 10000)
        b2 = salted_bucket_index("PT-88001", "arch_layer", "salt_alpha", 10000)
        b3 = salted_bucket_index("PT-88001", "arch_layer", "salt_beta", 10000)
        self.assertEqual(b1, b2)
        self.assertTrue(0 <= b1 < 10000)
        self.assertNotEqual(b1, b3)

    def test_hamilton_largest_remainder_quota_conservation(self) -> None:
        intervals = allocate_arm_quotas(self.arms, 100, 4100)
        self.assertEqual(sum(iv.width for iv in intervals), 4000)
        self.assertEqual(intervals[0].start_bucket, 100)
        self.assertEqual(intervals[-1].end_bucket, 4100)
        for prev, nxt in zip(intervals, intervals[1:]):
            self.assertEqual(prev.end_bucket, nxt.start_bucket)

    def test_route_batch_layers_digest_reproducible(self) -> None:
        d1 = self.router.route_batch_layers(self.sample_req, [self.layer_arch, self.layer_heel])
        d2 = self.router.route_batch_layers(self.sample_req, [self.layer_arch, self.layer_heel])
        self.assertTrue(d1.quota_conserved)
        self.assertEqual(d1.routing_digest, d2.routing_digest)
        self.assertEqual(len(d1.assignments), 2)

    def test_tripped_layer_reverts_all_traffic_to_baseline(self) -> None:
        tripped_cfg = LayerRouteConfig(
            experiment_id="exp_arch_v1",
            layer_id="arch_contour_mutex_layer",
            domain_id="medial_arch_domain",
            salt="arch_salt_v1",
            bucket_start=0,
            bucket_end=10000,
            arms=self.arms,
            tripped_to_baseline=True,
            baseline_arm_id="baseline_eva_support",
        )
        for idx in range(25):
            req = GaitRoutingRequest(
                session_id=f"GS-{idx}",
                patient_key=f"PT-{idx}",
                clinic_id="CLINIC-BJ-02",
                foot_arch_type="overpronated_medial",
                pronation_deg=10.0,
                heel_peak_kpa=220.0,
                metatarsal_peak_kpa=190.0,
                navicular_drop_mm=9.0,
                requested_at_utc="2026-12-07T08:00:00Z",
            )
            res = self.router.route_layer(req, tripped_cfg)
            self.assertTrue(res.reverted_by_breaker)
            self.assertEqual(res.arm_id, "baseline_eva_support")

    def test_orthogonal_layers_empirical_independence(self) -> None:
        keys = [f"PT-ORTHO-{i}" for i in range(600)]
        full_arch = LayerRouteConfig(
            experiment_id="exp_arch_full",
            layer_id="arch_contour_mutex_layer",
            domain_id="medial_arch_domain",
            salt="arch_salt_v1",
            bucket_start=0,
            bucket_end=10000,
            arms=(
                ArmAllocationSpec("baseline_eva_support", 0.5, True),
                ArmAllocationSpec("carbon_arch_3d_lattice", 0.5, False),
            ),
        )
        stats = self.router.check_orthogonality(keys, full_arch, self.layer_heel)
        self.assertEqual(stats["sample_count"], 600.0)
        self.assertLess(stats["max_cell_deviation"], 0.06)

    def test_invalid_arch_type_and_pressure_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.router.build_request(
                {
                    "session_id": "GS-BAD",
                    "patient_key": "PT-1",
                    "clinic_id": "C-1",
                    "foot_arch_type": "unknown_arch",
                    "pronation_deg": 5.0,
                    "heel_peak_kpa": 200.0,
                    "metatarsal_peak_kpa": 180.0,
                    "navicular_drop_mm": 6.0,
                }
            )
        with self.assertRaises(ValueError):
            self.router.build_request(
                {
                    "session_id": "GS-BAD-KPA",
                    "patient_key": "PT-1",
                    "clinic_id": "C-1",
                    "foot_arch_type": "neutral_arch",
                    "pronation_deg": 5.0,
                    "heel_peak_kpa": -10.0,
                    "metatarsal_peak_kpa": 180.0,
                    "navicular_drop_mm": 6.0,
                }
            )


if __name__ == "__main__":
    unittest.main()
