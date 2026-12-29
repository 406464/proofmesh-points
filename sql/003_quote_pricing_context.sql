-- Claims can arrive long after the Host read the features used for pricing.
-- Preserve those inputs across renewals for shadow evaluations and replay.
ALTER TABLE pm_points.score_quotes
    ADD COLUMN pricing_inputs JSONB,
    ADD COLUMN pricing_theta DOUBLE PRECISION;
ALTER TABLE pm_points.score_quote_history
    ADD COLUMN pricing_inputs JSONB,
    ADD COLUMN pricing_theta DOUBLE PRECISION;
