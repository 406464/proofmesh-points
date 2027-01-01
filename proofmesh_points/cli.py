"""Serve the private scoring API or replay historical settlement events."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from .experiments import add_retention, metrics, simulated_claim_score
from .strategies import POLICIES, evaluate_batch


def _time(value: str | datetime) -> datetime:
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def replay(events, policy, *, capacity, refill_per_hour):
    ordered = sorted(events, key=lambda event: _time(event["occurred_at"]))
    results = {}
    for selected in dict.fromkeys(("legacy_v1", policy)):
        minimum = {"solve": capacity * 0.65, "compute": capacity * 0.25}
        balance = minimum.copy()
        previous = {}
        samples = []
        prices = []
        denied = 0
        for event in ordered:
            timestamp = _time(event["occurred_at"])
            features = event["features"]
            group = "compute" if features.get("claim_type") == "VERIFIER_UPTIME_30M" else "solve"
            share = 0.25 if group == "compute" else 0.65
            elapsed = (timestamp - previous.get(group, timestamp)).total_seconds() / 3600
            balance[group] = min(capacity * share, balance[group] + elapsed * refill_per_hour * share)
            previous[group] = timestamp
            if group == "compute":
                paid = float(event.get("awarded_score") or 0)
            else:
                price = evaluate_batch(selected, [features], features.get("theta", 1.0))[0]
                paid = float(simulated_claim_score(features, price))
            if paid > balance[group]:
                denied += 1
                paid = 0.0
            balance[group] -= paid
            minimum[group] = min(minimum[group], balance[group])
            samples.append((features, paid))
            if group == "solve" and float(features.get("stalled_hours") or 0) >= 24:
                prices.append({"target_key": features.get("target_key"), "score": paid})
        results[selected] = {
            **metrics(samples), "minimum_pool_balance": minimum, "rejected_by_pool": denied,
            "stalled_rewards": prices,
        }
    add_retention(results)
    return {"events": len(ordered), "policies": results}


async def _load_history(database_url, since):
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        rows = await conn.fetch("""
            SELECT occurred_at, features, awarded_score
            FROM pm_points.experiment_evaluations
            WHERE event_kind = 'claim' AND policy = 'actual' AND occurred_at >= $1
            ORDER BY occurred_at, event_key
        """, since)
        return [{**dict(row), "features": json.loads(row["features"])} for row in rows]
    finally:
        await conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pm-points")
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve", help="run one loopback-only API worker")
    server.add_argument("--port", type=int, default=8765)
    command = commands.add_parser("replay", help="re-evaluate claim history without awarding points")
    command.add_argument("--days", type=int, default=7)
    command.add_argument("--policy", choices=sorted(POLICIES), default="boost_dynamic_v1")
    command.add_argument("--input", type=Path,
                         help="JSONL with occurred_at, features, and optional awarded_score")
    command.add_argument("--capacity", type=float, default=10000)
    command.add_argument("--refill-per-hour", type=float, default=100)
    args = parser.parse_args(argv)
    if args.command == "serve":
        import gc
        import uvicorn

        # A single large request creates thousands of short-lived objects.
        # Collect cycles between larger batches instead of several times per
        # request. Only adjust GC in this dedicated process, never on import.
        gc.set_threshold(12000, 20, 20)
        uvicorn.run("proofmesh_points.app:app", host="127.0.0.1",
                    port=args.port, access_log=False)
        return 0
    if args.days < 1 or not (0 < args.capacity < float("inf")) or not (0 <= args.refill_per_hour < float("inf")):
        parser.error("days and capacity must be positive, and refill per hour must be nonnegative")
    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    if args.input:
        with args.input.open(encoding="utf-8") as source:
            events = [event for line in source if line.strip()
                      if _time((event := json.loads(line))["occurred_at"]) >= since]
    else:
        database_url = os.environ.get("POINTS_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not database_url:
            parser.error("set POINTS_DATABASE_URL or provide --input")
        events = asyncio.run(_load_history(database_url, since))
    report = replay(events, args.policy, capacity=args.capacity, refill_per_hour=args.refill_per_hour)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
