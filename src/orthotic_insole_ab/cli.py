"""Argparse CLI entrypoint for orthotic_insole_ab routing, evaluation, and demos."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from orthotic_insole_ab.pipeline import OrthoticAbPipeline, load_json_file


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

    if args.command == "verify-ledger":
        res = pipeline.verify_and_export_ledger(export_path=args.export)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
