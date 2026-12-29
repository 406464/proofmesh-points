CREATE SCHEMA IF NOT EXISTS pm_points;

CREATE TABLE IF NOT EXISTS pm_points.pools (
    pool_id TEXT PRIMARY KEY CHECK (pool_id IN ('solve_pool', 'compute_pool', 'experiment_pool')),
    display_name TEXT NOT NULL,
    available_balance NUMERIC(18, 4) NOT NULL,
    max_capacity NUMERIC(18, 4) NOT NULL CHECK (max_capacity > 0),
    target_balance NUMERIC(18, 4) NOT NULL CHECK (target_balance > 0 AND target_balance <= max_capacity),
    overdraft_limit NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (overdraft_limit >= 0),
    refill_per_hour NUMERIC(18, 4) NOT NULL CHECK (refill_per_hour >= 0),
    last_refilled_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (pool_id = 'solve_pool' OR overdraft_limit = 0),
    CHECK (available_balance BETWEEN -overdraft_limit AND max_capacity)
);

-- Default budget is 10,000 capacity and 100 points/hour across the three pools.
INSERT INTO pm_points.pools
(pool_id, display_name, available_balance, max_capacity, target_balance, overdraft_limit, refill_per_hour)
VALUES
    ('solve_pool', '解题攻坚池', 6500, 6500, 3900, 975, 65),
    ('compute_pool', '验证机算力池', 2500, 2500, 1500, 0, 25),
    ('experiment_pool', '实验机动沙盒池', 1000, 1000, 600, 0, 10)
ON CONFLICT (pool_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS pm_points.pool_ledger (
    entry_id BIGSERIAL PRIMARY KEY,
    pool_id TEXT NOT NULL REFERENCES pm_points.pools(pool_id),
    delta NUMERIC(18, 4) NOT NULL,
    balance_after NUMERIC(18, 4) NOT NULL,
    thermostat_coeff NUMERIC(8, 4) NOT NULL,
    reason_kind TEXT NOT NULL,
    ref_claim_id TEXT,
    policy_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_pool_ledger_pool_time
ON pm_points.pool_ledger (pool_id, created_at DESC, entry_id DESC);

CREATE TABLE IF NOT EXISTS pm_points.score_quotes (
    user_id TEXT NOT NULL,
    target_key TEXT NOT NULL,
    policy_epoch TEXT NOT NULL,
    quote_id TEXT NOT NULL UNIQUE,
    quoted_score NUMERIC(12, 2) NOT NULL CHECK (quoted_score >= 0),
    legacy_baseline NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (legacy_baseline >= 0),
    experiment_delta NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (experiment_delta >= 0),
    policy_id TEXT NOT NULL DEFAULT 'legacy_v1',
    reward_tier TEXT NOT NULL DEFAULT 'STANDARD' CHECK (reward_tier IN ('HIGH_BOUNTY', 'BOOSTED', 'STANDARD')),
    locked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL CHECK (expires_at > locked_at),
    consumed_at TIMESTAMPTZ,
    leased_at TIMESTAMPTZ,
    PRIMARY KEY (user_id, target_key)
);
CREATE INDEX IF NOT EXISTS idx_score_quotes_expires ON pm_points.score_quotes (expires_at);
CREATE INDEX IF NOT EXISTS idx_score_quotes_leased_expires ON pm_points.score_quotes (expires_at)
WHERE leased_at IS NOT NULL AND consumed_at IS NULL;

CREATE TABLE IF NOT EXISTS pm_points.credit_ledger (
    ledger_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    member_login TEXT NOT NULL,
    pool_id TEXT NOT NULL REFERENCES pm_points.pools(pool_id),
    claim_type TEXT NOT NULL,
    target_key TEXT NOT NULL,
    awarded_score NUMERIC(12, 2) NOT NULL,
    legacy_equiv_score NUMERIC(12, 2) NOT NULL,
    policy_id TEXT NOT NULL,
    matched_quote_id TEXT,
    internal_debug_meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_credit_ledger_user_time
ON pm_points.credit_ledger (user_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_ledger_contribution
ON pm_points.credit_ledger (target_key, claim_type)
WHERE claim_type IN ('PROOF_SOLVED', 'DECOMP_ACCEPTED', 'VERIFIER_UPTIME_30M');

CREATE TABLE IF NOT EXISTS pm_points.member_balances (
    user_id TEXT PRIMARY KEY,
    member_login TEXT NOT NULL,
    total_score NUMERIC(18, 2) NOT NULL DEFAULT 0,
    solve_score NUMERIC(18, 2) NOT NULL DEFAULT 0,
    compute_score NUMERIC(18, 2) NOT NULL DEFAULT 0,
    legacy_shadow_score NUMERIC(18, 2) NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pm_points.claim_decisions (
    idempotency_key TEXT PRIMARY KEY,
    request_payload JSONB NOT NULL,
    response JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pm_points.policy_settings (
    singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
    active_mode TEXT NOT NULL DEFAULT 'boost_dynamic_v1',
    policy_epoch TEXT NOT NULL DEFAULT 'initial',
    shadow_policies JSONB NOT NULL DEFAULT '[]'::jsonb,
    cohorts JSONB NOT NULL DEFAULT '[]'::jsonb,
    task_slices JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO pm_points.policy_settings DEFAULT VALUES ON CONFLICT (singleton) DO NOTHING;

CREATE TABLE IF NOT EXISTS pm_points.experiment_evaluations (
    event_kind TEXT NOT NULL,
    event_key TEXT NOT NULL,
    policy TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id TEXT,
    task_id TEXT,
    features JSONB NOT NULL,
    baseline_score NUMERIC NOT NULL,
    simulated_score NUMERIC NOT NULL,
    awarded_score NUMERIC,
    virtual_balance NUMERIC,
    PRIMARY KEY (event_kind, event_key, policy)
);
CREATE INDEX IF NOT EXISTS idx_experiment_evaluations_policy_time
ON pm_points.experiment_evaluations (policy, occurred_at);

CREATE TABLE IF NOT EXISTS pm_points.experiment_shadow_pools (
    policy TEXT PRIMARY KEY,
    balance NUMERIC NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);


CREATE TABLE IF NOT EXISTS pm_points.compute_windows (
    window_start TIMESTAMPTZ PRIMARY KEY,
    roster JSONB NOT NULL,
    budget NUMERIC(18, 2) NOT NULL CHECK (budget >= 0),
    reserved NUMERIC(18, 2) NOT NULL DEFAULT 0 CHECK (reserved BETWEEN 0 AND budget)
);
