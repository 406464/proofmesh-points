-- Early 007 adopters indexed the entire (task_id, node_id) pair. Rejected
-- receipts may have unbounded IDs. New installations already use the hash
-- index from 007, so avoid locking and rebuilding it a second time.
DO $upgrade$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
        JOIN pg_catalog.pg_am am ON am.oid = c.relam
        WHERE i.indrelid = 'pm_points.claim_decisions'::regclass
          AND i.indexrelid = 'pm_points.decision_proof_identity'::regclass
          AND am.amname = 'btree'
    ) THEN
        DROP INDEX pm_points.decision_proof_identity;
        CREATE INDEX decision_proof_identity ON pm_points.claim_decisions
            USING hash ((request_payload #>> '{evidence,task_id}'))
            WHERE request_payload->>'claim_type' IN ('PROOF_SOLVED','DECOMP_ACCEPTED');
    END IF;
END;
$upgrade$;
