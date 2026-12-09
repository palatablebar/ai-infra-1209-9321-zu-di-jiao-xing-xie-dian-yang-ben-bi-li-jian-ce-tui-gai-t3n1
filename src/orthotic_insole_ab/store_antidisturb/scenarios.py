"""Deterministic replay scenario bundles for store anti-disturbance verification.

Three narrative scenarios map one-to-one to the acceptance clauses:

* ``spike_localized``      — one store probe emits a consecutive stomp-pressure run;
                              only that clinic's reading weight may be reduced.
* ``zero_variance_empty_arm`` — consecutive zero-remake arm yields exact zero variance;
                              metrics must converge stably and replay byte-for-byte.
* ``slow_drift_foam_collapse`` — a slow remake uptick precedes foam collapse; strict
                              filtering must be shown to miss it and the boundary adjudicated.

All randomness comes from the seeded LCG in :mod:`robust`; no wall clock or random
module is used, so regenerating the bundle with the same seed yields identical bytes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from orthotic_insole_ab.store_antidisturb.robust import lcg_values

GENERATOR_VERSION = "store_antidisturb_scenarios_v1"
DEFAULT_SEED = 20261208
BASE_TIME = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc)

ARCHES = ["flat_pes_planus", "overpronated_medial", "neutral_arch", "high_cavus"]


def _iso_offset(minutes: int) -> str:
    return (BASE_TIME + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _base_session(
    *,
    session_id: str,
    patient_key: str,
    clinic_id: str,
    index: int,
    u1: float,
    u2: float,
    u3: float,
    heel: float,
    meta: float | None = None,
    pron: float | None = None,
    drop: float | None = None,
    logits: list[float] | None = None,
    remake: int = 0,
    blister: int = 0,
    gain: float | None = None,
    foam_index: float | None = None,
    observed_minute: int | None = None,
) -> dict[str, Any]:
    arch = ARCHES[index % len(ARCHES)]
    sess: dict[str, Any] = {
        "session_id": session_id,
        "patient_key": patient_key,
        "clinic_id": clinic_id,
        "foot_arch_type": arch,
        "pronation_deg": round(pron if pron is not None else 6.4 + (u3 - 0.5) * 6.2, 2),
        "heel_peak_kpa": round(heel, 1),
        "metatarsal_peak_kpa": round(meta if meta is not None else 188.0 + (u2 - 0.5) * 72.0, 1),
        "navicular_drop_mm": round(drop if drop is not None else 7.2 + (u1 - 0.5) * 4.8, 2),
        "daily_steps": 7000 + int(u2 * 4000),
        "risk_logits": logits
        if logits is not None
        else [
            round(2.6 + (u1 - 0.5) * 1.2, 2),
            round(0.4 + (u2 - 0.5) * 0.8, 2),
            round(-1.5 + (u3 - 0.5) * 0.8, 2),
            round(-2.3 + (u1 - 0.5) * 0.8, 2),
        ],
        "propensity": 0.3 + 0.2 * (index % 2),
        "comfort_fit_accepted": 1 if (index % 3) else 0,
        "biomech_alignment_gain": round(gain if gain is not None else 0.1 + u3 * 0.2, 4),
        "blister_reported": int(blister),
        "remake_requested": int(remake),
    }
    if foam_index is not None:
        sess["foam_compression_index"] = round(foam_index, 4)
    if observed_minute is not None:
        sess["observed_at_utc"] = _iso_offset(observed_minute)
    return sess


@dataclass(frozen=True)
class ScenarioBundle:
    seed: int
    generator_version: str
    scenarios: dict[str, dict[str, Any]] = field(default_factory=dict)
    truth: dict[str, dict[str, Any]] = field(default_factory=dict)

    def batch(self, scenario_id: str) -> dict[str, Any]:
        return self.scenarios[scenario_id]


def _spike_localized(seed: int, clinics_cfg: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    target = clinics_cfg["spike_target"]
    controls = list(clinics_cfg["spike_controls"])
    sessions: list[dict[str, Any]] = []

    # Target store: 48 ordered readings, one confirmed consecutive stomp-spike run.
    target_n = 48
    us = lcg_values(target_n * 3, seed + 101)
    spike_start, spike_end = 20, 25  # inclusive, clinic-subsequence indices
    spike_heels = [486.0, 522.5, 590.0, 642.0, 575.5, 505.0]
    spike_ids: list[str] = []
    for i in range(target_n):
        u1, u2, u3 = us[3 * i], us[3 * i + 1], us[3 * i + 2]
        if spike_start <= i <= spike_end:
            pos = i - spike_start
            heel = spike_heels[pos]
            sid = f"SP-{target.split('-')[-1]}-T{i:03d}"
            spike_ids.append(sid)
            # Spike readings keep otherwise-normal outcomes: this is a probe disturbance,
            # not a real blister/remake surge.
            sessions.append(
                _base_session(
                    session_id=sid,
                    patient_key=f"PT-SP-T-{i:05d}",
                    clinic_id=target,
                    index=i,
                    u1=u1,
                    u2=u2,
                    u3=u3,
                    heel=heel,
                    observed_minute=i * 7,
                )
            )
        else:
            heel = 215.0 + (u1 - 0.5) * 36.0
            sessions.append(
                _base_session(
                    session_id=f"SP-{target.split('-')[-1]}-T{i:03d}",
                    patient_key=f"PT-SP-T-{i:05d}",
                    clinic_id=target,
                    index=i,
                    u1=u1,
                    u2=u2,
                    u3=u3,
                    heel=heel,
                    observed_minute=i * 7,
                )
            )

    # Control stores: clean normal readings, 24 sessions each.
    for c_idx, clinic in enumerate(controls):
        cus = lcg_values(24 * 3, seed + 200 + c_idx)
        for i in range(24):
            u1, u2, u3 = cus[3 * i], cus[3 * i + 1], cus[3 * i + 2]
            heel = 212.0 + (u1 - 0.5) * 34.0
            sessions.append(
                _base_session(
                    session_id=f"SP-{clinic.split('-')[-1]}-C{c_idx}-{i:03d}",
                    patient_key=f"PT-SP-C{c_idx}-{i:05d}",
                    clinic_id=clinic,
                    index=i + c_idx * 5,
                    u1=u1,
                    u2=u2,
                    u3=u3,
                    heel=heel,
                    observed_minute=(target_n + i) * 7,
                )
            )

    batch = {
        "batch_id": "store_batch_spike_localized_20261208",
        "requested_at_utc": "2026-12-08T10:00:00Z",
        "scenario_id": "spike_localized",
        "sessions": sessions,
    }
    truth = {
        "scenario_id": "spike_localized",
        "target_clinic_id": target,
        "control_clinic_ids": controls,
        "target_session_count": target_n,
        "spike_run_start": spike_start,
        "spike_run_end": spike_end,
        "spike_indices": list(range(spike_start, spike_end + 1)),
        "spike_session_ids": spike_ids,
        "expected_target_clinic_weight": clinics_cfg["disturbed_clinic_weight"],
        "expected_control_clinic_weight": clinics_cfg["clean_clinic_weight"],
    }
    return batch, truth


def _zero_variance(seed: int, clinic_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    n = 72
    us = lcg_values(n * 3, seed + 301)
    sessions: list[dict[str, Any]] = []
    for i in range(n):
        u1, u2, u3 = us[3 * i], us[3 * i + 1], us[3 * i + 2]
        window = i // 12 + 1
        sessions.append(
            _base_session(
                session_id=f"ZV-W{window}-{i % 12:02d}",
                patient_key=f"PT-ZV-{i:05d}",
                clinic_id=clinic_id,
                index=i,
                u1=u1,
                u2=u2,
                u3=u3,
                heel=216.0 + (u1 - 0.5) * 30.0,
                remake=0,
                blister=0,
                gain=0.16 + u3 * 0.12,
                observed_minute=i * 10,
            )
        )
    batch = {
        "batch_id": "store_batch_zero_remake_empty_arm_20261208",
        "requested_at_utc": "2026-12-08T08:00:00Z",
        "scenario_id": "zero_variance_empty_arm",
        "sessions": sessions,
    }
    truth = {
        "scenario_id": "zero_variance_empty_arm",
        "scope_id": f"remake_zero_arm:{clinic_id}",
        "clinic_id": clinic_id,
        "session_count": n,
        "all_remake_zero": True,
        "checkpoint_sizes": [12, 24, 36, 48, 60, 72],
        "expected_status": "ZERO_VARIANCE",
    }
    return batch, truth


def _slow_drift(seed: int, clinics_cfg: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    target = clinics_cfg["drift_target"]
    controls = list(clinics_cfg["drift_controls"])
    n = 84
    onset = 36
    collapse = 66
    # Deterministic slow-rising remake event schedule (sparse -> clustered) before collapse.
    drift_event_indices = [40, 45, 49, 52, 55, 57, 59, 61, 63, 64]
    collapse_event_indices = list(range(collapse, n))  # 66..83 sustained remake surge
    event_set = set(drift_event_indices) | set(collapse_event_indices)
    blister_set = {59, 61, 63, 64} | set(range(collapse + 2, n))

    us = lcg_values(n * 3, seed + 401)
    sessions: list[dict[str, Any]] = []
    for i in range(n):
        u1, u2, u3 = us[3 * i], us[3 * i + 1], us[3 * i + 2]
        if i < onset:
            heel = 212.0 + (u1 - 0.5) * 14.0
            foam = 0.10 + u2 * 0.03
            logits = [
                round(2.7 + (u1 - 0.5) * 0.8, 2),
                round(0.4 + (u2 - 0.5) * 0.5, 2),
                round(-1.6 + (u3 - 0.5) * 0.5, 2),
                round(-2.4 + (u1 - 0.5) * 0.5, 2),
            ]
        elif i < collapse:
            progress = (i - onset) / float(collapse - 1 - onset)  # 0..1 across 36..65
            heel = 214.0 + progress * 54.0 + (u1 - 0.5) * 12.0
            foam = 0.12 + progress * 0.30 + (u2 - 0.5) * 0.04
            if i in event_set:
                # Early degradation signatures: mildly elevated risk logits and pressure,
                # exactly the weak slow signal an over-strict gate censors.
                heel += 12.0
                logits = [-0.6 + (u1 - 0.5) * 0.3, 0.2 + (u2 - 0.5) * 0.2, 1.7 + (u3 - 0.5) * 0.3, 2.1 + (u1 - 0.5) * 0.3]
            else:
                logits = [
                    round(2.2 + (u1 - 0.5) * 1.0, 2),
                    round(0.5 + (u2 - 0.5) * 0.6, 2),
                    round(-1.2 + (u3 - 0.5) * 0.7, 2),
                    round(-1.9 + (u1 - 0.5) * 0.7, 2),
                ]
        else:
            progress = (i - collapse) / float(n - 1 - collapse)
            heel = 300.0 + progress * 60.0 + (u1 - 0.5) * 20.0
            foam = 0.55 + progress * 0.40 + (u2 - 0.5) * 0.04
            logits = [-2.0 + (u1 - 0.5) * 0.3, 0.1 + (u2 - 0.5) * 0.2, 2.6 + (u3 - 0.5) * 0.3, 3.0 + (u1 - 0.5) * 0.3]

        sessions.append(
            _base_session(
                session_id=f"FM-T{i:03d}",
                patient_key=f"PT-FM-T-{i:05d}",
                clinic_id=target,
                index=i,
                u1=u1,
                u2=u2,
                u3=u3,
                heel=heel,
                logits=logits,
                remake=1 if i in event_set else 0,
                blister=1 if i in blister_set else 0,
                gain=round(0.12 - min(0.1, i / n * 0.1) + u3 * 0.05, 4),
                foam_index=foam,
                observed_minute=i * 10,
            )
        )

    for c_idx, clinic in enumerate(controls):
        cus = lcg_values(24 * 3, seed + 500 + c_idx)
        for i in range(24):
            u1, u2, u3 = cus[3 * i], cus[3 * i + 1], cus[3 * i + 2]
            sessions.append(
                _base_session(
                    session_id=f"FM-{clinic.split('-')[-1]}-C{c_idx}-{i:03d}",
                    patient_key=f"PT-FM-C{c_idx}-{i:05d}",
                    clinic_id=clinic,
                    index=i + c_idx * 7,
                    u1=u1,
                    u2=u2,
                    u3=u3,
                    heel=214.0 + (u1 - 0.5) * 30.0,
                    foam_index=0.11 + u2 * 0.03,
                    observed_minute=(n + i) * 10,
                )
            )

    batch = {
        "batch_id": "store_batch_slow_drift_foam_collapse_20261208",
        "requested_at_utc": "2026-12-08T12:00:00Z",
        "scenario_id": "slow_drift_foam_collapse",
        "sessions": sessions,
    }
    truth = {
        "scenario_id": "slow_drift_foam_collapse",
        "target_clinic_id": target,
        "control_clinic_ids": controls,
        "target_session_count": n,
        "drift_onset_index": onset,
        "collapse_index": collapse,
        "calibration_window": onset,
        "drift_event_indices": drift_event_indices,
        "collapse_event_indices": collapse_event_indices,
        "expected_balanced_alarm_at": 49,
        "max_allowed_delay": 20,
    }
    return batch, truth


def build_scenario_bundle(seed: int = DEFAULT_SEED, policy: dict[str, Any] | None = None) -> ScenarioBundle:
    """Build the complete deterministic scenario bundle."""
    cfg = {
        "spike_target": "CLINIC-SP-01",
        "spike_controls": ["CLINIC-OK-02", "CLINIC-OK-03", "CLINIC-OK-04"],
        "zero_variance": "CLINIC-ZV-05",
        "drift_target": "CLINIC-FM-06",
        "drift_controls": ["CLINIC-CT-07", "CLINIC-CT-08"],
        "disturbed_clinic_weight": 0.25,
        "clean_clinic_weight": 1.0,
    }
    if policy:
        cfg.update(policy.get("scenario_clinics", {}))
        cfg["disturbed_clinic_weight"] = float(policy.get("disturbed_clinic_weight", cfg["disturbed_clinic_weight"]))
        cfg["clean_clinic_weight"] = float(policy.get("clean_clinic_weight", cfg["clean_clinic_weight"]))

    spike_batch, spike_truth = _spike_localized(seed, cfg)
    zv_batch, zv_truth = _zero_variance(seed, cfg["zero_variance"])
    drift_batch, drift_truth = _slow_drift(seed, cfg)

    return ScenarioBundle(
        seed=seed,
        generator_version=GENERATOR_VERSION,
        scenarios={
            "spike_localized": spike_batch,
            "zero_variance_empty_arm": zv_batch,
            "slow_drift_foam_collapse": drift_batch,
        },
        truth={
            "spike_localized": spike_truth,
            "zero_variance_empty_arm": zv_truth,
            "slow_drift_foam_collapse": drift_truth,
        },
    )


def build_peak_batch(n_sessions: int = 4000, seed: int = DEFAULT_SEED) -> dict[str, Any]:
    """Deterministic healthy peak-load batch for throughput/latency/memory benchmarking."""
    clinics = ["CLINIC-SH-01", "CLINIC-BJ-02", "CLINIC-GZ-03", "CLINIC-CD-04", "CLINIC-WH-05"]
    us = lcg_values(n_sessions * 4, seed + 901)
    sessions: list[dict[str, Any]] = []
    for i in range(n_sessions):
        u1, u2, u3, u4 = us[4 * i], us[4 * i + 1], us[4 * i + 2], us[4 * i + 3]
        sessions.append(
            _base_session(
                session_id=f"PK-{seed}-{i:06d}",
                patient_key=f"PT-PK-{i:06d}",
                clinic_id=clinics[i % len(clinics)],
                index=i,
                u1=u1,
                u2=u2,
                u3=u3,
                heel=215.0 + (u1 - 0.5) * 42.0,
                meta=188.0 + (u2 - 0.5) * 36.0,
                pron=6.4 + (u3 - 0.5) * 3.1,
                drop=7.2 + (u4 - 0.5) * 2.4,
                gain=0.12 + u3 * 0.18,
            )
        )
    return {
        "batch_id": f"peak_throughput_{n_sessions}",
        "requested_at_utc": "2026-12-09T09:00:00Z",
        "scenario_id": "peak_throughput",
        "sessions": sessions,
    }
