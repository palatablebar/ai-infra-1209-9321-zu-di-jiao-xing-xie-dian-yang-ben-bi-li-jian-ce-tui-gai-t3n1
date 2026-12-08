"""Data contracts for tamper-evident A/B routing and circuit-breaker ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerEntry:
    """Immutable hash-chained audit entry."""

    seq: int
    entry_type: str
    config_hash: str
    prev_hash: str
    entry_hash: str
    payload: dict[str, Any]
    recorded_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "entry_type": self.entry_type,
            "config_hash": self.config_hash,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "payload": self.payload,
            "recorded_at_utc": self.recorded_at_utc,
        }


@dataclass(frozen=True)
class LedgerVerificationResult:
    """Result of full hash-chain integrity verification."""

    valid: bool
    total_entries: int
    head_hash: str
    broken_seq: int | None = None
    reason_code: str = "CHAIN_VALID"
    detail: str = ""


@dataclass(frozen=True)
class LedgerExportReceipt:
    """Confirmation of atomic temp-file + fsync + replace JSON export."""

    output_path: str
    entry_count: int
    head_hash: str
    config_hash: str
    export_sha256: str
    bytes_written: int
    extra_meta: dict[str, Any] = field(default_factory=dict)
