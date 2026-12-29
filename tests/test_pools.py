import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from dataclasses import replace
import os
from uuid import uuid4

import asyncpg
import pytest

from proofmesh_points.db import connect, migrate
from proofmesh_points.pools import (
    InsufficientFunds,
    PoolSnapshot,
    adjust_pool,
    debit_pool,
    read_pool,
    record_credit,
    refill,
    thermostat,
)


D = Decimal
NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def test_thermostat_bounds_and_target():
    assert thermostat(D("-15"), D("100")) == D("0.4")
    assert thermostat(D("80"), D("100")) == D("1")
    assert thermostat(D("150"), D("100")) == D("1.5")


def test_lazy_refill_caps_water_and_accumulates_fractional_tokens():
    pool = PoolSnapshot("solve_pool", "Solve", D("0"), D("10"), D("6"), D("1.5"), D("2"), NOW, NOW)
    assert refill(pool, NOW - timedelta(seconds=1)) == pool
    assert refill(pool, NOW + timedelta(minutes=30)).available_balance == D("1")
    assert refill(replace(pool, available_balance=D("9")), NOW + timedelta(days=1)).available_balance == D("10")
    current = pool
    for index in range(1, 11):
        current = refill(current, NOW + timedelta(milliseconds=100 * index))
    assert current.available_balance == refill(pool, NOW + timedelta(seconds=1)).available_balance


@pytest.fixture
async def db_pool():
    dsn = os.environ.get("POINTS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set POINTS_TEST_DATABASE_URL to an isolated PostgreSQL 16 test database")
    pool = await connect(dsn)
    try:
        await migrate(pool)
        await migrate(pool)
        yield pool
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_pool_reserve_and_isolation(db_pool):
    async with db_pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            for name in ("solve_pool", "compute_pool", "experiment_pool"):
                await adjust_pool(conn, name, refill_per_hour=0)
            solve = await read_pool(conn, "solve_pool", for_update=True)
            compute = await read_pool(conn, "compute_pool")
            experiment = await read_pool(conn, "experiment_pool")
            assert solve.max_capacity / sum(p.max_capacity for p in (solve, compute, experiment)) == D("0.65")
            assert compute.max_capacity / sum(p.max_capacity for p in (solve, compute, experiment)) == D("0.25")
            assert solve.overdraft_limit == solve.max_capacity * D("0.15")
            await debit_pool(conn, "solve_pool", max(D(0), solve.available_balance))
            with pytest.raises(InsufficientFunds):
                await debit_pool(conn, "solve_pool", 1)
            reserved = await debit_pool(conn, "solve_pool", 1, settle_locked=True)
            assert reserved.available_balance == -1
            assert reserved.reserve_balance == solve.overdraft_limit - 1
            assert (await read_pool(conn, "compute_pool")).available_balance == compute.available_balance
            assert (await read_pool(conn, "experiment_pool")).available_balance == experiment.available_balance
            with pytest.raises(InsufficientFunds):
                await debit_pool(conn, "experiment_pool", experiment.available_balance + 1, settle_locked=True)
            assert (await read_pool(conn, "experiment_pool")).overdraft_limit == 0
        finally:
            await tx.rollback()


@pytest.mark.asyncio
async def test_duplicate_credit_rolls_back_pool_debit(db_pool):
    suffix = uuid4().hex
    async with db_pool.acquire() as conn:
        with pytest.raises(RuntimeError):
            await debit_pool(conn, "solve_pool", 1)
        tx = conn.transaction()
        await tx.start()
        try:
            before = await adjust_pool(conn, "solve_pool", refill_per_hour=0)
            claim = {
                "idempotency_key": f"claim-{suffix}",
                "ledger_id": f"ledger-{suffix}",
                "target_key": f"node:{suffix}:root",
                "user_id": suffix,
                "member_login": "example",
                "pool_id": "solve_pool",
                "claim_type": "PROOF_SOLVED",
                "policy_id": "legacy_v1",
                "awarded_score": 6,
                "legacy_equiv_score": 6,
            }
            async with conn.transaction():
                await debit_pool(conn, "solve_pool", 6, ref_claim_id=claim["ledger_id"])
                member = await record_credit(conn, **claim)
            assert (member["total_score"], member["solve_score"], member["compute_score"]) == (6, 6, 0)
            with pytest.raises(asyncpg.UniqueViolationError):
                async with conn.transaction():
                    await debit_pool(conn, "solve_pool", 6, ref_claim_id=f"retry-{suffix}")
                    await record_credit(conn, **{**claim, "ledger_id": f"retry-{suffix}"})
            assert (await read_pool(conn, "solve_pool")).available_balance == before.available_balance - 6
            assert await conn.fetchval(
                "SELECT count(*) FROM pm_points.pool_ledger WHERE ref_claim_id = ANY($1)",
                [claim["ledger_id"], f"retry-{suffix}"],
            ) == 1
            assert await conn.fetchval(
                "SELECT total_score FROM pm_points.member_balances WHERE user_id=$1", suffix
            ) == 6
        finally:
            await tx.rollback()


@pytest.mark.asyncio
async def test_pool_writer_waits_for_transaction_and_reads_rolled_back_balance(db_pool):
    async with db_pool.acquire() as first, db_pool.acquire() as second:
        tx = first.transaction()
        await tx.start()
        contender = None
        started = asyncio.Event()

        async def attempt_second_debit():
            second_tx = second.transaction()
            await second_tx.start()
            try:
                started.set()
                return await debit_pool(second, "solve_pool", 1)
            finally:
                await second_tx.rollback()

        try:
            initial = await adjust_pool(first, "solve_pool", refill_per_hour=0)
            await debit_pool(first, "solve_pool", initial.available_balance)
            contender = asyncio.create_task(attempt_second_debit())
            await started.wait()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(contender), timeout=0.1)
        finally:
            await tx.rollback()
        assert contender is not None
        updated = await contender
        # Rollback restores the original rate, so a tiny refill may accrue during the wait.
        assert initial.available_balance - 1 <= updated.available_balance <= initial.max_capacity - 1
