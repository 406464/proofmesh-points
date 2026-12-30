"""Non-monetary split notices retain replay identity without exposing request details."""

import json
from uuid import UUID

from proofmesh_points.events import flush
from scripts.verify_staging_invariants import post


async def test_unpaid_split_notice_telemetry(subtree_api, capsys):
    client, pool = subtree_api
    notice = {
        "claim_type": "SPLIT_INVALIDATED", "idempotency_key": "private-key",
        "task_id": "private-task", "node_id": "private-node", "node_version": 2,
        "user_id": "private-owner", "member_login": "private-login", "reason": "REPLAN",
    }
    receipt = await post(client, "/v1/claims", notice)
    assert receipt["ledger_event_id"] is None and receipt["awarded_score"] == 0
    assert await post(client, "/v1/claims", notice) == receipt
    duplicate = {**notice, "idempotency_key": "private-second"}
    again = await post(client, "/v1/claims", duplicate)
    assert again["decision_code"] == "SPLIT_ALREADY_INVALIDATED"
    assert await post(client, "/v1/claims", duplicate) == again
    assert await pool.fetchval("SELECT count(*) FROM pm_points.split_invalidations") == 1
    assert not await pool.fetchval("SELECT 1 FROM pm_points.credit_ledger")
    assert not await pool.fetchval("SELECT 1 FROM pm_points.member_balances")

    assert flush()
    lines = capsys.readouterr().out
    assert "private-" not in lines and "REPLAN" not in lines
    rows = [json.loads(line) for line in lines.splitlines() if "points.claim.adjudicated" in line]
    assert len(rows) == 4
    assert UUID(rows[0]["event_id"]) != UUID(rows[2]["event_id"])
    for first, retry, result in [(rows[0], rows[1], receipt), (rows[2], rows[3], again)]:
        assert first["event_id"] == retry["event_id"] and first["ts"] == retry["ts"]
        for row in (first, retry):
            assert set(row) == {"event", "event_id", "ts", "pool_id", "decision_code",
                                "granted", "awarded_score", "latency_ms"}
            assert row["pool_id"] == "solve_pool" and row["awarded_score"] == 0
            assert row["decision_code"] == result["decision_code"]
            assert row["granted"] == result["granted"]
