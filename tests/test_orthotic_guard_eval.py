"""Unit tests for offline guardrail slice evaluation under empty/all-negative slices."""

from __future__ import annotations

import unittest

from orthotic_insole_ab.orthotic_guard_eval import (
    OrthoticGuardEvalService,
    SliceEvalRecord,
    compute_pr_auc,
    compute_roc_auc,
)


class TestOrthoticGuardEval(unittest.TestCase):
    def setUp(self) -> None:
        self.service = OrthoticGuardEvalService(alarm_threshold=0.5)

    def test_empty_positive_and_all_negative_slices(self) -> None:
        all_neg = [
            SliceEvalRecord("N-1", y_true=0, y_score=0.12),
            SliceEvalRecord("N-2", y_true=0, y_score=0.08),
            SliceEvalRecord("N-3", y_true=0, y_score=0.19),
            SliceEvalRecord("N-4", y_true=0, y_score=0.05),
        ]
        rep_neg = self.service.evaluate_slice("neutral_arch_all_negative", all_neg)
        self.assertEqual(rep_neg.slice_status, "ALL_NEGATIVE_SLICE")
        self.assertIsNone(rep_neg.recall)
        self.assertIsNone(rep_neg.pr_auc)
        self.assertTrue(rep_neg.accuracy_misleading)
        self.assertEqual(rep_neg.false_alarm_rate, 0.0)

        no_pred_pos = [
            SliceEvalRecord("P-1", y_true=1, y_score=0.31),
            SliceEvalRecord("P-2", y_true=0, y_score=0.22),
            SliceEvalRecord("P-3", y_true=0, y_score=0.18),
        ]
        rep_nopred = self.service.evaluate_slice("cavus_no_alarm", no_pred_pos)
        self.assertEqual(rep_nopred.slice_status, "NO_PREDICTED_POSITIVE")
        self.assertIsNone(rep_nopred.precision)
        self.assertEqual(rep_nopred.recall, 0.0)
        self.assertEqual(rep_nopred.f1, 0.0)
        self.assertTrue(rep_nopred.accuracy_misleading)

        rep_empty = self.service.evaluate_slice("empty_pediatric", [])
        self.assertEqual(rep_empty.slice_status, "EMPTY_SLICE")
        self.assertIsNone(rep_empty.raw_accuracy)
        self.assertIsNone(rep_empty.f1)

    def test_valid_slice_precision_recall_pr_auc_and_remake_delta(self) -> None:
        recs = [
            SliceEvalRecord("S-1", y_true=1, y_score=0.92, baseline_remake=0.15, treated_remake=0.05),
            SliceEvalRecord("S-2", y_true=1, y_score=0.81, baseline_remake=0.14, treated_remake=0.06),
            SliceEvalRecord("S-3", y_true=0, y_score=0.24, baseline_remake=0.05, treated_remake=0.04),
            SliceEvalRecord("S-4", y_true=0, y_score=0.11, baseline_remake=0.04, treated_remake=0.03),
        ]
        rep = self.service.evaluate_slice("flat_pes_planus", recs)
        self.assertEqual(rep.slice_status, "OK")
        self.assertAlmostEqual(rep.precision or 0.0, 1.0, places=6)
        self.assertAlmostEqual(rep.recall or 0.0, 1.0, places=6)
        self.assertAlmostEqual(rep.pr_auc or 0.0, 1.0, places=6)
        self.assertAlmostEqual(rep.roc_auc or 0.0, 1.0, places=6)
        self.assertLess(rep.remake_delta or 0.0, 0.0)

    def test_benchmark_aggregates_mixed_slices_without_crashing(self) -> None:
        summary = self.service.evaluate_benchmark(
            bench_id="mixed_bench",
            slices={
                "valid": [
                    SliceEvalRecord("V1", 1, 0.88),
                    SliceEvalRecord("V2", 0, 0.21),
                ],
                "all_neg": [SliceEvalRecord("N1", 0, 0.15)],
                "no_pred": [SliceEvalRecord("M1", 1, 0.20), SliceEvalRecord("M2", 0, 0.10)],
                "empty": [],
            },
        )
        self.assertEqual(summary.empty_slice_ids, ("empty",))
        self.assertEqual(summary.all_negative_slice_ids, ("all_neg",))
        self.assertEqual(summary.no_alarm_slice_ids, ("no_pred",))
        self.assertIsNotNone(summary.micro_f1)
        self.assertIsNotNone(summary.macro_f1_valid_slices)

    def test_all_negative_false_positive_reports_zero_precision(self) -> None:
        recs = [
            SliceEvalRecord("FP-1", y_true=0, y_score=0.75),
            SliceEvalRecord("FP-2", y_true=0, y_score=0.15),
        ]
        rep = self.service.evaluate_slice("false_alarm_only", recs)
        self.assertEqual(rep.slice_status, "ALL_NEGATIVE_SLICE")
        self.assertEqual(rep.precision, 0.0)
        self.assertAlmostEqual(rep.false_alarm_rate or 0.0, 0.5, places=6)

    def test_pr_and_roc_auc_handle_ties_and_empty(self) -> None:
        self.assertIsNone(compute_pr_auc([]))
        self.assertIsNone(compute_roc_auc([SliceEvalRecord("A", 0, 0.5)]))
        tied = [
            SliceEvalRecord("A", 1, 0.5),
            SliceEvalRecord("B", 0, 0.5),
        ]
        self.assertAlmostEqual(compute_roc_auc(tied) or 0.0, 0.5, places=6)

    def test_invalid_threshold_rejected(self) -> None:
        with self.assertRaises(ValueError):
            OrthoticGuardEvalService(alarm_threshold=1.5)


if __name__ == "__main__":
    unittest.main()
