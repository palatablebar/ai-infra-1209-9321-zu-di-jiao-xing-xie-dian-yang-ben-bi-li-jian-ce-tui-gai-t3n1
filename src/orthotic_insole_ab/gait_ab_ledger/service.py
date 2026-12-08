"""SHA-256 hash-chained A/B routing & breaker ledger with tamper check and atomic export."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from orthotic_insole_ab.gait_ab_ledger.contracts import (
    LedgerEntry,
    LedgerExportReceipt,
    LedgerVerificationResult,
)

GENESIS_PREV_HASH = "0" * 64


def compute_entry_hash(
    seq: int,
    entry_type: str,
    config_hash: str,
    prev_hash: str,
    payload: dict[str, Any],
    recorded_at_utc: str,
) -> str:
    """Compute canonical SHA-256 digest chaining current payload with prev_hash."""
    canonical = json.dumps(
        {
            "seq": seq,
            "entry_type": entry_type,
            "config_hash": config_hash,
            "prev_hash": prev_hash,
            "payload": payload,
            "recorded_at_utc": recorded_at_utc,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class GaitAbLedgerService:
    """Append-only hash-chained audit ledger with config_hash summary cache."""

    def __init__(
        self,
        active_config_hash: str = "bootstrap",
        vault_db: Any | None = None,
    ) -> None:
        self.active_config_hash = active_config_hash
        self._vault_db = vault_db
        self._entries: list[LedgerEntry] = []
        self._summary_cache: dict[str, dict[str, Any]] = {}
        self.cache_invalidations = 0
        if self._vault_db is not None:
            for raw in self._vault_db.load_ledger_entries():
                self._entries.append(
                    LedgerEntry(
                        seq=int(raw["seq"]),
                        entry_type=str(raw["entry_type"]),
                        config_hash=str(raw["config_hash"]),
                        prev_hash=str(raw["prev_hash"]),
                        entry_hash=str(raw["entry_hash"]),
                        payload=copy.deepcopy(raw["payload"]),
                        recorded_at_utc=str(raw["recorded_at_utc"]),
                    )
                )

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear cached ledger summary views upon registry config_hash update."""
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self.active_config_hash = new_config_hash
        self.cache_invalidations += 1
        return cleared

    @property
    def head_hash(self) -> str:
        return self._entries[-1].entry_hash if self._entries else GENESIS_PREV_HASH

    def append_record(
        self,
        entry_type: str,
        payload: dict[str, Any],
        config_hash: str | None = None,
        recorded_at_utc: str | None = None,
    ) -> LedgerEntry:
        """Append a new tamper-evident record chained to the previous entry hash."""
        if not entry_type or not entry_type.strip():
            raise ValueError("INVALID_PAYLOAD: entry_type is required")
        eff_hash = config_hash or self.active_config_hash
        seq = len(self._entries) + 1
        prev_hash = self.head_hash
        ts = recorded_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload_copy = copy.deepcopy(payload)
        entry_hash = compute_entry_hash(
            seq=seq,
            entry_type=entry_type,
            config_hash=eff_hash,
            prev_hash=prev_hash,
            payload=payload_copy,
            recorded_at_utc=ts,
        )
        entry = LedgerEntry(
            seq=seq,
            entry_type=entry_type,
            config_hash=eff_hash,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            payload=payload_copy,
            recorded_at_utc=ts,
        )
        self._entries.append(entry)
        self._summary_cache.pop(eff_hash, None)
        if self._vault_db is not None:
            self._vault_db.append_ledger_entry(entry.to_dict())
        return entry

    def entries(self) -> tuple[LedgerEntry, ...]:
        return tuple(self._entries)

    def summarize_for_config(self, config_hash: str | None = None) -> dict[str, Any]:
        """Return cached summary statistics for active or requested config_hash."""
        eff_hash = config_hash or self.active_config_hash
        cached = self._summary_cache.get(eff_hash)
        if cached is not None:
            return dict(cached, cache_hit=True)
        matched = [e for e in self._entries if e.config_hash == eff_hash]
        by_type: dict[str, int] = {}
        for item in matched:
            by_type[item.entry_type] = by_type.get(item.entry_type, 0) + 1
        summary = {
            "config_hash": eff_hash,
            "total_entries": len(self._entries),
            "matched_entries": len(matched),
            "by_type": by_type,
            "head_hash": self.head_hash,
            "cache_hit": False,
        }
        self._summary_cache[eff_hash] = summary
        return summary

    def verify_chain(
        self,
        external_entries: Sequence[LedgerEntry] | None = None,
    ) -> LedgerVerificationResult:
        """Verify sequential numbering, prev_hash linking, and SHA-256 entry hashes."""
        items = list(external_entries) if external_entries is not None else self._entries
        if not items:
            return LedgerVerificationResult(
                valid=True,
                total_entries=0,
                head_hash=GENESIS_PREV_HASH,
                reason_code="EMPTY_CHAIN_VALID",
            )

        expected_prev = GENESIS_PREV_HASH
        for idx, entry in enumerate(items, start=1):
            if entry.seq != idx:
                return LedgerVerificationResult(
                    valid=False,
                    total_entries=len(items),
                    head_hash=items[-1].entry_hash,
                    broken_seq=entry.seq,
                    reason_code="SEQ_GAP",
                    detail=f"Expected seq {idx}, got {entry.seq}",
                )
            if entry.prev_hash != expected_prev:
                return LedgerVerificationResult(
                    valid=False,
                    total_entries=len(items),
                    head_hash=items[-1].entry_hash,
                    broken_seq=entry.seq,
                    reason_code="PREV_LINK_BROKEN",
                    detail=f"seq={entry.seq} prev_hash mismatch",
                )
            recomputed = compute_entry_hash(
                seq=entry.seq,
                entry_type=entry.entry_type,
                config_hash=entry.config_hash,
                prev_hash=entry.prev_hash,
                payload=entry.payload,
                recorded_at_utc=entry.recorded_at_utc,
            )
            if recomputed != entry.entry_hash:
                return LedgerVerificationResult(
                    valid=False,
                    total_entries=len(items),
                    head_hash=items[-1].entry_hash,
                    broken_seq=entry.seq,
                    reason_code="HASH_MISMATCH",
                    detail=f"seq={entry.seq} payload or metadata tampered",
                )
            expected_prev = entry.entry_hash

        return LedgerVerificationResult(
            valid=True,
            total_entries=len(items),
            head_hash=expected_prev,
            reason_code="CHAIN_VALID",
        )

    def export_atomic_json(self, output_path: str | Path) -> LedgerExportReceipt:
        """Atomically export verified ledger JSON via tempfile + flush + fsync + os.replace."""
        verification = self.verify_chain()
        if not verification.valid:
            raise ValueError(
                f"LEDGER_TAMPERED: cannot export invalid chain ({verification.reason_code})"
            )
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "config_hash": self.active_config_hash,
            "head_hash": self.head_hash,
            "entry_count": len(self._entries),
            "verification": {
                "valid": verification.valid,
                "reason_code": verification.reason_code,
            },
            "entries": [e.to_dict() for e in self._entries],
        }
        raw_bytes = (
            json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        digest = hashlib.sha256(raw_bytes).hexdigest()

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(target.parent),
                prefix=".ledger_export_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(raw_bytes)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, str(target))
            tmp_path = None
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                os.unlink(tmp_path)

        return LedgerExportReceipt(
            output_path=str(target),
            entry_count=len(self._entries),
            head_hash=self.head_hash,
            config_hash=self.active_config_hash,
            export_sha256=digest,
            bytes_written=len(raw_bytes),
        )
