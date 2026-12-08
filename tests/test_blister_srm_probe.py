"""Unit tests for chi-square SRM probe and Welford online variance engine."""

from __future__ import annotations

import math
import unittest

from orthotic_insole_ab.blister_srm_probe import (
    ArmTrafficSample,
    BlisterSrmProbeService,
    WelfordAccumulator,
    chi_square_p_value,
)


class TestBlisterSrmProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.service = BlisterSrmProbeService(srm_alpha=0.001, welford_eps=1e-12)

    def test_welford_large_offset_and_zero_variance_stability(self) -> None:
        # Catastrophic cancellation test: 1e5 offset + tiny perturbations
        shifted = [100000.0 + i * 1e-4 for i in range(-50, 51)]
        summary = self.service.summarize_metric("heel_shear_offset", shifted)
        expected_var = sum(((i * 1e-4) ** 2) for i in range(-50, 51)) / 100.0
        self.assertTrue(math.isfinite(summary.sample_variance))
        self.assertGreater(summary.sample_variance, 0.0)
        self.assertAlmostEqual(summary.sample_variance, expected_var, places=10)

        # Zero-variance constant slice must not produce NaN or ZeroDivisionError
        acc = WelfordAccumulator("blister_const", eps=1e-12)
        acc.update_many([0.05] * 40)
        const_sum = acc.summary()
        self.assertTrue(const_sum.is_constant_slice)
        self.assertEqual(const_sum.status, "ZERO_VARIANCE")
        self.assertEqual(const_sum.population_variance, 0.0)
        self.assertEqual(acc.z_score(0.05), 0.0)
        self.assertTrue(math.isfinite(acc.z_score(0.06)))

    def test_balanced_traffic_passes_srm_probe(self) -> None:
        samples = [
            ArmTrafficSample("baseline_eva_support", 5020, 0.50),
            ArmTrafficSample("carbon_arch_3d_lattice", 2990, 0.30),
            ArmTrafficSample("dual_density_tpu_wedge", 1990, 0.20),
        ]
        res = self.service.check_srm(samples)
        self.assertEqual(res.status, "OK")
        self.assertFalse(res.srm_alert)
        self.assertGreater(res.p_value, 0.5)

    def test_imbalanced_traffic_triggers_srm_alert(self) -> None:
        samples = [
            ArmTrafficSample("baseline_eva_support", 6400, 0.50),
            ArmTrafficSample("carbon_arch_3d_lattice", 3600, 0.50),
        ]
        res = self.service.check_srm(samples)
        self.assertEqual(res.status, "SRM_ALERT")
        self.assertTrue(res.srm_alert)
        self.assertLess(res.p_value, 0.001)

    def test_srm_handles_empty_and_zero_expected_ratios_safely(self) -> None:
        empty_res = self.service.check_srm(
            [
                ArmTrafficSample("baseline", 0, 0.5),
                ArmTrafficSample("treatment", 0, 0.5),
            ]
        )
        self.assertEqual(empty_res.status, "EMPTY_OBSERVATIONS")
        self.assertFalse(empty_res.srm_alert)

        zero_exp = self.service.check_srm(
            [
                ArmTrafficSample("baseline", 100, 1.0),
                ArmTrafficSample("treatment", 50, 0.0),
            ]
        )
        self.assertEqual(zero_exp.status, "ZERO_EXPECTED_COUNT")
        self.assertTrue(zero_exp.srm_alert)

    def test_chi_square_p_value_known_reference_points(self) -> None:
        # df=1, chi2=3.8414588 -> p ~= 0.05
        p_df1 = chi_square_p_value(3.8414588, 1)
        self.assertAlmostEqual(p_df1, 0.05, places=4)
        # df=2, chi2=5.9914645 -> p ~= 0.05
        p_df2 = chi_square_p_value(5.9914645, 2)
        self.assertAlmostEqual(p_df2, 0.05, places=4)

    def test_inspect_batch_telemetry_computes_baseline_z_scores(self) -> None:
        report = self.service.inspect_batch_telemetry(
            arm_samples=[
                ArmTrafficSample("baseline", 500, 0.5),
                ArmTrafficSample("treatment", 500, 0.5),
            ],
            blister_flags=[1.0, 1.0, 1.0, 0.0, 0.0, 1.0],
            remake_flags=[1.0, 0.0, 1.0, 0.0, 0.0, 1.0],
            heel_kpa_values=[220.0, 235.0, 240.0, 210.0, 205.0, 245.0],
            baseline_blister_rate=0.03,
        )
        self.assertFalse(report.srm.srm_alert)
        self.assertGreater(report.blister_z_against_baseline, 2.0)
        self.assertEqual(report.heel_kpa_stats.count, 6)


if __name__ == "__main__":
    unittest.main()
