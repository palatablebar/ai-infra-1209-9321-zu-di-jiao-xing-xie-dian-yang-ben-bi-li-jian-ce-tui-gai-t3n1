"""Unit tests for mutex domain priority arbitration and UTC half-open schedule checks."""

from __future__ import annotations

import unittest

from orthotic_insole_ab.arch_mutex_matrix import (
    ArchMutexMatrixService,
    MutexRuleSpec,
    compute_half_open_overlap,
    parse_utc_timestamp,
)


class TestArchMutexMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ArchMutexMatrixService(active_config_hash="hash_v1")
        self.rule_high = MutexRuleSpec(
            experiment_id="exp_carbon_arch_priority",
            layer_id="arch_layer_a",
            domain_id="medial_arch_domain",
            priority_rank=5,
            bucket_start=0,
            bucket_end=5000,
            effective_start_utc="2026-12-01T00:00:00Z",
            effective_end_utc="2026-12-15T00:00:00Z",
            arch_targets=("flat_pes_planus", "overpronated_medial"),
            status="ACTIVE",
        )
        self.rule_low = MutexRuleSpec(
            experiment_id="exp_tpu_wedge_fallback",
            layer_id="arch_layer_b",
            domain_id="medial_arch_domain",
            priority_rank=20,
            bucket_start=0,
            bucket_end=8000,
            effective_start_utc="2026-12-05T00:00:00Z",
            effective_end_utc="2026-12-20T00:00:00Z",
            arch_targets=("flat_pes_planus", "neutral_arch"),
            status="ACTIVE",
        )
        self.rule_mid = MutexRuleSpec(
            experiment_id="exp_arch_mid_priority",
            layer_id="arch_layer_c",
            domain_id="medial_arch_domain",
            priority_rank=10,
            bucket_start=1000,
            bucket_end=6000,
            effective_start_utc="2026-12-05T00:00:00Z",
            effective_end_utc="2026-12-10T00:00:00Z",
            arch_targets=("flat_pes_planus",),
            status="ACTIVE",
        )

    def test_priority_order_invariant_to_rule_shuffle(self) -> None:
        order_1 = [self.rule_high, self.rule_mid, self.rule_low]
        order_2 = [self.rule_low, self.rule_mid, self.rule_high]
        order_3 = [self.rule_mid, self.rule_low, self.rule_high]

        r1 = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="flat_pes_planus",
            bucket_id=2500,
            eval_time_utc="2026-12-07T12:00:00Z",
            rules=order_1,
            config_hash="hash_order_1",
        )
        r2 = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="flat_pes_planus",
            bucket_id=2500,
            eval_time_utc="2026-12-07T12:00:00Z",
            rules=order_2,
            config_hash="hash_order_2",
        )
        r3 = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="flat_pes_planus",
            bucket_id=2500,
            eval_time_utc="2026-12-07T12:00:00Z",
            rules=order_3,
            config_hash="hash_order_3",
        )
        self.assertEqual(r1.winning_experiment_id, "exp_carbon_arch_priority")
        self.assertEqual(r1.winning_experiment_id, r2.winning_experiment_id)
        self.assertEqual(r2.winning_experiment_id, r3.winning_experiment_id)
        self.assertEqual(
            [s.experiment_id for s in r1.suppressed_rules],
            [s.experiment_id for s in r2.suppressed_rules],
        )

    def test_utc_half_open_schedule_overlap_detection(self) -> None:
        adjacent_a = MutexRuleSpec(
            experiment_id="exp_win_1",
            layer_id="l1",
            domain_id="medial_arch_domain",
            priority_rank=1,
            bucket_start=0,
            bucket_end=5000,
            effective_start_utc="2026-12-01T00:00:00Z",
            effective_end_utc="2026-12-10T00:00:00Z",
            arch_targets=("flat_pes_planus",),
        )
        adjacent_b = MutexRuleSpec(
            experiment_id="exp_win_2",
            layer_id="l2",
            domain_id="medial_arch_domain",
            priority_rank=2,
            bucket_start=0,
            bucket_end=5000,
            effective_start_utc="2026-12-10T08:00:00+08:00",
            effective_end_utc="2026-12-20T00:00:00Z",
            arch_targets=("flat_pes_planus",),
        )
        no_conflicts = self.service.detect_schedule_overlaps([adjacent_a, adjacent_b])
        self.assertEqual(no_conflicts, ())

        overlapping_c = MutexRuleSpec(
            experiment_id="exp_win_3",
            layer_id="l3",
            domain_id="medial_arch_domain",
            priority_rank=3,
            bucket_start=2000,
            bucket_end=6000,
            effective_start_utc="2026-12-09T12:00:00Z",
            effective_end_utc="2026-12-12T00:00:00Z",
            arch_targets=("flat_pes_planus",),
        )
        conflicts = self.service.detect_schedule_overlaps([adjacent_a, overlapping_c])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].overlap_start_utc, "2026-12-09T12:00:00Z")
        self.assertEqual(conflicts[0].overlap_end_utc, "2026-12-10T00:00:00Z")
        self.assertEqual(conflicts[0].overlap_bucket_start, 2000)
        self.assertEqual(conflicts[0].overlap_bucket_end, 5000)

    def test_boundary_timestamp_belongs_exclusively_to_next_window(self) -> None:
        w1 = MutexRuleSpec(
            experiment_id="exp_phase_1",
            layer_id="l1",
            domain_id="medial_arch_domain",
            priority_rank=1,
            bucket_start=0,
            bucket_end=5000,
            effective_start_utc="2026-12-01T00:00:00Z",
            effective_end_utc="2026-12-10T00:00:00Z",
            arch_targets=("neutral_arch",),
        )
        w2 = MutexRuleSpec(
            experiment_id="exp_phase_2",
            layer_id="l2",
            domain_id="medial_arch_domain",
            priority_rank=2,
            bucket_start=0,
            bucket_end=5000,
            effective_start_utc="2026-12-10T00:00:00Z",
            effective_end_utc="2026-12-20T00:00:00Z",
            arch_targets=("neutral_arch",),
        )
        res = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="neutral_arch",
            bucket_id=1200,
            eval_time_utc="2026-12-10T00:00:00Z",
            rules=[w1, w2],
            config_hash="hash_boundary",
        )
        self.assertEqual(res.winning_experiment_id, "exp_phase_2")

    def test_cache_hit_and_config_hash_invalidation(self) -> None:
        first = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="flat_pes_planus",
            bucket_id=100,
            eval_time_utc="2026-12-07T00:00:00Z",
            rules=[self.rule_high],
            config_hash="hash_v1",
        )
        second = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="flat_pes_planus",
            bucket_id=100,
            eval_time_utc="2026-12-07T00:00:00Z",
            rules=[self.rule_high],
            config_hash="hash_v1",
        )
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        cleared = self.service.invalidate_cache("hash_v2")
        self.assertEqual(cleared, 1)
        third = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="flat_pes_planus",
            bucket_id=100,
            eval_time_utc="2026-12-07T00:00:00Z",
            rules=[self.rule_high],
            config_hash="hash_v2",
        )
        self.assertFalse(third.cache_hit)
        self.assertEqual(self.service.cache_stats().active_config_hash, "hash_v2")

    def test_no_matching_arch_returns_none_winner(self) -> None:
        res = self.service.arbitrate(
            domain_id="medial_arch_domain",
            foot_arch_type="high_cavus",
            bucket_id=100,
            eval_time_utc="2026-12-07T00:00:00Z",
            rules=[self.rule_high, self.rule_low],
            config_hash="hash_v1",
        )
        self.assertIsNone(res.winning_experiment_id)
        self.assertEqual(len(res.suppressed_rules), 2)

    def test_parse_utc_and_invalid_window_rejected(self) -> None:
        dt = parse_utc_timestamp("2026-12-07T08:00:00+08:00")
        self.assertEqual(dt.hour, 0)
        with self.assertRaises(ValueError):
            compute_half_open_overlap(dt, dt, dt, dt)
        with self.assertRaises(ValueError):
            parse_utc_timestamp("   ")


if __name__ == "__main__":
    unittest.main()
