"""Cross-version invalidation, reversal and private Host quota projection."""

import asyncio
import json
from decimal import Decimal

from scripts.verify_staging_invariants import post


CLAIMS = "/v1/claims"


def invalidate(key="undo", **changes):
    return {
        "claim_type": "SPLIT_INVALIDATED", "idempotency_key": key,
        "task_id": "t", "node_id": "r", "node_version": 1, "reason": "REPLAN",
        "user_id": "alice", "member_login": "alice", **changes,
    }


def dividend(task="t"):
    return {
        "claim_type": "DECOMP_ACCEPTED", "idempotency_key": f"pay:{task}",
        "target_key": f"decomp:{task}:r", "user_id": "alice", "member_login": "alice",
        "difficulty": "normal", "evidence": {
            "task_id": task, "node_id": "r", "node_version": 1, "merged": True,
            "verifier_verdict": "ACCEPTED",
            "subtree_path": [{"node_id": "r", "difficulty": "normal", "child_count": 2}],
        },
    }


async def test_duplicate_notices_reverse_once_and_reduce_next_dividend(api):
    client, pool = api
    await post(client, "/admin/v1/policy", {"active_mode": "legacy_v1"})
    assert (await post(client, CLAIMS, dividend()))["awarded_score"] == 1.2
    mismatch = invalidate(user_id="other")
    assert (await client.post(CLAIMS, json=mismatch)).status_code == 409
    assert not await pool.fetchval("SELECT 1 FROM pm_points.split_invalidations")
    notices = [invalidate(), invalidate("other", reason="TAUTOLOGICAL_SPLIT")]
    replies = await asyncio.gather(*(post(client, CLAIMS, n) for n in notices * 2))
    assert replies[:2] == replies[2:]
    assert sorted(r["awarded_score"] for r in replies[:2]) == [-1.2, 0]
    assert all(r["low_quality_split_penalty"] == 1 and r["user_total_score_after"] == 0 for r in replies)
    assert await pool.fetchval("SELECT sum(awarded_score) FROM pm_points.credit_ledger") == 0
    assert await pool.fetchval("SELECT count(*) FROM pm_points.split_invalidations") == 1
    assert await pool.fetchval("SELECT count(*) FROM pm_points.credit_ledger WHERE claim_type='REVERSAL'") == 1
    assert (await client.post(CLAIMS, json=invalidate(reason="TAUTOLOGICAL_SPLIT"))).status_code == 409
    board = (await client.get("/v1/leaderboard")).raise_for_status().json()["members"]
    assert board[0]["accepted_decompositions"] == board[0]["total_score"] == 0
    assert "low_quality_split_penalty" not in board[0]
    assert (await post(client, CLAIMS, dividend("fresh")))["awarded_score"] == 0.6
    await pool.execute("UPDATE pm_points.member_balances SET member_login='renamed' WHERE user_id='alice'")
    view = (await client.get("/v1/quota-snapshot")).raise_for_status().json()
    assert view["members"] == [{"member_login": "renamed", "extra_leases": 0,
                               "low_quality_split_penalty": 1}]


async def test_invalidation_precedes_credit_without_fabricating_balance(api):
    client, pool = api
    notice = invalidate(reason="TAUTOLOGICAL_SPLIT")
    assert (await client.post(CLAIMS, json=notice, headers={"X-Points-Token": "no"})).status_code == 401
    for bad in [invalidate(reason="UNCONFIRMED"), invalidate(node_version=True), invalidate(amount=999)]:
        assert (await client.post(CLAIMS, json=bad)).status_code == 422
    receipt = await post(client, CLAIMS, notice)
    assert receipt["decision_code"] == "SPLIT_INVALIDATED" and receipt["ledger_event_id"] is None
    assert await post(client, CLAIMS, notice) == receipt
    assert (await post(client, CLAIMS, dividend()))["decision_code"] == "REJECTED_INVALIDATED_SPLIT"
    assert not await pool.fetchval("SELECT 1 FROM pm_points.member_balances")
    assert not await pool.fetchval("SELECT 1 FROM pm_points.credit_ledger")
    protected = (await client.get("/v1/quota-snapshot", params={"member_login": "alice"})).json()
    assert protected["members"][0]["low_quality_split_penalty"] == 1
    public = (await client.get("/v1/members/alice/quota-snapshot")).json()
    assert "low_quality_split_penalty" not in public
    other = await post(client, CLAIMS, invalidate("v2", node_version=2))
    assert other["low_quality_split_penalty"] == 2


async def test_invalidation_aborts_on_inconsistent_wallet_then_handles_manual_refund(api):
    client, pool = api
    award = await post(client, CLAIMS, dividend())
    assert award["granted"]
    await pool.execute("UPDATE pm_points.member_balances SET solve_score=0")
    assert (await client.post(CLAIMS, json=invalidate())).status_code == 409
    assert not await pool.fetchval("SELECT 1 FROM pm_points.split_invalidations")
    assert not await pool.fetchval("SELECT 1 FROM pm_points.pool_ledger WHERE reason_kind='REVERSAL'")
    await pool.execute("UPDATE pm_points.member_balances SET solve_score=total_score")
    manual = {"claim_type": "REVERSAL", "idempotency_key": "manual",
              "original_ledger_id": award["ledger_event_id"]}
    await post(client, CLAIMS, manual)
    notice = await post(client, CLAIMS, invalidate())
    assert notice["awarded_score"] == 0 and notice["low_quality_split_penalty"] == 1
    assert await pool.fetchval("SELECT count(*) FROM pm_points.credit_ledger") == 2


async def test_legacy_per_leaf_refunds_are_atomic_and_version_scoped(api):
    client, pool = api
    # Pre-upgrade receipts could pay multiple shares on one parent.
    await pool.execute("""
        INSERT INTO pm_points.member_balances
            (user_id,member_login,total_score,solve_score,legacy_shadow_score)
        VALUES ('alice','alice',3,3,3)
    """)
    for idx, version in enumerate((1, 1, 2)):
        key = f"award-{idx}"
        receipt = dividend()
        receipt["evidence"] = {"task_id": "t", "node_id": "r", "node_version": version,
                               "source_leaf": str(idx)}
        await pool.execute("""
            INSERT INTO pm_points.claim_decisions (idempotency_key,request_payload,response)
            VALUES ($1,$2::jsonb,'{}')
        """, key, json.dumps(receipt))
        await pool.execute("""
            INSERT INTO pm_points.credit_ledger
            (ledger_id,idempotency_key,user_id,member_login,pool_id,claim_type,
             target_key,awarded_score,legacy_equiv_score,policy_id)
            VALUES ($1,$1,'alice','alice','solve_pool','DECOMP_ACCEPTED',$1,1,1,'legacy_v1')
        """, key)
        await pool.execute("""
            INSERT INTO pm_points.pool_ledger
            (pool_id,delta,balance_after,thermostat_coeff,reason_kind,ref_claim_id)
            VALUES ('solve_pool',-1,6499,1,'CLAIM_DISBURSE',$1)
        """, key)
    await pool.execute("UPDATE pm_points.pool_ledger SET delta=-2 WHERE ref_claim_id='award-1'")
    assert (await client.post(CLAIMS, json=invalidate())).status_code == 409
    assert await pool.fetchval("SELECT count(*) FROM pm_points.credit_ledger") == 3
    assert not await pool.fetchval("SELECT 1 FROM pm_points.split_invalidations")
    await pool.execute("UPDATE pm_points.pool_ledger SET delta=-1 WHERE ref_claim_id='award-1'")
    result = await post(client, CLAIMS, invalidate())
    assert len(result["reversal_ledger_ids"]) == 2
    assert result["awarded_score"] == -2 and result["user_total_score_after"] == 1
    assert await post(client, CLAIMS, invalidate()) == result
    assert await pool.fetchval("""
        SELECT sum(delta) FROM pm_points.pool_ledger WHERE reason_kind='REVERSAL'
    """) == Decimal("2")
    assert not await pool.fetchval("SELECT 1 FROM pm_points.credit_ledger WHERE reverses_ledger_id='award-2'")
