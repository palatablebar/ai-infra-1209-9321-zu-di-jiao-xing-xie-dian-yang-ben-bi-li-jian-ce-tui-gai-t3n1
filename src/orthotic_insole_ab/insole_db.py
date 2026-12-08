"""SQLite WAL vault store with optimistic version locking and unwritable-path fallback."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StaleVersionError(RuntimeError):
    """Raised when a registry commit carries an outdated optimistic version."""

    def __init__(self, expected_version: int, actual_version: int, message: str = "") -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        detail = message or (
            f"VERSION_CONFLICT: expected version {expected_version}, actual version {actual_version}"
        )
        super().__init__(detail)


def compute_canonical_hash(payload: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 hex digest over canonical JSON serialization."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class InsoleVaultDB:
    """Persistent WAL SQLite vault with automatic in-memory fallback when DB path is unwritable."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw_path = str(db_path or os.environ.get("INSOLE_VAULT_DB", "/tmp/orthotic_insole_ab_vault.sqlite"))
        self.db_path = Path(raw_path)
        self._lock = threading.RLock()
        self.degraded_memory_mode = False
        self.fallback_reason: str | None = None
        self._mem_state: dict[str, Any] | None = None
        self._mem_history: list[dict[str, Any]] = []
        self._mem_ledger: list[dict[str, Any]] = []
        self._initialize_backend()

    def _initialize_backend(self) -> None:
        try:
            parent = self.db_path.parent
            if parent.exists() and not parent.is_dir():
                raise NotADirectoryError(f"DB parent path is not a directory: {parent}")
            parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA foreign_keys=ON;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS registry_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        version INTEGER NOT NULL,
                        config_hash TEXT NOT NULL,
                        snapshot_json TEXT NOT NULL,
                        breaker_state_json TEXT NOT NULL,
                        updated_at_utc TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS registry_history (
                        version INTEGER PRIMARY KEY,
                        config_hash TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        snapshot_json TEXT NOT NULL,
                        breaker_state_json TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ledger_entries (
                        seq INTEGER PRIMARY KEY,
                        entry_type TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        prev_hash TEXT NOT NULL,
                        entry_hash TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        recorded_at_utc TEXT NOT NULL
                    );
                    """
                )
                conn.commit()
        except (OSError, sqlite3.Error) as exc:
            self.degraded_memory_mode = True
            self.fallback_reason = f"{type(exc).__name__}: {exc}"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def bootstrap_if_empty(
        self,
        initial_snapshot: dict[str, Any],
        initial_breaker_state: dict[str, Any],
        actor: str = "system_bootstrap",
    ) -> dict[str, Any]:
        """Seed version=1 state if vault is empty; otherwise return existing state."""
        with self._lock:
            existing = self.load_state()
            if existing is not None:
                return existing

            version = int(initial_snapshot.get("version", 1))
            config_hash = compute_canonical_hash(
                {"version": version, "snapshot": initial_snapshot, "breaker": initial_breaker_state}
            )
            now = utc_now_iso()
            snap_json = json.dumps(initial_snapshot, sort_keys=True, ensure_ascii=False)
            brk_json = json.dumps(initial_breaker_state, sort_keys=True, ensure_ascii=False)

            if self.degraded_memory_mode:
                self._mem_state = {
                    "version": version,
                    "config_hash": config_hash,
                    "snapshot": copy.deepcopy(initial_snapshot),
                    "breaker_state": copy.deepcopy(initial_breaker_state),
                    "updated_at_utc": now,
                }
                self._mem_history.append(
                    {
                        "version": version,
                        "config_hash": config_hash,
                        "event_type": "BOOTSTRAP",
                        "actor": actor,
                        "reason": "initial_seed",
                        "created_at_utc": now,
                    }
                )
                return copy.deepcopy(self._mem_state)

            try:
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT version FROM registry_state WHERE id = 1").fetchone()
                    if row is None:
                        conn.execute(
                            """
                            INSERT INTO registry_state
                            (id, version, config_hash, snapshot_json, breaker_state_json, updated_at_utc)
                            VALUES (1, ?, ?, ?, ?, ?)
                            """,
                            (version, config_hash, snap_json, brk_json, now),
                        )
                        conn.execute(
                            """
                            INSERT INTO registry_history
                            (version, config_hash, event_type, actor, reason, snapshot_json, breaker_state_json, created_at_utc)
                            VALUES (?, ?, 'BOOTSTRAP', ?, 'initial_seed', ?, ?, ?)
                            """,
                            (version, config_hash, actor, snap_json, brk_json, now),
                        )
                    conn.commit()
                loaded = self.load_state()
                assert loaded is not None
                return loaded
            except sqlite3.Error as exc:
                self._switch_to_memory(exc)
                return self.bootstrap_if_empty(initial_snapshot, initial_breaker_state, actor=actor)

    def _switch_to_memory(self, exc: Exception) -> None:
        self.degraded_memory_mode = True
        self.fallback_reason = f"{type(exc).__name__}: {exc}"

    def load_state(self) -> dict[str, Any] | None:
        """Load current active experiment snapshot and breaker state."""
        with self._lock:
            if self.degraded_memory_mode:
                return copy.deepcopy(self._mem_state)
            try:
                with self._connect() as conn:
                    row = conn.execute(
                        """
                        SELECT version, config_hash, snapshot_json, breaker_state_json, updated_at_utc
                        FROM registry_state WHERE id = 1
                        """
                    ).fetchone()
                    if row is None:
                        return None
                    return {
                        "version": int(row["version"]),
                        "config_hash": str(row["config_hash"]),
                        "snapshot": json.loads(row["snapshot_json"]),
                        "breaker_state": json.loads(row["breaker_state_json"]),
                        "updated_at_utc": str(row["updated_at_utc"]),
                    }
            except sqlite3.Error as exc:
                self._switch_to_memory(exc)
                return copy.deepcopy(self._mem_state)

    def commit_transition(
        self,
        expected_version: int,
        new_snapshot: dict[str, Any],
        new_breaker_state: dict[str, Any],
        event_type: str,
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        """Atomically advance version under BEGIN IMMEDIATE optimistic lock."""
        with self._lock:
            if self.degraded_memory_mode:
                if self._mem_state is None:
                    raise StaleVersionError(expected_version, 0, "Registry not bootstrapped")
                actual = int(self._mem_state["version"])
                if expected_version != actual:
                    raise StaleVersionError(expected_version, actual)
                next_version = actual + 1
                snap_copy = copy.deepcopy(new_snapshot)
                snap_copy["version"] = next_version
                brk_copy = copy.deepcopy(new_breaker_state)
                config_hash = compute_canonical_hash(
                    {"version": next_version, "snapshot": snap_copy, "breaker": brk_copy}
                )
                now = utc_now_iso()
                self._mem_state = {
                    "version": next_version,
                    "config_hash": config_hash,
                    "snapshot": snap_copy,
                    "breaker_state": brk_copy,
                    "updated_at_utc": now,
                }
                self._mem_history.append(
                    {
                        "version": next_version,
                        "config_hash": config_hash,
                        "event_type": event_type,
                        "actor": actor,
                        "reason": reason,
                        "created_at_utc": now,
                    }
                )
                return copy.deepcopy(self._mem_state)

            try:
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT version FROM registry_state WHERE id = 1").fetchone()
                    actual = int(row["version"]) if row is not None else 0
                    if expected_version != actual:
                        conn.execute("ROLLBACK")
                        raise StaleVersionError(expected_version, actual)
                    next_version = actual + 1
                    snap_copy = copy.deepcopy(new_snapshot)
                    snap_copy["version"] = next_version
                    brk_copy = copy.deepcopy(new_breaker_state)
                    config_hash = compute_canonical_hash(
                        {"version": next_version, "snapshot": snap_copy, "breaker": brk_copy}
                    )
                    now = utc_now_iso()
                    snap_json = json.dumps(snap_copy, sort_keys=True, ensure_ascii=False)
                    brk_json = json.dumps(brk_copy, sort_keys=True, ensure_ascii=False)
                    conn.execute(
                        """
                        UPDATE registry_state
                        SET version = ?, config_hash = ?, snapshot_json = ?, breaker_state_json = ?, updated_at_utc = ?
                        WHERE id = 1
                        """,
                        (next_version, config_hash, snap_json, brk_json, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO registry_history
                        (version, config_hash, event_type, actor, reason, snapshot_json, breaker_state_json, created_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (next_version, config_hash, event_type, actor, reason, snap_json, brk_json, now),
                    )
                    conn.commit()
                    return {
                        "version": next_version,
                        "config_hash": config_hash,
                        "snapshot": snap_copy,
                        "breaker_state": brk_copy,
                        "updated_at_utc": now,
                    }
            except StaleVersionError:
                raise
            except sqlite3.Error as exc:
                self._switch_to_memory(exc)
                return self.commit_transition(
                    expected_version, new_snapshot, new_breaker_state, event_type, actor, reason
                )

    def list_history(self) -> list[dict[str, Any]]:
        """Return chronological version transition history."""
        with self._lock:
            if self.degraded_memory_mode:
                return copy.deepcopy(self._mem_history)
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT version, config_hash, event_type, actor, reason, created_at_utc
                        FROM registry_history ORDER BY version ASC
                        """
                    ).fetchall()
                    return [dict(r) for r in rows]
            except sqlite3.Error as exc:
                self._switch_to_memory(exc)
                return copy.deepcopy(self._mem_history)

    def append_ledger_entry(self, entry: dict[str, Any]) -> None:
        """Persist a hash-chained ledger entry."""
        with self._lock:
            if self.degraded_memory_mode:
                self._mem_ledger.append(copy.deepcopy(entry))
                return
            try:
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO ledger_entries
                        (seq, entry_type, config_hash, prev_hash, entry_hash, payload_json, recorded_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            int(entry["seq"]),
                            str(entry["entry_type"]),
                            str(entry["config_hash"]),
                            str(entry["prev_hash"]),
                            str(entry["entry_hash"]),
                            json.dumps(entry["payload"], sort_keys=True, ensure_ascii=False),
                            str(entry["recorded_at_utc"]),
                        ),
                    )
                    conn.commit()
            except sqlite3.Error as exc:
                self._switch_to_memory(exc)
                self._mem_ledger.append(copy.deepcopy(entry))

    def load_ledger_entries(self) -> list[dict[str, Any]]:
        """Load persisted hash-chained ledger entries in sequence order."""
        with self._lock:
            if self.degraded_memory_mode:
                return copy.deepcopy(self._mem_ledger)
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT seq, entry_type, config_hash, prev_hash, entry_hash, payload_json, recorded_at_utc
                        FROM ledger_entries ORDER BY seq ASC
                        """
                    ).fetchall()
                    return [
                        {
                            "seq": int(r["seq"]),
                            "entry_type": str(r["entry_type"]),
                            "config_hash": str(r["config_hash"]),
                            "prev_hash": str(r["prev_hash"]),
                            "entry_hash": str(r["entry_hash"]),
                            "payload": json.loads(r["payload_json"]),
                            "recorded_at_utc": str(r["recorded_at_utc"]),
                        }
                        for r in rows
                    ]
            except sqlite3.Error as exc:
                self._switch_to_memory(exc)
                return copy.deepcopy(self._mem_ledger)
