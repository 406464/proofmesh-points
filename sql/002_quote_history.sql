-- A finalized receipt can reach Points after the original three-hour quote expired.
-- Retain replaced quotes for settlement against the receipt's finalization timestamp.
CREATE TABLE IF NOT EXISTS pm_points.score_quote_history (
    LIKE pm_points.score_quotes INCLUDING DEFAULTS INCLUDING CONSTRAINTS,
    PRIMARY KEY (quote_id)
);

CREATE INDEX IF NOT EXISTS idx_quote_history_member_target_time
ON pm_points.score_quote_history (user_id, target_key, locked_at DESC);

CREATE INDEX IF NOT EXISTS idx_score_quotes_active_experiment
ON pm_points.score_quotes (expires_at)
WHERE consumed_at IS NULL AND experiment_delta > 0;
