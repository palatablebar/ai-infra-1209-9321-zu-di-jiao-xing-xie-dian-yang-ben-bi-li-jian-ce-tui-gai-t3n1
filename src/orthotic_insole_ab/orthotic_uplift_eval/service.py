"""Welch t-interval inference and Hajek IPS debiased uplift evaluator."""

from __future__ import annotations

import math
from typing import Sequence

from orthotic_insole_ab.orthotic_uplift_eval.contracts import (
    ArmOutcomeSeries,
    IpsObservation,
    IpsUpliftEstimate,
    WelchUpliftResult,
)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction expansion for incomplete beta function I_x(a, b)."""
    tiny = 1e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-13:
            break
    return h


def regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """Compute regularized incomplete beta function I_x(a, b) in [0, 1]."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return min(1.0, max(0.0, bt * _betacf(a, b, x) / a))
    return min(1.0, max(0.0, 1.0 - bt * _betacf(b, a, 1.0 - x) / b))


def student_t_cdf(t_val: float, df: float) -> float:
    """Two-sided Student-t cumulative probability P(T <= t_val)."""
    if df <= 0.0:
        raise ValueError("degrees of freedom must be positive")
    if t_val == 0.0:
        return 0.5
    x = df / (df + t_val * t_val)
    ib = regularized_incomplete_beta(df / 2.0, 0.5, x)
    if t_val > 0.0:
        return 1.0 - 0.5 * ib
    return 0.5 * ib


def student_t_critical(alpha: float, df: float) -> float:
    """Inverse two-sided Student-t quantile t_{1 - alpha/2, df} via bisection."""
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be in (0, 1)")
    target = 1.0 - alpha / 2.0
    lo, hi = 0.0, 40.0
    while student_t_cdf(hi, df) < target and hi < 1e4:
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if student_t_cdf(mid, df) < target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _mean_and_sample_var(values: Sequence[float]) -> tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = sum(values) / n
    if n == 1:
        return mean, 0.0
    m2 = sum((x - mean) ** 2 for x in values)
    return mean, max(0.0, m2 / (n - 1))


class OrthoticUpliftEvalService:
    """Evaluates orthotic insole comfort/alignment uplift with empty & zero-variance guards."""

    def __init__(self, alpha: float = 0.05, min_propensity: float = 0.05) -> None:
        if not (0.0 < alpha < 1.0):
            raise ValueError("alpha must lie in (0, 1)")
        if not (0.0 < min_propensity < 1.0):
            raise ValueError("min_propensity must lie in (0, 1)")
        self.alpha = alpha
        self.min_propensity = min_propensity

    def evaluate_welch(
        self,
        control: ArmOutcomeSeries,
        treatment: ArmOutcomeSeries,
        alpha: float | None = None,
    ) -> WelchUpliftResult:
        """Compute Welch's two-sample t-test and confidence interval safely."""
        eff_alpha = self.alpha if alpha is None else alpha
        n0 = len(control.values)
        n1 = len(treatment.values)
        if n0 == 0 or n1 == 0:
            m0 = sum(control.values) / n0 if n0 > 0 else 0.0
            m1 = sum(treatment.values) / n1 if n1 > 0 else 0.0
            return WelchUpliftResult(
                control_arm_id=control.arm_id,
                treatment_arm_id=treatment.arm_id,
                control_count=n0,
                treatment_count=n1,
                control_mean=m0,
                treatment_mean=m1,
                absolute_uplift=m1 - m0 if (n0 > 0 and n1 > 0) else 0.0,
                relative_uplift=None,
                t_statistic=0.0,
                degrees_of_freedom=0.0,
                p_value=1.0,
                ci_lower=0.0,
                ci_upper=0.0,
                alpha=eff_alpha,
                statistically_significant=False,
                status="EMPTY_ARM",
            )

        m0, v0 = _mean_and_sample_var(control.values)
        m1, v1 = _mean_and_sample_var(treatment.values)
        abs_diff = m1 - m0
        rel_diff = (abs_diff / m0) if abs(m0) > 1e-12 else None

        if n0 < 2 or n1 < 2:
            return WelchUpliftResult(
                control_arm_id=control.arm_id,
                treatment_arm_id=treatment.arm_id,
                control_count=n0,
                treatment_count=n1,
                control_mean=m0,
                treatment_mean=m1,
                absolute_uplift=abs_diff,
                relative_uplift=rel_diff,
                t_statistic=0.0,
                degrees_of_freedom=0.0,
                p_value=1.0,
                ci_lower=abs_diff,
                ci_upper=abs_diff,
                alpha=eff_alpha,
                statistically_significant=False,
                status="INSUFFICIENT_SAMPLES",
            )

        se_sq = (v0 / n0) + (v1 / n1)
        if se_sq <= 1e-18:
            return WelchUpliftResult(
                control_arm_id=control.arm_id,
                treatment_arm_id=treatment.arm_id,
                control_count=n0,
                treatment_count=n1,
                control_mean=m0,
                treatment_mean=m1,
                absolute_uplift=abs_diff,
                relative_uplift=rel_diff,
                t_statistic=0.0,
                degrees_of_freedom=float(n0 + n1 - 2),
                p_value=1.0 if abs(abs_diff) <= 1e-12 else 0.0,
                ci_lower=abs_diff,
                ci_upper=abs_diff,
                alpha=eff_alpha,
                statistically_significant=False,
                status="ZERO_VARIANCE",
            )

        se = math.sqrt(se_sq)
        t_stat = abs_diff / se
        denom_df = ((v0 / n0) ** 2) / (n0 - 1) + ((v1 / n1) ** 2) / (n1 - 1)
        df = (se_sq ** 2) / denom_df if denom_df > 1e-18 else float(n0 + n1 - 2)
        cdf_abs = student_t_cdf(abs(t_stat), df)
        p_val = min(1.0, max(0.0, 2.0 * (1.0 - cdf_abs)))
        t_crit = student_t_critical(eff_alpha, df)
        margin = t_crit * se

        return WelchUpliftResult(
            control_arm_id=control.arm_id,
            treatment_arm_id=treatment.arm_id,
            control_count=n0,
            treatment_count=n1,
            control_mean=m0,
            treatment_mean=m1,
            absolute_uplift=abs_diff,
            relative_uplift=rel_diff,
            t_statistic=t_stat,
            degrees_of_freedom=df,
            p_value=p_val,
            ci_lower=abs_diff - margin,
            ci_upper=abs_diff + margin,
            alpha=eff_alpha,
            statistically_significant=p_val < eff_alpha,
            status="OK",
        )

    def evaluate_ips_uplift(
        self,
        observations: Sequence[IpsObservation],
    ) -> IpsUpliftEstimate:
        """Compute Hajek-normalized IPS debiased treatment uplift with propensity clipping."""
        if not observations:
            return IpsUpliftEstimate(
                control_weighted_mean=0.0,
                treatment_weighted_mean=0.0,
                ips_uplift=0.0,
                effective_sample_size_control=0.0,
                effective_sample_size_treatment=0.0,
                clipped_count=0,
                status="EMPTY_OBSERVATIONS",
            )

        w_ctrl: list[float] = []
        y_ctrl: list[float] = []
        w_trt: list[float] = []
        y_trt: list[float] = []
        clipped = 0

        for obs in observations:
            raw_p = float(obs.propensity)
            p = min(1.0 - self.min_propensity, max(self.min_propensity, raw_p))
            if abs(p - raw_p) > 1e-12:
                clipped += 1
            weight = 1.0 / p
            if obs.is_treatment:
                w_trt.append(weight)
                y_trt.append(float(obs.outcome))
            else:
                w_ctrl.append(weight)
                y_ctrl.append(float(obs.outcome))

        if not w_ctrl or not w_trt:
            return IpsUpliftEstimate(
                control_weighted_mean=0.0,
                treatment_weighted_mean=0.0,
                ips_uplift=0.0,
                effective_sample_size_control=0.0,
                effective_sample_size_treatment=0.0,
                clipped_count=clipped,
                status="EMPTY_ARM",
            )

        sum_w0 = sum(w_ctrl)
        sum_w1 = sum(w_trt)
        mean0 = sum(w * y for w, y in zip(w_ctrl, y_ctrl)) / sum_w0
        mean1 = sum(w * y for w, y in zip(w_trt, y_trt)) / sum_w1
        ess0 = (sum_w0 ** 2) / sum(w * w for w in w_ctrl)
        ess1 = (sum_w1 ** 2) / sum(w * w for w in w_trt)

        return IpsUpliftEstimate(
            control_weighted_mean=mean0,
            treatment_weighted_mean=mean1,
            ips_uplift=mean1 - mean0,
            effective_sample_size_control=ess0,
            effective_sample_size_treatment=ess1,
            clipped_count=clipped,
            status="OK",
            arm_summaries={
                "control_n": float(len(w_ctrl)),
                "treatment_n": float(len(w_trt)),
            },
        )
