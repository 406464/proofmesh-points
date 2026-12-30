-- Gross awards consume the budget even when later reversed. Replanning a
-- branch or changing its version cannot reset its ancestors' spending.
CREATE TABLE pm_points.subtree_budgets (
    task_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    parent_node_id TEXT,
    subtree_cap NUMERIC(12,2) NOT NULL CHECK (subtree_cap >= 0),
    spent NUMERIC(12,2) NOT NULL CHECK (spent BETWEEN 0 AND subtree_cap),
    descendant_spent NUMERIC(12,2) NOT NULL CHECK (descendant_spent BETWEEN 0 AND spent),
    PRIMARY KEY (task_id,node_id)
);
CREATE UNIQUE INDEX one_root_per_task ON pm_points.subtree_budgets(task_id)
    WHERE parent_node_id IS NULL;

-- Confirmed invalidations, including those arriving before a delayed award.
CREATE TABLE pm_points.split_invalidations (
    task_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    node_version INTEGER NOT NULL CHECK (node_version >= 0),
    user_id TEXT NOT NULL,
    member_login TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('REPLAN','TAUTOLOGICAL_SPLIT')),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id,node_id,node_version)
);
CREATE INDEX split_invalidations_user ON pm_points.split_invalidations (user_id);
CREATE INDEX split_invalidations_login ON pm_points.split_invalidations (member_login);
-- Rejected claims also carry request_payload, including invalid or oversized
-- IDs. Bound index entries regardless of the shape of those receipts. Both
-- lookups compare the full task ID and check any node/version in the query.
CREATE INDEX decision_proof_identity ON pm_points.claim_decisions
    USING hash ((request_payload #>> '{evidence,task_id}'))
    WHERE request_payload->>'claim_type' IN ('PROOF_SOLVED','DECOMP_ACCEPTED');
