"""End-to-end orchestrator wiring all 8 orthotic A/B modules and config_hash propagation."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping, Sequence

from orthotic_insole_ab.arch_mutex_matrix import (
    ArchMutexMatrixService,
    MutexRuleSpec,
)
from orthotic_insole_ab.blister_srm_probe import (
    ArmTrafficSample,
    BlisterSrmProbeService,
)
from orthotic_insole_ab.gait_ab_ledger import GaitAbLedgerService
from orthotic_insole_ab.gait_req_router import (
    ArmAllocationSpec,
    GaitRequestRouter,
    LayerRouteConfig,
)
from orthotic_insole_ab.insole_db import InsoleVaultDB
from orthotic_insole_ab.insole_exp_registry import (
    InsoleExpRegistryService,
    PublishExperimentRequest,
)
from orthotic_insole_ab.orthotic_guard_eval import OrthoticGuardEvalService
from orthotic_insole_ab.orthotic_uplift_eval import (
    ArmOutcomeSeries,
    IpsObservation,
    OrthoticUpliftEvalService,
)
from orthotic_insole_ab.remake_breaker_gate import (
    BreakerPolicyConfig,
    RemakeBreakerGateService,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_json_file(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


class OrthoticAbPipeline:
    """DAG orchestrator coordinating routing, arbitration, SRM, breaker, uplift, and ledger."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        root = _repo_root()
        eff_policy = Path(
            policy_path or os.environ.get("INSOLE_POLICY_PATH", root / "configs/insole_ab_policy.json")
        )
        eff_seed = Path(
            seed_path or os.environ.get("INSOLE_SEED_PATH", root / "configs/insole_ab_seed.json")
        )

        self.policy_raw = load_json_file(eff_policy) if eff_policy.is_file() else {}
        self.vault_db = InsoleVaultDB(db_path=db_path)
        self.registry = InsoleExpRegistryService(
            vault_db=self.vault_db,
            seed_path=eff_seed if eff_seed.is_file() else None,
        )

        snap = self.registry.current_snapshot()
        self.router = GaitRequestRouter(
            default_total_buckets=int(self.policy_raw.get("total_buckets", 10000))
        )
        self.mutex_matrix = ArchMutexMatrixService(active_config_hash=snap.config_hash)
        self.srm_probe = BlisterSrmProbeService(
            srm_alpha=float(self.policy_raw.get("srm_alpha", 0.001)),
            welford_eps=float(self.policy_raw.get("welford_eps", 1e-12)),
        )
        breaker_policy = BreakerPolicyConfig(
            blister_rate_limit=float(self.policy_raw.get("blister_rate_limit", 0.06)),
            remake_rate_limit=float(self.policy_raw.get("remake_rate_limit", 0.08)),
            blister_z_limit=float(self.policy_raw.get("blister_z_limit", 2.5)),
            calibration_temperature=float(self.policy_raw.get("calibration_temperature", 1.35)),
            ood_energy_threshold=float(self.policy_raw.get("ood_energy_threshold", -2.15)),
            ood_z_threshold=float(self.policy_raw.get("ood_z_threshold", 4.2)),
            severe_risk_prob_limit=float(self.policy_raw.get("severe_risk_prob_limit", 0.35)),
            baseline_arm_id=str(self.policy_raw.get("baseline_arm_id", snap.baseline_arm_id)),
        )
        self.breaker_gate = RemakeBreakerGateService(
            policy=breaker_policy,
            feature_stats=self.policy_raw.get("feature_reference_stats"),
            active_config_hash=snap.config_hash,
        )
        self.uplift_eval = OrthoticUpliftEvalService(
            alpha=float(self.policy_raw.get("uplift_alpha", 0.05))
        )
        self.ledger = GaitAbLedgerService(
            active_config_hash=snap.config_hash,
            vault_db=self.vault_db,
        )
        self.guard_eval = OrthoticGuardEvalService(alarm_threshold=0.5)

        # Wire downstream cache invalidation targets for config_hash propagation
        self.registry.register_invalidation_target("arch_mutex_matrix", self.mutex_matrix)
        self.registry.register_invalidation_target("remake_breaker_gate", self.breaker_gate)
        self.registry.register_invalidation_target("gait_ab_ledger", self.ledger)

    def _build_layer_configs(
        self,
        experiments: Sequence[Mapping[str, Any]],
        baseline_arm_id: str,
        tripped_layers: Mapping[str, Any],
    ) -> list[LayerRouteConfig]:
        total_buckets = int(self.policy_raw.get("total_buckets", 10000))
        configs: list[LayerRouteConfig] = []
        for exp in experiments:
            layer_id = str(exp["layer_id"])
            tripped = bool(exp.get("tripped_to_baseline", False)) or (layer_id in tripped_layers)
            arms = tuple(
                ArmAllocationSpec(
                    arm_id=str(a["arm_id"]),
                    weight=float(a["weight"]),
                    is_baseline=bool(a.get("is_baseline", False)),
                )
                for a in exp["arms"]
            )
            configs.append(
                LayerRouteConfig(
                    experiment_id=str(exp["experiment_id"]),
                    layer_id=layer_id,
                    domain_id=str(exp["domain_id"]),
                    salt=str(exp["salt"]),
                    bucket_start=int(exp["bucket_start"]),
                    bucket_end=int(exp["bucket_end"]),
                    arms=arms,
                    total_buckets=total_buckets,
                    tripped_to_baseline=tripped,
                    baseline_arm_id=baseline_arm_id,
                )
            )
        return configs

    def _build_mutex_rules(
        self,
        experiments: Sequence[Mapping[str, Any]],
    ) -> list[MutexRuleSpec]:
        rules: list[MutexRuleSpec] = []
        for exp in experiments:
            raw_status = str(exp.get("status", "ACTIVE"))
            norm_status = "ACTIVE" if raw_status in {"ACTIVE", "TRIPPED_BASELINE"} else raw_status
            rules.append(
                MutexRuleSpec(
                    experiment_id=str(exp["experiment_id"]),
                    layer_id=str(exp["layer_id"]),
                    domain_id=str(exp["domain_id"]),
                    priority_rank=int(exp["priority_rank"]),
                    bucket_start=int(exp["bucket_start"]),
                    bucket_end=int(exp["bucket_end"]),
                    effective_start_utc=str(exp["effective_start_utc"]),
                    effective_end_utc=str(exp["effective_end_utc"]),
                    arch_targets=tuple(str(t) for t in exp["arch_targets"]),
                    status=norm_status,
                )
            )
        return rules

    def route_session(
        self,
        raw_session: Mapping[str, Any],
        record_ledger: bool = True,
    ) -> dict[str, Any]:
        """Route a single gait session with mutex arbitration and OOD safety gating."""
        snap = self.registry.current_snapshot()
        req = self.router.build_request(dict(raw_session))
        tripped_layers = snap.breaker_state.get("tripped_layers", {})
        layer_configs = self._build_layer_configs(
            snap.experiments, snap.baseline_arm_id, tripped_layers
        )
        rules = self._build_mutex_rules(snap.experiments)

        routing = self.router.route_batch_layers(req, layer_configs)
        risk_res = self.breaker_gate.assess_session(raw_session)

        arbitrations = []
        effective_arms = []
        for assignment in routing.assignments:
            arb = self.mutex_matrix.arbitrate(
                domain_id=assignment.domain_id,
                foot_arch_type=req.foot_arch_type,
                bucket_id=assignment.bucket_id,
                eval_time_utc=req.requested_at_utc,
                rules=rules,
                config_hash=snap.config_hash,
            )
            arbitrations.append(asdict(arb))
            final_arm = (
                snap.baseline_arm_id
                if (risk_res.fallback_to_baseline or assignment.reverted_by_breaker)
                else assignment.arm_id
            )
            effective_arms.append(
                {
                    "experiment_id": assignment.experiment_id,
                    "layer_id": assignment.layer_id,
                    "domain_id": assignment.domain_id,
                    "bucket_id": assignment.bucket_id,
                    "routed_arm_id": assignment.arm_id,
                    "effective_arm_id": final_arm,
                    "arbitration_winner": arb.winning_experiment_id,
                    "reverted_by_breaker": assignment.reverted_by_breaker,
                    "overridden_by_safety_gate": risk_res.fallback_to_baseline,
                    "safety_reason_code": risk_res.reason_code,
                }
            )

        payload = {
            "session_id": req.session_id,
            "patient_key": req.patient_key,
            "foot_arch_type": req.foot_arch_type,
            "registry_version": snap.version,
            "config_hash": snap.config_hash,
            "routing_digest": routing.routing_digest,
            "quota_conserved": routing.quota_conserved,
            "effective_arms": effective_arms,
            "risk_assessment": asdict(risk_res),
            "arbitrations": arbitrations,
        }
        if record_ledger:
            self.ledger.append_record(
                entry_type="ROUTE_DECISION",
                payload={
                    "session_id": req.session_id,
                    "routing_digest": routing.routing_digest,
                    "effective_arms": effective_arms,
                    "ood_rejected": risk_res.ood_rejected,
                },
                config_hash=snap.config_hash,
            )
        return payload

    def evaluate_batch(self, raw_batch: Mapping[str, Any]) -> dict[str, Any]:
        """Execute full batch routing, SRM, Welford, Welch uplift, and breaker evaluation."""
        snap = self.registry.current_snapshot()
        sessions = list(raw_batch.get("sessions", []))
        if not sessions:
            raise ValueError("INVALID_PAYLOAD: batch sessions cannot be empty")
        batch_ts = str(raw_batch.get("requested_at_utc", "2026-12-07T10:30:00Z"))

        routed_sessions = []
        primary_exp = snap.experiments[0]
        primary_layer = str(primary_exp["layer_id"])
        primary_exp_id = str(primary_exp["experiment_id"])
        arm_counts: dict[str, int] = {str(a["arm_id"]): 0 for a in primary_exp["arms"]}

        ctrl_outcomes: list[float] = []
        trt_outcomes: list[float] = []
        ips_obs: list[IpsObservation] = []
        blister_flags: list[float] = []
        remake_flags: list[float] = []
        heel_kpas: list[float] = []

        for idx, raw_s in enumerate(sessions):
            enriched = dict(raw_s)
            enriched.setdefault("requested_at_utc", batch_ts)
            routed = self.route_session(enriched, record_ledger=False)
            routed_sessions.append(routed)

            primary_choice = next(
                (a for a in routed["effective_arms"] if a["layer_id"] == primary_layer),
                routed["effective_arms"][0],
            )
            routed_arm = str(primary_choice["routed_arm_id"])
            arm_counts[routed_arm] = arm_counts.get(routed_arm, 0) + 1

            gain = float(raw_s.get("biomech_alignment_gain", 0.0))
            prop = float(raw_s.get("propensity", 0.5))
            is_trt = routed_arm != snap.baseline_arm_id
            if is_trt:
                trt_outcomes.append(gain)
            else:
                ctrl_outcomes.append(gain)
            ips_obs.append(
                IpsObservation(
                    session_id=str(raw_s["session_id"]),
                    is_treatment=is_trt,
                    outcome=gain,
                    propensity=prop,
                )
            )
            blister_flags.append(float(raw_s.get("blister_reported", 0)))
            remake_flags.append(float(raw_s.get("remake_requested", 0)))
            heel_kpas.append(float(raw_s.get("heel_peak_kpa", 215.0)))

        traffic_samples = [
            ArmTrafficSample(
                arm_id=str(a["arm_id"]),
                observed_count=arm_counts.get(str(a["arm_id"]), 0),
                expected_ratio=float(a["weight"]),
            )
            for a in primary_exp["arms"]
        ]
        # Only raise SRM alert when sample size is sufficient for chi-square power (>=30)
        telemetry = self.srm_probe.inspect_batch_telemetry(
            arm_samples=traffic_samples,
            blister_flags=blister_flags,
            remake_flags=remake_flags,
            heel_kpa_values=heel_kpas,
        )
        effective_srm_alert = telemetry.srm.srm_alert and len(sessions) >= 30

        welch = self.uplift_eval.evaluate_welch(
            control=ArmOutcomeSeries(arm_id=snap.baseline_arm_id, values=tuple(ctrl_outcomes)),
            treatment=ArmOutcomeSeries(arm_id="treatment_combined", values=tuple(trt_outcomes)),
        )
        ips = self.uplift_eval.evaluate_ips_uplift(ips_obs)

        breaker = self.breaker_gate.evaluate_breaker(
            layer_id=primary_layer,
            experiment_id=primary_exp_id,
            sessions=sessions,
            srm_alert=effective_srm_alert,
            blister_z=telemetry.blister_z_against_baseline,
            config_hash=snap.config_hash,
        )

        propagation_receipt = None
        if breaker.tripped and breaker.voucher is not None:
            new_snap, prop_rec = self.registry.record_breaker_trip(
                expected_version=snap.version,
                layer_id=primary_layer,
                voucher_dict=asdict(breaker.voucher),
            )
            propagation_receipt = asdict(prop_rec)
            self.ledger.append_record(
                entry_type="BREAKER_TRIP_VOUCHER",
                payload=asdict(breaker.voucher),
                config_hash=new_snap.config_hash,
            )
            snap = new_snap
        else:
            self.ledger.append_record(
                entry_type="BATCH_EVALUATION",
                payload={
                    "batch_id": str(raw_batch.get("batch_id", "batch")),
                    "session_count": len(sessions),
                    "blister_rate": breaker.blister_rate,
                    "remake_rate": breaker.remake_rate,
                    "state": breaker.state,
                },
                config_hash=snap.config_hash,
            )

        return {
            "batch_id": str(raw_batch.get("batch_id", "batch")),
            "registry_version": snap.version,
            "config_hash": snap.config_hash,
            "degraded_memory_mode": self.vault_db.degraded_memory_mode,
            "session_count": len(sessions),
            "routed_sessions": routed_sessions,
            "telemetry": asdict(telemetry),
            "welch_uplift": asdict(welch),
            "ips_uplift": asdict(ips),
            "breaker_decision": asdict(breaker),
            "propagation_receipt": propagation_receipt,
            "ledger_head_hash": self.ledger.head_hash,
        }

    def publish_experiments(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Publish updated experiment snapshot under optimistic version lock."""
        req = PublishExperimentRequest(
            expected_version=int(payload["expected_version"]),
            experiments=tuple(payload["experiments"]),
            layers=tuple(payload.get("layers", self.registry.current_snapshot().layers)),
            actor=str(payload.get("actor", "orthotic_operator")),
            reason=str(payload.get("reason", "policy_update")),
            baseline_arm_id=str(
                payload.get("baseline_arm_id", self.registry.current_snapshot().baseline_arm_id)
            ),
            dependencies={
                str(k): tuple(str(x) for x in v)
                for k, v in dict(payload.get("dependencies", {})).items()
            },
        )
        new_snap, receipt = self.registry.publish_experiment(req)
        self.ledger.append_record(
            entry_type="REGISTRY_PUBLISH",
            payload={
                "version": new_snap.version,
                "actor": req.actor,
                "reason": req.reason,
                "invalidated_modules": receipt.invalidated_modules,
            },
            config_hash=new_snap.config_hash,
        )
        return {
            "snapshot": asdict(new_snap),
            "propagation_receipt": asdict(receipt),
            "cache_telemetry": {
                "arch_mutex_matrix": asdict(self.mutex_matrix.cache_stats()),
                "remake_breaker_gate_invalidations": self.breaker_gate.cache_invalidations,
                "gait_ab_ledger_invalidations": self.ledger.cache_invalidations,
            },
        }

    def verify_and_export_ledger(self, export_path: str | Path | None = None) -> dict[str, Any]:
        """Verify SHA-256 ledger integrity and optionally write atomic JSON export."""
        verif = self.ledger.verify_chain()
        summary = self.ledger.summarize_for_config(self.registry.current_snapshot().config_hash)
        export_receipt = None
        if export_path is not None:
            export_receipt = asdict(self.ledger.export_atomic_json(export_path))
        return {
            "verification": asdict(verif),
            "summary": summary,
            "export_receipt": export_receipt,
        }

    def evaluate_guard_bench(self, bench_payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run offline guardrail benchmark evaluation over sliced replay logs."""
        bench_id = str(bench_payload.get("bench_id", "guard_bench"))
        parsed_slices: list[tuple[str, list[Any]]] = []
        for s_item in bench_payload.get("slices", []):
            sid = str(s_item["slice_id"])
            recs = [self.guard_eval.parse_record(r) for r in s_item.get("records", [])]
            parsed_slices.append((sid, recs))
        summary = self.guard_eval.evaluate_benchmark(bench_id=bench_id, slices=parsed_slices)
        return asdict(summary)
