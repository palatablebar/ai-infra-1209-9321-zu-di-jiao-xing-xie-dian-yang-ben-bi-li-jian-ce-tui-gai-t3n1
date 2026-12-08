"""Public contracts and offline guardrail slice evaluator."""

from orthotic_insole_ab.orthotic_guard_eval.contracts import (
    GuardBenchSummary,
    GuardSliceReport,
    SliceEvalRecord,
)
from orthotic_insole_ab.orthotic_guard_eval.service import (
    OrthoticGuardEvalService,
    compute_pr_auc,
    compute_roc_auc,
)

__all__ = [
    "GuardBenchSummary",
    "GuardSliceReport",
    "OrthoticGuardEvalService",
    "SliceEvalRecord",
    "compute_pr_auc",
    "compute_roc_auc",
]
