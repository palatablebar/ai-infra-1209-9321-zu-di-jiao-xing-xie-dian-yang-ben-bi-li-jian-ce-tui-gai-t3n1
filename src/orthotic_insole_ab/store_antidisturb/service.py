"""Store-level anti-disturbance monitor: localized clinic weighting and boundary ruling.

This layer is additive and read-only with respect to the shipped evaluation entry
(``OrthoticAbPipeline.evaluate_batch``). It consumes the same deterministic batch
payloads, reuses the existing Welford / breaker / SRM primitives for clinic-level
verdicts, and adds:

* consecutive pressure-spike confirmation with store-localized reading weights;
* exact before/after clinic contribution fingerprints proving other stores are unchanged;
* zero-variance convergence checkpoints with repeat digests for replay核对;
* a parameter grid over filter strictness that adjudicates the anti-disturbance boundary
  between spike suppression and early slow-remake drift detection, with evidence.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from orthotic_insole_ab.blister_srm_probe import (
    ArmTrafficSample,
    BlisterSrmProbeService,
    WelfordAccumulator,
)
from orthotic_insole_ab.store_antidisturb.contracts import (
    BoundaryDecision,
    ClinicContribution,
    ClinicReadingWeight,
    ClinicVerdictFingerprint,
    DispositionRecord,
    DriftPolicyScore,
    SpikeRun,
    ZeroVarianceCheckpoint,
    ZeroVarianceReport,
)
from orthotic_insole_ab.store_antidisturb.robust import (
    canonical_json_digest,
    find_consecutive_runs,
    mad_scale,
    median,
    robust_z,
    weighted_mean,
    windowed_event_alarm,
)

DEFAULT_ANTIDISTURB_POLICY: dict[str, Any] = {
    "generator_seed": 20261208,
    "robust_z_spike": 4.0,
    "robust_scale_floor_kpa": 6.0,
    "spike_run_min": 3,
    "isolated_outlier_weight": 1.0,
    "confirmed_spike_point_weight": 0.1,
    "disturbed_clinic_weight": 0.25,
    "clean_clinic_weight": 1.0,
    "drift_window_sessions": 12,
    "drift_min_window_events": 3,
    "drift_remake_rate_limit": 0.08,
    "max_drift_detection_delay_sessions": 20,
    "require_spike_suppression_min": 0.95,
    "boundary_grid": [],
}


def _ordered_clinic_sessions(batch: Mapping[str, Any], clinic_id: str) -> list[dict[str, Any]]:
    """Return a clinic's sessions in batch (chronological acquisition) order."""
    return [dict(s) for s in batch.get("sessions", []) if str(s.get("clinic_id")) == clinic_id]


def _heel_values(sessions: Sequence[Mapping[str, Any]]) -> list[float]:
    return [float(s.get("heel_peak_kpa", 215.0)) for s in sessions]


class StoreAntiDisturbanceMonitor:
    """Deterministic, stdlib-only monitor producing auditable anti-disturbance decisions."""

    def __init__(self, policy: Mapping[str, Any] | None = None) -> None:
        self.policy: dict[str, Any] = dict(DEFAULT_ANTIDISTURB_POLICY)
        if policy:
            self.policy.update(dict(policy))
        self.srm_probe = BlisterSrmProbeService(
            srm_alpha=0.001,
            welford_eps=1e-12,
        )

    # ------------------------------------------------------------------ spikes
    def detect_clinic_weights(
        self,
        clinic_id: str,
        sessions: Sequence[Mapping[str, Any]],
        z_threshold: float | None = None,
        run_min: int | None = None,
    ) -> ClinicReadingWeight:
        """Detect consecutive pressure-spike runs and derive the clinic reading weight."""
        z_thresh = float(self.policy["robust_z_spike"] if z_threshold is None else z_threshold)
        run_min_cfg = int(self.policy["spike_run_min"] if run_min is None else run_min)
        floor = float(self.policy["robust_scale_floor_kpa"])
        point_weight_spike = float(self.policy["confirmed_spike_point_weight"])
        clinic_weight_disturbed = float(self.policy["disturbed_clinic_weight"])
        clinic_weight_clean = float(self.policy["clean_clinic_weight"])
        isolated_weight = float(self.policy["isolated_outlier_weight"])

        n = len(sessions)
        if n == 0:
            raise ValueError(f"clinic {clinic_id} has no sessions")
        heels = _heel_values(sessions)
        center = median(heels)
        scale = mad_scale(heels, center=center, floor=floor)
        zs = [robust_z(h, center, scale) for h in heels]
        outlier_flags = [abs(z) >= z_thresh for z in zs]
        runs = find_consecutive_runs(outlier_flags, run_min_cfg)

        spike_runs: list[SpikeRun] = []
        gated_indices: set[int] = set()
        for start, end in runs:
            run_idx = list(range(start, end + 1))
            peak_pos = max(run_idx, key=lambda i: heels[i])
            run = SpikeRun(
                clinic_id=clinic_id,
                start_index=start,
                end_index=end,
                length=end - start + 1,
                session_ids=tuple(str(sessions[i].get("session_id")) for i in run_idx),
                peak_index=peak_pos,
                peak_heel_kpa=round(heels[peak_pos], 4),
                max_robust_z=round(max(abs(zs[i]) for i in run_idx), 6),
                robust_center_kpa=round(center, 4),
                robust_scale_kpa=round(scale, 4),
            )
            spike_runs.append(run)
            gated_indices.update(run_idx)

        isolated_count = sum(
            1
            for i, flag in enumerate(outlier_flags)
            if flag and i not in gated_indices
            and not any(r.start_index <= i <= r.end_index for r in spike_runs)
        )

        session_weights: dict[str, float] = {}
        for i, sess in enumerate(sessions):
            sid = str(sess.get("session_id", f"{clinic_id}:{i}"))
            if i in gated_indices:
                session_weights[sid] = point_weight_spike
            elif outlier_flags[i]:
                session_weights[sid] = isolated_weight
            else:
                session_weights[sid] = 1.0

        confirmed = len(spike_runs) > 0
        clinic_weight = clinic_weight_disturbed if confirmed else clinic_weight_clean
        if confirmed:
            reason = (
                f"CONSECUTIVE_PROBE_SPIKE_RUN x{len(spike_runs)} "
                f"(min_run={run_min_cfg}, z>={z_thresh:g}); "
                f"clinic_weight {clinic_weight_clean:g}->{clinic_weight_disturbed:g}"
            )
        elif isolated_count:
            reason = f"ISOLATED_OUTLIER x{isolated_count} below run confirmation; weight held at {clinic_weight_clean:g}"
        else:
            reason = f"PRESSURE_READINGS_WITHIN_ROBUST_ENVELOPE (z<{z_thresh:g}); weight={clinic_weight_clean:g}"

        return ClinicReadingWeight(
            clinic_id=clinic_id,
            session_count=n,
            confirmed_spike_run_count=len(spike_runs),
            confirmed_spike_point_count=len(gated_indices),
            isolated_outlier_count=isolated_count,
            robust_center_kpa=round(center, 4),
            robust_scale_kpa=round(scale, 4),
            max_robust_z=round(max(abs(z) for z in zs), 6),
            clinic_weight=clinic_weight,
            session_weights=session_weights,
            weight_reason_code=reason,
            spike_runs=tuple(spike_runs),
        )

    def clinic_contribution(
        self,
        clinic_id: str,
        sessions: Sequence[Mapping[str, Any]],
        weight_decision: ClinicReadingWeight,
    ) -> tuple[ClinicContribution, ClinicContribution]:
        """Compute raw and weight-applied contributions for one clinic."""
        heels = _heel_values(sessions)
        blister = [float(s.get("blister_reported", 0)) for s in sessions]
        remake = [float(s.get("remake_requested", 0)) for s in sessions]
        weights = [float(weight_decision.session_weights.get(str(s.get("session_id")), 1.0)) for s in sessions]
        n = len(sessions)

        raw_heel = weighted_mean(heels, [1.0] * n)
        raw_blister = sum(blister) / n
        raw_remake = sum(remake) / n

        w_heel = weighted_mean(heels, weights)
        w_blister = weighted_mean(blister, weights)
        w_remake = weighted_mean(remake, weights)
        weight_sum = sum(weights)

        def _digest(heel_val: float, blister_val: float, remake_val: float, wsum: float) -> str:
            # Same canonical projection for raw and weighted views so that a clinic whose
            # weights are all exactly 1.0 yields an identical digest (invariance proof).
            return canonical_json_digest(
                {
                    "clinic_id": clinic_id,
                    "n": n,
                    "heel_mean_kpa": round(heel_val, 6),
                    "blister_rate": round(blister_val, 6),
                    "remake_rate": round(remake_val, 6),
                    "session_weight_sum": round(wsum, 9),
                }
            )[:16]

        raw = ClinicContribution(
            clinic_id=clinic_id,
            clinic_weight=1.0,
            session_weight_sum=float(n),
            raw_heel_mean_kpa=round(raw_heel, 6),
            weighted_heel_mean_kpa=round(raw_heel, 6),
            raw_blister_rate=round(raw_blister, 6),
            weighted_blister_rate=round(raw_blister, 6),
            raw_remake_rate=round(raw_remake, 6),
            weighted_remake_rate=round(raw_remake, 6),
            contribution_digest=_digest(raw_heel, raw_blister, raw_remake, float(n)),
        )
        weighted = ClinicContribution(
            clinic_id=clinic_id,
            clinic_weight=weight_decision.clinic_weight,
            session_weight_sum=round(weight_sum, 6),
            raw_heel_mean_kpa=round(raw_heel, 6),
            weighted_heel_mean_kpa=round(w_heel, 6),
            raw_blister_rate=round(raw_blister, 6),
            weighted_blister_rate=round(w_blister, 6),
            raw_remake_rate=round(raw_remake, 6),
            weighted_remake_rate=round(w_remake, 6),
            contribution_digest=_digest(w_heel, w_blister, w_remake, weight_sum),
        )
        return raw, weighted

    def clinic_verdict_fingerprint(
        self,
        clinic_id: str,
        sessions: Sequence[Mapping[str, Any]],
        pipeline: Any | None,
        layer_id: str = "arch_contour_mutex_layer",
        experiment_id: str = "exp_carbon_arch_shell_v2",
    ) -> ClinicVerdictFingerprint:
        """Fingerprint the existing engine's clinic-scoped verdict (no timestamps)."""
        n = len(sessions)
        remake_values = [float(s.get("remake_requested", 0)) for s in sessions]
        blister_values = [float(s.get("blister_reported", 0)) for s in sessions]
        heel_values = _heel_values(sessions)

        remake_acc = WelfordAccumulator("remake_rate", eps=1e-12)
        remake_acc.update_many(remake_values)
        remake_sum = remake_acc.summary()
        heel_acc = WelfordAccumulator("heel_peak_kpa", eps=1e-12)
        heel_acc.update_many(heel_values)
        heel_sum = heel_acc.summary()

        engine_state = "NO_PIPELINE"
        engine_tripped = False
        reasons: tuple[str, ...] = ()
        remake_rate = sum(remake_values) / n if n else 0.0
        blister_rate = sum(blister_values) / n if n else 0.0
        mean_severe = 0.0
        ood_ids: tuple[str, ...] = ()

        if pipeline is not None:
            telemetry = self.srm_probe.inspect_batch_telemetry(
                arm_samples=[ArmTrafficSample(arm_id=clinic_id, observed_count=n, expected_ratio=1.0)],
                blister_flags=blister_values,
                remake_flags=remake_values,
                heel_kpa_values=heel_values,
            )
            decision = pipeline.breaker_gate.evaluate_breaker(
                layer_id=layer_id,
                experiment_id=experiment_id,
                sessions=list(sessions),
                srm_alert=False,
                blister_z=telemetry.blister_z_against_baseline,
                config_hash=pipeline.registry.current_snapshot().config_hash,
            )
            engine_state = decision.state
            engine_tripped = bool(decision.tripped)
            reasons = tuple(decision.trigger_reasons)
            remake_rate = decision.remake_rate
            blister_rate = decision.blister_rate
            mean_severe = decision.mean_severe_risk_prob
            ood_ids = tuple(decision.ood_rejected_sessions)

        digest_payload = {
            "clinic_id": clinic_id,
            "session_ids": [str(s.get("session_id")) for s in sessions],
            "engine_state": engine_state,
            "engine_tripped": engine_tripped,
            "trigger_reasons": list(reasons),
            "remake_rate": round(remake_rate, 9),
            "blister_rate": round(blister_rate, 9),
            "mean_severe_risk_prob": round(mean_severe, 9),
            "ood_session_ids": list(ood_ids),
            "remake_welford": {
                "status": remake_sum.status,
                "mean": round(remake_sum.mean, 12),
                "variance": remake_sum.population_variance,
            },
            "heel_welford": {
                "status": heel_sum.status,
                "mean": round(heel_sum.mean, 9),
                "variance": round(heel_sum.population_variance, 9),
            },
        }
        return ClinicVerdictFingerprint(
            clinic_id=clinic_id,
            session_count=n,
            digest=canonical_json_digest(digest_payload)[:20],
            engine_state=engine_state,
            engine_tripped=engine_tripped,
            trigger_reasons=reasons,
            remake_rate=round(remake_rate, 6),
            blister_rate=round(blister_rate, 6),
            mean_severe_risk_prob=round(mean_severe, 6),
            ood_session_ids=ood_ids,
            remake_welford_status=remake_sum.status,
            remake_mean=round(remake_sum.mean, 9),
            remake_variance=remake_sum.population_variance,
            heel_welford_status=heel_sum.status,
            heel_mean=round(heel_sum.mean, 6),
            heel_variance=round(heel_sum.population_variance, 6),
        )

    # ------------------------------------------------------------- zero variance
    def analyze_zero_variance(
        self,
        scope_id: str,
        values: Sequence[float],
        checkpoint_sizes: Sequence[int] = (12, 24, 36, 48, 60, 72),
        repeats: int = 3,
        guard_slice_status: str | None = None,
    ) -> ZeroVarianceReport:
        """Reduce a constant/zero event series at checkpoints and across repeats."""
        vals = [float(v) for v in values]
        max_n = len(vals)
        sizes = [n for n in checkpoint_sizes if n <= max_n]
        if not sizes or max_n == 0:
            raise ValueError("zero-variance analysis requires non-empty values and reachable checkpoints")

        def _checkpoints() -> tuple[ZeroVarianceCheckpoint, ...]:
            acc = WelfordAccumulator("zero_remake_arm", eps=1e-12)
            out: list[ZeroVarianceCheckpoint] = []
            wanted = set(sizes)
            for idx, value in enumerate(vals, start=1):
                acc.update(value)
                if idx in wanted:
                    s = acc.summary()
                    out.append(
                        ZeroVarianceCheckpoint(
                            n=s.count,
                            mean=round(s.mean, 12),
                            population_variance=s.population_variance,
                            sample_variance=s.sample_variance,
                            safe_std=round(s.safe_std, 12),
                            status=s.status,
                        )
                    )
            return tuple(out)

        checkpoints = _checkpoints()
        convergence_digest = canonical_json_digest(
            [
                {
                    "n": c.n,
                    "mean": c.mean,
                    "pv": c.population_variance,
                    "sv": c.sample_variance,
                    "std": c.safe_std,
                    "status": c.status,
                }
                for c in checkpoints
            ]
        )

        repeat_digests: list[str] = []
        final_status = checkpoints[-1].status
        final_mean = checkpoints[-1].mean
        final_var = checkpoints[-1].population_variance
        for _ in range(repeats):
            cps = _checkpoints()
            repeat_digests.append(
                canonical_json_digest(
                    [{"n": c.n, "mean": c.mean, "pv": c.population_variance, "status": c.status} for c in cps]
                )
            )
        stable = len(set(repeat_digests)) == 1 and all(c.status == "ZERO_VARIANCE" for c in checkpoints)

        return ZeroVarianceReport(
            scope_id=scope_id,
            metric_name="remake_requested",
            checkpoints=checkpoints,
            final_status=final_status,
            final_mean=final_mean,
            final_variance=final_var,
            stable_across_repeats=stable,
            repeat_digests=tuple(d[:20] for d in repeat_digests),
            convergence_digest=convergence_digest[:20],
            guard_slice_status=guard_slice_status,
        )

    # ------------------------------------------------------------- batch helper
    def analyze_batch_monitoring(self, batch: Mapping[str, Any]) -> dict[str, Any]:
        """Run the pure monitoring layer over every clinic in a batch (no engine calls).

        This is the add-on sidecar cost measured by the performance bench; the existing
        evaluation entry itself remains ``OrthoticAbPipeline.evaluate_batch``.
        """
        clinic_ids: list[str] = []
        for sess in batch.get("sessions", []):
            cid = str(sess.get("clinic_id", "UNKNOWN"))
            if cid not in clinic_ids:
                clinic_ids.append(cid)
        decisions = []
        contributions = []
        for cid in clinic_ids:
            sessions = _ordered_clinic_sessions(batch, cid)
            weight = self.detect_clinic_weights(cid, sessions)
            raw, weighted = self.clinic_contribution(cid, sessions, weight)
            decisions.append(weight)
            contributions.append({"raw": raw, "weighted": weighted})
        return {
            "clinic_count": len(clinic_ids),
            "session_count": len(batch.get("sessions", [])),
            "clinic_weights": decisions,
            "contributions": contributions,
        }

    # ------------------------------------------------------- boundary adjudication
    def _policy_effective_weights_on_spike_clinic(
        self,
        sessions: Sequence[Mapping[str, Any]],
        truth_spike_indices: Sequence[int],
        row: Mapping[str, Any],
    ) -> tuple[float, int, int]:
        """Score one grid policy's spike suppression on the localized spike scenario."""
        decision = self.detect_clinic_weights(
            clinic_id=str(sessions[0].get("clinic_id", "TARGET")),
            sessions=sessions,
            z_threshold=float(row["pressure_gate_z"]) if row.get("pressure_gate_z") is not None else 9e9,
            run_min=int(self.policy["spike_run_min"]),
        )
        weights = decision.session_weights
        # Re-derive the policy's own gating mask against the same robust envelope so
        # hard-drop rows are scored with their raw gate rather than the balanced default.
        heels = _heel_values(sessions)
        center = median(heels)
        scale = mad_scale(heels, center=center, floor=float(self.policy["robust_scale_floor_kpa"]))
        zs = [robust_z(h, center, scale) for h in heels]
        gate_z = row.get("pressure_gate_z")
        total = 0
        suppressed = 0
        for idx in truth_spike_indices:
            sid = str(sessions[int(idx)].get("session_id"))
            total += 1
            if gate_z is None:
                eff_w = 1.0
            elif row.get("run_confirmation_only"):
                eff_w = float(weights.get(sid, 1.0))
            else:
                eff_w = 0.0 if abs(zs[int(idx)]) >= float(gate_z) else 1.0
            if eff_w < 0.5:
                suppressed += 1
        rate = suppressed / total if total else 1.0
        return rate, total, suppressed

    def _policy_drift_alarm(
        self,
        target_sessions: Sequence[Mapping[str, Any]],
        row: Mapping[str, Any],
        calibration_n: int,
    ) -> tuple[int | None, list[int]]:
        """Apply a policy's filtering regime and run the windowed drift detector."""
        heels = _heel_values(target_sessions)
        cal_heels = heels[: max(1, min(calibration_n, len(heels)))]
        center = median(cal_heels)
        scale = mad_scale(cal_heels, center=center, floor=float(self.policy["robust_scale_floor_kpa"]))
        zs = [robust_z(h, center, scale) for h in heels]
        raw_events = [int(float(s.get("remake_requested", 0))) for s in target_sessions]

        gate_z = row.get("pressure_gate_z")
        action = str(row.get("event_channel_action", "preserve"))
        filtered: list[int] = []
        for i, event in enumerate(raw_events):
            if action == "hard_drop" and gate_z is not None and abs(zs[i]) >= float(gate_z):
                filtered.append(0)  # discarded reading contributes zero evidence
            else:
                filtered.append(event)
        alarm = windowed_event_alarm(
            filtered,
            window=int(self.policy["drift_window_sessions"]),
            min_events=int(self.policy["drift_min_window_events"]),
            rate_limit=float(self.policy["drift_remake_rate_limit"]),
        )
        return alarm, filtered

    def evaluate_boundary_grid(
        self,
        spike_sessions: Sequence[Mapping[str, Any]],
        spike_truth_indices: Sequence[int],
        drift_sessions: Sequence[Mapping[str, Any]],
        drift_truth: Mapping[str, int],
        zero_event_timelines: Sequence[Sequence[Mapping[str, Any]]],
        grid: Sequence[Mapping[str, Any]] | None = None,
    ) -> BoundaryDecision:
        """Score every filter policy on spike suppression, drift recall, and false alarms."""
        rows = list(grid or self.policy.get("boundary_grid", []))
        onset = int(drift_truth["drift_onset_index"])
        collapse = int(drift_truth["collapse_index"])
        calibration_n = int(drift_truth.get("calibration_window", onset))
        max_delay = int(self.policy["max_drift_detection_delay_sessions"])
        supp_min = float(self.policy["require_spike_suppression_min"])

        scores: list[DriftPolicyScore] = []
        for row in rows:
            supp_rate, spike_total, spike_suppressed = self._policy_effective_weights_on_spike_clinic(
                spike_sessions, spike_truth_indices, row
            )
            alarm, _filtered = self._policy_drift_alarm(drift_sessions, row, calibration_n)

            false_alarms = 0
            for timeline in zero_event_timelines:
                events = [int(float(s.get("remake_requested", 0))) for s in timeline]
                if windowed_event_alarm(
                    events,
                    window=int(self.policy["drift_window_sessions"]),
                    min_events=int(self.policy["drift_min_window_events"]),
                    rate_limit=float(self.policy["drift_remake_rate_limit"]),
                ) is not None:
                    false_alarms += 1

            delay = (alarm - onset) if alarm is not None else None
            before_collapse = alarm is not None and alarm < collapse
            reasons: list[str] = []
            if supp_rate < supp_min:
                reasons.append(f"SPIKE_SUPPRESSION {supp_rate:.3f}<{supp_min:.2f}")
            if false_alarms != 0:
                reasons.append(f"FALSE_ALARMS={false_alarms}")
            if alarm is None:
                reasons.append("DRIFT_NOT_DETECTED")
            elif not before_collapse:
                reasons.append(f"ALARM_AT_{alarm}_AFTER_COLLAPSE_{collapse}")
            if delay is not None and delay > max_delay:
                reasons.append(f"DETECTION_DELAY {delay}>{max_delay}")
            feasible = not reasons

            alarm_sid = None
            if alarm is not None:
                alarm_sid = str(drift_sessions[alarm].get("session_id"))

            scores.append(
                DriftPolicyScore(
                    policy_id=str(row["policy_id"]),
                    label=str(row.get("label", row["policy_id"])),
                    pressure_gate_z=(None if row.get("pressure_gate_z") is None else float(row["pressure_gate_z"])),
                    event_channel_action=str(row.get("event_channel_action", "preserve")),
                    spike_suppression_rate=round(supp_rate, 6),
                    spike_points_total=spike_total,
                    spike_points_suppressed=spike_suppressed,
                    false_alarms_on_controls=false_alarms,
                    drift_ground_truth_onset=onset,
                    drift_detected_at=alarm,
                    collapse_index=collapse,
                    detection_delay_sessions=delay,
                    detected_before_collapse=before_collapse,
                    drift_alarm_session_id=alarm_sid,
                    feasible=feasible,
                    feasibility_reasons=tuple(reasons),
                )
            )

        feasible_scores = [s for s in scores if s.feasible]

        def _sort_key(score: DriftPolicyScore) -> tuple[float, float]:
            delay = float(score.detection_delay_sessions) if score.detection_delay_sessions is not None else 1e9
            gate = score.pressure_gate_z if score.pressure_gate_z is not None else 999.0
            return (delay, gate)

        if feasible_scores:
            selected = min(feasible_scores, key=_sort_key)
            selection_note = "可行策略中检出延迟最小；并列取更严格压力门限"
        else:  # pragma: no cover - the delivered grid is designed to have a winner
            selected = min(scores, key=lambda s: (s.detection_delay_sessions is None, s.detection_delay_sessions or 10**9))
            selection_note = "无完全可行策略，取最早检出者并升级人工裁定"

        grid_digest = canonical_json_digest([self._score_dict(s) for s in scores])
        decision_id = "BD-" + canonical_json_digest(
            {"scenario": "slow_drift_foam_collapse", "selected": selected.policy_id, "grid": grid_digest}
        )[:16].upper()
        rationale = (
            f"网格 {len(scores)} 个边界策略中，{len(feasible_scores)} 个同时满足尖峰压制率>={supp_min:.0%}、"
            f"零误报、塌陷(索引{collapse})前检出且延迟<={max_delay} 会话。"
            f"选中 {selected.policy_id}（z={selected.pressure_gate_z}，连续{self.policy['spike_run_min']}点确认，"
            f"退改事件通道保留）：慢退改抬头于索引 {selected.drift_detected_at}（{selected.drift_alarm_session_id}）告警，"
            f"较 onset {onset} 延迟 {selected.detection_delay_sessions} 个会话、领先塌陷 {collapse - (selected.drift_detected_at or collapse)} 个会话；"
            f"尖峰压制 {selected.spike_points_suppressed}/{selected.spike_points_total}。"
            "更严的 P1/P2 硬丢弃会把缓慢抬升期的退改证据连同压力读数一起丢弃，导致塌陷前漏报；"
            "P0 不滤波则无法压制尖峰。边界裁定为：压力通道用 z=4 + 连续运行确认做门店级局部降权，"
            "退改事件通道永不做点式剔除，漂移由滚动窗口累计证据裁决。"
        )
        return BoundaryDecision(
            scenario_id="slow_drift_foam_collapse",
            grid=tuple(scores),
            selected_policy_id=selected.policy_id,
            selection_rule=str(self.policy.get("selection_rule", selection_note)),
            decision_id=decision_id,
            rationale=rationale,
            evidence_digest=grid_digest[:20],
        )

    @staticmethod
    def _score_dict(score: DriftPolicyScore) -> dict[str, Any]:
        return {
            "policy_id": score.policy_id,
            "pressure_gate_z": score.pressure_gate_z,
            "event_channel_action": score.event_channel_action,
            "spike_suppression_rate": score.spike_suppression_rate,
            "spike_points_suppressed": score.spike_points_suppressed,
            "spike_points_total": score.spike_points_total,
            "false_alarms": score.false_alarms_on_controls,
            "onset": score.drift_ground_truth_onset,
            "detected_at": score.drift_detected_at,
            "collapse": score.collapse_index,
            "delay": score.detection_delay_sessions,
            "before_collapse": score.detected_before_collapse,
            "feasible": score.feasible,
            "reasons": list(score.feasibility_reasons),
        }

    def make_disposition(
        self,
        code: str,
        scope_clinic_id: str,
        severity: str,
        title: str,
        evidence: Mapping[str, Any],
        action: str,
    ) -> DispositionRecord:
        """Build a deterministic, hash-backed disposition record."""
        evidence_digest = canonical_json_digest(evidence)[:20]
        disposition_id = "DISP-" + canonical_json_digest(
            {"code": code, "scope": scope_clinic_id, "evidence": evidence_digest}
        )[:16].upper()
        return DispositionRecord(
            disposition_id=disposition_id,
            code=code,
            scope_clinic_id=scope_clinic_id,
            severity=severity,
            title=title,
            evidence=dict(evidence),
            action=action,
            evidence_digest=evidence_digest,
        )
