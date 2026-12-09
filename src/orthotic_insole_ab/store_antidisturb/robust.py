"""Deterministic robust statistics, weighted moments, drift detector, and digest helpers.

Pure Python standard library. Every routine is order-preserving and seed-free so that
replays on the same input bytes produce identical results across runs and machines.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Iterable, Sequence


def canonical_json_digest(payload: object) -> str:
    """SHA-256 over canonical JSON (sort keys, no whitespace, ensure ascii)."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_json_default)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _json_default(obj: object) -> object:
    if isinstance(obj, (tuple, list)):
        return list(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError("canonical digest requires finite floats")
        return obj
    if hasattr(obj, "asdict"):
        return obj.asdict()
    if hasattr(obj, "__dict__"):
        return vars(obj)
    raise TypeError(f"Object not canonical-JSON serializable: {type(obj)!r}")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def median(values: Sequence[float]) -> float:
    """Median with deterministic even-count averaging."""
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    if n == 0:
        raise ValueError("median requires at least one value")
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def mad_scale(values: Sequence[float], center: float | None = None, floor: float = 0.0) -> float:
    """Robust scale 1.4826 * MAD, with an absolute sensor-noise floor."""
    if not values:
        raise ValueError("mad_scale requires at least one value")
    center_val = median(values) if center is None else float(center)
    mad = median([abs(float(v) - center_val) for v in values])
    return max(1.4826 * mad, float(floor))


def robust_z(value: float, center: float, scale: float) -> float:
    """Robust z-score with a guaranteed-positive scale."""
    if scale <= 0.0 or not math.isfinite(scale):
        raise ValueError("robust scale must be positive finite")
    return (float(value) - float(center)) / scale


def weighted_mean(values: Sequence[float], weights: Sequence[float]) -> float:
    if len(values) != len(weights) or not values:
        raise ValueError("weighted_mean requires matching non-empty sequences")
    total_w = sum(float(w) for w in weights)
    if total_w <= 0.0:
        raise ValueError("weighted_mean requires positive total weight")
    return sum(float(v) * float(w) for v, w in zip(values, weights)) / total_w


def weighted_population_variance(values: Sequence[float], weights: Sequence[float], mean: float | None = None) -> float:
    """Reliability-weighted population variance with normalized weights."""
    if len(values) != len(weights) or not values:
        raise ValueError("weighted variance requires matching non-empty sequences")
    total_w = sum(float(w) for w in weights)
    if total_w <= 0.0:
        raise ValueError("weighted variance requires positive total weight")
    mu = weighted_mean(values, weights) if mean is None else float(mean)
    return max(0.0, sum(float(w) * (float(v) - mu) ** 2 for v, w in zip(values, weights)) / total_w)


def find_consecutive_runs(flags: Sequence[bool], min_length: int) -> tuple[tuple[int, int], ...]:
    """Return maximal inclusive [start, end] runs of True flags with length >= min_length."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for idx, flag in enumerate(flags):
        if flag and start is None:
            start = idx
        elif not flag and start is not None:
            if idx - start >= min_length:
                runs.append((start, idx - 1))
            start = None
    if start is not None and len(flags) - start >= min_length:
        runs.append((start, len(flags) - 1))
    return tuple(runs)


def windowed_event_alarm(
    events: Sequence[int],
    window: int,
    min_events: int,
    rate_limit: float,
) -> int | None:
    """First index at which a trailing window contains enough events above rate limit.

    Deterministic O(n*W) detector used by the slow-drift channel. Returns the alarm
    index (inclusive) or None when no window fires.
    """
    if window <= 0 or min_events <= 0:
        raise ValueError("window and min_events must be positive")
    for end in range(len(events)):
        lo = max(0, end - window + 1)
        window_events = sum(int(v) for v in events[lo : end + 1])
        window_len = end - lo + 1
        if window_events >= min_events and (window_events / window_len) > rate_limit:
            return end
    return None


def cusum_series(events: Sequence[int], slack: float = 0.25, threshold: float = 3.0) -> tuple[list[float], int | None]:
    """One-sided CUSUM accumulation of binary events; returns series and first alarm index."""
    scores: list[float] = []
    state = 0.0
    alarm_at: int | None = None
    for idx, event in enumerate(events):
        state = max(0.0, state + float(int(event)) - float(slack))
        scores.append(state)
        if alarm_at is None and state >= threshold:
            alarm_at = idx
    return scores, alarm_at


def lcg_values(count: int, seed: int, modulus: int = 1 << 31) -> list[float]:
    """Deterministic Lehmer-style LCG uniform values in [0, 1); no random module."""
    state = int(seed) % modulus
    out: list[float] = []
    for _ in range(count):
        state = (state * 1103515245 + 12345) % modulus
        out.append(state / modulus)
    return out


def round_f(value: float, digits: int = 6) -> float:
    return round(float(value), digits)
