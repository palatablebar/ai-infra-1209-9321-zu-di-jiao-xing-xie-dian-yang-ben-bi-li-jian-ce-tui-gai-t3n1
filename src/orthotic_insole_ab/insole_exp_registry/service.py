"""Optimistic-lock experiment registry and config_hash cache invalidation broadcaster."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping

from orthotic_insole_ab.insole_db import InsoleVaultDB
from orthotic_insole_ab.insole_exp_registry.contracts import (
    CacheInvalidationTarget,
    PropagationReceipt,
    PublishExperimentRequest,
    RegistrySnapshotView,
)


def detect_experiment_dag_cycle(
    dependencies: Mapping[str, tuple[str, ...] | list[str]],
) -> list[str] | None:
    """Detect cycles in experiment prerequisite DAG; returns cycle path or None."""
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(dependencies.get(node, ())):
            st = state.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
            if st == 0:
                found = dfs(nxt)
                if found is not None:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for key in sorted(dependencies):
        if state.get(key, 0) == 0:
            cycle = dfs(key)
            if cycle is not None:
                return cycle
    return None


class InsoleExpRegistryService:
    """Manages versioned experiment configs, breaker persistence, and downstream invalidation."""

    def __init__(
        self,
        vault_db: InsoleVaultDB,
        seed_path: str | Path | None = None,
        seed_payload: dict[str, Any] | None = None,
    ) -> None:
        self.vault_db = vault_db
        self._targets: dict[str, CacheInvalidationTarget] = {}
        self.propagation_history: list[PropagationReceipt] = []

        if seed_payload is not None:
            initial = copy.deepcopy(seed_payload)
        elif seed_path is not None and Path(seed_path).is_file():
            initial = json.loads(Path(seed_path).read_text(encoding="utf-8"))
        else:
            initial = {
                "version": 1,
                "baseline_arm_id": "baseline_eva_support",
                "layers": [],
                "experiments": [],
            }

        initial_breaker = {
            "tripped_layers": {},
            "last_voucher": None,
        }
        self._bootstrapped_state = self.vault_db.bootstrap_if_empty(
            initial_snapshot=initial,
            initial_breaker_state=initial_breaker,
        )

    def register_invalidation_target(
        self,
        module_name: str,
        target: CacheInvalidationTarget,
    ) -> None:
        """Register a downstream module that caches state keyed by config_hash."""
        self._targets[module_name] = target
        current = self.current_snapshot()
        target.invalidate_cache(current.config_hash)

    def _broadcast_invalidation(
        self,
        previous_hash: str,
        new_hash: str,
        version: int,
        event_type: str,
    ) -> PropagationReceipt:
        counts: dict[str, int] = {}
        for name, target in sorted(self._targets.items()):
            counts[name] = target.invalidate_cache(new_hash)
        receipt = PropagationReceipt(
            version=version,
            previous_config_hash=previous_hash,
            new_config_hash=new_hash,
            event_type=event_type,
            invalidated_modules=counts,
            degraded_memory_mode=self.vault_db.degraded_memory_mode,
        )
        self.propagation_history.append(receipt)
        return receipt

    def current_snapshot(self) -> RegistrySnapshotView:
        """Load the latest persisted registry snapshot view."""
        state = self.vault_db.load_state()
        if state is None:
            raise RuntimeError("Registry state unavailable")
        snap = state["snapshot"]
        return RegistrySnapshotView(
            version=int(state["version"]),
            config_hash=str(state["config_hash"]),
            baseline_arm_id=str(snap.get("baseline_arm_id", "baseline_eva_support")),
            experiments=tuple(copy.deepcopy(snap.get("experiments", []))),
            layers=tuple(copy.deepcopy(snap.get("layers", []))),
            breaker_state=copy.deepcopy(state["breaker_state"]),
            updated_at_utc=str(state["updated_at_utc"]),
            degraded_memory_mode=self.vault_db.degraded_memory_mode,
        )

    def publish_experiment(
        self,
        request: PublishExperimentRequest,
    ) -> tuple[RegistrySnapshotView, PropagationReceipt]:
        """Publish updated experiment rules using BEGIN IMMEDIATE optimistic version lock."""
        request.validate()
        if request.dependencies:
            cycle = detect_experiment_dag_cycle(request.dependencies)
            if cycle is not None:
                raise ValueError(
                    f"EXPERIMENT_DAG_CYCLE: cyclic dependency detected: {' -> '.join(cycle)}"
                )

        prev_state = self.current_snapshot()
        new_snapshot = {
            "version": request.expected_version + 1,
            "baseline_arm_id": request.baseline_arm_id,
            "layers": [copy.deepcopy(item) for item in request.layers],
            "experiments": [copy.deepcopy(item) for item in request.experiments],
        }
        updated = self.vault_db.commit_transition(
            expected_version=request.expected_version,
            new_snapshot=new_snapshot,
            new_breaker_state=prev_state.breaker_state,
            event_type="EXPERIMENT_PUBLISH",
            actor=request.actor,
            reason=request.reason,
        )
        receipt = self._broadcast_invalidation(
            previous_hash=prev_state.config_hash,
            new_hash=str(updated["config_hash"]),
            version=int(updated["version"]),
            event_type="EXPERIMENT_PUBLISH",
        )
        return self.current_snapshot(), receipt

    def record_breaker_trip(
        self,
        expected_version: int,
        layer_id: str,
        voucher_dict: dict[str, Any],
        actor: str = "remake_breaker_gate",
    ) -> tuple[RegistrySnapshotView, PropagationReceipt]:
        """Atomically persist circuit-breaker trip & revert active layer to baseline."""
        prev_state = self.current_snapshot()
        new_snapshot = {
            "version": expected_version + 1,
            "baseline_arm_id": prev_state.baseline_arm_id,
            "layers": [copy.deepcopy(item) for item in prev_state.layers],
            "experiments": [copy.deepcopy(item) for item in prev_state.experiments],
        }
        for exp in new_snapshot["experiments"]:
            if exp.get("layer_id") == layer_id:
                exp["status"] = "TRIPPED_BASELINE"
                exp["tripped_to_baseline"] = True

        new_breaker = copy.deepcopy(prev_state.breaker_state)
        tripped_map = dict(new_breaker.get("tripped_layers", {}))
        tripped_map[layer_id] = voucher_dict
        new_breaker["tripped_layers"] = tripped_map
        new_breaker["last_voucher"] = voucher_dict

        updated = self.vault_db.commit_transition(
            expected_version=expected_version,
            new_snapshot=new_snapshot,
            new_breaker_state=new_breaker,
            event_type="BREAKER_TRIP",
            actor=actor,
            reason=f"Breaker tripped on layer {layer_id}",
        )
        receipt = self._broadcast_invalidation(
            previous_hash=prev_state.config_hash,
            new_hash=str(updated["config_hash"]),
            version=int(updated["version"]),
            event_type="BREAKER_TRIP",
        )
        return self.current_snapshot(), receipt

    def list_history(self) -> list[dict[str, Any]]:
        """Return version audit history from vault DB."""
        return self.vault_db.list_history()
