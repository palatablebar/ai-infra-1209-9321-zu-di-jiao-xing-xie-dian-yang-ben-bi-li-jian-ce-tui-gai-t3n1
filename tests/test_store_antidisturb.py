"""Tests for the store-level anti-disturbance monitor, localized weighting, boundary ruling,
deterministic replay artifacts, and the new CLI bench/fault-replay entries."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from orthotic_insole_ab.cli import run_cli
from orthotic_insole_ab.store_antidisturb import (
    StoreAntiDisturbanceMonitor,
    build_scenario_bundle,
)
from orthotic_insole_ab.store_antidisturb.runner import (
    _invariance_checks,
    http_evaluate_parity,
    run_replay_check,
    run_report,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_policy() -> dict:
    return json.loads((REPO_ROOT / "configs" / "antidisturb_policy.json").read_text(encoding="utf-8"))


def clinic_sessions(batch: dict, clinic_id: str) -> list[dict]:
    return [s for s in batch["sessions"] if s["clinic_id"] == clinic_id]


class TestScenarioBundleDeterminism(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_policy()

    def test_bundle_is_byte_deterministic_across_builds(self) -> None:
        first = build_scenario_bundle(seed=20261208, policy=self.policy)
        second = build_scenario_bundle(seed=20261208, policy=self.policy)
        self.assertEqual(
            json.dumps(first.scenarios, sort_keys=True, ensure_ascii=False),
            json.dumps(second.scenarios, sort_keys=True, ensure_ascii=False),
        )
        self.assertEqual(first.truth, second.truth)
        # Different seed must change the peak-ish synthetic content where LCG drives it.
        other = build_scenario_bundle(seed=1, policy=self.policy)
        self.assertNotEqual(
            json.dumps(first.scenarios["spike_localized"], sort_keys=True),
            json.dumps(other.scenarios["spike_localized"], sort_keys=True),
        )

    def test_scenario_shapes_match_acceptance_clauses(self) -> None:
        bundle = build_scenario_bundle(policy=self.policy)
        self.assertEqual(len(bundle.scenarios["spike_localized"]["sessions"]), 120)
        self.assertEqual(len(bundle.scenarios["zero_variance_empty_arm"]["sessions"]), 72)
        drift = bundle.truth["slow_drift_foam_collapse"]
        self.assertEqual(drift["drift_onset_index"], 36)
        self.assertEqual(drift["collapse_index"], 66)
        self.assertEqual(bundle.truth["spike_localized"]["spike_indices"], list(range(20, 26)))


class TestSpikeLocalization(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_policy()
        self.mon = StoreAntiDisturbanceMonitor(self.policy)
        self.bundle = build_scenario_bundle(policy=self.policy)
        self.a = self.bundle.batch("spike_localized")
        self.truth = self.bundle.truth["spike_localized"]
        self.target_id = self.truth["target_clinic_id"]
        self.target_sessions = clinic_sessions(self.a, self.target_id)

    def test_consecutive_spike_run_detected_only_at_target(self) -> None:
        weight = self.mon.detect_clinic_weights(self.target_id, self.target_sessions)
        self.assertEqual(weight.confirmed_spike_run_count, 1)
        run = weight.spike_runs[0]
        self.assertEqual((run.start_index, run.end_index), (20, 25))
        self.assertEqual(run.length, 6)
        self.assertEqual(tuple(run.session_ids), tuple(self.truth["spike_session_ids"]))
        self.assertGreater(run.max_robust_z, 10.0)
        self.assertEqual(weight.clinic_weight, 0.25)
        for sid in self.truth["spike_session_ids"]:
            self.assertAlmostEqual(weight.session_weights[sid], 0.1)
        # Non-spike target points keep full weight.
        self.assertEqual(weight.session_weights[self.target_sessions[0]["session_id"]], 1.0)

        for cid in self.truth["control_clinic_ids"]:
            cw = self.mon.detect_clinic_weights(cid, clinic_sessions(self.a, cid))
            self.assertEqual(cw.confirmed_spike_run_count, 0)
            self.assertEqual(cw.clinic_weight, 1.0)
            self.assertTrue(all(abs(w - 1.0) < 1e-12 for w in cw.session_weights.values()))

    def test_other_clinic_contribution_digests_are_invariant(self) -> None:
        ids = [self.target_id] + list(self.truth["control_clinic_ids"])
        weights, raw, weighted, fps, by_clinic = {}, {}, {}, {}, {}
        for cid in ids:
            sessions = clinic_sessions(self.a, cid)
            by_clinic[cid] = sessions
            w = self.mon.detect_clinic_weights(cid, sessions)
            weights[cid] = w
            r, wd = self.mon.clinic_contribution(cid, sessions, w)
            raw[cid], weighted[cid] = r, wd
            fps[cid] = self.mon.clinic_verdict_fingerprint(cid, sessions, None)

        checks = _invariance_checks(self.target_id, ids, weights, raw, weighted, fps, by_clinic)
        self.assertTrue(checks["invariance_ok"])
        self.assertTrue(checks["other_clinics_weights_held_at_one"])
        self.assertTrue(checks["other_clinic_contribution_digests_unchanged"])
        for p in checks["per_clinic"]:
            if not p["is_disturbance_target"]:
                self.assertTrue(p["contribution_digest_unchanged"])
                self.assertEqual(p["clinic_weight"], 1.0)
            else:
                self.assertFalse(p["contribution_digest_unchanged"])
        # Downweighting moves the distorted pressure mean back toward the clean envelope.
        self.assertLess(
            checks["cross_clinic_pooled_weighted"]["heel_mean_kpa"],
            checks["cross_clinic_pooled_raw"]["heel_mean_kpa"],
        )

    def test_single_isolated_outlier_does_not_trigger_weight_down(self) -> None:
        sessions = [dict(s) for s in self.target_sessions]
        # Replace the confirmed run region with normal values and inject one isolated spike.
        for i in range(20, 26):
            sessions[i]["heel_peak_kpa"] = 218.0 + (i % 3)
        sessions[10]["heel_peak_kpa"] = 560.0
        w = self.mon.detect_clinic_weights(self.target_id, sessions)
        self.assertEqual(w.confirmed_spike_run_count, 0)
        self.assertEqual(w.clinic_weight, 1.0)
        self.assertGreaterEqual(w.isolated_outlier_count, 1)


class TestZeroVarianceConvergence(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_policy()
        self.mon = StoreAntiDisturbanceMonitor(self.policy)
        self.bundle = build_scenario_bundle(policy=self.policy)
        self.b = self.bundle.batch("zero_variance_empty_arm")

    def test_constant_zero_series_converges_to_zero_variance_and_repeats(self) -> None:
        values = [float(s["remake_requested"]) for s in self.b["sessions"]]
        report = self.mon.analyze_zero_variance("remake_zero_arm:CLINIC-ZV-05", values)
        self.assertEqual(len(report.checkpoints), 6)
        for cp in report.checkpoints:
            self.assertEqual(cp.status, "ZERO_VARIANCE")
            self.assertEqual(cp.mean, 0.0)
            self.assertEqual(cp.population_variance, 0.0)
            self.assertEqual(cp.sample_variance, 0.0)
            self.assertAlmostEqual(cp.safe_std, 1e-6, places=12)
        self.assertTrue(report.stable_across_repeats)
        self.assertEqual(len(set(report.repeat_digests)), 1)

        again = self.mon.analyze_zero_variance("remake_zero_arm:CLINIC-ZV-05", values)
        self.assertEqual(again.convergence_digest, report.convergence_digest)
        self.assertEqual(again.repeat_digests[0], report.repeat_digests[0])


class TestBoundaryAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_policy()
        self.mon = StoreAntiDisturbanceMonitor(self.policy)
        self.bundle = build_scenario_bundle(policy=self.policy)
        self.a = self.bundle.batch("spike_localized")
        self.c = self.bundle.batch("slow_drift_foam_collapse")
        self.ta = self.bundle.truth["spike_localized"]
        self.tc = self.bundle.truth["slow_drift_foam_collapse"]
        self.a_target = clinic_sessions(self.a, self.ta["target_clinic_id"])
        self.c_target = clinic_sessions(self.c, self.tc["target_clinic_id"])
        self.zero_timelines = [
            self.bundle.batch("zero_variance_empty_arm")["sessions"],
            *[clinic_sessions(self.c, cid) for cid in self.tc["control_clinic_ids"]],
            *[clinic_sessions(self.a, cid) for cid in self.ta["control_clinic_ids"]],
            self.a_target,
        ]
        self.decision = self.mon.evaluate_boundary_grid(
            self.a_target,
            self.ta["spike_indices"],
            self.c_target,
            self.tc,
            self.zero_timelines,
            grid=self.policy["boundary_grid"],
        )

    def test_balanced_boundary_wins_and_strict_filters_miss_drift(self) -> None:
        by_id = {g.policy_id: g for g in self.decision.grid}
        self.assertEqual(self.decision.selected_policy_id, "P3_balanced_run_weight")
        balanced = by_id["P3_balanced_run_weight"]
        self.assertTrue(balanced.feasible)
        self.assertEqual(balanced.drift_detected_at, 49)
        self.assertEqual(balanced.detection_delay_sessions, 13)
        self.assertTrue(balanced.detected_before_collapse)
        self.assertEqual(balanced.spike_points_suppressed, 6)
        self.assertEqual(balanced.false_alarms_on_controls, 0)
        for strict_id in ("P1_strict_hard_drop", "P2_moderate_hard_drop"):
            self.assertIsNone(by_id[strict_id].drift_detected_at)
            self.assertFalse(by_id[strict_id].detected_before_collapse)
            self.assertFalse(by_id[strict_id].feasible)
        raw = by_id["P0_raw_no_filter"]
        self.assertEqual(raw.spike_suppression_rate, 0.0)
        self.assertFalse(raw.feasible)
        # Decision id is deterministic.
        mon2 = StoreAntiDisturbanceMonitor(self.policy)
        again = mon2.evaluate_boundary_grid(
            self.a_target, self.ta["spike_indices"], self.c_target, self.tc, self.zero_timelines,
            grid=self.policy["boundary_grid"],
        )
        self.assertEqual(again.decision_id, self.decision.decision_id)


class TestReportRunnerAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.policy = load_policy()

    def test_full_report_run_and_replay_check(self) -> None:
        out = self.tmp_path / "reports"
        summary = run_report(out, peak_sessions=300, rounds=2, run_perf=True, http_check=False)
        self.assertTrue(summary["ok"], msg=json.dumps(summary["gates"], ensure_ascii=False, indent=2))
        report_md = out / "antidisturb_monitoring_report.md"
        self.assertTrue(report_md.is_file())
        text = report_md.read_text(encoding="utf-8")
        for needle in (
            "抗扰监控报告",
            "CLINIC-SP-01",
            "ZERO_VARIANCE",
            "P3_balanced_run_weight",
            "DISP-",
            "p99",
        ):
            self.assertIn(needle, text)
        artifacts = out / "artifacts"
        for name in ("scenario_results.json", "dispositions.json", "perf_result.json", "perf_baseline.json", "SHA256SUMS"):
            self.assertTrue((artifacts / name).is_file(), msg=name)
        replay = run_replay_check(out)
        self.assertTrue(replay["replay_ok"], msg=json.dumps(replay, ensure_ascii=False, indent=2))

    def test_http_entry_parity_for_spike_batch(self) -> None:
        bundle = build_scenario_bundle(policy=self.policy)
        seed_path = REPO_ROOT / "configs" / "antidisturb_peak_seed.json"
        parity = http_evaluate_parity(bundle.batch("spike_localized"), seed_path)
        self.assertTrue(parity["parity_ok"])
        self.assertEqual(parity["http_status"], 200)
        self.assertEqual(parity["breaker_state"], "HEALTHY")
        self.assertEqual(parity["srm_status"], "OK")

    def test_cli_fault_replay_and_replay_flag(self) -> None:
        out = self.tmp_path / "cli_reports"
        db = self.tmp_path / "cli.sqlite"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(["--db-path", str(db), "fault-replay", "--out", str(out), "--no-perf", "--no-http"])
        self.assertEqual(code, 0, msg=buf.getvalue()[-2000:])
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue((out / "antidisturb_monitoring_report.md").is_file())

        replay_buf = io.StringIO()
        with redirect_stdout(replay_buf):
            code = run_cli(["--db-path", str(db), "fault-replay", "--replay", "--out", str(out)])
        self.assertEqual(code, 0, msg=replay_buf.getvalue()[-2000:])
        self.assertTrue(json.loads(replay_buf.getvalue())["replay_ok"])

    def test_cli_bench_command_gates_pass_at_small_scale(self) -> None:
        out = self.tmp_path / "bench"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(
                ["--db-path", str(self.tmp_path / "bench.sqlite"), "bench", "--out", str(out),
                 "--sessions", "200", "--rounds", "2"]
            )
        self.assertEqual(code, 0, msg=buf.getvalue()[-2000:])
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["gates"]["all_pass"])
        self.assertTrue((out / "artifacts" / "perf_result.json").is_file())

    def test_cli_run_evaluates_shipped_normal_batch(self) -> None:
        sample = REPO_ROOT / "sample_data" / "gait_sessions_normal.json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(["--db-path", str(self.tmp_path / "run.sqlite"), "run", "--input", str(sample)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["session_count"], 12)
        self.assertEqual(payload["breaker_decision"]["state"], "HEALTHY")


if __name__ == "__main__":
    unittest.main()
