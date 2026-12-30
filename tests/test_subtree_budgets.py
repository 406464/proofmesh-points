"""Offline and PostgreSQL replay of authenticated Host tree receipts."""

import asyncio
from decimal import Decimal

import pytest

from proofmesh_points.claims_lib.budgets import Budget
from proofmesh_points.strategies import legacy_contributions
from scripts.verify_staging_invariants import post


def test_low_quotes_are_still_penalized_and_rounded_down():
    budget = Budget("task", [], Decimal("1.20"), penalty=1, reduction_bps=5000)
    assert budget.adjusted(Decimal("0.21")) == Decimal("0.05")
    assert budget.adjusted(Decimal("8.00")) == Decimal("0.30")


def test_offline_null_root_is_rejected():
    with pytest.raises(ValueError):
        legacy_contributions([{"node_id": None}])


def branch(node, count, difficulty="normal"):
    return {"node_id": node, "difficulty": difficulty, "child_count": count}


def receipt(task, *path, author=None, **evidence):
    item = path[-1]
    split = item["child_count"] > 0
    member = author or ("planner" if split else "prover")
    node = item["node_id"]
    return {
        "idempotency_key": f"{task}-{node}",
        "user_id": member, "member_login": member,
        "target_key": f"node:{task}:{node}",
        "claim_type": "DECOMP_ACCEPTED" if split else "PROOF_SOLVED",
        "difficulty": item["difficulty"],
        "evidence": {
            "task_id": task, "node_id": node, "node_version": 1,
            "verifier_verdict": "ACCEPTED" if split else "VERIFIED",
            "subtree_path": path, "merged": split, **evidence,
        },
    }


@pytest.mark.parametrize("fanout", [2, 3, 7, 10, 99])
def test_offline_tree(fanout):
    root = {"node_id": "root", "contributor": "planner", "status": "DECOMPOSED", "merged": True}
    leaves = [{"node_id": str(i), "statement": f"lemma_{i}", "parent_node_id": "root",
               "difficulty": "hard", "status": "VERIFIED", "contributor": "worker"}
              for i in range(fanout)]
    totals = legacy_contributions([root, *leaves])
    assert totals == {"planner": 1.2, "worker": (480 // fanout) * fanout / 100}
    assert sum(totals.values()) <= 6
    assert "planner" not in legacy_contributions([{**root, "merged": False}, *leaves])
    leaves[-1]["status"] = "OPEN"
    assert "planner" not in legacy_contributions([root, *leaves])


@pytest.mark.parametrize("fanout", [2, 10])
@pytest.mark.parametrize("policy", ["legacy_v1", "boost_dynamic_v1", "hybrid_blend"])
async def test_concurrent_tree_caps_and_duplicate_merge(api, fanout, policy):
    client, pool = api
    await post(client, "/admin/v1/policy", {"active_mode": policy})
    root = branch("root", fanout)
    leaves = [receipt("t", root, branch(f"leaf{i}", 0, "hard"), author=f"solver{i}")
              for i in range(fanout)]
    merged = receipt("t", root)
    part = await post(client, "/v1/claims", {**receipt("t", root, merged=False), "idempotency_key": "partial"})
    assert not part["granted"] and part["decision_code"] == "PENDING_SUBTREE_MERGE"
    assert not await pool.fetchval("SELECT 1 FROM pm_points.member_balances")
    # FULL can beat a previously enqueued proof to the Points service.
    results = await asyncio.gather(*(post(client, "/v1/claims", body)
                                     for body in [*leaves[:1], merged, *leaves[1:], merged]))
    assert results[1] == results[-1]
    assert all(r["granted"] for r in results)
    assert results[1]["awarded_score"] == 1.2
    assert tuple(await pool.fetchrow("""
        SELECT subtree_cap, spent, descendant_spent FROM pm_points.subtree_budgets WHERE node_id='root'
    """)) == (6, 6, Decimal("4.80"))
    assert await pool.fetchval("SELECT sum(total_score) FROM pm_points.member_balances") == 6
    assert await pool.fetchval("SELECT sum(awarded_score) FROM pm_points.credit_ledger") == 6
    assert await pool.fetchval("SELECT sum(delta) FROM pm_points.pool_ledger WHERE delta < 0") == -6
    duplicate = await post(client, "/v1/claims", {**merged, "idempotency_key": "alias"})
    assert duplicate["decision_code"] == "REJECTED_TARGET_ALREADY_SETTLED"
    extra = await post(client, "/v1/claims", receipt("t", root, branch("extra", 0)))
    assert extra["decision_code"] == "REJECTED_SUBTREE_CAP"
    for path in [[branch("other", 0)], [branch("other", 2), branch("another", 0)]]:
        invalid = await post(client, "/v1/claims", receipt("t", *path))
        assert invalid["decision_code"] == "REJECTED_SUBTREE_MISMATCH"


async def test_nested_split_cannot_spend_sibling_share_or_reset_after_refund(api):
    client, pool = api
    root = branch("root", 2)
    inner = branch("inner", 2)
    for suffix in ["a", "b"]:
        paid = await post(client, "/v1/claims", receipt("t", root, inner, branch(suffix, 0, "hard")))
        assert paid["awarded_score"] == .96
    closed = await post(client, "/v1/claims", receipt("t", root, inner))
    assert closed["awarded_score"] == .48
    await post(client, "/v1/claims", {"claim_type": "REVERSAL", "idempotency_key": "manual",
                                       "original_ledger_id": closed["ledger_event_id"]})
    extra = await post(client, "/v1/claims", receipt("t", root, branch("inner", 1), branch("c", 0)))
    assert extra["decision_code"] == "REJECTED_SUBTREE_CAP"
    sibling = await post(client, "/v1/claims", receipt("t", root, branch("sibling", 0)))
    assert sibling["awarded_score"] == 2.40
    assert await pool.fetchval("SELECT spent FROM pm_points.subtree_budgets WHERE node_id='inner'") == Decimal("2.4")


async def test_single_successor_no_split_reward_and_reduction_bps(api):
    client, _ = api
    await post(client, "/admin/v1/policy", {"active_mode": "legacy_v1"})
    root = branch("root", 1)
    assert not (await post(client, "/v1/claims", receipt("single", root)))["granted"]
    assert (await post(client, "/v1/claims", receipt("single", root, branch("leaf", 0, "hard"))))["awarded_score"] == 6
    half = receipt("half", branch("root", 2), reduction_bps=5000)
    assert (await post(client, "/v1/claims", half))["awarded_score"] == .6
    own = receipt("own", branch("root", 2), reduction_bps=5000, self_decomposed=True)
    assert (await post(client, "/v1/claims", own))["awarded_score"] == .15


async def test_bad_path_is_never_a_direct_proof(api):
    client, pool = api
    body = receipt("t", branch("leaf", 0))
    malformed = receipt("t", branch("bad\0root", 2), branch("leaf", 0))
    assert (await client.post("/v1/claims", json=malformed)).status_code == 422
    for i, path in enumerate([None, [], [branch("other", 0)], [branch("leaf", 2)],
                              [branch("root", 0), branch("leaf", 0)],
                              [branch("leaf", 2), branch("leaf", 0)],
                              [branch("leaf", False)], [branch("leaf", 0, "hard")]]):
        invalid = {**body, "idempotency_key": f"bad{i}",
                   "evidence": {**body["evidence"], "subtree_path": path}}
        assert (await post(client, "/v1/claims", invalid))["decision_code"] == "REJECTED_INVALID_RECEIPT"
    assert not await pool.fetchval("SELECT 1 FROM pm_points.subtree_budgets")
    assert not await pool.fetchval("SELECT 1 FROM pm_points.credit_ledger")


async def test_reprice_and_depth_cannot_raise_earlier_cap(api):
    client, pool = api
    root = branch("root", 7)
    inner = branch("inner", 5)
    # 600 -> 68 -> 10, rounding down before every division.
    first = await post(client, "/v1/claims", receipt("tree", root, inner, branch("a", 0)))
    assert first["awarded_score"] == 0.10
    await post(client, "/admin/v1/policy", {
        "cohorts": [{"policy": "boost_dynamic_v1", "members": ["prover"]}],
    })
    locked = await post(client, "/v1/quotes", {
        "user_id": "prover", "member_login": "prover",
        "targets": [{"target_key": "node:tree:b", "difficulty": "hard", "stalled_hours": 72}],
    })
    assert locked["quotes"][0]["quoted_score"] > 14
    next_body = receipt("tree", branch("root", 2, "hard"), branch("inner", 5, "hard"),
                        branch("b", 0, "hard"))
    second = await post(client, "/v1/claims", next_body)
    assert second["awarded_score"] == 0.10
    assert second["matched_quote_id"] == locked["quotes"][0]["quote_id"]
    assert not await pool.fetchval("""
        SELECT 1 FROM pm_points.pool_ledger WHERE pool_id='experiment_pool' AND delta < 0
    """)
    assert await pool.fetchval("""
        SELECT subtree_cap FROM pm_points.subtree_budgets WHERE node_id='inner'
    """) == Decimal("0.68")
    no_path = receipt("tree", branch("direct", 0))
    no_path["evidence"].pop("subtree_path")
    assert (await post(client, "/v1/claims", no_path))["decision_code"] == "REJECTED_SUBTREE_MISMATCH"
