"""Pearson chi-square SRM probe and Welford single-pass online variance engine."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from orthotic_insole_ab.blister_srm_probe.contracts import (
    ArmTrafficSample,
    BlisterTelemetryReport,
    SrmProbeResult,
    WelfordSummary,
)


def _gamma_series_p(a: float, x: float) -> float:
    """Lower regularized incomplete gamma P(a, x) via power series (x < a + 1)."""
    if x <= 0.0:
        return 0.0
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(300):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    return total * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _gamma_cf_q(a: float, x: float) -> float:
    """Upper regularized incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    tiny = 1e-30
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / (b if abs(b) > tiny else tiny)
    h = d
    for idx in range(1, 300):
        an = -idx * (idx - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-14:
            break
    return math.exp(-x + a * math.log(x) - math.lgamma(a)) * h


def regularized_upper_gamma(a: float, x: float) -> float:
    """Compute regularized upper incomplete gamma Q(a, x) in [0.0, 1.0]."""
    if a <= 0.0:
        raise ValueError("Shape parameter a must be positive")
    if x <= 0.0:
        return 1.0
    if x < a + 1.0:
        val = 1.0 - _gamma_series_p(a, x)
    else:
        val = _gamma_cf_q(a, x)
    return min(1.0, max(0.0, val))


def chi_square_p_value(chi_square: float, df: int) -> float:
    """Upper-tail chi-square p-value Q(df / 2, chi_square / 2)."""
    if df <= 0:
        return 1.0
    if chi_square <= 0.0:
        return 1.0
    return regularized_upper_gamma(df / 2.0, chi_square / 2.0)


class WelfordAccumulator:
    """Single-pass Welford variance accumulator avoiding cancellation and div0."""

    def __init__(self, metric_name: str, eps: float = 1e-12) -> None:
        if eps <= 0.0:
            raise ValueError("eps must be positive")
        self.metric_name = metric_name
        self.eps = eps
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        x = float(value)
        if not math.isfinite(x):
            raise ValueError(f"Non-finite value in WelfordAccumulator({self.metric_name}): {value}")
        self.count += 1
        delta = x - self.mean
        self.mean += delta / self.count
        delta2 = x - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    @property
    def population_variance(self) -> float:
        if self.count <= 0:
            return 0.0
        return max(0.0, self.m2 / self.count)

    @property
    def sample_variance(self) -> float:
        if self.count <= 1:
            return 0.0
        return max(0.0, self.m2 / (self.count - 1))

    def safe_std(self, sample: bool = True) -> float:
        var = self.sample_variance if sample else self.population_variance
        return math.sqrt(var + self.eps)

    def z_score(self, value: float, sample: bool = True) -> float:
        """Compute finite Z-score with eps inside sqrt(var + eps)."""
        if self.count == 0:
            return 0.0
        denom = self.safe_std(sample=sample)
        return (float(value) - self.mean) / denom

    def summary(self) -> WelfordSummary:
        pop_var = self.population_variance
        samp_var = self.sample_variance
        is_const = self.count > 0 and pop_var <= 1e-18
        if self.count == 0:
            status = "EMPTY_SLICE"
        elif is_const:
            status = "ZERO_VARIANCE"
        else:
            status = "OK"
        return WelfordSummary(
            metric_name=self.metric_name,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            population_variance=pop_var,
            sample_variance=samp_var,
            safe_std=self.safe_std(sample=True),
            eps=self.eps,
            is_constant_slice=is_const,
            status=status,
        )


class BlisterSrmProbeService:
    """Monitors A/B traffic ratio integrity and blister/remake variance stability."""

    def __init__(self, srm_alpha: float = 0.001, welford_eps: float = 1e-12) -> None:
        self.srm_alpha = srm_alpha
        self.welford_eps = welford_eps

    def check_srm(
        self,
        arm_samples: Sequence[ArmTrafficSample],
        alpha: float | None = None,
    ) -> SrmProbeResult:
        """Run Pearson chi-square SRM test with zero-expected-count protection."""
        effective_alpha = self.srm_alpha if alpha is None else alpha
        if len(arm_samples) < 2:
            return SrmProbeResult(
                total_observed=sum(max(0, s.observed_count) for s in arm_samples),
                chi_square_stat=0.0,
                degrees_of_freedom=0,
                p_value=1.0,
                alpha=effective_alpha,
                srm_alert=False,
                status="INSUFFICIENT_ARMS",
            )

        total_obs = sum(s.observed_count for s in arm_samples)
        if total_obs <= 0:
            return SrmProbeResult(
                total_observed=0,
                chi_square_stat=0.0,
                degrees_of_freedom=len(arm_samples) - 1,
                p_value=1.0,
                alpha=effective_alpha,
                srm_alert=False,
                status="EMPTY_OBSERVATIONS",
            )

        total_ratio = sum(s.expected_ratio for s in arm_samples)
        if total_ratio <= 0.0 or any(s.expected_ratio <= 0.0 for s in arm_samples):
            return SrmProbeResult(
                total_observed=total_obs,
                chi_square_stat=0.0,
                degrees_of_freedom=len(arm_samples) - 1,
                p_value=1.0,
                alpha=effective_alpha,
                srm_alert=True,
                status="ZERO_EXPECTED_COUNT",
            )

        chi2 = 0.0
        expected_map: dict[str, float] = {}
        deviations_map: dict[str, float] = {}
        for sample in arm_samples:
            exp_val = total_obs * (sample.expected_ratio / total_ratio)
            if exp_val <= 0.0:
                return SrmProbeResult(
                    total_observed=total_obs,
                    chi_square_stat=0.0,
                    degrees_of_freedom=len(arm_samples) - 1,
                    p_value=1.0,
                    alpha=effective_alpha,
                    srm_alert=True,
                    status="ZERO_EXPECTED_COUNT",
                )
            diff = sample.observed_count - exp_val
            chi2 += (diff * diff) / exp_val
            expected_map[sample.arm_id] = round(exp_val, 4)
            deviations_map[sample.arm_id] = round(diff / exp_val, 6)

        df = len(arm_samples) - 1
        p_val = chi_square_p_value(chi2, df)
        alert = p_val < effective_alpha
        return SrmProbeResult(
            total_observed=total_obs,
            chi_square_stat=chi2,
            degrees_of_freedom=df,
            p_value=p_val,
            alpha=effective_alpha,
            srm_alert=alert,
            status="SRM_ALERT" if alert else "OK",
            expected_counts=expected_map,
            deviations=deviations_map,
        )

    def summarize_metric(self, metric_name: str, values: Iterable[float]) -> WelfordSummary:
        """Reduce a metric sequence via single-pass Welford online variance."""
        acc = WelfordAccumulator(metric_name=metric_name, eps=self.welford_eps)
        acc.update_many(values)
        return acc.summary()

    def inspect_batch_telemetry(
        self,
        arm_samples: Sequence[ArmTrafficSample],
        blister_flags: Sequence[float],
        remake_flags: Sequence[float],
        heel_kpa_values: Sequence[float],
        baseline_blister_rate: float = 0.03,
        baseline_remake_rate: float = 0.04,
    ) -> BlisterTelemetryReport:
        """Evaluate SRM integrity alongside Welford blister/remake/pressure telemetry."""
        srm_res = self.check_srm(arm_samples)
        blister_acc = WelfordAccumulator("blister_rate", eps=self.welford_eps)
        blister_acc.update_many(blister_flags)
        remake_acc = WelfordAccumulator("remake_rate", eps=self.welford_eps)
        remake_acc.update_many(remake_flags)
        heel_acc = WelfordAccumulator("heel_peak_kpa", eps=self.welford_eps)
        heel_acc.update_many(heel_kpa_values)

        b_sum = blister_acc.summary()
        r_sum = remake_acc.summary()
        h_sum = heel_acc.summary()

        # Standard error Z-score against historical baseline rate with eps inside sqrt
        if b_sum.count > 0:
            b_se = math.sqrt((b_sum.population_variance / b_sum.count) + self.welford_eps)
            b_z = (b_sum.mean - baseline_blister_rate) / b_se
        else:
            b_z = 0.0

        if r_sum.count > 0:
            r_se = math.sqrt((r_sum.population_variance / r_sum.count) + self.welford_eps)
            r_z = (r_sum.mean - baseline_remake_rate) / r_se
        else:
            r_z = 0.0

        return BlisterTelemetryReport(
            srm=srm_res,
            blister_stats=b_sum,
            remake_stats=r_sum,
            heel_kpa_stats=h_sum,
            blister_z_against_baseline=b_z,
            remake_z_against_baseline=r_z,
        )
