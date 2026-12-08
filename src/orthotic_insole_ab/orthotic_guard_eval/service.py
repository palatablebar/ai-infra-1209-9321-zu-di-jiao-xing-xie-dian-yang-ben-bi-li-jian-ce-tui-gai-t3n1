"""Offline guardrail replay evaluator isolating empty-positive and all-negative slices."""

from __future__ import annotations

from typing import Iterable, Mapping, Sequence

from orthotic_insole_ab.orthotic_guard_eval.contracts import (
    GuardBenchSummary,
    GuardSliceReport,
    SliceEvalRecord,
)


def compute_pr_auc(records: Sequence[SliceEvalRecord]) -> float | None:
    """Compute trapezoidal Precision-Recall AUC; returns None if positives == 0."""
    total_pos = sum(1 for r in records if r.y_true == 1)
    if total_pos == 0 or not records:
        return None
    ranked = sorted(records, key=lambda r: (-r.y_score, r.session_id))
    tp = 0
    fp = 0
    prev_recall = 0.0
    prev_precision = 1.0
    auc = 0.0

    idx = 0
    n = len(ranked)
    while idx < n:
        score = ranked[idx].y_score
        while idx < n and ranked[idx].y_score == score:
            if ranked[idx].y_true == 1:
                tp += 1
            else:
                fp += 1
            idx += 1
        recall = tp / total_pos
        precision = tp / (tp + fp) if (tp + fp) > 0 else 1.0
        auc += (recall - prev_recall) * (precision + prev_precision) * 0.5
        prev_recall = recall
        prev_precision = precision
    return min(1.0, max(0.0, auc))


def compute_roc_auc(records: Sequence[SliceEvalRecord]) -> float | None:
    """Compute tie-aware Mann-Whitney ROC-AUC; returns None if single-class or empty."""
    pos_scores = [r.y_score for r in records if r.y_true == 1]
    neg_scores = [r.y_score for r in records if r.y_true == 0]
    if not pos_scores or not neg_scores:
        return None
    wins = 0.0
    for ps in pos_scores:
        for ns in neg_scores:
            if ps > ns:
                wins += 1.0
            elif ps == ns:
                wins += 0.5
    return wins / (len(pos_scores) * len(neg_scores))


class OrthoticGuardEvalService:
    """Evaluates blister/remake guardrail detection across imbalanced orthotic slices."""

    def __init__(self, alarm_threshold: float = 0.5) -> None:
        if not (0.0 <= alarm_threshold <= 1.0):
            raise ValueError("alarm_threshold must lie in [0, 1]")
        self.alarm_threshold = alarm_threshold

    def parse_record(self, raw: Mapping[str, object]) -> SliceEvalRecord:
        return SliceEvalRecord(
            session_id=str(raw["session_id"]),
            y_true=1 if int(raw["y_true"]) > 0 else 0,
            y_score=float(raw["y_score"]),
            baseline_remake=float(raw.get("baseline_remake", 0.0)),
            treated_remake=float(raw.get("treated_remake", 0.0)),
        )

    def evaluate_slice(
        self,
        slice_id: str,
        records: Sequence[SliceEvalRecord],
        threshold: float | None = None,
    ) -> GuardSliceReport:
        """Evaluate a single slice while preventing 0/0 division and accuracy inflation."""
        eff_thresh = self.alarm_threshold if threshold is None else threshold
        total = len(records)
        if total == 0:
            return GuardSliceReport(
                slice_id=slice_id,
                sample_count=0,
                positive_count=0,
                negative_count=0,
                predicted_positive_count=0,
                tp=0,
                fp=0,
                tn=0,
                fn=0,
                precision=None,
                recall=None,
                f1=None,
                pr_auc=None,
                roc_auc=None,
                raw_accuracy=None,
                false_alarm_rate=None,
                remake_delta=None,
                accuracy_misleading=True,
                slice_status="EMPTY_SLICE",
            )

        tp = sum(1 for r in records if r.y_true == 1 and r.y_score >= eff_thresh)
        fp = sum(1 for r in records if r.y_true == 0 and r.y_score >= eff_thresh)
        tn = sum(1 for r in records if r.y_true == 0 and r.y_score < eff_thresh)
        fn = sum(1 for r in records if r.y_true == 1 and r.y_score < eff_thresh)

        positives = tp + fn
        negatives = tn + fp
        pred_pos = tp + fp
        raw_acc = (tp + tn) / total
        false_alarm = (fp / negatives) if negatives > 0 else None
        mean_base_remake = sum(r.baseline_remake for r in records) / total
        mean_trt_remake = sum(r.treated_remake for r in records) / total
        remake_delta = mean_trt_remake - mean_base_remake

        if positives == 0:
            precision = 0.0 if pred_pos > 0 else None
            return GuardSliceReport(
                slice_id=slice_id,
                sample_count=total,
                positive_count=0,
                negative_count=negatives,
                predicted_positive_count=pred_pos,
                tp=tp,
                fp=fp,
                tn=tn,
                fn=fn,
                precision=precision,
                recall=None,
                f1=None,
                pr_auc=None,
                roc_auc=None,
                raw_accuracy=raw_acc,
                false_alarm_rate=false_alarm,
                remake_delta=remake_delta,
                accuracy_misleading=True,
                slice_status="ALL_NEGATIVE_SLICE",
            )

        recall = tp / positives
        if pred_pos == 0:
            return GuardSliceReport(
                slice_id=slice_id,
                sample_count=total,
                positive_count=positives,
                negative_count=negatives,
                predicted_positive_count=0,
                tp=0,
                fp=fp,
                tn=tn,
                fn=fn,
                precision=None,
                recall=0.0,
                f1=0.0,
                pr_auc=compute_pr_auc(records),
                roc_auc=compute_roc_auc(records),
                raw_accuracy=raw_acc,
                false_alarm_rate=false_alarm,
                remake_delta=remake_delta,
                accuracy_misleading=(raw_acc >= 0.6),
                slice_status="NO_PREDICTED_POSITIVE",
            )

        precision = tp / pred_pos
        f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0
        imbalance_flag = (positives / total) < 0.15 and recall == 0.0

        return GuardSliceReport(
            slice_id=slice_id,
            sample_count=total,
            positive_count=positives,
            negative_count=negatives,
            predicted_positive_count=pred_pos,
            tp=tp,
            fp=fp,
            tn=tn,
            fn=fn,
            precision=precision,
            recall=recall,
            f1=f1,
            pr_auc=compute_pr_auc(records),
            roc_auc=compute_roc_auc(records),
            raw_accuracy=raw_acc,
            false_alarm_rate=false_alarm,
            remake_delta=remake_delta,
            accuracy_misleading=imbalance_flag,
            slice_status="OK",
        )

    def evaluate_benchmark(
        self,
        bench_id: str,
        slices: Mapping[str, Iterable[SliceEvalRecord]] | Sequence[tuple[str, Sequence[SliceEvalRecord]]],
        threshold: float | None = None,
    ) -> GuardBenchSummary:
        """Evaluate all slices and aggregate micro/macro metrics safely."""
        eff_thresh = self.alarm_threshold if threshold is None else threshold
        items = list(slices.items()) if isinstance(slices, Mapping) else list(slices)
        reports = tuple(
            self.evaluate_slice(slice_id, list(recs), threshold=eff_thresh)
            for slice_id, recs in items
        )

        total_n = sum(r.sample_count for r in reports)
        total_pos = sum(r.positive_count for r in reports)
        total_tp = sum(r.tp for r in reports)
        total_fp = sum(r.fp for r in reports)
        total_fn = sum(r.fn for r in reports)

        micro_prec = (total_tp / (total_tp + total_fp)) if (total_tp + total_fp) > 0 else None
        micro_rec = (total_tp / (total_tp + total_fn)) if (total_tp + total_fn) > 0 else None
        if micro_prec is not None and micro_rec is not None and (micro_prec + micro_rec) > 0.0:
            micro_f1 = 2.0 * micro_prec * micro_rec / (micro_prec + micro_rec)
        elif total_pos > 0:
            micro_f1 = 0.0
        else:
            micro_f1 = None

        valid_f1s = [r.f1 for r in reports if r.f1 is not None and r.slice_status == "OK"]
        macro_f1 = (sum(valid_f1s) / len(valid_f1s)) if valid_f1s else None

        return GuardBenchSummary(
            bench_id=bench_id,
            threshold=eff_thresh,
            total_samples=total_n,
            total_positives=total_pos,
            micro_precision=micro_prec,
            micro_recall=micro_rec,
            micro_f1=micro_f1,
            macro_f1_valid_slices=macro_f1,
            empty_slice_ids=tuple(r.slice_id for r in reports if r.slice_status == "EMPTY_SLICE"),
            all_negative_slice_ids=tuple(
                r.slice_id for r in reports if r.slice_status == "ALL_NEGATIVE_SLICE"
            ),
            no_alarm_slice_ids=tuple(
                r.slice_id for r in reports if r.slice_status == "NO_PREDICTED_POSITIVE"
            ),
            slice_reports=reports,
        )
