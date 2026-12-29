"""Public leaderboard projection and internal quota snapshots."""

from fastapi import APIRouter, Request

from .quotes import PUBLIC_HIGHLIGHTS

router = APIRouter()
FORMULA_LABEL = "Dynamic Pool & Incentive Engine (3h Price-Locked, Multi-Pool Managed)"


def format_markdown(members: list[dict]) -> str:
    lines = ["### ProofMesh leaderboard", ""]
    for row in members:
        name = " ".join(row["member"].split())
        lines.append(
            f"    {name} | {row['total_score']:.2f} pts ({row['share_pct']:.1f}%) | "
            f"{row['verified_leaves']} leaves, {row['accepted_decompositions']} decompositions, "
            f"{row['assisted_handoffs']} handoffs, {row['useful_replan_triggers']} replan triggers | "
            f"{row['research_events']} exploration events ({row['research_self_reported_tokens']} exploration tokens) | "
            f"{row['active_minutes']:.2f} active min [SERVER-MEASURED] | {row['self_reported_tokens']} tokens [SELF-REPORTED]"
        )
    if not members:
        lines.append("No contributions yet.")
    return "\n".join(lines)


@router.get("/v1/leaderboard")
async def leaderboard(request: Request):
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(
            """WITH outcomes AS (
                   SELECT user_id,
                          count(*) FILTER (WHERE claim_type='PROOF_SOLVED') AS verified_leaves,
                          count(*) FILTER (WHERE claim_type='DECOMP_ACCEPTED') AS accepted_decompositions
                   FROM pm_points.credit_ledger GROUP BY user_id
               )
               SELECT b.*, coalesce(o.verified_leaves,0) AS verified_leaves,
                      coalesce(o.accepted_decompositions,0) AS accepted_decompositions
               FROM pm_points.member_balances b LEFT JOIN outcomes o USING(user_id)
               ORDER BY b.total_score DESC,b.member_login,b.user_id"""
        )
    total = sum(row["total_score"] for row in rows)
    members = [
        {
            "member": row["member_login"], "total_score": float(row["total_score"]),
            "impact_score": float(row["solve_score"]), "effort_score": float(row["compute_score"]),
            "solve_score": float(row["solve_score"]), "compute_score": float(row["compute_score"]),
            "verified_leaves": row["verified_leaves"], "accepted_decompositions": row["accepted_decompositions"],
            "share_pct": round(float(row["total_score"] / total * 100), 1) if total else 0.0,
            "online": False, "models": [], "harnesses": [], "verified_lines": 0, "verify_calls": 0,
            "compile_seconds": 0.0, "self_reported_input_tokens": 0, "self_reported_output_tokens": 0,
            "assisted_handoffs": 0, "useful_replan_triggers": 0, "sessions": 0, "active_minutes": 0.0, "active_seconds": 0.0,
            "research_events": 0, "research_self_reported_tokens": 0, "self_reported_tokens": 0,
        }
        for row in rows
    ]
    return {
        "tasks_total": 0, "tasks_merged": 0, "members": members, "models": [], "harnesses": [],
        "scoring_formula": FORMULA_LABEL, "leaderboard_markdown": format_markdown(members),
        "scoring_source": "proofmesh-points", "reward_highlights": PUBLIC_HIGHLIGHTS,
    }


@router.get("/v1/members/{user_id}/quota-snapshot")
async def quota_snapshot(request: Request, user_id: str):
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT user_id,total_score,solve_score,compute_score,updated_at
               FROM pm_points.member_balances WHERE user_id=$1""",
            user_id,
        )
        if row:
            return {**dict(row), "extra_leases": min(4, max(0, int(row["total_score"] // 100)))}
        return {"user_id": user_id, "total_score": 0.0, "solve_score": 0.0, "compute_score": 0.0,
                "extra_leases": 0, "updated_at": await conn.fetchval("SELECT clock_timestamp()")}
