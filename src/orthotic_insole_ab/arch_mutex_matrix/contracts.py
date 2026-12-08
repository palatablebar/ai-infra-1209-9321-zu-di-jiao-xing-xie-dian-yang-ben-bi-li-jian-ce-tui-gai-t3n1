"""Data contracts for orthotic mutex experiment domain arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class MutexRuleSpec:
    """Mutual-exclusion experiment rule covering an arch domain, bucket slice, and UTC window."""

    experiment_id: str
    layer_id: str
    domain_id: str
    priority_rank: int
    bucket_start: int
    bucket_end: int
    effective_start_utc: str
    effective_end_utc: str
    arch_targets: tuple[str, ...]
    status: str = "ACTIVE"

    def validate(self) -> None:
        if not self.experiment_id or not self.domain_id:
            raise ValueError("INVALID_PAYLOAD: experiment_id and domain_id are required")
        if self.bucket_start < 0 or self.bucket_start >= self.bucket_end:
            raise ValueError(
                f"INVALID_PAYLOAD: invalid bucket slice [{self.bucket_start}, {self.bucket_end})"
            )
        if not self.arch_targets:
            raise ValueError("INVALID_PAYLOAD: arch_targets cannot be empty")


@dataclass(frozen=True)
class ScheduleOverlapConflict:
    """Detected overlap between two active mutex rules in the same domain and bucket range."""

    domain_id: str
    rule_a: str
    rule_b: str
    overlap_start_utc: str
    overlap_end_utc: str
    overlap_bucket_start: int
    overlap_bucket_end: int
    code: str = "SCHEDULE_OVERLAP"


@dataclass(frozen=True)
class SuppressedRuleNote:
    """Record explaining why a competing rule was shadowed during arbitration."""

    experiment_id: str
    priority_rank: int
    reason: str


@dataclass(frozen=True)
class ArbitrationResult:
    """Deterministic arbitration verdict for a domain/arch/bucket/timestamp query."""

    domain_id: str
    foot_arch_type: str
    bucket_id: int
    evaluated_at_utc: str
    config_hash: str
    winning_experiment_id: str | None
    winning_layer_id: str | None
    winning_priority: int | None
    suppressed_rules: tuple[SuppressedRuleNote, ...] = field(default_factory=tuple)
    schedule_conflicts: tuple[ScheduleOverlapConflict, ...] = field(default_factory=tuple)
    cache_hit: bool = False


@dataclass(frozen=True)
class MatrixCacheStats:
    """Cache telemetry for config_hash invalidation tracking."""

    active_config_hash: str
    entries_count: int
    cache_hits: int
    cache_misses: int
    invalidations: int
