-- Explicitly opt in together with a matching Host, on an isolated ledger.
ALTER TABLE pm_points.policy_settings
    ADD COLUMN subtree_enabled BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE pm_points.split_invalidations
    ADD COLUMN root_budget_difficulty TEXT
    CHECK (root_budget_difficulty IN ('chore','normal','hard'));
