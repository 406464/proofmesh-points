"""Cross-version invalidation, reversal and private Host quota projection."""

import asyncio
import json
import multiprocessing
import random
from contextlib import redirect_stdout
from io import StringIO
from decimal import Decimal

import pytest

from proofmesh_points.events import flush
from scripts.verify_staging_invariants import post, scratch_database, service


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


@pytest.mark.parametrize("long_key", [True, False])
async def test_uncompressible_invalidation_index_fields_are_rejected(subtree_api, long_key):
    client, pool = subtree_api
    rng = random.Random(357)

    def text(size):
        return "".join(chr(rng.randint(0x4E00, 0x9FFF)) for _ in range(size))

    payload = invalidate(text(1200)) if long_key else invalidate(task_id=text(512), node_id=text(512))
    assert (await client.post(CLAIMS, json=payload)).status_code == 422
    assert not await pool.fetchval("SELECT 1 FROM pm_points.split_invalidations")
    assert not await pool.fetchval("SELECT 1 FROM pm_points.claim_decisions")


async def test_utf8_byte_limits_and_replay(subtree_api):
    client, pool = subtree_api
    key = "键" * 600  # 1800 bytes
    ident = "题" * 170 + "ab"  # 512 bytes
    for field, value in (("idempotency_key", key), ("task_id", ident), ("node_id", ident)):
        bad = {**invalidate(), field: value + "x"}
        reply = await client.post(CLAIMS, json=bad)
        assert reply.status_code == 422 and field in reply.text
    oversized = key + "x"
    for payload in ({**dividend(), "idempotency_key": oversized},
                    {"claim_type": "REVERSAL", "idempotency_key": oversized,
                     "original_ledger_id": "missing"}):
        assert (await client.post(CLAIMS, json=payload)).status_code == 422
    assert not await pool.fetchval("SELECT 1 FROM pm_points.claim_decisions")
    assert not await pool.fetchval("SELECT 1 FROM pm_points.credit_ledger")
    valid = invalidate(key, task_id=ident, node_id=ident)
    reply = await post(client, CLAIMS, valid)
    assert await post(client, CLAIMS, valid) == reply
    assert await pool.fetchval("SELECT count(*) FROM pm_points.split_invalidations") == 1


async def test_historical_multibyte_decisions_still_replay(subtree_api):
    client, pool = subtree_api
    old = invalidate("键" * 700, task_id="题" * 200)
    original = {"idempotency_key": old["idempotency_key"], "granted": False,
                "decision_code": "SPLIT_ALREADY_INVALIDATED", "awarded_score": 0}
    await pool.execute("""
        INSERT INTO pm_points.claim_decisions (idempotency_key,request_payload,response)
        VALUES ($1,$2::jsonb,$3::jsonb)
    """, old["idempotency_key"], json.dumps(old), json.dumps(original))
    assert await post(client, CLAIMS, old) == original
    changed = {**old, "reason": "TAUTOLOGICAL_SPLIT"}
    assert (await client.post(CLAIMS, json=changed)).status_code == 409
    assert not await pool.fetchval("SELECT 1 FROM pm_points.split_invalidations")


async def test_duplicate_notices_reverse_once_and_reduce_next_dividend(subtree_api):
    client, pool = subtree_api
    await post(client, "/admin/v1/policy", {"active_mode": "legacy_v1"})
    assert (await post(client, CLAIMS, dividend()))["awarded_score"] == 1.2
    mismatch = invalidate(user_id="other")
    assert (await client.post(CLAIMS, json=mismatch)).status_code == 409
    assert not await pool.fetchval("SELECT 1 FROM pm_points.split_invalidations")
    notices = [invalidate(), invalidate("other", reason="TAUTOLOGICAL_SPLIT")]
    replies = await asyncio.gather(*(post(client, CLAIMS, n) for n in notices * 2))
    assert replies[:2] == replies[2:]
    assert sorted(r["awarded_score"] for r in replies[:2]) == [-1.2, 0]
    assert all(r["user_total_score_after"] == 0 for r in replies)
    # A replan that won the refund race has no strike yet. A later one
    # sees the previous confirmation and cannot undo it.
    assert replies[0]["low_quality_split_penalty"] == (0 if replies[0]["granted"] else 1)
    assert replies[1]["low_quality_split_penalty"] == 1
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


async def test_quota_batch_matches_current_login_and_counts_older_strikes(subtree_api):
    client, pool = subtree_api
    await pool.execute("""
        INSERT INTO pm_points.member_balances (user_id,member_login,total_score,solve_score)
        VALUES ('a','current',70,70), ('b','current',30,30);
        INSERT INTO pm_points.split_invalidations
            (task_id,node_id,node_version,user_id,member_login,reason,idempotency_key,created_at)
        VALUES
            ('a','r',1,'a','former','TAUTOLOGICAL_SPLIT','k1','2026-01-01'),
            ('b','r',1,'b','current','TAUTOLOGICAL_SPLIT','k2','2026-01-01'),
            ('c','r',1,'c','older','TAUTOLOGICAL_SPLIT','k3','2026-01-01'),
            ('c','r',2,'c','latest','TAUTOLOGICAL_SPLIT','k4','2026-01-02'),
            ('c','r',3,'c','other','REPLAN','k5','2026-01-03');
    """)
    path = "/v1/quota-snapshot"
    page = (await client.get(path)).raise_for_status().json()["members"]
    assert page == [
        {"member_login": "current", "extra_leases": 1, "low_quality_split_penalty": 2},
        {"member_login": "latest", "extra_leases": 0, "low_quality_split_penalty": 2},
    ]
    for names in (["latest", "current"], ["older", "former", "other"], ["current", "former", "current"]):
        batch = (await client.get(path, params={"member_login": names})).raise_for_status().json()
        expected = {m["member_login"]: m for m in page}
        assert batch["members"] == [
            expected.get(name, {"member_login": name, "extra_leases": 0, "low_quality_split_penalty": 0})
            for name in dict.fromkeys(names)
        ]
        assert batch["next_after"] is None


async def test_replan_only_refunds_then_confirmation_upgrades_once(subtree_api):
    client, pool = subtree_api
    await post(client, "/admin/v1/policy", {"active_mode": "legacy_v1"})
    assert (await post(client, CLAIMS, dividend()))["awarded_score"] == 1.2
    refund = await post(client, CLAIMS, invalidate())
    assert refund["awarded_score"] == -1.2 and refund["low_quality_split_penalty"] == 0
    view = (await client.get("/v1/quota-snapshot")).raise_for_status().json()
    assert view["members"][0]["low_quality_split_penalty"] == 0
    assert (await post(client, CLAIMS, dividend("before")))["awarded_score"] == 1.2

    confirmed = invalidate("confirm", reason="TAUTOLOGICAL_SPLIT")
    conflict = {**confirmed, "user_id": "other"}
    assert (await client.post(CLAIMS, json=conflict)).status_code == 409
    assert await pool.fetchval("SELECT reason FROM pm_points.split_invalidations") == "REPLAN"
    upgraded = await post(client, CLAIMS, confirmed)
    assert upgraded["granted"] and upgraded["decision_code"] == "SPLIT_INVALIDATED"
    assert upgraded["awarded_score"] == 0 and upgraded["reversal_ledger_ids"] == []
    assert upgraded["low_quality_split_penalty"] == 1
    assert await post(client, CLAIMS, confirmed) == upgraded
    assert await post(client, CLAIMS, invalidate()) == refund
    for repeat in [invalidate("late"), {**confirmed, "idempotency_key": "confirm-again"}]:
        response = await post(client, CLAIMS, repeat)
        assert not response["granted"] and response["decision_code"] == "SPLIT_ALREADY_INVALIDATED"
        assert response["awarded_score"] == 0 and response["low_quality_split_penalty"] == 1
    assert await pool.fetchval("SELECT reason FROM pm_points.split_invalidations") == "TAUTOLOGICAL_SPLIT"
    assert await pool.fetchval("SELECT count(*) FROM pm_points.credit_ledger WHERE claim_type='REVERSAL'") == 1
    assert (await post(client, CLAIMS, dividend("after")))["awarded_score"] == 0.6
    view = (await client.get("/v1/quota-snapshot")).raise_for_status().json()
    assert view["members"][0]["low_quality_split_penalty"] == 1


async def test_reduction_rounding_is_not_budget_exhaustion(subtree_api):
    client, pool = subtree_api
    for bps in [0, 1]:
        claim = dividend(f"reduced-{bps}")
        claim["evidence"]["reduction_bps"] = bps
        result = await post(client, CLAIMS, claim)
        assert result["decision_code"] == "REJECTED_ZERO_AWARD" and result["awarded_score"] == 0
    assert not await pool.fetchval("SELECT 1 FROM pm_points.subtree_budgets")


async def test_invalidation_precedes_credit_without_fabricating_balance(subtree_api):
    client, pool = subtree_api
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
    assert other["low_quality_split_penalty"] == 1
    confirmed = await post(client, CLAIMS, invalidate("v2-confirm", node_version=2, reason="TAUTOLOGICAL_SPLIT"))
    assert confirmed["low_quality_split_penalty"] == 2


async def test_invalidation_aborts_on_inconsistent_wallet_then_handles_manual_refund(subtree_api):
    client, pool = subtree_api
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
    assert notice["awarded_score"] == 0 and notice["low_quality_split_penalty"] == 0
    assert await pool.fetchval("SELECT count(*) FROM pm_points.credit_ledger") == 2


async def test_legacy_per_leaf_refunds_are_atomic_and_version_scoped(subtree_api):
    client, pool = subtree_api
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


def _consume(scratch, messages, barrier, results):
    """Run one independently started service with its own pool and event writer."""
    async def run():
        async with service(scratch) as (_, client):
            replies = []
            for body in messages:
                await asyncio.to_thread(barrier.wait, 30)
                replies.append(await post(client, CLAIMS, body))
            return replies

    with redirect_stdout(StringIO()) as log:
        replies = asyncio.run(run())
        assert flush()
    results.put((replies, log.getvalue()))


async def test_two_process_split_refund_and_restart(dsn, capsys):
    root = dividend()
    leaf = {
        "claim_type": "PROOF_SOLVED", "idempotency_key": "leaf", "target_key": "node:t:l",
        "user_id": "bob", "member_login": "bob", "difficulty": "normal",
        "evidence": {
            "task_id": "t", "node_id": "l", "node_version": 1, "verifier_verdict": "VERIFIED",
            "subtree_path": [*root["evidence"]["subtree_path"],
                             {"node_id": "l", "difficulty": "normal", "child_count": 0}],
        },
    }
    async with scratch_database(dsn) as scratch:
        async with service(scratch) as (app, client):
            await app.state.pool.execute("UPDATE pm_points.policy_settings SET subtree_enabled=true")
            await post(client, "/admin/v1/policy", {"active_mode": "legacy_v1"})

        # Duplicate the merge, then race a sibling credit against invalidation.
        # Swap the last two requests so both operations are also replayed.
        ctx = multiprocessing.get_context("spawn")
        barrier, results = ctx.Barrier(2), ctx.Queue()
        workers = [ctx.Process(target=_consume, args=(scratch, batch, barrier, results))
                   for batch in ([root, leaf, invalidate()], [root, invalidate(), leaf])]
        try:
            for worker in workers:
                worker.start()
            runs = [await asyncio.to_thread(results.get, timeout=60) for _ in workers]
        finally:
            for worker in workers:
                if worker.pid is not None:
                    worker.join(5)
                    if worker.is_alive():
                        worker.terminate()
                        worker.join()
            results.close()
        assert all(worker.exitcode == 0 for worker in workers)

        async with service(scratch) as (app, client):
            replay = [await post(client, CLAIMS, body) for body in (root, leaf, invalidate())]
            assert [r["awarded_score"] for r in replay] == [1.2, 2.4, -1.2]
            for replies, _ in runs:
                assert {r["idempotency_key"]: r for r in replies} == {r["idempotency_key"]: r for r in replay}
            pool = app.state.pool
            assert await pool.fetchval("SELECT count(*) FROM pm_points.split_invalidations") == 1
            ledger = await pool.fetch("SELECT awarded_score FROM pm_points.credit_ledger")
            total = sum(r["awarded_score"] for r in ledger)
            assert len(ledger) == 3 and total == Decimal("2.40")
            assert await pool.fetchval("SELECT sum(total_score) FROM pm_points.member_balances") == total
            assert await pool.fetchval("""
                SELECT sum(delta) FROM pm_points.pool_ledger
                WHERE reason_kind IN ('CLAIM_DISBURSE','REVERSAL')
            """) == -total

        assert flush()
        logs = [log for _, log in runs] + [capsys.readouterr().out]
        snapshots = []
        for log in logs:
            records = [json.loads(line) for line in log.splitlines() if "points.claim.adjudicated" in line]
            events = {r["event_id"]: (r["ts"], Decimal(str(r["awarded_score"]))) for r in records}
            assert len(records) == len(events) == 3
            assert sum(score for _, score in events.values()) == total
            snapshots.append(events)
        assert snapshots[0] == snapshots[1] == snapshots[2]
