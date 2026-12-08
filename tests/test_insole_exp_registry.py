"""Unit tests for optimistic-locked experiment registry and config_hash propagation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orthotic_insole_ab.insole_db import InsoleVaultDB, StaleVersionError
from orthotic_insole_ab.insole_exp_registry import (
    InsoleExpRegistryService,
    PublishExperimentRequest,
    detect_experiment_dag_cycle,
)


class _DummyCacheSubscriber:
    def __init__(self) -> None:
        self.active_hash = ""
        self.invalidation_calls = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        self.active_hash = new_config_hash
        self.invalidation_calls += 1
        return 3


class TestInsoleExpRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.db_path = Path(self.tmp_dir.name) / "registry_test.sqlite"
        self.seed = {
            "version": 1,
            "baseline_arm_id": "baseline_eva_support",
            "layers": [{"layer_id": "arch_layer", "domain_id": "arch_dom", "salt": "s1"}],
            "experiments": [
                {
                    "experiment_id": "exp_v1",
                    "layer_id": "arch_layer",
                    "domain_id": "arch_dom",
                    "priority_rank": 10,
                    "salt": "s1",
                    "bucket_start": 0,
                    "bucket_end": 5000,
                    "effective_start_utc": "2026-12-01T00:00:00Z",
                    "effective_end_utc": "2027-01-01T00:00:00Z",
                    "arch_targets": ["flat_pes_planus"],
                    "arms": [
                        {"arm_id": "baseline_eva_support", "weight": 0.5, "is_baseline": True},
                        {"arm_id": "carbon_arch", "weight": 0.5, "is_baseline": False},
                    ],
                    "status": "ACTIVE",
                }
            ],
        }
        self.db = InsoleVaultDB(db_path=self.db_path)
        self.registry = InsoleExpRegistryService(vault_db=self.db, seed_payload=self.seed)

    def test_optimistic_lock_rejects_stale_version(self) -> None:
        snap1 = self.registry.current_snapshot()
        self.assertEqual(snap1.version, 1)

        new_exps = list(snap1.experiments)
        new_exps[0] = dict(new_exps[0], bucket_end=7000)
        req_ok = PublishExperimentRequest(
            expected_version=1,
            experiments=tuple(new_exps),
            layers=snap1.layers,
            actor="clinician_a",
            reason="expand_bucket_to_7000",
        )
        snap2, _ = self.registry.publish_experiment(req_ok)
        self.assertEqual(snap2.version, 2)

        # Concurrent stale submitter still holding expected_version=1 must fail
        stale_req = PublishExperimentRequest(
            expected_version=1,
            experiments=tuple(new_exps),
            layers=snap1.layers,
            actor="clinician_b",
            reason="stale_overwrite_attempt",
        )
        with self.assertRaises(StaleVersionError) as ctx:
            self.registry.publish_experiment(stale_req)
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)

    def test_config_hash_invalidation_broadcast(self) -> None:
        sub_matrix = _DummyCacheSubscriber()
        sub_breaker = _DummyCacheSubscriber()
        sub_ledger = _DummyCacheSubscriber()
        self.registry.register_invalidation_target("arch_mutex_matrix", sub_matrix)
        self.registry.register_invalidation_target("remake_breaker_gate", sub_breaker)
        self.registry.register_invalidation_target("gait_ab_ledger", sub_ledger)

        snap1 = self.registry.current_snapshot()
        self.assertEqual(sub_matrix.active_hash, snap1.config_hash)

        updated_exps = list(snap1.experiments)
        updated_exps[0] = dict(updated_exps[0], priority_rank=2)
        snap2, receipt = self.registry.publish_experiment(
            PublishExperimentRequest(
                expected_version=1,
                experiments=tuple(updated_exps),
                layers=snap1.layers,
                actor="lead_orthotist",
                reason="priority_bump",
            )
        )
        self.assertNotEqual(snap1.config_hash, snap2.config_hash)
        self.assertEqual(sub_matrix.active_hash, snap2.config_hash)
        self.assertEqual(sub_breaker.active_hash, snap2.config_hash)
        self.assertEqual(sub_ledger.active_hash, snap2.config_hash)
        self.assertEqual(receipt.invalidated_modules["arch_mutex_matrix"], 3)

    def test_breaker_trip_updates_version_and_marks_layer_tripped(self) -> None:
        snap, receipt = self.registry.record_breaker_trip(
            expected_version=1,
            layer_id="arch_layer",
            voucher_dict={"voucher_id": "TV-1234", "reverted_to_arm": "baseline_eva_support"},
        )
        self.assertEqual(snap.version, 2)
        self.assertEqual(receipt.event_type, "BREAKER_TRIP")
        self.assertIn("arch_layer", snap.breaker_state["tripped_layers"])
        self.assertEqual(snap.experiments[0]["status"], "TRIPPED_BASELINE")

    def test_experiment_dag_cycle_detection_blocks_publish(self) -> None:
        cycle = detect_experiment_dag_cycle({"exp_a": ["exp_b"], "exp_b": ["exp_a"]})
        self.assertEqual(cycle, ["exp_a", "exp_b", "exp_a"])
        snap1 = self.registry.current_snapshot()
        with self.assertRaises(ValueError):
            self.registry.publish_experiment(
                PublishExperimentRequest(
                    expected_version=1,
                    experiments=snap1.experiments,
                    layers=snap1.layers,
                    actor="operator",
                    reason="cyclic_test",
                    dependencies={"exp_a": ("exp_b",), "exp_b": ("exp_a",)},
                )
            )

    def test_history_persists_across_db_reopen(self) -> None:
        snap1 = self.registry.current_snapshot()
        self.registry.publish_experiment(
            PublishExperimentRequest(
                expected_version=1,
                experiments=snap1.experiments,
                layers=snap1.layers,
                actor="operator",
                reason="reopen_check",
            )
        )
        reopened_db = InsoleVaultDB(db_path=self.db_path)
        reopened_reg = InsoleExpRegistryService(vault_db=reopened_db, seed_payload=self.seed)
        self.assertEqual(reopened_reg.current_snapshot().version, 2)
        self.assertEqual(len(reopened_reg.list_history()), 2)

    def test_unwritable_db_path_falls_back_without_crashing(self) -> None:
        blocker = Path(self.tmp_dir.name) / "regular_file_blocker"
        blocker.write_text("not_a_dir", encoding="utf-8")
        unwritable_db = InsoleVaultDB(db_path=blocker / "nested.sqlite")
        self.assertTrue(unwritable_db.degraded_memory_mode)
        reg = InsoleExpRegistryService(vault_db=unwritable_db, seed_payload=self.seed)
        snap = reg.current_snapshot()
        self.assertTrue(snap.degraded_memory_mode)
        self.assertEqual(snap.version, 1)


if __name__ == "__main__":
    unittest.main()
