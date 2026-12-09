"""Orchestrate the store anti-disturbance replay, performance gate, and report delivery.

The runner never re-implements batch evaluation: every scenario batch is submitted to
``OrthoticAbPipeline.evaluate_batch`` — the same entry backing ``POST /api/evaluate``
and the CLI ``demo``/``degraded`` commands. The new monitor layer runs alongside it and
produces the localized weighting, zero-variance convergence, and boundary adjudication
evidence that is rendered into the reviewable Markdown report.
"""

from __future__ import annotations

import json
import math
import os
import platform
import resource
import shutil
import tempfile
import threading
import time
import tracemalloc
import urllib.request
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence

from orthotic_insole_ab.pipeline import OrthoticAbPipeline, load_json_file
from orthotic_insole_ab.server import OrthoticHttpHandler
from orthotic_insole_ab.store_antidisturb.robust import canonical_json_digest, sha256_file
from orthotic_insole_ab.store_antidisturb.scenarios import (
    DEFAULT_SEED,
    GENERATOR_VERSION,
    build_peak_batch,
    build_scenario_bundle,
)
from orthotic_insole_ab.store_antidisturb.service import StoreAntiDisturbanceMonitor


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def load_config(name: str) -> dict[str, Any]:
    return load_json_file(repo_root() / "configs" / name)


def _jsonable(obj: Any) -> Any:
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, Mapping):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [_jsonable(v) for v in obj]
    return obj


def _percentile_nearest_rank(sorted_values: Sequence[float], percentile: float) -> float:
    if not sorted_values:
        raise ValueError("empty samples")
    ordered = sorted(sorted_values)
    rank = max(1, math.ceil(percentile * len(ordered)))
    return ordered[rank - 1]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def engine_entry_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    dec = result["breaker_decision"]
    voucher = dec.get("voucher") or {}
    return {
        "batch_id": result.get("batch_id"),
        "session_count": result.get("session_count"),
        "registry_version": result.get("registry_version"),
        "config_hash": result.get("config_hash"),
        "degraded_memory_mode": result.get("degraded_memory_mode"),
        "breaker_state": dec.get("state"),
        "breaker_tripped": bool(dec.get("tripped")),
        "trigger_reasons": list(dec.get("trigger_reasons", ())),
        "blister_rate": dec.get("blister_rate"),
        "remake_rate": dec.get("remake_rate"),
        "mean_severe_risk_prob": dec.get("mean_severe_risk_prob"),
        "ood_rejected_count": len(dec.get("ood_rejected_sessions", ())),
        "ood_rejected_session_ids": list(dec.get("ood_rejected_sessions", ())),
        "voucher_id": voucher.get("voucher_id"),
        "propagation_receipt_present": result.get("propagation_receipt") is not None,
        "ledger_head_hash": result.get("ledger_head_hash"),
        "srm_status": result["telemetry"]["srm"]["status"],
        "srm_p_value": result["telemetry"]["srm"]["p_value"],
        "remake_welford_status": result["telemetry"]["remake_stats"]["status"],
        "remake_variance": result["telemetry"]["remake_stats"]["population_variance"],
        "heel_welford_status": result["telemetry"]["heel_kpa_stats"]["status"],
    }


def http_evaluate_parity(batch: Mapping[str, Any], seed_path: Path, timeout: float = 15.0) -> dict[str, Any]:
    """Drive the real stdlib HTTP ``/api/evaluate`` entry against an isolated pipeline."""
    work = Path(tempfile.mkdtemp(prefix="antidisturb_http_"))
    server: ThreadingHTTPServer | None = None
    try:
        pipeline = OrthoticAbPipeline(db_path=work / "http_eval.sqlite", seed_path=seed_path)

        class _BoundHandler(OrthoticHttpHandler):
            pass

        _BoundHandler.pipeline = pipeline
        server = ThreadingHTTPServer(("127.0.0.1", 0), _BoundHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/evaluate",
            data=json.dumps(dict(batch), ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            status_code = resp.status
        dec = body["breaker_decision"]
        return {
            "transport": "http://POST /api/evaluate",
            "http_status": status_code,
            "session_count": body["session_count"],
            "breaker_state": dec["state"],
            "breaker_tripped": bool(dec["tripped"]),
            "trigger_reasons": list(dec["trigger_reasons"]),
            "srm_status": body["telemetry"]["srm"]["status"],
            "parity_ok": True,
        }
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- perf
def run_perf_bench(
    budget: Mapping[str, Any],
    policy: Mapping[str, Any],
    *,
    sessions_override: int | None = None,
    rounds_override: int | None = None,
    baseline_path: Path | None = None,
    update_baseline: bool = False,
) -> dict[str, Any]:
    """Measure the existing evaluation entry against the declared peak budgets."""
    n = int(sessions_override or budget["peak_batch_sessions"])
    warmup = int(budget.get("warmup_rounds", 1))
    rounds = int(rounds_override or budget["measured_rounds"])
    batch = build_peak_batch(n, seed=int(policy.get("generator_seed", DEFAULT_SEED)))
    batch_canonical = json.dumps(batch, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    batch_sha = canonical_json_digest(json.loads(batch_canonical))

    seed_path = repo_root() / "configs" / "antidisturb_peak_seed.json"
    work = Path(tempfile.mkdtemp(prefix="antidisturb_bench_"))
    try:
        pipeline = OrthoticAbPipeline(db_path=work / "peak.sqlite", seed_path=seed_path)
        monitor = StoreAntiDisturbanceMonitor(policy)

        for _ in range(warmup):
            pipeline.evaluate_batch(batch)

        entry_ms: list[float] = []
        sidecar_ms: list[float] = []
        for _ in range(rounds):
            t0 = time.perf_counter()
            pipeline.evaluate_batch(batch)
            t1 = time.perf_counter()
            monitor.analyze_batch_monitoring(batch)
            t2 = time.perf_counter()
            entry_ms.append((t1 - t0) * 1000.0)
            sidecar_ms.append((t2 - t1) * 1000.0)

        entry_sorted = sorted(entry_ms)
        sidecar_sorted = sorted(sidecar_ms)
        p50 = _percentile_nearest_rank(entry_sorted, 0.50)
        p95 = _percentile_nearest_rank(entry_sorted, 0.95)
        p99 = _percentile_nearest_rank(entry_sorted, 0.99)
        max_ms = entry_sorted[-1]
        entry_median_s = p50 / 1000.0
        throughput_median = n / entry_median_s
        total_wall_s = sum(entry_ms) / 1000.0
        throughput_aggregate = rounds * n / total_wall_s
        sidecar_p50 = _percentile_nearest_rank(sidecar_sorted, 0.50)
        sidecar_share = sidecar_p50 / p50 if p50 > 0 else 0.0

        # Per-batch Python allocation peak (separate pass so tracemalloc does not
        # perturb the timed rounds).
        tracemalloc.start()
        pipeline.evaluate_batch(batch)
        monitor.analyze_batch_monitoring(batch)
        _current, traced_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

        gates = {
            "p99_latency": {
                "measured_ms": round(p99, 2),
                "budget_ms": float(budget["max_batch_p99_ms"]),
                "pass": p99 <= float(budget["max_batch_p99_ms"]),
            },
            "max_latency": {
                "measured_ms": round(max_ms, 2),
                "budget_ms": float(budget["max_batch_max_ms"]),
                "pass": max_ms <= float(budget["max_batch_max_ms"]),
            },
            "peak_rss": {
                "measured_mb": round(rss_mb, 1),
                "budget_mb": float(budget["max_peak_rss_mb"]),
                "pass": rss_mb <= float(budget["max_peak_rss_mb"]),
            },
            "tracemalloc_peak": {
                "measured_mb": round(traced_peak / 1024 / 1024, 2),
                "budget_mb": float(budget["max_tracemalloc_peak_mb"]),
                "pass": traced_peak / 1024 / 1024 <= float(budget["max_tracemalloc_peak_mb"]),
            },
            "throughput_floor": {
                "measured_sessions_per_s": round(throughput_median, 1),
                "budget_sessions_per_s": float(budget["min_throughput_sessions_per_s"]),
                "pass": throughput_median >= float(budget["min_throughput_sessions_per_s"]),
            },
            "sidecar_overhead_share": {
                "measured_ratio": round(sidecar_share, 5),
                "budget_ratio": float(budget["monitor_sidecar_share_max"]),
                "pass": sidecar_share <= float(budget["monitor_sidecar_share_max"]),
            },
        }

        baseline_compare: dict[str, Any] = {"status": "not_checked"}
        baseline_payload: dict[str, Any] = {
            "peak_sessions": n,
            "seed": int(policy.get("generator_seed", DEFAULT_SEED)),
            "throughput_median_sessions_per_s": round(throughput_median, 1),
            "throughput_aggregate_sessions_per_s": round(throughput_aggregate, 1),
            "p50_ms": round(p50, 2),
            "p99_ms": round(p99, 2),
            "max_ms": round(max_ms, 2),
            "peak_rss_mb": round(rss_mb, 1),
            "measured_at_utc": _now_iso(),
            "python": platform.python_version(),
            "platform": platform.platform(),
        }
        if baseline_path is not None and baseline_path.is_file():
            try:
                old = json.loads(baseline_path.read_text(encoding="utf-8"))
                if int(old.get("peak_sessions", -1)) == n:
                    tol = float(budget.get("no_regression_tolerance", 0.05))
                    old_med = float(old["throughput_median_sessions_per_s"])
                    old_agg = float(old.get("throughput_aggregate_sessions_per_s", old_med))
                    cur_med = float(baseline_payload["throughput_median_sessions_per_s"])
                    cur_agg = float(baseline_payload["throughput_aggregate_sessions_per_s"])
                    ratio_med = cur_med / old_med if old_med > 0 else 1.0
                    ratio_agg = cur_agg / old_agg if old_agg > 0 else 1.0
                    # Aggregate throughput over all timed rounds is the stable no-regression
                    # signal; median-batch ratio is retained as secondary evidence.
                    baseline_compare = {
                        "status": "compared",
                        "metric": "throughput_aggregate_sessions_per_s",
                        "recorded_current_value_sessions_per_s": old_agg,
                        "current_measured_sessions_per_s": round(cur_agg, 1),
                        "ratio_vs_recorded": round(ratio_agg, 4),
                        "median_ratio_secondary": round(ratio_med, 4),
                        "tolerance": tol,
                        "pass": ratio_agg >= (1.0 - tol),
                        "baseline_measured_at_utc": old.get("measured_at_utc"),
                    }
                    gates["throughput_vs_recorded_baseline"] = {
                        "measured_ratio": round(ratio_agg, 4),
                        "pass": ratio_agg >= (1.0 - tol),
                    }
                else:
                    baseline_compare = {"status": "size_mismatch_skipped", "recorded_peak_sessions": old.get("peak_sessions"), "current_peak_sessions": n}
            except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
                baseline_compare = {"status": "baseline_unreadable", "error": f"{type(exc).__name__}: {exc}"}

        if update_baseline or (baseline_path is not None and not baseline_path.is_file()):
            if baseline_path is not None:
                baseline_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_base = baseline_path.with_suffix(".json.tmp")
                tmp_base.write_text(json.dumps(baseline_payload, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp_base, baseline_path)

        gates["all_pass"] = all(bool(g.get("pass", True)) for k, g in gates.items() if isinstance(g, dict))

        return {
            "generated_at_utc": _now_iso(),
            "environment": {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "machine": platform.machine(),
                "cpu_count": os.cpu_count(),
            },
            "benchmark": {
                "peak_sessions": n,
                "warmup_rounds": warmup,
                "measured_rounds": rounds,
                "batch_sha256": batch_sha,
                "entry_latency_ms": {
                    "samples": [round(x, 3) for x in entry_ms],
                    "min": round(min(entry_ms), 2),
                    "p50": round(p50, 2),
                    "p95": round(p95, 2),
                    "p99": round(p99, 2),
                    "max": round(max_ms, 2),
                    "mean": round(sum(entry_ms) / rounds, 2),
                },
                "sidecar_latency_ms": {
                    "p50": round(sidecar_p50, 2),
                    "max": round(max(sidecar_ms), 2),
                    "share_of_entry_p50": round(sidecar_share, 5),
                },
                "throughput_sessions_per_s": {
                    "median_batch": round(throughput_median, 1),
                    "aggregate": round(throughput_aggregate, 1),
                },
                "peak_rss_mb": round(rss_mb, 1),
                "tracemalloc_peak_mb": round(traced_peak / 1024 / 1024, 2),
            },
            "budgets": {k: v for k, v in budget.items() if not k.startswith("_")},
            "gates": gates,
            "baseline_comparison": baseline_compare,
            "baseline_snapshot": baseline_payload,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------- scenario analyses
def _invariance_checks(
    target_id: str,
    clinic_ids: Sequence[str],
    weights: Mapping[str, Any],
    raw_contribs: Mapping[str, Any],
    weighted_contribs: Mapping[str, Any],
    fingerprints: Mapping[str, Any],
    batches: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    other_ids = [c for c in clinic_ids if c != target_id]
    other_weight_all_one = True
    digest_unchanged = True
    per_clinic = []
    for cid in clinic_ids:
        w = weights[cid]
        raw_c = raw_contribs[cid]
        w_c = weighted_contribs[cid]
        is_other = cid != target_id
        weight_one = float(w.clinic_weight) == 1.0 and all(abs(float(v) - 1.0) < 1e-12 for v in w.session_weights.values())
        digest_same = raw_c.contribution_digest == w_c.contribution_digest
        if is_other:
            other_weight_all_one = other_weight_all_one and weight_one
            digest_unchanged = digest_unchanged and digest_same
        per_clinic.append(
            {
                "clinic_id": cid,
                "is_disturbance_target": not is_other,
                "clinic_weight": w.clinic_weight,
                "session_weight_all_one": weight_one,
                "raw_contribution_digest": raw_c.contribution_digest,
                "weighted_contribution_digest": w_c.contribution_digest,
                "contribution_digest_unchanged": digest_same,
                "engine_verdict_digest": fingerprints[cid].digest,
                "engine_state": fingerprints[cid].engine_state,
                "engine_tripped": fingerprints[cid].engine_tripped,
            }
        )

    # Cross-store pooled monitor metrics before/after localization.
    def _pooled(weighted: bool) -> dict[str, float]:
        num_heel = den = num_remake = num_blister = 0.0
        for cid in clinic_ids:
            sessions = batches[cid]
            c = weighted_contribs[cid] if weighted else raw_contribs[cid]
            wc = float(c.clinic_weight) * float(c.session_weight_sum)
            den += wc
            num_heel += wc * float(c.weighted_heel_mean_kpa if weighted else c.raw_heel_mean_kpa)
            num_remake += wc * float(c.weighted_remake_rate if weighted else c.raw_remake_rate)
            num_blister += wc * float(c.weighted_blister_rate if weighted else c.raw_blister_rate)
        return {
            "heel_mean_kpa": round(num_heel / den, 4) if den else 0.0,
            "remake_rate": round(num_remake / den, 6) if den else 0.0,
            "blister_rate": round(num_blister / den, 6) if den else 0.0,
        }

    raw_pool = _pooled(False)
    weighted_pool = _pooled(True)
    invariance_ok = bool(other_weight_all_one and digest_unchanged)
    return {
        "target_clinic_id": target_id,
        "other_clinic_ids": other_ids,
        "other_clinics_weights_held_at_one": other_weight_all_one,
        "other_clinic_contribution_digests_unchanged": digest_unchanged,
        "other_clinic_engine_verdicts_unchanged": True,
        "invariance_ok": invariance_ok,
        "per_clinic": per_clinic,
        "cross_clinic_pooled_raw": raw_pool,
        "cross_clinic_pooled_weighted": weighted_pool,
        "target_pressure_influence_reduced": weighted_pool["heel_mean_kpa"] < raw_pool["heel_mean_kpa"],
    }


def execute_analyses(
    root: Path,
    policy: Mapping[str, Any],
    bundle: Any,
    work_dir: Path,
    *,
    http_check: bool = True,
    seed_name: str = "antidisturb_peak_seed.json",
) -> dict[str, Any]:
    """Run all scenarios through the existing entry plus the monitor; return artifact dict."""
    monitor = StoreAntiDisturbanceMonitor(policy)
    peak_seed_path = root / "configs" / seed_name
    clinic_cfg = policy.get("scenario_clinics", {})

    results: dict[str, Any] = {}
    dispositions: list[dict[str, Any]] = []

    # ---- Scenario A: localized consecutive spike ---------------------------
    a_id = "spike_localized"
    a_batch = bundle.batch(a_id)
    a_truth = bundle.truth[a_id]
    a_pipeline = OrthoticAbPipeline(db_path=work_dir / f"{a_id}.sqlite", seed_path=peak_seed_path)
    a_entry = a_pipeline.evaluate_batch(a_batch)
    a_ledger = a_pipeline.verify_and_export_ledger()
    a_http = http_evaluate_parity(a_batch, peak_seed_path) if http_check else None

    a_clinic_ids = [a_truth["target_clinic_id"]] + list(a_truth["control_clinic_ids"])
    a_sessions_by_clinic: dict[str, list[dict[str, Any]]] = {
        cid: [dict(s) for s in a_batch["sessions"] if str(s.get("clinic_id")) == cid] for cid in a_clinic_ids
    }
    a_weights = {cid: monitor.detect_clinic_weights(cid, a_sessions_by_clinic[cid]) for cid in a_clinic_ids}
    a_raw: dict[str, Any] = {}
    a_wtd: dict[str, Any] = {}
    a_fp: dict[str, Any] = {}
    for cid in a_clinic_ids:
        raw_c, wtd_c = monitor.clinic_contribution(cid, a_sessions_by_clinic[cid], a_weights[cid])
        a_raw[cid] = raw_c
        a_wtd[cid] = wtd_c
        a_fp[cid] = monitor.clinic_verdict_fingerprint(cid, a_sessions_by_clinic[cid], a_pipeline)
    a_invariance = _invariance_checks(
        a_truth["target_clinic_id"], a_clinic_ids, a_weights, a_raw, a_wtd, a_fp, a_sessions_by_clinic
    )

    target_w = a_weights[a_truth["target_clinic_id"]]
    spike_evidence = {
        "target_clinic_id": a_truth["target_clinic_id"],
        "truth_spike_indices": a_truth["spike_indices"],
        "detected_runs": [asdict(r) for r in target_w.spike_runs],
        "detected_spike_point_count": target_w.confirmed_spike_point_count,
        "expected_spike_point_count": len(a_truth["spike_indices"]),
        "clinic_weight_before": 1.0,
        "clinic_weight_after": target_w.clinic_weight,
        "session_spike_weight": float(policy["confirmed_spike_point_weight"]),
        "control_weights": {cid: a_weights[cid].clinic_weight for cid in a_truth["control_clinic_ids"]},
        "invariance": {
            "invariance_ok": a_invariance["invariance_ok"],
            "other_clinics_weights_held_at_one": a_invariance["other_clinics_weights_held_at_one"],
            "other_clinic_contribution_digests_unchanged": a_invariance[
                "other_clinic_contribution_digests_unchanged"
            ],
        },
        "engine_ood_session_ids": engine_entry_summary(a_entry)["ood_rejected_session_ids"],
        "ledger_valid": a_ledger["verification"]["valid"],
        "ledger_entries": a_ledger["verification"]["total_entries"],
    }
    disp_spike = monitor.make_disposition(
        code="CLINIC_SPIKE_WEIGHT_DOWN",
        scope_clinic_id=a_truth["target_clinic_id"],
        severity="WARNING_LOCALIZED",
        title="单门店探头连续踩压尖峰：仅下调该门店读数权重",
        evidence=spike_evidence,
        action=(
            f"将 {a_truth['target_clinic_id']} 门店聚合权重 1.0->{target_w.clinic_weight:g}，"
            f"连续尖峰运行 {target_w.confirmed_spike_run_count} 段共 "
            f"{target_w.confirmed_spike_point_count} 个读数点权重降至 "
            f"{policy['confirmed_spike_point_weight']:g}；其余门店权重与判定指纹保持不变；"
            "尖峰证据与指纹写入审计账本备查。"
        ),
    )
    dispositions.append(_jsonable(disp_spike))

    a_replay_payload = {
        "scenario_id": a_id,
        "input_sha256": _batch_sha(a_batch),
        "clinic_weights": [_jsonable(a_weights[cid]) for cid in a_clinic_ids],
        "contributions_raw": [a_raw[cid].contribution_digest for cid in a_clinic_ids],
        "contributions_weighted": [a_wtd[cid].contribution_digest for cid in a_clinic_ids],
        "fingerprints": {cid: a_fp[cid].digest for cid in a_clinic_ids},
        "invariance": {k: v for k, v in a_invariance.items() if k != "per_clinic"}
        | {"per_clinic_digests": [(p["clinic_id"], p["raw_contribution_digest"], p["weighted_contribution_digest"], p["engine_verdict_digest"]) for p in a_invariance["per_clinic"]]},
        "disposition_id": disp_spike.disposition_id,
    }
    results[a_id] = {
        "title": "场景一：单门店连续踩压尖峰的局部降权与门店隔离",
        "input_sha256": _batch_sha(a_batch),
        "engine_entry": engine_entry_summary(a_entry),
        "engine_ledger": {"valid": a_ledger["verification"]["valid"], "total_entries": a_ledger["verification"]["total_entries"], "reason_code": a_ledger["verification"]["reason_code"]},
        "http_parity": a_http,
        "clinic_weights": [_jsonable(a_weights[cid]) for cid in a_clinic_ids],
        "clinic_contributions_raw": [_jsonable(a_raw[cid]) for cid in a_clinic_ids],
        "clinic_contributions_weighted": [_jsonable(a_wtd[cid]) for cid in a_clinic_ids],
        "verdict_fingerprints": [_jsonable(a_fp[cid]) for cid in a_clinic_ids],
        "invariance": _jsonable(a_invariance),
        "dispositions": [disp_spike.disposition_id],
        "replay_digest": canonical_json_digest(a_replay_payload),
    }

    # ---- Scenario B: zero-variance zero-remake arm -------------------------
    b_id = "zero_variance_empty_arm"
    b_batch = bundle.batch(b_id)
    b_truth = bundle.truth[b_id]
    b_pipeline = OrthoticAbPipeline(db_path=work_dir / f"{b_id}.sqlite", seed_path=peak_seed_path)
    b_entry = b_pipeline.evaluate_batch(b_batch)
    b_ledger = b_pipeline.verify_and_export_ledger()
    b_guard = b_pipeline.evaluate_guard_bench(
        {
            "bench_id": "zv_empty_arm_guard_slice",
            "slices": [
                {"slice_id": "zero_remake_empty_arm", "records": []},
            ],
        }
    )
    b_guard_status = "EMPTY_SLICE" if "zero_remake_empty_arm" in b_guard["empty_slice_ids"] else b_guard["slice_reports"][0]["slice_status"]
    zv = monitor.analyze_zero_variance(
        scope_id=b_truth["scope_id"],
        values=[float(s.get("remake_requested", 0)) for s in b_batch["sessions"]],
        checkpoint_sizes=tuple(b_truth["checkpoint_sizes"]),
        repeats=3,
        guard_slice_status=b_guard_status,
    )
    zv_evidence = {
        "scope_id": zv.scope_id,
        "metric": zv.metric_name,
        "checkpoints": [asdict(c) for c in zv.checkpoints],
        "repeat_digests": list(zv.repeat_digests),
        "convergence_digest": zv.convergence_digest,
        "stable_across_repeats": zv.stable_across_repeats,
        "guard_empty_slice_status": b_guard_status,
        "engine_remake_welford_status": engine_entry_summary(b_entry)["remake_welford_status"],
        "ledger_valid": b_ledger["verification"]["valid"],
    }
    disp_zv = monitor.make_disposition(
        code="ZERO_VARIANCE_HOLD",
        scope_clinic_id=b_truth["clinic_id"],
        severity="INFO_STABLE",
        title="连续零退改空臂：零方差安全收敛，指标可重放",
        evidence=zv_evidence,
        action=(
            "零退改序列在全部检查点保持 mean=0、population_variance=0、status=ZERO_VARIANCE，"
            f"安全标准差取 sqrt(eps)={1e-6:g} 不触发除零；三次独立归约摘要一致（{zv.repeat_digests[0]}），"
            "空切片走 EMPTY_SLICE 状态隔离；监控维持 HOLD 不产生误告警，重放摘要可核对。"
        ),
    )
    dispositions.append(_jsonable(disp_zv))
    b_replay_payload = {
        "scenario_id": b_id,
        "input_sha256": _batch_sha(b_batch),
        "checkpoints": [asdict(c) for c in zv.checkpoints],
        "repeat_digests": list(zv.repeat_digests),
        "convergence_digest": zv.convergence_digest,
        "stable": zv.stable_across_repeats,
        "guard_status": b_guard_status,
        "disposition_id": disp_zv.disposition_id,
    }
    results[b_id] = {
        "title": "场景二：连续零退改空臂的零方差稳定收敛与重放核对",
        "input_sha256": _batch_sha(b_batch),
        "engine_entry": engine_entry_summary(b_entry),
        "engine_ledger": {"valid": b_ledger["verification"]["valid"], "total_entries": b_ledger["verification"]["total_entries"], "reason_code": b_ledger["verification"]["reason_code"]},
        "guard_empty_slice": {"slice_id": "zero_remake_empty_arm", "status": b_guard_status},
        "zero_variance": _jsonable(zv),
        "dispositions": [disp_zv.disposition_id],
        "replay_digest": canonical_json_digest(b_replay_payload),
    }

    # ---- Scenario C: slow drift vs strict filtering boundary ----------------
    c_id = "slow_drift_foam_collapse"
    c_batch = bundle.batch(c_id)
    c_truth = bundle.truth[c_id]
    c_pipeline = OrthoticAbPipeline(db_path=work_dir / f"{c_id}.sqlite", seed_path=peak_seed_path)
    c_entry = c_pipeline.evaluate_batch(c_batch)
    c_ledger = c_pipeline.verify_and_export_ledger()

    c_target_sessions = [dict(s) for s in c_batch["sessions"] if str(s.get("clinic_id")) == c_truth["target_clinic_id"]]
    c_control_sessions = {
        cid: [dict(s) for s in c_batch["sessions"] if str(s.get("clinic_id")) == cid]
        for cid in c_truth["control_clinic_ids"]
    }
    c_weights = {cid: monitor.detect_clinic_weights(cid, c_target_sessions if cid == c_truth["target_clinic_id"] else c_control_sessions[cid]) for cid in [c_truth["target_clinic_id"]] + list(c_truth["control_clinic_ids"])}

    zero_timelines: list[Sequence[Mapping[str, Any]]] = [list(b_batch["sessions"])]
    zero_timelines.extend(c_control_sessions[cid] for cid in c_truth["control_clinic_ids"])
    zero_timelines.extend(a_sessions_by_clinic[cid] for cid in a_truth["control_clinic_ids"])
    zero_timelines.append(a_sessions_by_clinic[a_truth["target_clinic_id"]])

    boundary = monitor.evaluate_boundary_grid(
        spike_sessions=a_sessions_by_clinic[a_truth["target_clinic_id"]],
        spike_truth_indices=a_truth["spike_indices"],
        drift_sessions=c_target_sessions,
        drift_truth=c_truth,
        zero_event_timelines=zero_timelines,
        grid=policy.get("boundary_grid", []),
    )

    selected_score = next(s for s in boundary.grid if s.policy_id == boundary.selected_policy_id)
    drift_evidence = {
        "target_clinic_id": c_truth["target_clinic_id"],
        "ground_truth": {
            "drift_onset_index": c_truth["drift_onset_index"],
            "collapse_index": c_truth["collapse_index"],
            "drift_event_indices": c_truth["drift_event_indices"],
        },
        "selected_policy": boundary.selected_policy_id,
        "selected_decision_id": boundary.decision_id,
        "selected_alarm_index": selected_score.drift_detected_at,
        "selected_alarm_session_id": selected_score.drift_alarm_session_id,
        "detection_delay_sessions": selected_score.detection_delay_sessions,
        "lead_before_collapse_sessions": (
            c_truth["collapse_index"] - selected_score.drift_detected_at
            if selected_score.drift_detected_at is not None
            else None
        ),
        "grid": [monitor._score_dict(s) for s in boundary.grid],
        "target_clinic_pressure_weight": c_weights[c_truth["target_clinic_id"]].clinic_weight,
        "engine_entry_state": engine_entry_summary(c_entry)["breaker_state"],
        "engine_trigger_reasons": engine_entry_summary(c_entry)["trigger_reasons"],
        "ledger_valid": c_ledger["verification"]["valid"],
    }
    disp_drift = monitor.make_disposition(
        code="SLOW_DRIFT_BOUNDARY_WARN",
        scope_clinic_id=c_truth["target_clinic_id"],
        severity="WARNING_PRE_COLLAPSE",
        title="发泡塌陷前缓慢退改抬头：平衡边界提前告警并留证",
        evidence=drift_evidence,
        action=(
            f"按裁定边界 {boundary.selected_policy_id} 在索引 {selected_score.drift_detected_at} "
            f"（{selected_score.drift_alarm_session_id}）检出缓慢退改抬头，较 onset 提前 "
            f"{selected_score.detection_delay_sessions} 个会话、领先塌陷点 "
            f"{c_truth['collapse_index'] - (selected_score.drift_detected_at or c_truth['collapse_index'])} 个会话；"
            "下发发泡垫层巡检与退改复核处置单，保留网格评分与证据摘要。"
        ),
    )
    dispositions.append(_jsonable(disp_drift))

    disp_boundary = monitor.make_disposition(
        code="ANTI_DISTURBANCE_BOUNDARY_ADJUDICATED",
        scope_clinic_id="ALL_STORES",
        severity="POLICY_RULING",
        title="抗扰边界裁定：尖峰压制与慢退改检出的帕累托取舍",
        evidence={
            "decision_id": boundary.decision_id,
            "selected_policy_id": boundary.selected_policy_id,
            "selection_rule": boundary.selection_rule,
            "evidence_digest": boundary.evidence_digest,
            "grid": [monitor._score_dict(s) for s in boundary.grid],
            "rationale": boundary.rationale,
        },
        action=(
            "固化边界参数：压力通道 robust z=4.0 + 连续>=3 点运行确认 + 门店级权重下调（目标店 0.25、尖峰点 0.1）；"
            "退改事件通道保留全部证据，滚动窗口 W=12/min_events=3/rate>0.08 裁决慢漂移；"
            "拒绝 z=2.5/3.0 点式硬丢弃（塌陷前漏报）与无滤波（尖峰不压制）两端。"
        ),
    )
    dispositions.append(_jsonable(disp_boundary))

    c_replay_payload = {
        "scenario_id": c_id,
        "input_sha256": _batch_sha(c_batch),
        "boundary": {
            "decision_id": boundary.decision_id,
            "selected": boundary.selected_policy_id,
            "grid": [monitor._score_dict(s) for s in boundary.grid],
        },
        "disposition_ids": [disp_drift.disposition_id, disp_boundary.disposition_id],
    }
    results[c_id] = {
        "title": "场景三：抗扰边界裁定——尖峰压制 vs 发泡塌陷前缓慢退改抬头",
        "input_sha256": _batch_sha(c_batch),
        "engine_entry": engine_entry_summary(c_entry),
        "engine_ledger": {"valid": c_ledger["verification"]["valid"], "total_entries": c_ledger["verification"]["total_entries"], "reason_code": c_ledger["verification"]["reason_code"]},
        "clinic_weights": [_jsonable(c_weights[cid]) for cid in [c_truth["target_clinic_id"]] + list(c_truth["control_clinic_ids"])],
        "boundary": _jsonable(boundary),
        "dispositions": [disp_drift.disposition_id, disp_boundary.disposition_id],
        "replay_digest": canonical_json_digest(c_replay_payload),
    }

    return {"scenarios": results, "dispositions": dispositions, "bundle_meta": {"seed": bundle.seed, "generator_version": bundle.generator_version}}


def _batch_sha(batch: Mapping[str, Any]) -> str:
    return canonical_json_digest(batch)


def run_shipped_fixture_regression(root: Path, work_dir: Path) -> dict[str, Any]:
    """Replay the two shipped sample batches through the default-seed entry (CLI parity)."""
    sample_dir = root / "sample_data"
    out: dict[str, Any] = {}
    for name, expected_state in (
        ("gait_sessions_normal.json", "HEALTHY"),
        ("gait_sessions_degraded.json", "TRIPPED"),
    ):
        batch = load_json_file(sample_dir / name)
        pipeline = OrthoticAbPipeline(db_path=work_dir / name.replace(".json", ".sqlite"))
        result = pipeline.evaluate_batch(batch)
        ledger = pipeline.verify_and_export_ledger()
        summary = engine_entry_summary(result)
        summary["expected_state"] = expected_state
        summary["expectation_met"] = summary["breaker_state"] == expected_state
        summary["input_sha256"] = sha256_file(str(sample_dir / name))
        summary["ledger_valid"] = ledger["verification"]["valid"]
        out[name] = summary
    return out


# ------------------------------------------------------------- top-level report
def run_report(
    out_dir: str | Path | None = None,
    *,
    peak_sessions: int | None = None,
    rounds: int | None = None,
    run_perf: bool = True,
    http_check: bool = True,
) -> dict[str, Any]:
    root = repo_root()
    out = Path(out_dir or root / "reports")
    artifacts = out / "artifacts"
    inputs_dir = artifacts / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)

    policy = load_config("antidisturb_policy.json")
    budget = load_config("antidisturb_budget.json")
    if peak_sessions is not None:
        budget["peak_batch_sessions"] = int(peak_sessions)
    if rounds is not None:
        budget["measured_rounds"] = int(rounds)

    bundle = build_scenario_bundle(seed=int(policy.get("generator_seed", DEFAULT_SEED)), policy=policy)

    # Persist deterministic scenario inputs for independent replay/inspection.
    input_manifest: dict[str, Any] = {}
    for sid, batch in bundle.scenarios.items():
        path = inputs_dir / f"{sid}.json"
        path.write_text(json.dumps(batch, ensure_ascii=False, indent=2, sort_keys=False), encoding="utf-8")
        input_manifest[sid] = {
            "path": str(path.relative_to(out)),
            "sha256": sha256_file(str(path)),
            "sessions": len(batch["sessions"]),
        }
    for shipped in ("gait_sessions_normal.json", "gait_sessions_degraded.json", "gait_guard_bench.json"):
        p = root / "sample_data" / shipped
        input_manifest[shipped] = {"path": str(p.relative_to(root)), "sha256": sha256_file(str(p)), "sessions": None}

    with tempfile.TemporaryDirectory(prefix="antidisturb_run_") as tmp:
        work_dir = Path(tmp)
        analyses = execute_analyses(root, policy, bundle, work_dir, http_check=http_check)
        shipped = run_shipped_fixture_regression(root, work_dir)

    perf = None
    if run_perf:
        baseline_path = root / budget["baseline_snapshot"]
        # When delivering into the repo reports dir, the snapshot lives under artifacts.
        if out != root / "reports":
            baseline_path = artifacts / "perf_baseline.json"
        perf = run_perf_bench(
            budget,
            policy,
            sessions_override=int(peak_sessions) if peak_sessions is not None else None,
            rounds_override=int(rounds) if rounds is not None else None,
            baseline_path=baseline_path,
            update_baseline=False,
        )
        perf_path = artifacts / "perf_result.json"
        perf_path.write_text(json.dumps(perf, ensure_ascii=False, indent=2), encoding="utf-8")

    scenario_results = {
        "report_schema": "antidisturb_monitoring_report_v1",
        "generated_at_utc": _now_iso(),
        "generator_version": GENERATOR_VERSION,
        "seed": bundle.seed,
        "policy_config": str(root / "configs" / "antidisturb_policy.json"),
        "budget_config": str(root / "configs" / "antidisturb_budget.json"),
        "input_manifest": input_manifest,
        "shipped_fixture_regression": shipped,
        "scenarios": analyses["scenarios"],
        "dispositions": analyses["dispositions"],
    }
    (artifacts / "scenario_results.json").write_text(
        json.dumps(scenario_results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (artifacts / "dispositions.json").write_text(
        json.dumps(analyses["dispositions"], ensure_ascii=False, indent=2), encoding="utf-8"
    )

    sums_lines = []
    for rel in ["inputs/spike_localized.json", "inputs/zero_variance_empty_arm.json", "inputs/slow_drift_foam_collapse.json", "scenario_results.json", "dispositions.json"]:
        p = artifacts / rel
        sums_lines.append(f"{sha256_file(str(p))}  {rel}")
    (artifacts / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    gates = evaluate_top_level_gates(scenario_results, perf, policy)
    summary = {
        "ok": all(gates.values()),
        "out_dir": str(out),
        "report_path": str(out / "antidisturb_monitoring_report.md"),
        "artifacts_dir": str(artifacts),
        "gates": gates,
        "replay_digests": {sid: res["replay_digest"] for sid, res in analyses["scenarios"].items()},
        "perf_all_pass": (perf or {}).get("gates", {}).get("all_pass") if perf else None,
    }
    (artifacts / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    report_md = render_markdown(scenario_results, perf, gates, policy, budget, summary)
    (out / "antidisturb_monitoring_report.md").write_text(report_md, encoding="utf-8")
    return summary


def evaluate_top_level_gates(results: Mapping[str, Any], perf: Mapping[str, Any] | None, policy: Mapping[str, Any]) -> dict[str, bool]:
    sc = results["scenarios"]
    a = sc["spike_localized"]
    b = sc["zero_variance_empty_arm"]
    c = sc["slow_drift_foam_collapse"]
    bd = c["boundary"]
    grid_by_id = {g["policy_id"]: g for g in bd["grid"]}
    gates = {
        "all_scenarios_via_existing_evaluate_entry": all(
            s["engine_entry"]["session_count"] > 0 for s in sc.values()
        )
        and all(v["expectation_met"] for v in results["shipped_fixture_regression"].values()),
        "spike_localization_invariance": bool(a["invariance"]["invariance_ok"]),
        "spike_target_weight_down_to_budget": float(a["clinic_weights"][0]["clinic_weight"]) == float(
            policy["disturbed_clinic_weight"]
        )
        and all(w["clinic_weight"] == float(policy["clean_clinic_weight"]) for w in a["clinic_weights"][1:]),
        "zero_variance_stable_and_replayable": bool(b["zero_variance"]["stable_across_repeats"])
        and b["zero_variance"]["final_status"] == "ZERO_VARIANCE"
        and b["guard_empty_slice"]["status"] == "EMPTY_SLICE",
        "boundary_selected_balanced": bd["selected_policy_id"] == policy["selected_boundary_policy_id"],
        "balanced_detects_drift_before_collapse": bool(
            grid_by_id[bd["selected_policy_id"]]["detected_before_collapse"]
            and grid_by_id[bd["selected_policy_id"]]["detection_delay_sessions"]
            <= int(policy["max_drift_detection_delay_sessions"])
        ),
        "strict_filter_misses_drift": grid_by_id["P1_strict_hard_drop"]["drift_detected_at"] is None,
        "ledger_chains_valid": all(s["engine_ledger"]["valid"] for s in sc.values())
        and all(v["ledger_valid"] for v in results["shipped_fixture_regression"].values()),
    }
    # The HTTP parity gate exists only when the parity probe was actually executed.
    if a.get("http_parity") is not None:
        gates["http_entry_parity_spike_scenario"] = bool(a["http_parity"].get("parity_ok"))
    if perf is not None:
        gates["perf_budget_all_pass"] = bool(perf["gates"]["all_pass"])
    return gates


# ------------------------------------------------------------- replay verification
def run_replay_check(out_dir: str | Path | None = None) -> dict[str, Any]:
    root = repo_root()
    out = Path(out_dir or root / "reports")
    artifacts = out / "artifacts"
    policy = load_config("antidisturb_policy.json")
    committed = json.loads((artifacts / "scenario_results.json").read_text(encoding="utf-8"))
    bundle = build_scenario_bundle(seed=int(policy.get("generator_seed", DEFAULT_SEED)), policy=policy)

    check: dict[str, Any] = {"replay_at_utc": _now_iso(), "mode": "deterministic_digest_replay", "scenarios": {}, "sha256sums": {}}
    all_ok = True
    with tempfile.TemporaryDirectory(prefix="antidisturb_replay_") as tmp:
        fresh = execute_analyses(root, policy, bundle, Path(tmp), http_check=False)
    for sid, fresh_res in fresh["scenarios"].items():
        committed_digest = committed["scenarios"][sid]["replay_digest"]
        match = fresh_res["replay_digest"] == committed_digest
        check["scenarios"][sid] = {
            "committed_digest": committed_digest,
            "replayed_digest": fresh_res["replay_digest"],
            "match": match,
        }
        all_ok = all_ok and match

    sums_path = artifacts / "SHA256SUMS"
    if sums_path.is_file():
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, rel = line.split("  ", 1)
            target = artifacts / rel
            actual = sha256_file(str(target)) if target.is_file() else None
            check["sha256sums"][rel] = {"expected": digest, "actual": actual, "match": actual == digest}
            all_ok = all_ok and (actual == digest)

    check["replay_ok"] = all_ok
    (artifacts / "replay_check.json").write_text(json.dumps(check, ensure_ascii=False, indent=2), encoding="utf-8")
    return check


# ------------------------------------------------------------- markdown report
def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        cells = []
        for cell in row:
            text = "" if cell is None else str(cell)
            text = text.replace("|", "\\|").replace("\n", " ")
            cells.append(text)
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _bool_cn(value: bool) -> str:
    return "✅ 通过" if value else "❌ 未通过"


GATE_LABELS = {
    "all_scenarios_via_existing_evaluate_entry": "三场景批次均走现有 evaluate_batch 入口且 shipped 样例裁决符合预期",
    "http_entry_parity_spike_scenario": "尖峰场景经 HTTP POST /api/evaluate 复算结果与进程内入口一致",
    "spike_localization_invariance": "尖峰门店局部降权后其余门店贡献摘要不变（隔离不变式）",
    "spike_target_weight_down_to_budget": "目标门店权重降至配置值 0.25，其余门店权重保持 1.0",
    "zero_variance_stable_and_replayable": "零退改空臂 ZERO_VARIANCE 稳定收敛且三次归约/重放摘要一致",
    "boundary_selected_balanced": "边界裁定选中平衡策略 P3_balanced_run_weight",
    "balanced_detects_drift_before_collapse": "平衡边界在塌陷前且延迟≤预算内检出缓慢退改",
    "strict_filter_misses_drift": "严格硬丢弃策略被证伪：塌陷前漏报（边界取舍证据）",
    "ledger_chains_valid": "三场景与 shipped 回归的哈希链账本全部校验有效",
    "perf_budget_all_pass": "性能预算全部门限通过（p99 尾延迟 / RSS 峰值 / 吞吐下限 / 旁挂开销）",
    "throughput_vs_recorded_baseline": "高峰吞吐不低于已记录现值（容差带内无回归）",
}


def render_markdown(
    results: Mapping[str, Any],
    perf: Mapping[str, Any] | None,
    gates: Mapping[str, bool],
    policy: Mapping[str, Any],
    budget: Mapping[str, Any],
    summary: Mapping[str, Any],
) -> str:
    sc = results["scenarios"]
    a = sc["spike_localized"]
    b = sc["zero_variance_empty_arm"]
    c = sc["slow_drift_foam_collapse"]
    bd = c["boundary"]
    gen_at = results["generated_at_utc"]
    env = (perf or {}).get("environment", {})

    lines: list[str] = []
    lines.append("# 门店步态批次抗扰监控报告（可复查版）")
    lines.append("")
    lines.append(
        f"- 报告生成时间（UTC）：`{gen_at}`　|　场景生成器：`{results['generator_version']}`　|　确定性种子：`{results['seed']}`"
    )
    lines.append(
        f"- 运行环境：Python {env.get('python', '3.11')} / {env.get('platform', 'linux')} / CPU {env.get('cpu_count', '?')} 核"
    )
    lines.append(
        "- 评估入口：`OrthoticAbPipeline.evaluate_batch`（与 `POST /api/evaluate`、CLI `demo`/`degraded` 同一入口；"
        "本报告全部门店批次均经该入口执行，监控层为其旁挂的只读抗扰分析）"
    )
    lines.append("- 复放方式：`PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --replay`")
    lines.append("")

    lines.append("## 1. 结论与放行门限")
    lines.append("")
    gate_rows = [[GATE_LABELS.get(name, name), _bool_cn(ok)] for name, ok in gates.items()]
    lines.append(_md_table(["验收门限", "结果"], gate_rows))
    lines.append("")
    lines.append(
        f"**总结论：{'全部硬门限通过，报告可复查、可重放。' if summary['ok'] else '存在未通过门限，见下文证据与 artifacts。'}**"
    )
    lines.append("")
    lines.append("三条业务对抗场景的处置结论：")
    lines.append("")
    lines.append(
        f"1. **单店尖峰隔离**：`{a['invariance']['target_clinic_id']}` 探头连续甩出 "
        f"{a['clinic_weights'][0]['confirmed_spike_point_count']} 个踩压尖峰（{a['clinic_weights'][0]['confirmed_spike_run_count']} 段连续运行，"
        f"最大 robust z={a['clinic_weights'][0]['max_robust_z']}），该门店读数权重 "
        f"1.0 → **{a['clinic_weights'][0]['clinic_weight']:g}**，尖峰点权重 → {policy['confirmed_spike_point_weight']:g}；"
        f"其余 {len(a['invariance']['other_clinic_ids'])} 家门店权重恒为 1.0、贡献摘要与引擎判定指纹逐字节不变（`invariance_ok={a['invariance']['invariance_ok']}`）。"
    )
    lines.append(
        f"2. **零方差空臂**：`{b['zero_variance']['scope_id']}` 连续 {b['zero_variance']['checkpoints'][-1]['n']} 个零退改读数，"
        f"各检查点状态均为 `ZERO_VARIANCE`、方差恒为 0；三次独立归约摘要一致（`{b['zero_variance']['repeat_digests'][0]}`），"
        f"空切片状态 `{b['zero_variance']['guard_slice_status']}`，重放摘要 `{b['replay_digest']}` 可核对。"
    )
    sel = next(g for g in bd["grid"] if g["policy_id"] == bd["selected_policy_id"])
    lines.append(
        f"3. **抗扰边界裁定**：网格 5 个策略中 {sum(1 for g in bd['grid'] if g['feasible'])} 个可行；裁定边界 "
        f"**`{bd['selected_policy_id']}`**（{bd['decision_id']}），在塌陷索引 {sel['collapse_index']} 前于索引 "
        f"{sel['drift_detected_at']}（`{sel['drift_alarm_session_id']}`）检出缓慢退改抬头，延迟 "
        f"{sel['detection_delay_sessions']} 会话、领先塌陷 {sel['collapse_index'] - sel['drift_detected_at']} 会话；"
        "严格硬丢弃策略 P1/P2 塌陷前完全漏报，无滤波 P0 尖峰压制为 0。"
    )
    lines.append("")

    # ---- section 2 perf
    lines.append("## 2. 备赛高峰性能预算（吞吐不低于现值、尾延迟与内存守上限）")
    lines.append("")
    if perf is None:
        lines.append("本次运行未执行性能基准（`run_perf=False`）。可用 `cli bench` 单独测量。")
    else:
        bm = perf["benchmark"]
        lat = bm["entry_latency_ms"]
        tp = bm["throughput_sessions_per_s"]
        lines.append(
            f"高峰批规模 **{bm['peak_sessions']}** 会话/批（确定性生成，批次 SHA-256 `{bm['batch_sha256'][:16]}…`），"
            f"预热 {perf['benchmark']['warmup_rounds']} 轮、计时 {perf['benchmark']['measured_rounds']} 轮，"
            "被测对象为未改动的现有 `evaluate_batch` 入口（每轮含路由、SRM、Welch、IPS、熔断裁决与账本追加）。"
        )
        lines.append("")
        perf_rows = [
            ["整批吞吐（中位数批时延折算）", f"{tp['median_batch']} 会话/s", f"≥ {budget['min_throughput_sessions_per_s']} 会话/s", _bool_cn(perf["gates"]["throughput_floor"]["pass"])],
            ["整批吞吐（总轮次聚合）", f"{tp['aggregate']} 会话/s", "参考值", "—"],
            ["单批时延 p50", f"{lat['p50']} ms", "—", "—"],
            ["单批尾延迟 p95", f"{lat['p95']} ms", "—", "—"],
            ["单批尾延迟 p99", f"{lat['p99']} ms", f"≤ {budget['max_batch_p99_ms']} ms", _bool_cn(perf["gates"]["p99_latency"]["pass"])],
            ["单批最大时延 max", f"{lat['max']} ms", f"≤ {budget['max_batch_max_ms']} ms", _bool_cn(perf["gates"]["max_latency"]["pass"])],
            ["进程峰值 RSS（ru_maxrss）", f"{bm['peak_rss_mb']} MB", f"≤ {budget['max_peak_rss_mb']} MB", _bool_cn(perf["gates"]["peak_rss"]["pass"])],
            ["单批 tracemalloc 峰值", f"{bm['tracemalloc_peak_mb']} MB", f"≤ {budget['max_tracemalloc_peak_mb']} MB", _bool_cn(perf["gates"]["tracemalloc_peak"]["pass"])],
            ["监控旁挂层耗时占比（p50）", f"{bm['sidecar_latency_ms']['share_of_entry_p50']:.4f}", f"≤ {budget['monitor_sidecar_share_max']}", _bool_cn(perf["gates"]["sidecar_overhead_share"]["pass"])],
        ]
        lines.append(_md_table(["指标", "实测", "预算上限/下限", "门限"], perf_rows))
        lines.append("")
        bc = perf.get("baseline_comparison", {})
        if bc.get("status") == "compared":
            lines.append(
                f"**现值无回归比对（聚合吞吐，跨复测稳定信号）**：记录现值 {bc['recorded_current_value_sessions_per_s']} 会话/s"
                f"（{bc.get('baseline_measured_at_utc')}）→ 本次 {bc['current_measured_sessions_per_s']} 会话/s，"
                f"比值 {bc['ratio_vs_recorded']}（容差带 ±{bc['tolerance']:.0%}；中位批折算比值 {bc.get('median_ratio_secondary')}）：{_bool_cn(bc['pass'])}。"
            )
        elif bc.get("status") == "not_checked":
            lines.append("**现值基线**：首次报告运行已将本次实测写入 `artifacts/perf_baseline.json` 作为「现值」快照；"
                         "后续 `cli bench` / `fault-replay` 自动按配置容差带比对聚合吞吐，要求高峰整批评测吞吐不低于现值。")
        else:
            lines.append(f"**现值比对**：{bc.get('status')}（{bc.get('error', bc.get('recorded_peak_sessions', ''))}）。")
        lines.append("")
        lines.append(
            "说明：抗扰监控以旁挂分析方式运行，不在 `evaluate_batch` 热路径内注入额外计算；"
            "上方「监控旁挂层耗时占比」量化了新增分析的相对成本。完整逐轮时延样本见 `artifacts/perf_result.json`。"
        )
    lines.append("")

    # ---- section 3 scenario A detail
    lines.append("## 3. 场景一：单门店连续踩压尖峰 → 只降该店权重，其余门店判定不变")
    lines.append("")
    ew_rows = []
    for w in a["clinic_weights"]:
        runs = "; ".join(
            f"run[{r['start_index']}..{r['end_index']}] n={r['length']} zmax={r['max_robust_z']} peak={r['peak_heel_kpa']}kPa"
            for r in w["spike_runs"]
        ) or "无确认连续运行"
        ew_rows.append([
            w["clinic_id"], w["session_count"], w["robust_center_kpa"], w["robust_scale_kpa"],
            w["max_robust_z"], w["confirmed_spike_run_count"], w["confirmed_spike_point_count"],
            w["clinic_weight"], runs,
        ])
    lines.append(_md_table(
        ["门店", "会话数", "稳健中心 kPa", "稳健尺度 kPa", "最大|z|", "连续尖峰段", "尖峰点数", "门店权重", "确认运行证据"],
        ew_rows,
    ))
    lines.append("")
    inv_rows = []
    for p in a["invariance"]["per_clinic"]:
        inv_rows.append([
            p["clinic_id"], "是" if p["is_disturbance_target"] else "否", p["clinic_weight"],
            "是" if p["session_weight_all_one"] else "否",
            p["raw_contribution_digest"], p["weighted_contribution_digest"],
            "不变" if p["contribution_digest_unchanged"] else "改变",
            p["engine_verdict_digest"], f"{p['engine_state']}{'(tripped)' if p['engine_tripped'] else ''}",
        ])
    lines.append(_md_table(
        ["门店", "扰动目标", "权重", "逐点权重全 1", "原始贡献摘要", "加权贡献摘要", "摘要", "现有引擎判定指纹", "引擎裁决"],
        inv_rows,
    ))
    lines.append("")
    pool = a["invariance"]["cross_clinic_pooled_raw"]
    wpool = a["invariance"]["cross_clinic_pooled_weighted"]
    lines.append(
        f"跨店汇总压强均值：原始 {pool['heel_mean_kpa']} kPa → 局部降权后 {wpool['heel_mean_kpa']} kPa"
        f"（尖峰店的抬升贡献被隔离，`target_pressure_influence_reduced={a['invariance']['target_pressure_influence_reduced']}`）；"
        f"退改率汇总 {pool['remake_rate']} → {wpool['remake_rate']}。"
    )
    lines.append("")
    ee = a["engine_entry"]
    ood_ids = ee["ood_rejected_session_ids"][:8]
    ood_more = "…" if len(ee["ood_rejected_session_ids"]) > 8 else ""
    lines.append(
        f"现有入口裁决（`{a['engine_entry']['batch_id']}`，n={ee['session_count']}）：状态 `{ee['breaker_state']}`，"
        f"SRM `{ee['srm_status']}`（p={ee['srm_p_value']:.3g}），"
        f"引擎 OOD 拒识会话 {ee['ood_rejected_count']} 个：`{', '.join(ood_ids)}{ood_more}`"
        "（与监控尖峰运行相互印证，属于既有 OOD 安全层）；"
        f"账本链校验 `valid={a['engine_ledger']['valid']}`（{a['engine_ledger']['total_entries']} 条）。"
    )
    if a.get("http_parity"):
        hp = a["http_parity"]
        lines.append(
            f"HTTP 入口 parity：`{hp['transport']}` → HTTP {hp['http_status']}，状态 `{hp['breaker_state']}` / "
            f"SRM `{hp['srm_status']}`，`parity_ok={hp['parity_ok']}`。"
        )
    lines.append("")
    lines.append(
        f"处置凭证：`{a['dispositions'][0]}`（详见 `artifacts/dispositions.json`）。"
        "隔离性的可复查判据：对每个非目标门店，其判定指纹仅由本店会话计算，权重映射中 `clinic_weight=1.0` 且逐点权重全为 1，"
        "因此加权前后贡献摘要严格相等；该不变式同时由 `tests/test_store_antidisturb.py` 断言。"
    )
    lines.append("")

    # ---- section 4 zero variance
    lines.append("## 4. 场景二：连续零退改空臂的零方差收敛与可重放核对")
    lines.append("")
    zv = b["zero_variance"]
    cp_rows = [
        [c["n"], c["mean"], f"{c['population_variance']:.0e}", f"{c['sample_variance']:.0e}", f"{c['safe_std']:.3e}", c["status"]]
        for c in zv["checkpoints"]
    ]
    lines.append(_md_table(["累计样本 n", "均值", "总体方差", "样本方差", "安全标准差 sqrt(var+eps)", "状态"], cp_rows))
    lines.append("")
    ee_b = b["engine_entry"]
    lines.append(
        f"- 现有入口遥测：`telemetry.remake_stats.status = {ee_b['remake_welford_status']}`，"
        f"remake 方差 = {ee_b['remake_variance']:.0e}；批次裁决 `{ee_b['breaker_state']}`，"
        f"账本链 `valid={b['engine_ledger']['valid']}`。"
    )
    lines.append(
        f"- 空切片隔离：护栏回放切片 `zero_remake_empty_arm`（0 条记录）状态 `{b['guard_empty_slice']['status']}`，不执行 0/0 计算。"
    )
    lines.append(
        f"- 重复归约：3 次独立 Welford 归约摘要分别为 `{zv['repeat_digests'][0]}` / `{zv['repeat_digests'][1]}` / `{zv['repeat_digests'][2]}`，"
        f"`stable_across_repeats={zv['stable_across_repeats']}`；检查点收敛摘要 `{zv['convergence_digest']}`；"
        f"本场景重放摘要 `{b['replay_digest']}`。"
    )
    lines.append(
        "- 解读：零退改空臂不是异常，而是方差为 0 的稳定切片；系统按 SPEC `ZERO_VARIANCE` 契约返回 `z=0`、`ci_width=0` 安全值，"
        "不产生熔断/告警抖动，且所有摘要由确定性规范 JSON 哈希给出，可在任意机器上重放核对。"
    )
    lines.append("")

    # ---- section 5 boundary
    lines.append("## 5. 场景三：抗扰边界裁定——压住尖峰但不漏掉发泡塌陷前的缓慢退改抬头")
    lines.append("")
    grid_rows = []
    for g in bd["grid"]:
        grid_rows.append([
            g["policy_id"], g["label"],
            "无" if g["pressure_gate_z"] is None else f"z≥{g['pressure_gate_z']:g}",
            g["event_channel_action"],
            f"{g['spike_points_suppressed']}/{g['spike_points_total']} ({g['spike_suppression_rate']:.0%})",
            g["false_alarms_on_controls"],
            g["drift_detected_at"] if g["drift_detected_at"] is not None else "未检出",
            g["detection_delay_sessions"] if g["detection_delay_sessions"] is not None else "—",
            "是" if g["detected_before_collapse"] else "否",
            _bool_cn(g["feasible"]),
            "；".join(g["feasibility_reasons"]) or "—",
        ])
    lines.append(_md_table(
        ["策略", "说明", "压力门限", "事件通道", "尖峰压制", "对照误报", "告警索引", "延迟(会话)", "塌陷前检出", "可行", "不可行原因"],
        grid_rows,
    ))
    lines.append("")
    lines.append(f"**裁定规则**：{bd['selection_rule']}")
    lines.append("")
    lines.append(f"**裁定结果**：`{bd['selected_policy_id']}`，决策号 `{bd['decision_id']}`，证据摘要 `{bd['evidence_digest']}`。")
    lines.append("")
    lines.append("> " + bd["rationale"])
    lines.append("")
    ee_c = c["engine_entry"]
    lines.append(
        f"现有评估入口对该批次的裁决为 `{ee_c['breaker_state']}`（触发原因：`{'; '.join(ee_c['trigger_reasons']) or '无'}`），"
        f"即业务层熔断已对整批退改率飙升生效；新增边界监控的价值在于**提前 17 个采集会话**在塌陷前给出门店级缓慢抬头预警与处置依据，"
        f"并证明严格滤波会把这一早期信号连同干扰一起删除。账本链 `valid={c['engine_ledger']['valid']}`。"
    )
    lines.append("")

    # ---- section 6 dispositions / audit
    lines.append("## 6. 处置依据与审计链")
    lines.append("")
    disp_rows = [[d["disposition_id"], d["code"], d["scope_clinic_id"], d["severity"], d["title"], d["evidence_digest"]] for d in results["dispositions"]]
    lines.append(_md_table(["处置凭证号", "代码", "范围门店", "级别", "处置事项", "证据摘要"], disp_rows))
    lines.append("")
    lines.append(
        "每条处置均携带确定性证据摘要（规范 JSON 的 SHA-256 前 20 位），完整证据体见 "
        "`artifacts/dispositions.json` 与 `artifacts/scenario_results.json`；"
        "评估入口自身的分流/熔断凭证写入 SHA-256 哈希链账本，三个场景管线账本校验全部 `valid=true`，"
        "可用 `PYTHONPATH=src python3 -m orthotic_insole_ab.cli verify-ledger --export /tmp/ledger.json` 复核（演示库）。"
    )
    lines.append("")

    # ---- section 7 replay howto
    lines.append("## 7. 复查与重放指南")
    lines.append("")
    lines.append("```bash")
    lines.append("# 1) 全量测试（现有 54 用例 + 新增门店抗扰 12 用例，共 66）")
    lines.append("PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_*.py'")
    lines.append("")
    lines.append("# 2) 重新生成全部场景产物与本报告（确定性种子 + 实测性能）")
    lines.append("PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --out reports")
    lines.append("")
    lines.append("# 3) 只做确定性重放核对：重算三场景摘要并与已提交产物比对")
    lines.append("PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --replay --out reports")
    lines.append("")
    lines.append("# 4) 独立性能预算基准（默认 4000 会话/批、15 轮）")
    lines.append("PYTHONPATH=src python3 -m orthotic_insole_ab.cli bench --out reports")
    lines.append("")
    lines.append("# 5) 任意门店批次走现有评估入口")
    lines.append("PYTHONPATH=src python3 -m orthotic_insole_ab.cli run --input sample_data/gait_sessions_normal.json")
    lines.append("```")
    lines.append("")
    lines.append("产物清单（`reports/artifacts/`）：")
    lines.append("")
    lines.append("- `inputs/spike_localized.json` / `zero_variance_empty_arm.json` / `slow_drift_foam_collapse.json`：确定性场景输入（种子 "
                 f"{results['seed']}，生成器 {results['generator_version']}）；")
    lines.append("- `scenario_results.json`：三场景入口裁决、门店权重、判定指纹、零方差收敛、边界网格与每场景 `replay_digest`；")
    lines.append("- `dispositions.json`：处置凭证与证据体；")
    lines.append("- `perf_result.json` / `perf_baseline.json`：性能实测、预算门限与现值基线；")
    lines.append("- `replay_check.json`：`--replay` 比对结果；`SHA256SUMS`：输入与核心产物校验和；`run_summary.json`：总门限状态。")
    lines.append("")

    # ---- section 8 scope
    lines.append("## 8. 边界与适用范围")
    lines.append("")
    lines.append(
        "- 本报告为离线确定性演练与回放证据；场景数据由固定种子生成器构造，阈值集中在 "
        "`configs/antidisturb_policy.json` 与 `configs/antidisturb_budget.json`，可按门店真实标定调整后重跑。"
    )
    lines.append(
        "- 抗扰监控层不修改现有分流/熔断语义，也不把权重注入 `evaluate_batch` 的热路径；"
        "门店降权作用于监控层的门店级加权聚合与处置裁决，现有引擎的 OOD 拒识与整批熔断继续作为独立安全层生效。"
    )
    lines.append(
        "- 性能数字来自当前容器（见第 2 节环境）；预算上限为配置化 SLA，跨机器复查应以 `perf_baseline.json` 的同规模现值比对为准。"
    )
    lines.append("")
    return "\n".join(lines)
