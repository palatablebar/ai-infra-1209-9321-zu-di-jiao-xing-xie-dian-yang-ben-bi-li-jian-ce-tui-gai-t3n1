"""End-to-end integration tests covering CLI, HTTP server, propagation, and fallback."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from orthotic_insole_ab.cli import run_cli
from orthotic_insole_ab.pipeline import OrthoticAbPipeline, load_json_file
from orthotic_insole_ab.server import create_http_server


class TestEndToEndOrthoticAb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.project_root = Path(__file__).resolve().parents[1]
        self.sample_dir = self.project_root / "sample_data"

    def test_cli_demo_command_succeeds_and_verifies_ledger(self) -> None:
        db_path = Path(self.tmp_dir.name) / "cli_demo.sqlite"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(["--db-path", str(db_path), "demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        self.assertEqual(payload["batch_evaluation"]["breaker_decision"]["state"], "HEALTHY")
        self.assertTrue(payload["ledger"]["verification"]["valid"])
        self.assertIn("neutral_arch_all_negative", payload["guard_benchmark"]["all_negative_slice_ids"])

    def test_cli_degraded_command_trips_breaker_and_reverts_baseline(self) -> None:
        db_path = Path(self.tmp_dir.name) / "cli_degraded.sqlite"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(["--db-path", str(db_path), "degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        dec = payload["batch_evaluation"]["breaker_decision"]
        self.assertTrue(dec["tripped"])
        self.assertEqual(dec["reverted_to_arm"], "baseline_eva_support")
        self.assertIn("GS-D203", dec["ood_rejected_sessions"])
        self.assertIsNotNone(payload["batch_evaluation"]["propagation_receipt"])
        self.assertTrue(payload["ledger"]["verification"]["valid"])

    def test_http_server_healthz_routes_post_and_400_malformed_json(self) -> None:
        db_path = Path(self.tmp_dir.name) / "http_srv.sqlite"
        server = create_http_server(host="127.0.0.1", port=0, db_path=str(db_path))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base_url}/healthz", timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["registry_version"], 1)

        with urllib.request.urlopen(f"{base_url}/routes", timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            routes = json.loads(resp.read().decode("utf-8"))
            paths = {r["path"] for r in routes["routes"]}
            self.assertIn("/api/route", paths)
            self.assertIn("/api/evaluate", paths)

        normal_batch = load_json_file(self.sample_dir / "gait_sessions_normal.json")
        first_session = normal_batch["sessions"][0]
        req = urllib.request.Request(
            f"{base_url}/api/route",
            data=json.dumps(first_session).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            routed = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(routed["quota_conserved"])
            self.assertEqual(len(routed["effective_arms"]), 2)

        # Malformed JSON must cleanly return HTTP 400
        bad_req = urllib.request.Request(
            f"{base_url}/api/route",
            data=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as err_ctx:
            urllib.request.urlopen(bad_req, timeout=3)
        self.assertEqual(err_ctx.exception.code, 400)
        err_body = json.loads(err_ctx.exception.read().decode("utf-8"))
        self.assertEqual(err_body["error"], "INVALID_PAYLOAD")

    def test_publish_version_propagation_invalidates_three_downstream_modules(self) -> None:
        db_path = Path(self.tmp_dir.name) / "prop.sqlite"
        pipeline = OrthoticAbPipeline(db_path=db_path)
        normal_batch = load_json_file(self.sample_dir / "gait_sessions_normal.json")
        pipeline.route_session(normal_batch["sessions"][0])
        pipeline.verify_and_export_ledger()

        snap1 = pipeline.registry.current_snapshot()
        updated_exps = [dict(e) for e in snap1.experiments]
        updated_exps[0]["bucket_end"] = 8500
        pub_res = pipeline.publish_experiments(
            {
                "expected_version": snap1.version,
                "experiments": updated_exps,
                "actor": "chief_biomechanist",
                "reason": "widen_arch_traffic",
            }
        )
        new_hash = pub_res["snapshot"]["config_hash"]
        self.assertNotEqual(new_hash, snap1.config_hash)
        self.assertEqual(pipeline.mutex_matrix.active_config_hash, new_hash)
        self.assertEqual(pipeline.breaker_gate.active_config_hash, new_hash)
        self.assertEqual(pipeline.ledger.active_config_hash, new_hash)
        self.assertGreaterEqual(pipeline.mutex_matrix.cache_stats().invalidations, 2)

    def test_unwritable_db_parent_file_triggers_memory_fallback(self) -> None:
        blocker = Path(self.tmp_dir.name) / "blocker_file"
        blocker.write_text("file_blocks_mkdir", encoding="utf-8")
        unwritable_path = blocker / "nested.sqlite"

        pipeline = OrthoticAbPipeline(db_path=unwritable_path)
        self.assertTrue(pipeline.vault_db.degraded_memory_mode)
        degraded_batch = load_json_file(self.sample_dir / "gait_sessions_degraded.json")
        res = pipeline.evaluate_batch(degraded_batch)
        self.assertTrue(res["degraded_memory_mode"])
        self.assertTrue(res["breaker_decision"]["tripped"])
        export_target = Path(self.tmp_dir.name) / "fallback_ledger.json"
        ledger_out = pipeline.verify_and_export_ledger(export_path=export_target)
        self.assertTrue(ledger_out["verification"]["valid"])
        self.assertTrue(export_target.is_file())

    def test_post_evaluate_and_publish_conflict_via_http(self) -> None:
        db_path = Path(self.tmp_dir.name) / "http_eval.sqlite"
        server = create_http_server(host="127.0.0.1", port=0, db_path=str(db_path))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{port}"
        degraded = load_json_file(self.sample_dir / "gait_sessions_degraded.json")
        req_eval = urllib.request.Request(
            f"{base_url}/api/evaluate",
            data=json.dumps(degraded).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_eval, timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            eval_body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(eval_body["breaker_decision"]["tripped"])
            self.assertEqual(eval_body["registry_version"], 2)

        # Submitting publish with stale version=1 must return HTTP 409 CONFLICT
        stale_pub = urllib.request.Request(
            f"{base_url}/api/experiments/publish",
            data=json.dumps(
                {
                    "expected_version": 1,
                    "experiments": [{"experiment_id": "x"}],
                    "actor": "stale_client",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as conflict_ctx:
            urllib.request.urlopen(stale_pub, timeout=3)
        self.assertEqual(conflict_ctx.exception.code, 409)


if __name__ == "__main__":
    unittest.main()
