"""Argparse CLI entrypoint for orthotic_insole_ab routing, evaluation, and demos."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from orthotic_insole_ab.pipeline import OrthoticAbPipeline, load_json_file
from orthotic_insole_ab.store_antidisturb.runner import (
    repo_root as antidisturb_repo_root,
    run_perf_bench,
    run_replay_check,
    run_report,
)


def _default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orthotic-insole-ab",
        description="Orthotic insole recommendation mutex A/B routing and blister/remake circuit-breaker CLI",
    )
    parser.add_argument("--db-path", default=None, help="Override SQLite vault DB path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal gait routing, uplift, and guardrail benchmark demo")
    sub.add_parser("degraded", help="Run blister/remake surge demo triggering automatic circuit-breaker")

    route_p = sub.add_parser("route", help="Route a single gait session JSON file")
    route_p.add_argument("--input", required=True, help="Path to gait session JSON")

    eval_p = sub.add_parser("eval", help="Evaluate offline guardrail replay benchmark JSON")
    eval_p.add_argument("--input", required=True, help="Path to guard bench JSON")

    run_p = sub.add_parser("run", help="Run an arbitrary store gait batch through the existing evaluate_batch entry")
    run_p.add_argument("--input", required=True, help="Path to gait batch JSON")

    bench_p = sub.add_parser("bench", help="Peak-load throughput / tail-latency / memory budget benchmark")
    bench_p.add_argument("--out", default=None, help="Report output directory (default: <repo>/reports)")
    bench_p.add_argument("--sessions", type=int, default=None, help="Override peak batch session count")
    bench_p.add_argument("--rounds", type=int, default=None, help="Override measured rounds")
    bench_p.add_argument("--update-baseline", action="store_true", help="Refresh the recorded throughput baseline snapshot")

    replay_p = sub.add_parser("fault-replay", help="Run store anti-disturbance scenarios and generate the reviewable report")
    replay_p.add_argument("--out", default=None, help="Report output directory (default: <repo>/reports)")
    replay_p.add_argument("--replay", action="store_true", help="Recompute deterministic digests and verify committed artifacts")
    replay_p.add_argument("--peak-sessions", type=int, default=None, help="Override peak batch session count for the perf gate")
    replay_p.add_argument("--rounds", type=int, default=None, help="Override perf measured rounds")
    replay_p.add_argument("--no-perf", action="store_true", help="Skip the performance benchmark (scenario analysis only)")
    replay_p.add_argument("--no-http", action="store_true", help="Skip the HTTP /api/evaluate parity check")

    verify_p = sub.add_parser("verify-ledger", help="Verify hash-chain ledger and optionally export")
    verify_p.add_argument("--export", default=None, help="Optional atomic JSON export path")
    return parser


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = args.db_path or os.environ.get("INSOLE_VAULT_DB", "/tmp/orthotic_insole_ab_vault.sqlite")
    pipeline = OrthoticAbPipeline(db_path=db_path)
    sample_dir = _default_sample_dir()

    if args.command == "demo":
        normal_batch = load_json_file(sample_dir / "gait_sessions_normal.json")
        guard_bench = load_json_file(sample_dir / "gait_guard_bench.json")
        batch_res = pipeline.evaluate_batch(normal_batch)
        bench_res = pipeline.evaluate_guard_bench(guard_bench)
        ledger_res = pipeline.verify_and_export_ledger()
        output = {
            "mode": "demo",
            "batch_evaluation": batch_res,
            "guard_benchmark": bench_res,
            "ledger": ledger_res,
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        degraded_batch = load_json_file(sample_dir / "gait_sessions_degraded.json")
        batch_res = pipeline.evaluate_batch(degraded_batch)
        ledger_res = pipeline.verify_and_export_ledger()
        output = {
            "mode": "degraded",
            "batch_evaluation": batch_res,
            "ledger": ledger_res,
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "route":
        payload = load_json_file(args.input)
        res = pipeline.route_session(payload)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "eval":
        payload = load_json_file(args.input)
        res = pipeline.evaluate_guard_bench(payload)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "run":
        payload = load_json_file(args.input)
        res = pipeline.evaluate_batch(payload)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "bench":
        root = antidisturb_repo_root()
        out_dir = Path(args.out) if args.out else root / "reports"
        artifacts = out_dir / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        policy = load_json_file(root / "configs" / "antidisturb_policy.json")
        budget = load_json_file(root / "configs" / "antidisturb_budget.json")
        baseline_path = artifacts / "perf_baseline.json"
        perf = run_perf_bench(
            budget,
            policy,
            sessions_override=args.sessions,
            rounds_override=args.rounds,
            baseline_path=baseline_path,
            update_baseline=args.update_baseline,
        )
        (artifacts / "perf_result.json").write_text(
            json.dumps(perf, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        summary = {
            "mode": "bench",
            "out_dir": str(out_dir),
            "peak_sessions": perf["benchmark"]["peak_sessions"],
            "throughput_sessions_per_s": perf["benchmark"]["throughput_sessions_per_s"],
            "latency_ms": perf["benchmark"]["entry_latency_ms"],
            "peak_rss_mb": perf["benchmark"]["peak_rss_mb"],
            "gates": perf["gates"],
            "baseline_comparison": perf["baseline_comparison"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if perf["gates"]["all_pass"] else 1

    if args.command == "fault-replay":
        if args.replay:
            check = run_replay_check(args.out)
            print(json.dumps(check, ensure_ascii=False, indent=2))
            return 0 if check["replay_ok"] else 1
        summary = run_report(
            out_dir=args.out,
            peak_sessions=args.peak_sessions,
            rounds=args.rounds,
            run_perf=not args.no_perf,
            http_check=not args.no_http,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary["ok"] else 1

    if args.command == "verify-ledger":
        res = pipeline.verify_and_export_ledger(export_path=args.export)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
