"""Mutex priority arbitration and UTC half-open [start, end) schedule conflict detector."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, Sequence

from orthotic_insole_ab.arch_mutex_matrix.contracts import (
    ArbitrationResult,
    MatrixCacheStats,
    MutexRuleSpec,
    ScheduleOverlapConflict,
    SuppressedRuleNote,
)


def parse_utc_timestamp(ts_str: str) -> datetime:
    """Parse ISO-8601 timestamp (Z or explicit offset) and normalize to UTC."""
    text = ts_str.strip()
    if not text:
        raise ValueError("INVALID_PAYLOAD: timestamp cannot be empty")
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    """Format UTC datetime consistently with Z suffix."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_half_open_overlap(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> tuple[datetime, datetime] | None:
    """Return overlapping [start, end) interval if max(start) < min(end), else None.

    Adjacent windows [t0, t1) and [t1, t2) yield None because boundary t1 belongs
    exclusively to the second interval.
    """
    if start_a >= end_a or start_b >= end_b:
        raise ValueError("INVALID_PAYLOAD: half-open window requires start < end")
    overlap_start = max(start_a, start_b)
    overlap_end = min(end_a, end_b)
    if overlap_start < overlap_end:
        return overlap_start, overlap_end
    return None


def _rule_sort_key(rule: MutexRuleSpec) -> tuple[int, int, str]:
    """Canonical total ordering independent of input sequence order."""
    bucket_span = rule.bucket_end - rule.bucket_start
    return (rule.priority_rank, -bucket_span, rule.experiment_id)


class ArchMutexMatrixService:
    """Arbitrates mutually exclusive orthotic experiment rules with config_hash caching."""

    def __init__(self, active_config_hash: str = "bootstrap") -> None:
        self.active_config_hash = active_config_hash
        self._cache: dict[tuple[str, str, str, int, str], ArbitrationResult] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Purge cached arbitration decisions when registry config_hash changes."""
        cleared = len(self._cache)
        self._cache.clear()
        self.active_config_hash = new_config_hash
        self._invalidations += 1
        return cleared

    def cache_stats(self) -> MatrixCacheStats:
        return MatrixCacheStats(
            active_config_hash=self.active_config_hash,
            entries_count=len(self._cache),
            cache_hits=self._cache_hits,
            cache_misses=self._cache_misses,
            invalidations=self._invalidations,
        )

    def detect_schedule_overlaps(
        self,
        rules: Sequence[MutexRuleSpec],
    ) -> tuple[ScheduleOverlapConflict, ...]:
        """Detect pairwise half-open UTC schedule & bucket overlaps among active rules."""
        parsed_windows: dict[str, tuple[datetime, datetime]] = {}
        active_rules: list[MutexRuleSpec] = []
        for rule in rules:
            rule.validate()
            s_dt = parse_utc_timestamp(rule.effective_start_utc)
            e_dt = parse_utc_timestamp(rule.effective_end_utc)
            if s_dt >= e_dt:
                raise ValueError(
                    f"INVALID_PAYLOAD: rule {rule.experiment_id} has start >= end"
                )
            parsed_windows[rule.experiment_id] = (s_dt, e_dt)
            if rule.status.upper() == "ACTIVE":
                active_rules.append(rule)

        ordered = sorted(active_rules, key=_rule_sort_key)
        conflicts: list[ScheduleOverlapConflict] = []
        for idx in range(len(ordered)):
            ra = ordered[idx]
            sa, ea = parsed_windows[ra.experiment_id]
            for jdx in range(idx + 1, len(ordered)):
                rb = ordered[jdx]
                if ra.domain_id != rb.domain_id:
                    continue
                if not (set(ra.arch_targets) & set(rb.arch_targets)):
                    continue
                b_start = max(ra.bucket_start, rb.bucket_start)
                b_end = min(ra.bucket_end, rb.bucket_end)
                if b_start >= b_end:
                    continue
                sb, eb = parsed_windows[rb.experiment_id]
                overlap = compute_half_open_overlap(sa, ea, sb, eb)
                if overlap is not None:
                    conflicts.append(
                        ScheduleOverlapConflict(
                            domain_id=ra.domain_id,
                            rule_a=ra.experiment_id,
                            rule_b=rb.experiment_id,
                            overlap_start_utc=format_utc_iso(overlap[0]),
                            overlap_end_utc=format_utc_iso(overlap[1]),
                            overlap_bucket_start=b_start,
                            overlap_bucket_end=b_end,
                        )
                    )
        return tuple(conflicts)

    def arbitrate(
        self,
        domain_id: str,
        foot_arch_type: str,
        bucket_id: int,
        eval_time_utc: str,
        rules: Iterable[MutexRuleSpec],
        config_hash: str | None = None,
    ) -> ArbitrationResult:
        """Select the highest-priority active rule covering (domain, arch, bucket, time).

        Result is strictly invariant to rule permutation order.
        """
        effective_hash = config_hash or self.active_config_hash
        if effective_hash != self.active_config_hash:
            self.invalidate_cache(effective_hash)

        eval_dt = parse_utc_timestamp(eval_time_utc)
        eval_key = format_utc_iso(eval_dt)
        cache_key = (effective_hash, domain_id, foot_arch_type, bucket_id, eval_key)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache_hits += 1
            return ArbitrationResult(
                domain_id=cached.domain_id,
                foot_arch_type=cached.foot_arch_type,
                bucket_id=cached.bucket_id,
                evaluated_at_utc=cached.evaluated_at_utc,
                config_hash=cached.config_hash,
                winning_experiment_id=cached.winning_experiment_id,
                winning_layer_id=cached.winning_layer_id,
                winning_priority=cached.winning_priority,
                suppressed_rules=cached.suppressed_rules,
                schedule_conflicts=cached.schedule_conflicts,
                cache_hit=True,
            )

        self._cache_misses += 1
        rule_list = list(rules)
        conflicts = self.detect_schedule_overlaps(rule_list)
        domain_conflicts = tuple(c for c in conflicts if c.domain_id == domain_id)

        eligible: list[MutexRuleSpec] = []
        suppressed: list[SuppressedRuleNote] = []

        for rule in sorted(rule_list, key=_rule_sort_key):
            if rule.domain_id != domain_id:
                continue
            if rule.status.upper() != "ACTIVE":
                suppressed.append(
                    SuppressedRuleNote(
                        experiment_id=rule.experiment_id,
                        priority_rank=rule.priority_rank,
                        reason=f"INACTIVE_STATUS:{rule.status}",
                    )
                )
                continue
            if foot_arch_type not in rule.arch_targets:
                suppressed.append(
                    SuppressedRuleNote(
                        experiment_id=rule.experiment_id,
                        priority_rank=rule.priority_rank,
                        reason=f"ARCH_MISMATCH:{foot_arch_type}",
                    )
                )
                continue
            if not (rule.bucket_start <= bucket_id < rule.bucket_end):
                suppressed.append(
                    SuppressedRuleNote(
                        experiment_id=rule.experiment_id,
                        priority_rank=rule.priority_rank,
                        reason=f"OUTSIDE_BUCKET_SLICE:{bucket_id}",
                    )
                )
                continue
            start_dt = parse_utc_timestamp(rule.effective_start_utc)
            end_dt = parse_utc_timestamp(rule.effective_end_utc)
            if not (start_dt <= eval_dt < end_dt):
                suppressed.append(
                    SuppressedRuleNote(
                        experiment_id=rule.experiment_id,
                        priority_rank=rule.priority_rank,
                        reason="OUTSIDE_EFFECTIVE_UTC_WINDOW",
                    )
                )
                continue
            eligible.append(rule)

        eligible.sort(key=_rule_sort_key)
        winner = eligible[0] if eligible else None
        for shadowed in eligible[1:]:
            suppressed.append(
                SuppressedRuleNote(
                    experiment_id=shadowed.experiment_id,
                    priority_rank=shadowed.priority_rank,
                    reason=f"SHADOWED_BY:{winner.experiment_id}" if winner else "SHADOWED",
                )
            )

        suppressed.sort(key=lambda item: (item.priority_rank, item.experiment_id, item.reason))
        result = ArbitrationResult(
            domain_id=domain_id,
            foot_arch_type=foot_arch_type,
            bucket_id=bucket_id,
            evaluated_at_utc=eval_key,
            config_hash=effective_hash,
            winning_experiment_id=winner.experiment_id if winner else None,
            winning_layer_id=winner.layer_id if winner else None,
            winning_priority=winner.priority_rank if winner else None,
            suppressed_rules=tuple(suppressed),
            schedule_conflicts=domain_conflicts,
            cache_hit=False,
        )
        self._cache[cache_key] = result
        return result
