"""Unit tests for SHA-256 hash-chained A/B ledger, tamper detection, and atomic export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orthotic_insole_ab.gait_ab_ledger import (
    GENESIS_PREV_HASH,
    GaitAbLedgerService,
    LedgerEntry,
)


class TestGaitAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.ledger = GaitAbLedgerService(active_config_hash="cfg_v1")

    def test_hash_chain_links_and_verifies_valid_entries(self) -> None:
        e1 = self.ledger.append_record("ROUTE_DECISION", {"session_id": "GS-1", "arm": "A"})
        e2 = self.ledger.append_record("BREAKER_CHECK", {"blister_rate": 0.02})
        e3 = self.ledger.append_record("BREAKER_TRIP", {"voucher_id": "TV-99"})
        self.assertEqual(e1.prev_hash, GENESIS_PREV_HASH)
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        self.assertEqual(e3.prev_hash, e2.entry_hash)

        verif = self.ledger.verify_chain()
        self.assertTrue(verif.valid)
        self.assertEqual(verif.total_entries, 3)
        self.assertEqual(verif.head_hash, e3.entry_hash)

    def test_tamper_detection_identifies_modified_payload_and_broken_link(self) -> None:
        self.ledger.append_record("ROUTE_DECISION", {"session_id": "GS-1", "arm": "A"})
        self.ledger.append_record("ROUTE_DECISION", {"session_id": "GS-2", "arm": "B"})
        original = list(self.ledger.entries())

        tampered_entry = LedgerEntry(
            seq=original[0].seq,
            entry_type=original[0].entry_type,
            config_hash=original[0].config_hash,
            prev_hash=original[0].prev_hash,
            entry_hash=original[0].entry_hash,
            payload={"session_id": "GS-1", "arm": "TAMPERED"},
            recorded_at_utc=original[0].recorded_at_utc,
        )
        res = self.ledger.verify_chain([tampered_entry, original[1]])
        self.assertFalse(res.valid)
        self.assertEqual(res.broken_seq, 1)
        self.assertEqual(res.reason_code, "HASH_MISMATCH")

        broken_link = LedgerEntry(
            seq=original[1].seq,
            entry_type=original[1].entry_type,
            config_hash=original[1].config_hash,
            prev_hash="f" * 64,
            entry_hash=original[1].entry_hash,
            payload=original[1].payload,
            recorded_at_utc=original[1].recorded_at_utc,
        )
        res2 = self.ledger.verify_chain([original[0], broken_link])
        self.assertFalse(res2.valid)
        self.assertEqual(res2.broken_seq, 2)
        self.assertEqual(res2.reason_code, "PREV_LINK_BROKEN")

    def test_seq_gap_rejected_in_verification(self) -> None:
        e1 = self.ledger.append_record("ROUTE_DECISION", {"session_id": "GS-1"})
        e2 = self.ledger.append_record("ROUTE_DECISION", {"session_id": "GS-2"})
        gapped = LedgerEntry(
            seq=3,
            entry_type=e2.entry_type,
            config_hash=e2.config_hash,
            prev_hash=e2.prev_hash,
            entry_hash=e2.entry_hash,
            payload=e2.payload,
            recorded_at_utc=e2.recorded_at_utc,
        )
        res = self.ledger.verify_chain([e1, gapped])
        self.assertFalse(res.valid)
        self.assertEqual(res.reason_code, "SEQ_GAP")

    def test_atomic_json_export_roundtrip_and_no_leftover_tmp(self) -> None:
        self.ledger.append_record("ROUTE_DECISION", {"session_id": "GS-10", "arm": "carbon"})
        self.ledger.append_record("BATCH_EVAL", {"blister_rate": 0.01})
        with tempfile.TemporaryDirectory() as tmp_dir:
            target = Path(tmp_dir) / "nested" / "ledger_export.json"
            receipt = self.ledger.export_atomic_json(target)
            self.assertTrue(target.is_file())
            self.assertEqual(receipt.entry_count, 2)
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertTrue(loaded["verification"]["valid"])
            self.assertEqual(len(loaded["entries"]), 2)
            leftovers = [p for p in target.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_summarize_cache_and_invalidation_on_config_hash_change(self) -> None:
        self.ledger.append_record("ROUTE_DECISION", {"session_id": "GS-1"}, config_hash="cfg_v1")
        s1 = self.ledger.summarize_for_config("cfg_v1")
        s2 = self.ledger.summarize_for_config("cfg_v1")
        self.assertFalse(s1["cache_hit"])
        self.assertTrue(s2["cache_hit"])
        cleared = self.ledger.invalidate_cache("cfg_v2")
        self.assertEqual(cleared, 1)
        self.assertEqual(self.ledger.active_config_hash, "cfg_v2")

    def test_empty_chain_verification_valid(self) -> None:
        res = self.ledger.verify_chain()
        self.assertTrue(res.valid)
        self.assertEqual(res.reason_code, "EMPTY_CHAIN_VALID")
        self.assertEqual(res.head_hash, GENESIS_PREV_HASH)


if __name__ == "__main__":
    unittest.main()
