"""Unit tests for shifted LogSumExp/Softmax, calibration, Helmholtz OOD, and breaker."""

from __future__ import annotations

import math
import unittest

from orthotic_insole_ab.remake_breaker_gate import (
    BreakerPolicyConfig,
    RemakeBreakerGateService,
    compute_ece,
    decimal_reference_softmax,
    helmholtz_free_energy,
    shifted_logsumexp,
    shifted_softmax,
)


class TestRemakeBreakerGate(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = BreakerPolicyConfig(
            blister_rate_limit=0.06,
            remake_rate_limit=0.08,
            blister_z_limit=2.5,
            calibration_temperature=1.35,
            ood_energy_threshold=-2.15,
            ood_z_threshold=4.2,
            severe_risk_prob_limit=0.35,
            baseline_arm_id="baseline_eva_support",
        )
        self.service = RemakeBreakerGateService(policy=self.policy, active_config_hash="cfg_1")

    def test_shifted_softmax_logsumexp_extreme_logits(self) -> None:
        extreme_pos = [500.0, 498.5, 495.0, -500.0]
        extreme_neg = [-500.0, -502.0, -505.0, -510.0]

        for vec in (extreme_pos, extreme_neg):
            lse = shifted_logsumexp(vec)
            probs = shifted_softmax(vec, temperature=1.0)
            oracle = decimal_reference_softmax(vec, temperature=1.0, precision=60)
            self.assertTrue(math.isfinite(lse))
            self.assertTrue(all(math.isfinite(p) for p in probs))
            self.assertAlmostEqual(sum(probs), 1.0, places=12)
            for p_val, o_val in zip(probs, oracle):
                self.assertLess(abs(p_val - o_val), 1e-6)

    def test_temperature_calibration_and_helmholtz_ood_rejection(self) -> None:
        # Overconfident misclassified logits where temperature > 1 reduces ECE
        logits_batch = [
            [4.5, 0.2, -1.0, -2.0],
            [4.2, 0.3, -1.0, -2.0],
            [0.2, 4.4, -1.0, -2.0],
            [3.8, 0.5, -1.0, -2.0],
            [-1.0, 0.2, 3.6, 0.1],
            [0.1, -1.0, 0.2, 3.9],
            [3.9, 0.1, -1.2, -2.0],
            [4.1, 0.2, -1.2, -2.0],
        ]
        labels = [0, 1, 1, 1, 2, 3, 0, 0]
        cal = self.service.calibrate_temperature(logits_batch, labels)
        self.assertLessEqual(cal.calibrated_ece, cal.raw_ece)
        self.assertGreater(cal.temperature, 1.0)

        # In-distribution confident session has low Helmholtz free energy
        id_energy = helmholtz_free_energy([3.0, 0.4, -1.5, -2.2], temperature=1.35)
        ood_energy = helmholtz_free_energy([0.1, 0.1, 0.1, 0.1], temperature=1.35)
        self.assertLess(id_energy, ood_energy)

        ood_assessment = self.service.assess_session(
            {
                "session_id": "GS-OOD-99",
                "pronation_deg": 28.0,
                "heel_peak_kpa": 580.0,
                "metatarsal_peak_kpa": 510.0,
                "navicular_drop_mm": 21.0,
                "risk_logits": [0.1, 0.1, 0.1, 0.1],
            }
        )
        self.assertTrue(ood_assessment.ood_rejected)
        self.assertTrue(ood_assessment.fallback_to_baseline)
        self.assertEqual(ood_assessment.reason_code, "OOD_BIOMECH_REJECTED")

    def test_healthy_batch_keeps_breaker_closed(self) -> None:
        sessions = [
            {
                "session_id": f"GS-OK-{i}",
                "pronation_deg": 6.5,
                "heel_peak_kpa": 215.0,
                "metatarsal_peak_kpa": 185.0,
                "navicular_drop_mm": 7.0,
                "risk_logits": [2.9, 0.3, -1.6, -2.3],
                "blister_reported": 0,
                "remake_requested": 0,
            }
            for i in range(10)
        ]
        dec = self.service.evaluate_breaker(
            layer_id="arch_contour_mutex_layer",
            experiment_id="exp_carbon_arch",
            sessions=sessions,
        )
        self.assertEqual(dec.state, "HEALTHY")
        self.assertFalse(dec.tripped)
        self.assertIsNone(dec.voucher)

    def test_blister_remake_surge_trips_breaker_and_emits_voucher(self) -> None:
        sessions = [
            {
                "session_id": f"GS-SURGE-{i}",
                "pronation_deg": 10.1,
                "heel_peak_kpa": 240.0,
                "metatarsal_peak_kpa": 205.0,
                "navicular_drop_mm": 9.5,
                "risk_logits": [-1.8, 0.3, 2.5, 2.8],
                "blister_reported": 1 if i < 3 else 0,
                "remake_requested": 1 if i < 2 else 0,
            }
            for i in range(10)
        ]
        dec = self.service.evaluate_breaker(
            layer_id="arch_contour_mutex_layer",
            experiment_id="exp_carbon_arch",
            sessions=sessions,
            srm_alert=False,
            blister_z=3.1,
        )
        self.assertEqual(dec.state, "TRIPPED")
        self.assertTrue(dec.tripped)
        self.assertEqual(dec.reverted_to_arm, "baseline_eva_support")
        self.assertIsNotNone(dec.voucher)
        self.assertTrue(dec.voucher.voucher_id.startswith("TV-"))

    def test_empty_batch_returns_safe_hold_state(self) -> None:
        dec = self.service.evaluate_breaker(
            layer_id="arch_contour_mutex_layer",
            experiment_id="exp_carbon_arch",
            sessions=[],
        )
        self.assertEqual(dec.state, "OPEN_EMPTY_HOLD")
        self.assertFalse(dec.tripped)
        self.assertEqual(dec.blister_rate, 0.0)

    def test_compute_ece_and_cache_invalidation(self) -> None:
        ece = compute_ece([0.9, 0.9, 0.9, 0.9], [1, 1, 0, 0], num_bins=10)
        self.assertAlmostEqual(ece, 0.4, places=6)
        self.service.evaluate_breaker(
            layer_id="arch_contour_mutex_layer",
            experiment_id="exp_carbon_arch",
            sessions=[],
            config_hash="cfg_1",
        )
        cleared = self.service.invalidate_cache("cfg_2")
        self.assertEqual(cleared, 1)
        self.assertEqual(self.service.active_config_hash, "cfg_2")


if __name__ == "__main__":
    unittest.main()
