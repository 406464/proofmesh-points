"""One equipment-independent JSON line per event, suitable for Vector."""

from datetime import datetime, timezone
import json
import sys


def emit(event: str, **fields) -> None:
    # Allowlist only the numeric and categorical fields used by the dashboard.
    # Never forward request bodies, member identities, tokens or model features.
    record = {"event": event, "ts": datetime.now(timezone.utc).isoformat()}
    for key in ("pool_id", "balance", "rho", "thermostat_coeff", "exposure_3h",
                "latency_ms", "cache_layer", "granted", "decision_code",
                "awarded_score", "quoted_score", "reward_tier", "target_type",
                "strategy_id", "quote_count"):
        if key in fields:
            record[key] = fields[key]
    try:
        print(json.dumps(record, default=float, allow_nan=False,
                         separators=(",", ":")), flush=True)
    except (TypeError, ValueError, OSError):
        # Telemetry failures must never undo a committed award.
        print("points telemetry unavailable", file=sys.stderr)
