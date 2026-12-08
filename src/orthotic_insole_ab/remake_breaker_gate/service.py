"""Shifted LogSumExp/Softmax stability, temperature calibration, OOD rejection, and circuit breaker."""

from __future__ import annotations

import decimal
import hashlib
import math
from datetime import datetime, timezone
from typing import Mapping, Sequence

from orthotic_insole_ab.remake_breaker_gate.contracts import (
    BreakerDecision,
    BreakerPolicyConfig,
    CalibrationMetrics,
    RiskInferenceResult,
    TripVoucher,
)

DEFAULT_FEATURE_REF: dict[str, dict[str, float]] = {
    "pronation_deg": {"mean": 6.4, "std": 3.1},
    "heel_peak_kpa": {"mean": 215.0, "std": 42.0},
    "metatarsal_peak_kpa": {"mean": 188.0, "std": 36.0},
    "navicular_drop_mm": {"mean": 7.2, "std": 2.4},
}


def shifted_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) safely via max-shift to prevent +/-500 overflow/underflow."""
    if not logits:
        raise ValueError("INVALID_PAYLOAD: logits cannot be empty")
    vals = [float(x) for x in logits]
    if any(not math.isfinite(x) for x in vals):
        raise ValueError("INVALID_PAYLOAD: logits must be finite")
    m = max(vals)
    sum_exp = sum(math.exp(x - m) for x in vals)
    return m + math.log(sum_exp)


def shifted_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute numerically stable temperature-scaled softmax probabilities."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError("INVALID_PAYLOAD: temperature must be finite and positive")
    if not logits:
        raise ValueError("INVALID_PAYLOAD: logits cannot be empty")
    scaled = [float(x) / temperature for x in logits]
    if any(not math.isfinite(x) for x in scaled):
        raise ValueError("INVALID_PAYLOAD: scaled logits must be finite")
    m = max(scaled)
    exps = [math.exp(x - m) for x in scaled]
    denom = sum(exps)
    return tuple(val / denom for val in exps)


def decimal_reference_softmax(
    logits: Sequence[float],
    temperature: float = 1.0,
    precision: int = 60,
) -> tuple[float, ...]:
    """High-precision Decimal reference oracle for verifying shifted softmax accuracy."""
    if temperature <= 0.0:
        raise ValueError("temperature must be positive")
    if not logits:
        raise ValueError("logits cannot be empty")
    with decimal.localcontext() as ctx:
        ctx.prec = precision
        t_dec = decimal.Decimal(str(temperature))
        scaled = [decimal.Decimal(str(x)) / t_dec for x in logits]
        m_dec = max(scaled)
        exps = [(x - m_dec).exp() for x in scaled]
        denom = sum(exps)
        return tuple(float(v / denom) for v in exps)


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute Helmholtz free energy E_T(x) = -T * LogSumExp(logits / T)."""
    if temperature <= 0.0:
        raise ValueError("temperature must be positive")
    scaled = [float(x) / temperature for x in logits]
    return -temperature * shifted_logsumexp(scaled)


def compute_ece(
    confidences: Sequence[float],
    correctness: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) over equal-width [0, 1] confidence bins."""
    if len(confidences) != len(correctness):
        raise ValueError("confidences and correctness must have equal length")
    n = len(confidences)
    if n == 0:
        return 0.0
    if num_bins <= 0:
        raise ValueError("num_bins must be positive")

    bin_totals = [0] * num_bins
    bin_conf_sum = [0.0] * num_bins
    bin_acc_sum = [0.0] * num_bins
    for conf, corr in zip(confidences, correctness):
        c = min(1.0, max(0.0, float(conf)))
        idx = min(num_bins - 1, int(c * num_bins))
        bin_totals[idx] += 1
        bin_conf_sum[idx] += c
        bin_acc_sum[idx] += float(corr)

    ece = 0.0
    for idx in range(num_bins):
        cnt = bin_totals[idx]
        if cnt == 0:
            continue
        avg_conf = bin_conf_sum[idx] / cnt
        avg_acc = bin_acc_sum[idx] / cnt
        ece += (cnt / n) * abs(avg_acc - avg_conf)
    return ece


class RemakeBreakerGateService:
    """Evaluates orthotic risk calibration, OOD rejection, and automatic baseline rollback."""

    def __init__(
        self,
        policy: BreakerPolicyConfig | None = None,
        feature_stats: Mapping[str, Mapping[str, float]] | None = None,
        active_config_hash: str = "bootstrap",
    ) -> None:
        self.policy = policy or BreakerPolicyConfig()
        self.policy.validate()
        self.feature_stats = {
            k: dict(v) for k, v in (feature_stats or DEFAULT_FEATURE_REF).items()
        }
        self.active_config_hash = active_config_hash
        self._policy_cache: dict[str, dict[str, float]] = {}
        self.cache_invalidations = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear cached policy calibration snapshots upon registry config_hash change."""
        cleared = len(self._policy_cache)
        self._policy_cache.clear()
        self.active_config_hash = new_config_hash
        self.cache_invalidations += 1
        return cleared

    def calibrate_temperature(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
    ) -> CalibrationMetrics:
        """Fit optimal temperature T > 0 by minimizing NLL over a deterministic log-grid."""
        if len(logits_batch) != len(labels) or not logits_batch:
            raise ValueError("INVALID_PAYLOAD: non-empty matching logits_batch and labels required")

        raw_confs = []
        raw_corr = []
        for logits, lbl in zip(logits_batch, labels):
            probs = shifted_softmax(logits, temperature=1.0)
            pred = max(range(len(probs)), key=lambda i: probs[i])
            raw_confs.append(probs[pred])
            raw_corr.append(1 if pred == lbl else 0)
        raw_ece = compute_ece(raw_confs, raw_corr)

        best_t = self.policy.calibration_temperature
        best_nll = float("inf")
        for step in range(25, 401, 5):
            cand_t = step / 100.0
            nll = 0.0
            for logits, lbl in zip(logits_batch, labels):
                probs = shifted_softmax(logits, temperature=cand_t)
                p_true = max(1e-15, probs[lbl])
                nll -= math.log(p_true)
            if nll < best_nll:
                best_nll = nll
                best_t = cand_t

        cal_confs = []
        cal_corr = []
        for logits, lbl in zip(logits_batch, labels):
            probs = shifted_softmax(logits, temperature=best_t)
            pred = max(range(len(probs)), key=lambda i: probs[i])
            cal_confs.append(probs[pred])
            cal_corr.append(1 if pred == lbl else 0)
        cal_ece = compute_ece(cal_confs, cal_corr)

        self.policy = BreakerPolicyConfig(
            blister_rate_limit=self.policy.blister_rate_limit,
            remake_rate_limit=self.policy.remake_rate_limit,
            blister_z_limit=self.policy.blister_z_limit,
            calibration_temperature=best_t,
            ood_energy_threshold=self.policy.ood_energy_threshold,
            ood_z_threshold=self.policy.ood_z_threshold,
            severe_risk_prob_limit=self.policy.severe_risk_prob_limit,
            baseline_arm_id=self.policy.baseline_arm_id,
        )
        return CalibrationMetrics(
            raw_ece=raw_ece,
            calibrated_ece=cal_ece,
            temperature=best_t,
            sample_count=len(labels),
        )

    def _compute_biomech_z_norm(self, session: Mapping[str, float]) -> float:
        sq_sum = 0.0
        for feat_name, ref in self.feature_stats.items():
            val = float(session.get(feat_name, ref["mean"]))
            std = max(1e-6, float(ref["std"]))
            z = (val - float(ref["mean"])) / std
            sq_sum += z * z
        return math.sqrt(sq_sum)

    def assess_session(self, session: Mapping[str, object]) -> RiskInferenceResult:
        """Score a single gait session for calibrated blister/remake risk and OOD rejection."""
        session_id = str(session.get("session_id", "unknown"))
        logits = session.get("risk_logits", [2.5, 0.3, -1.5, -2.2])
        if not isinstance(logits, Sequence) or len(logits) < 4:
            raise ValueError(f"INVALID_PAYLOAD: risk_logits must have >=4 classes for {session_id}")
        float_logits = [float(x) for x in logits]

        temp = self.policy.calibration_temperature
        lse_val = shifted_logsumexp([x / temp for x in float_logits])
        probs = shifted_softmax(float_logits, temperature=temp)
        energy = -temp * lse_val
        z_norm = self._compute_biomech_z_norm(
            {
                "pronation_deg": float(session.get("pronation_deg", 6.4)),
                "heel_peak_kpa": float(session.get("heel_peak_kpa", 215.0)),
                "metatarsal_peak_kpa": float(session.get("metatarsal_peak_kpa", 188.0)),
                "navicular_drop_mm": float(session.get("navicular_drop_mm", 7.2)),
            }
        )
        # Classes 2 & 3 represent blister_surge and severe_remake
        severe_prob = probs[2] + probs[3]
        energy_ood = energy > self.policy.ood_energy_threshold
        feature_ood = z_norm > self.policy.ood_z_threshold
        ood_rejected = energy_ood or feature_ood

        if ood_rejected:
            reason = "OOD_BIOMECH_REJECTED"
            fallback = True
        elif severe_prob >= self.policy.severe_risk_prob_limit:
            reason = "HIGH_RISK_REVERT_BASELINE"
            fallback = True
        else:
            reason = "RISK_WITHIN_GUARDRAIL"
            fallback = False

        return RiskInferenceResult(
            session_id=session_id,
            calibrated_probs=probs,
            logsumexp_value=lse_val,
            helmholtz_energy=energy,
            biomech_z_norm=z_norm,
            severe_risk_prob=severe_prob,
            ood_rejected=ood_rejected,
            fallback_to_baseline=fallback,
            reason_code=reason,
        )

    def evaluate_breaker(
        self,
        layer_id: str,
        experiment_id: str,
        sessions: Sequence[Mapping[str, object]],
        srm_alert: bool = False,
        blister_z: float = 0.0,
        config_hash: str | None = None,
    ) -> BreakerDecision:
        """Evaluate batch safety guardrails and emit TripVoucher when limits are breached."""
        effective_hash = config_hash or self.active_config_hash
        if effective_hash != self.active_config_hash:
            self.invalidate_cache(effective_hash)

        self._policy_cache[effective_hash] = {
            "blister_rate_limit": self.policy.blister_rate_limit,
            "remake_rate_limit": self.policy.remake_rate_limit,
            "ood_energy_threshold": self.policy.ood_energy_threshold,
        }

        if not sessions:
            return BreakerDecision(
                state="OPEN_EMPTY_HOLD",
                tripped=False,
                reverted_to_arm=self.policy.baseline_arm_id,
                trigger_reasons=("EMPTY_SESSION_BATCH",),
                blister_rate=0.0,
                remake_rate=0.0,
                mean_severe_risk_prob=0.0,
                ood_rejected_sessions=(),
                voucher=None,
                config_hash=effective_hash,
                session_assessments=(),
            )

        assessments = tuple(self.assess_session(s) for s in sessions)
        n = float(len(sessions))
        blister_rate = sum(int(s.get("blister_reported", 0)) for s in sessions) / n
        remake_rate = sum(int(s.get("remake_requested", 0)) for s in sessions) / n
        mean_severe = sum(a.severe_risk_prob for a in assessments) / n
        ood_ids = tuple(a.session_id for a in assessments if a.ood_rejected)

        reasons: list[str] = []
        if blister_rate > self.policy.blister_rate_limit:
            reasons.append(
                f"BLISTER_RATE_SURGE:{blister_rate:.4f}>{self.policy.blister_rate_limit:.4f}"
            )
        if remake_rate > self.policy.remake_rate_limit:
            reasons.append(
                f"REMAKE_RATE_SURGE:{remake_rate:.4f}>{self.policy.remake_rate_limit:.4f}"
            )
        if blister_z > self.policy.blister_z_limit:
            reasons.append(f"BLISTER_Z_EXCEEDED:{blister_z:.3f}>{self.policy.blister_z_limit:.3f}")
        if srm_alert:
            reasons.append("SRM_RATIO_MISMATCH")
        if mean_severe > self.policy.severe_risk_prob_limit:
            reasons.append(
                f"CALIBRATED_RISK_SURGE:{mean_severe:.4f}>{self.policy.severe_risk_prob_limit:.4f}"
            )

        tripped = len(reasons) > 0
        voucher: TripVoucher | None = None
        if tripped:
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            seed_str = f"{layer_id}:{experiment_id}:{effective_hash}:{','.join(reasons)}"
            vid = "TV-" + hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:16].upper()
            voucher = TripVoucher(
                voucher_id=vid,
                layer_id=layer_id,
                experiment_id=experiment_id,
                reverted_to_arm=self.policy.baseline_arm_id,
                trigger_reasons=tuple(reasons),
                blister_rate=round(blister_rate, 6),
                remake_rate=round(remake_rate, 6),
                srm_alert=srm_alert,
                ood_rejection_count=len(ood_ids),
                config_hash=effective_hash,
                issued_at_utc=now_utc,
            )

        return BreakerDecision(
            state="TRIPPED" if tripped else "HEALTHY",
            tripped=tripped,
            reverted_to_arm=self.policy.baseline_arm_id if tripped else "",
            trigger_reasons=tuple(reasons),
            blister_rate=blister_rate,
            remake_rate=remake_rate,
            mean_severe_risk_prob=mean_severe,
            ood_rejected_sessions=ood_ids,
            voucher=voucher,
            config_hash=effective_hash,
            session_assessments=assessments,
        )
