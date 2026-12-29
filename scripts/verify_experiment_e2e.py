"""Exercise cohort funding and shadow evaluation against a disposable service."""

import os
from uuid import uuid4

from verify_dual_mode_e2e import API, amount, assert_pool_debit, claim, require


def verify(points):
    original = points.request("/admin/v1/experiments")
    user = "sandbox-" + uuid4().hex
    policy = {
        "active_mode": "legacy_v1",
        "shadow_policies": ["hybrid_blend"],
        "cohorts": [{"policy": "boost_dynamic_v1", "members": [user]}],
        "task_slices": [],
    }
    target = f"node:{user}:root"
    try:
        points.request("/admin/v1/policy", policy)
        quote = points.request("/v1/quotes", {
            "user_id": user, "member_login": user,
            "targets": [{"target_key": target, "difficulty": "normal", "stalled_hours": 96,
                         "failed_attempts": 8, "blocked_descendants": 10}],
        })["quotes"][0]
        require(quote["reward_tier"] == "HIGH_BOUNTY", "Missing high bounty tier")
        award = claim(points, {
            "idempotency_key": user, "user_id": user, "member_login": user,
            "target_key": target, "claim_type": "PROOF_SOLVED", "difficulty": "normal",
            "evidence": {"task_id": user, "node_id": "root", "verifier_verdict": "VERIFIED"},
        })
        score = amount(award["awarded_score"])
        require(score == amount(quote["quoted_score"]) and score > 6, "Incorrect cohort amount")
        assert_pool_debit(points, "solve_pool", award["ledger_event_id"], amount(6))
        assert_pool_debit(points, "experiment_pool", award["ledger_event_id"], score - 6)
        series = points.request("/admin/v1/experiments")["series"]
        require(any(row["policy"] == "hybrid_blend" and row["points"] for row in series),
                "Shadow result missing from comparison")
        print(f"PASS cohort + shadow, solve debit 6, experiment debit {score - 6}, award {score}")
    finally:
        restored = points.request("/admin/v1/policy", {key: original[key] for key in policy})
        require(all(restored[key] == original[key] for key in policy), "Policy restore failed")


if __name__ == "__main__":
    verify(API(os.environ["E2E_POINTS_URL"], os.environ["POINTS_SERVICE_TOKEN"]))
