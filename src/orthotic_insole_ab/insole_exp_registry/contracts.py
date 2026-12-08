"""Data contracts for optimistic-locked experiment registry and cache propagation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


class CacheInvalidationTarget(Protocol):
    """Protocol implemented by downstream modules supporting config_hash invalidation."""

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear stale entries and record the active config_hash."""


@dataclass(frozen=True)
class PublishExperimentRequest:
    """Versioned experiment snapshot update submitted under optimistic locking."""

    expected_version: int
    experiments: tuple[dict[str, Any], ...]
    layers: tuple[dict[str, Any], ...]
    actor: str
    reason: str
    baseline_arm_id: str = "baseline_eva_support"
    dependencies: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def validate(self) -> None:
        if self.expected_version < 1:
            raise ValueError("INVALID_PAYLOAD: expected_version must be >= 1")
        if not self.actor or not self.actor.strip():
            raise ValueError("INVALID_PAYLOAD: actor is required")
        if not self.experiments:
            raise ValueError("INVALID_PAYLOAD: experiments cannot be empty")


@dataclass(frozen=True)
class PropagationReceipt:
    """Confirmation of registry transition and downstream cache invalidation broadcast."""

    version: int
    previous_config_hash: str
    new_config_hash: str
    event_type: str
    invalidated_modules: dict[str, int]
    degraded_memory_mode: bool


@dataclass(frozen=True)
class RegistrySnapshotView:
    """Read-only view of the currently active registry state."""

    version: int
    config_hash: str
    baseline_arm_id: str
    experiments: tuple[dict[str, Any], ...]
    layers: tuple[dict[str, Any], ...]
    breaker_state: dict[str, Any]
    updated_at_utc: str
    degraded_memory_mode: bool
