import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from proofmesh_points.app import create_app
from proofmesh_points.claims import WorkerReceipt, compute_share
from proofmesh_points.quotes import QuoteCache
from proofmesh_points import db


def machine(name, weight=0, faults=0):
    return WorkerReceipt(
        worker_id=name, user_id=name, uptime_ratio=Decimal("0.95"), env_fault_count=faults,
        timeout_reject_count=0, verified_jobs_weighted=weight, sandbox_ok=True, lcas_warm=True,
    )


def test_compute_slice_excludes_faults_and_keeps_unused_work_budget():
    active, idle, broken = machine("active", 6), machine("idle"), machine("fault", 50, 1)
    roster = [active, idle, broken]
    assert compute_share(Decimal(30), active, roster) == Decimal("25.50")
    assert compute_share(Decimal(30), idle, roster) == Decimal("4.50")
    assert compute_share(Decimal(30), idle, [idle, broken]) == Decimal("9.00")


@pytest.mark.asyncio
async def test_locked_claim_is_atomic_and_idempotent():
    url = os.getenv("POINTS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("POINTS_TEST_DATABASE_URL is required for PostgreSQL integration tests")
    pool = await db.connect(url, min_size=1, max_size=4)
    app = create_app()
    app.state.pool = pool
    app.state.quote_cache = QuoteCache()
    app.state.token = "test-points-token"
    app.state.service_token = "test-points-token"
    try:
        await db.migrate(pool)
        identity = uuid4().hex
        user, task, node = f"github:{identity}", f"task-{identity}", "proof-A"
        target = f"node:{task}:{node}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://points",
            headers={"Authorization": "Bearer test-points-token"},
        ) as client:
            quote_response = await client.post("/v1/quotes", json={
                "user_id": user, "member_login": identity,
                "targets": [{"target_key": target, "task_id": task, "node_id": node, "difficulty": "hard",
                             "blocked_descendants": 3, "stalled_hours": 72, "ignored": "omit me"}],
            })
            quote_response.raise_for_status()
            quote = quote_response.json()["quotes"][0]
            receipt = {
                "idempotency_key": f"host:{identity}", "user_id": user, "member_login": identity,
                "target_key": target, "claim_type": "PROOF_SOLVED", "difficulty": "hard",
                "evidence": {"task_id": task, "node_id": node, "node_version": 1, "verifier_verdict": "VERIFIED"},
            }
            first, replay = await asyncio.gather(*(client.post("/v1/claims", json=receipt) for _ in range(2)))
            first.raise_for_status()
            assert first.json() == replay.json()
            award = first.json()
            assert award["decision_code"] == "GRANTED_LOCKED_QUOTE"
            assert award["matched_quote_id"] == quote["quote_id"]
            assert award["awarded_score"] == quote["quoted_score"]
            context = await pool.fetchrow("""
                SELECT features->>'stalled_hours' AS hours, features->>'blocked_descendants' AS blocked,
                       features ? 'ignored' AS leaked
                FROM pm_points.experiment_evaluations
                WHERE event_kind='claim' AND policy='actual' AND event_key=$1
            """, receipt["idempotency_key"])
            assert float(context["hours"]) == 72 and context["blocked"] == "3" and not context["leaked"]
            conflict = await client.post("/v1/claims", json={**receipt, "user_id": "different"})
            assert conflict.status_code == 409
            duplicate = await client.post("/v1/claims", json={**receipt, "idempotency_key": f"duplicate:{identity}"})
            assert duplicate.json()["decision_code"] == "REJECTED_TARGET_ALREADY_SETTLED"
            ledger = await client.get("/admin/v1/pools/solve_pool/ledger?limit=250&hours=24")
            charges = [row for row in ledger.json()["entries"] if row["ref_claim_id"] == award["ledger_event_id"]]
            assert len(charges) == 1
            assert -charges[0]["delta"] == award["awarded_score"]
            assert ledger.json()["history"]
            await check_compute_window(client, identity)
            await check_rolled_quote(client, pool, user, identity)
            await check_experiment_insolvency(client, pool, user, identity)
            experiments = (await client.get("/admin/v1/experiments")).json()
            unchanged = await client.post("/admin/v1/policy", json={})
            assert unchanged.json()["policy_epoch"] == experiments["policy_epoch"]
    finally:
        await pool.close()


async def check_compute_window(client, identity):
    active, idle, broken = machine(f"active-{identity}", 6), machine(f"idle-{identity}"), machine(f"fault-{identity}", 50, 1)
    now = datetime.now(UTC)
    start = now.replace(minute=now.minute // 30 * 30, second=0, microsecond=0) - timedelta(
        minutes=30 * (1 + int(identity, 16) % 100_000))
    start_text = start.isoformat()

    async def settle(worker, roster, suffix=""):
        response = await client.post("/v1/claims", json={
            "idempotency_key": f"pmev:{worker.worker_id}:{start_text}:{suffix}",
            "user_id": worker.user_id, "member_login": worker.worker_id,
            "claim_type": "VERIFIER_UPTIME_30M", "target_key": f"uptime:{worker.worker_id}:{start_text}",
            "evidence": {"window_start": start_text, "worker_id": worker.worker_id,
                         "workers": [item.model_dump(mode="json") for item in roster]},
        })
        response.raise_for_status()
        return response.json()

    roster = [active, idle, broken]
    denied = await settle(broken, roster)
    assert denied["decision_code"] == "REJECTED_ENV_FAULT_IN_WINDOW"
    standby = await settle(idle, roster)
    assert standby["granted"]
    modified = await settle(active, [active], "changed")
    assert modified["decision_code"] == "REJECTED_WINDOW_ROSTER_MISMATCH"
    work = await settle(active, list(reversed(roster)))
    assert work["granted"]
    assert work["awarded_score"] > standby["awarded_score"]



async def check_rolled_quote(client, pool, user, identity):
    task, node = f"task-{identity}", "proof-historical"
    canonical = f"node:{task}:{node}"
    historical_id = f"qt_historical_{identity}"
    settled = datetime.now(UTC) - timedelta(hours=2)
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO pm_points.score_quotes
               (user_id,target_key,policy_epoch,quote_id,quoted_score,legacy_baseline,locked_at,expires_at)
               VALUES ($1,$2,'older',$3,21,6,$4,$5)""",
            user, canonical, historical_id, settled - timedelta(hours=2), settled + timedelta(hours=1),
        )
    replacement = await client.post("/v1/quotes", json={
        "user_id": user,
        "targets": [{"target_key": canonical, "task_id": task, "node_id": node, "difficulty": "chore"}],
    })
    replacement.raise_for_status()
    assert replacement.json()["quotes"][0]["quote_id"] != historical_id
    claim = await client.post("/v1/claims", json={
        "idempotency_key": f"host:historical:{identity}", "user_id": user, "member_login": identity,
        "target_key": canonical, "claim_type": "PROOF_SOLVED",
        "evidence": {"task_id": task, "node_id": node, "node_version": 1,
                     "verifier_verdict": "VERIFIED", "settled_at": int(settled.timestamp())},
    })
    claim.raise_for_status()
    assert claim.json()["matched_quote_id"] == historical_id
    assert claim.json()["awarded_score"] == 21



async def check_experiment_insolvency(client, pool, user, identity):
    task, node = f"task-{identity}", "proof-experimental"
    canonical = f"node:{task}:{node}"
    quote_id = f"qt_experimental_{identity}"
    receipt_id = f"host:experimental:{identity}"
    async with pool.acquire() as conn:
        # Bypass quote issuance to exercise an existing lock made insolvent by later spending.
        await conn.execute(
            """INSERT INTO pm_points.score_quotes
               (user_id,target_key,policy_epoch,quote_id,quoted_score,legacy_baseline,
                experiment_delta,expires_at)
               SELECT $1,$2,'experiment-test',$3,max_capacity+11,10,max_capacity+1,
                      clock_timestamp()+interval '3 hours'
               FROM pm_points.pools WHERE pool_id='experiment_pool'""",
            user, canonical, quote_id,
        )
    response = await client.post("/v1/claims", json={
        "idempotency_key": receipt_id, "user_id": user, "member_login": identity,
        "target_key": canonical, "claim_type": "PROOF_SOLVED",
        "evidence": {"task_id": task, "node_id": node, "node_version": 1,
                     "verifier_verdict": "VERIFIED"},
    })
    assert response.status_code == 503
    async with pool.acquire() as conn:
        assert await conn.fetchval(
            "SELECT consumed_at IS NULL FROM pm_points.score_quotes WHERE quote_id=$1", quote_id)
        assert not await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pm_points.claim_decisions WHERE idempotency_key=$1)", receipt_id)
        await conn.execute("DELETE FROM pm_points.score_quotes WHERE quote_id=$1", quote_id)
