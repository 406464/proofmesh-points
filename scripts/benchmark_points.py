"""Sequential loopback HTTP benchmark. Writes real claims in an isolated test DB."""

import argparse
from http.client import HTTPConnection
import json
from math import ceil
import os
from time import perf_counter
from uuid import uuid4


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18767)
    parser.add_argument("--samples", type=int, default=200)
    parser.add_argument("--batch", type=int, default=50)
    parser.add_argument("--isolated-test-db", action="store_true", required=True)
    args = parser.parse_args()
    assert args.samples >= 100 and 1 <= args.batch <= 200
    prefix = uuid4().hex
    http = HTTPConnection("127.0.0.1", args.port, timeout=10)
    headers = {"Authorization": "Bearer " + os.environ["POINTS_SERVICE_TOKEN"],
               "Content-Type": "application/json"}

    def measure(path, payload):
        body = json.dumps(payload, separators=(",", ":")).encode()
        start = perf_counter()
        http.request("POST", path, body, headers)
        resp = http.getresponse()
        raw = resp.read()
        elapsed = (perf_counter() - start) * 1000
        assert resp.status == 200, (resp.status, raw[:160])
        return elapsed, json.loads(raw)

    def report(series, samples):
        ordered = sorted(samples)
        print(series, len(ordered), {
            f"p{p}_ms": round(ordered[ceil(p * len(ordered) / 100) - 1], 3)
            for p in (50, 95, 99, 100)
        }, flush=True)

    cache = {"user_id": prefix, "targets": [{"target_key": "node:hot:0"}]}
    measure("/v1/quotes", cache)
    hot, cold, claim = [], [], []
    for i in range(-15, args.samples):
        dt, response = measure("/v1/quotes", cache)
        assert response["quotes"][0]["cache_hit"]
        hot.append(dt)
        task = f"{prefix}-{i}"
        targets = [{"target_key": f"node:{task}:{j}", "difficulty": "chore",
                    "task_id": task, "node_id": str(j)} for j in range(args.batch)]
        dt, response = measure("/v1/quotes", {"user_id": prefix, "targets": targets})
        assert len(response["quotes"]) == args.batch
        assert all(not quote["cache_hit"] for quote in response["quotes"])
        cold.append(dt)
        quote = response["quotes"][0]
        dt, award = measure("/v1/claims", {
            "idempotency_key": task, "user_id": prefix, "member_login": prefix,
            "target_key": targets[0]["target_key"], "claim_type": "PROOF_SOLVED",
            "difficulty": "chore",
            "evidence": {"task_id": task, "node_id": "0", "verifier_verdict": "VERIFIED"},
        })
        assert award["granted"] and award["matched_quote_id"] == quote["quote_id"]
        assert award["awarded_score"] == quote["quoted_score"]
        claim.append(dt)
    http.close()
    for name, series in (("hot_1", hot), (f"cold_{args.batch}", cold), ("locked_claim", claim)):
        report(name, series[15:])


if __name__ == "__main__":
    main()
