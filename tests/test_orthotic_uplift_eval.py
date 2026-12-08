"""Unit tests for Welch two-sample uplift confidence intervals and IPS debiasing."""

from __future__ import annotations

import math
import unittest

from orthotic_insole_ab.orthotic_uplift_eval import (
    ArmOutcomeSeries,
    IpsObservation,
    OrthoticUpliftEvalService,
    student_t_cdf,
    student_t_critical,
)


class TestOrthoticUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.service = OrthoticUpliftEvalService(alpha=0.05, min_propensity=0.05)

    def test_welch_significant_positive_uplift_and_ci_bounds(self) -> None:
        ctrl = ArmOutcomeSeries("baseline_eva_support", (0.08, 0.11, 0.09, 0.12, 0.10, 0.09, 0.11))
        trt = ArmOutcomeSeries("carbon_arch_3d_lattice", (0.21, 0.24, 0.22, 0.25, 0.23, 0.20, 0.26))
        res = self.service.evaluate_welch(ctrl, trt)
        self.assertEqual(res.status, "OK")
        self.assertTrue(res.statistically_significant)
        self.assertGreater(res.absolute_uplift, 0.10)
        self.assertGreater(res.ci_lower, 0.0)
        self.assertLess(res.ci_lower, res.absolute_uplift)
        self.assertGreater(res.ci_upper, res.absolute_uplift)
        self.assertLess(res.p_value, 0.001)

    def test_welch_empty_arm_and_single_sample_isolation(self) -> None:
        empty_res = self.service.evaluate_welch(
            ArmOutcomeSeries("ctrl", ()),
            ArmOutcomeSeries("trt", (0.2, 0.3)),
        )
        self.assertEqual(empty_res.status, "EMPTY_ARM")
        self.assertFalse(empty_res.statistically_significant)

        single_res = self.service.evaluate_welch(
            ArmOutcomeSeries("ctrl", (0.1,)),
            ArmOutcomeSeries("trt", (0.2, 0.3)),
        )
        self.assertEqual(single_res.status, "INSUFFICIENT_SAMPLES")
        self.assertEqual(single_res.t_statistic, 0.0)

    def test_welch_zero_variance_arms_no_div0(self) -> None:
        res = self.service.evaluate_welch(
            ArmOutcomeSeries("ctrl", (0.15, 0.15, 0.15, 0.15)),
            ArmOutcomeSeries("trt", (0.15, 0.15, 0.15, 0.15)),
        )
        self.assertEqual(res.status, "ZERO_VARIANCE")
        self.assertEqual(res.t_statistic, 0.0)
        self.assertEqual(res.ci_lower, 0.0)
        self.assertEqual(res.ci_upper, 0.0)
        self.assertTrue(math.isfinite(res.p_value))

    def test_student_t_cdf_and_critical_values(self) -> None:
        # For df=10, t_{0.975, 10} ~= 2.2281389
        crit = student_t_critical(0.05, 10.0)
        self.assertAlmostEqual(crit, 2.2281, places=3)
        self.assertAlmostEqual(student_t_cdf(0.0, 10.0), 0.5, places=6)

    def test_ips_hajek_debiasing_and_propensity_clipping(self) -> None:
        obs = [
            IpsObservation("s1", False, 0.10, 0.50),
            IpsObservation("s2", False, 0.12, 0.50),
            IpsObservation("s3", True, 0.30, 0.01),  # Clipped to min_propensity=0.05
            IpsObservation("s4", True, 0.22, 0.40),
        ]
        ips = self.service.evaluate_ips_uplift(obs)
        self.assertEqual(ips.status, "OK")
        self.assertEqual(ips.clipped_count, 1)
        self.assertGreater(ips.ips_uplift, 0.0)
        self.assertGreater(ips.effective_sample_size_treatment, 1.0)

    def test_ips_empty_observations_handled_cleanly(self) -> None:
        ips = self.service.evaluate_ips_uplift([])
        self.assertEqual(ips.status, "EMPTY_OBSERVATIONS")
        self.assertEqual(ips.ips_uplift, 0.0)


if __name__ == "__main__":
    unittest.main()
