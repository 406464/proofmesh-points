"""Task-serialized conservation for verified split trees, in integer cents."""

from dataclasses import dataclass
from decimal import Decimal

from fastapi import HTTPException

from ..experiments import Pricing
from ..strategies import DIFFICULTIES, adjust_subtree_price, descendant_cents
from .models import CENT, ZERO, Claim


@dataclass(frozen=True)
class Branch:
    node: str
    children: int
    cap: int

    @property
    def dividend(self) -> int:
        return self.cap // 5 if self.children >= 2 else 0


def validate_subtree_id(field: str, value: str) -> None:
    # A budget key must also fit the eventual SPLIT_INVALIDATED receipt.
    if len(value.encode("utf-8")) > 512:
        raise HTTPException(422, f"{field} exceeds 512 UTF-8 bytes")


def path_for(claim: Claim) -> list[Branch]:
    """Require the authoritative path even when a proof directly solves the root."""
    evidence = claim.evidence
    split = claim.claim_type == "DECOMP_ACCEPTED"
    version = evidence.get("node_version")
    if split and (type(version) is not int or not 0 <= version < 2**31):
        raise ValueError("Missing split version")
    frozen = evidence.get("root_budget_difficulty")
    if "root_budget_difficulty" in evidence and (not isinstance(frozen, str) or frozen not in DIFFICULTIES):
        raise ValueError("Invalid frozen difficulty")
    path = evidence.get("subtree_path")
    if not isinstance(path, list) or not 1 <= len(path) <= 512:
        raise ValueError("Missing or invalid path")
    validate_subtree_id("task_id", evidence["task_id"])
    seen = set()
    result = []
    for item in path:
        if not isinstance(item, dict):
            raise ValueError("Invalid branch")
        node, difficulty, count = (item.get(key) for key in ("node_id", "difficulty", "child_count"))
        if (not isinstance(node, str) or not node or node.strip() != node
                or node in seen or not isinstance(difficulty, str) or difficulty not in DIFFICULTIES
                or type(count) is not int or not 0 <= count < 2**31):
            raise ValueError("Invalid branch")
        validate_subtree_id("node_id", node)
        seen.add(node)
        cap = 100 * DIFFICULTIES[difficulty]
        if not result and frozen is not None:
            cap = min(cap, 100 * DIFFICULTIES[frozen])
        if result:
            parent = result[-1]
            if not parent.children:
                raise ValueError("Child under leaf")
            cap = min(cap, descendant_cents(parent.cap, parent.children) // parent.children)
        result.append(Branch(node, count, cap))
    if (result[-1].node != evidence["node_id"] or bool(result[-1].children) != split
            or path[-1]["difficulty"] != claim.difficulty):
        raise ValueError("Receipt does not match path")
    return result


@dataclass(frozen=True)
class Budget:
    task: str
    path: list[Branch]
    limit: Decimal
    penalty: int = 0
    reduction_bps: int = 10_000

    def adjusted(self, price: Decimal) -> Decimal:
        # Apply the user penalty even to quotes already lower than the cap.
        return adjust_subtree_price(price, self.limit, self.reduction_bps, self.penalty)

    def constrain(self, pricing: Pricing) -> Pricing:
        score = self.adjusted(pricing.score)
        baseline = self.adjusted(pricing.baseline_score)
        # Debit premiums only on the portion that survives the cut. A fallback
        # to baseline must also stay within the same budget.
        delta = min(pricing.experiment_delta, max(ZERO, score - baseline))
        return Pricing(score, baseline, delta, pricing.policy, pricing.epoch)

    async def charge(self, conn, awarded: Decimal):
        """Debit every ancestor in the same transaction as pool and member."""
        nodes = [b.node for b in self.path]
        caps = [b.cap * CENT for b in self.path]
        if not self.limit.is_finite():
            # A direct, unsplit proof keeps the original 3h quote. Its receipt
            # spends the entire root and blocks later claims under other IDs.
            caps[0] = awarded
        await conn.execute("""
            INSERT INTO pm_points.subtree_budgets AS b
                (task_id,node_id,parent_node_id,subtree_cap,spent,descendant_spent)
            SELECT $1,node,parent,cap,$5::numeric,CASE WHEN node=$6 THEN 0 ELSE $5::numeric END
            FROM unnest($2::text[], $3::text[], $4::numeric[]) AS p(node,parent,cap)
            ON CONFLICT (task_id,node_id) DO UPDATE SET
                spent=b.spent+excluded.spent,
                descendant_spent=b.descendant_spent+excluded.descendant_spent
        """, self.task, nodes, [None, *nodes[:-1]], caps, awarded, nodes[-1])


async def confirmed_penalty(conn, user_id: str) -> int:
    """Ordinary replans cancel a version without impairing future dividends."""
    return await conn.fetchval("""
        SELECT count(*) FROM pm_points.split_invalidations
        WHERE user_id=$1 AND reason='TAUTOLOGICAL_SPLIT'
    """, user_id)


async def remaining(conn, claim: Claim, path: list[Branch]) -> Budget | str:
    """Caller holds both the task lock and the member pricing lock."""
    evidence = claim.evidence
    task = evidence["task_id"]
    final = path[-1]
    split = bool(final.children)
    penalty = 0
    if split:
        if await conn.fetchval("""
            SELECT 1 FROM pm_points.split_invalidations
            WHERE task_id=$1 AND node_id=$2 AND node_version=$3
        """, task, final.node, evidence["node_version"]):
            return "REJECTED_INVALIDATED_SPLIT"
        penalty = await confirmed_penalty(conn, claim.user_id)
    rows = await conn.fetch("""
        SELECT node_id, parent_node_id, subtree_cap, spent, descendant_spent
        FROM pm_points.subtree_budgets
        WHERE task_id=$1 AND (parent_node_id IS NULL OR node_id=ANY($2::text[]))
    """, task, [b.node for b in path])
    if rows and any(r["parent_node_id"] is None and r["node_id"] != path[0].node for r in rows):
        return "REJECTED_SUBTREE_MISMATCH"
    if not rows and await conn.fetchval("""
        SELECT 1 FROM pm_points.claim_decisions d JOIN pm_points.credit_ledger c USING(idempotency_key)
        WHERE d.request_payload->>'claim_type' IN ('PROOF_SOLVED','DECOMP_ACCEPTED')
          AND d.request_payload #>> '{evidence,task_id}'=$1 LIMIT 1
    """, task):
        # A pre-migration task has no reliable branch breakdown. Its old
        # grants are replayable, but adding a fresh budget could pay twice.
        return "REJECTED_UNMIGRATED_SUBTREE"
    # A replan can overtake the old proof in the outbox. Prefer the
    # original root budget from the Host and honor any smaller prior freeze.
    frozen = evidence.get("root_budget_difficulty")
    history = await conn.fetchrow("""
        SELECT count(*) AS notices,
               min(CASE root_budget_difficulty WHEN 'chore' THEN 2
                    WHEN 'normal' THEN 6 WHEN 'hard' THEN 14 END) AS ceiling
        FROM pm_points.split_invalidations WHERE task_id=$1
    """, task)
    if history["ceiling"] is not None:
        root = path[0]
        path = [Branch(root.node, root.children, min(root.cap, history["ceiling"] * 100)), *path[1:]]
    elif not rows and frozen is None and history["notices"]:
        return "REJECTED_SUBTREE_MISMATCH"
    if not split and len(path) == 1:
        if not rows and frozen is None and not history["notices"]:
            return Budget(task, path, Decimal("Infinity"))
        # A replan can replace the previous split by a verified direct proof.
        # Only an explicit, versioned path identifies this same, funded root.
        # Preserve the original cap and gross spending in the normal path below.
        version = evidence.get("node_version")
        if ("subtree_path" not in evidence or type(version) is not int
                or not 0 <= version < 2**31):
            return "REJECTED_SUBTREE_MISMATCH"

    # Even a forged width or repeated replan cannot spend past the first
    # branch cap. Keep dividends available when leaves arrive first.
    previous = {r["node_id"]: r for r in rows}
    available = path[0].cap
    effective = []
    for idx, branch in enumerate(path):
        row = previous.get(branch.node)
        cap = branch.cap
        if effective:
            parent = effective[-1]
            cap = min(cap, descendant_cents(parent.cap, parent.children) // parent.children)
        if row is not None:
            cap = min(cap, int(row["subtree_cap"] * 100))
        effective.append(Branch(branch.node, branch.children, cap))
        if row is None:
            continue
        if row["parent_node_id"] != (path[idx - 1].node if idx else None):
            return "REJECTED_SUBTREE_MISMATCH"
        available = min(available, cap - int(row["spent"] * 100))
        if idx < len(path) - 1:
            space = descendant_cents(cap, branch.children) - int(row["descendant_spent"] * 100)
            available = min(available, space)
    final = effective[-1]
    limit = final.cap
    bps = 10_000
    if split:
        bps = evidence.get("reduction_bps", 10_000)
        if type(bps) is not int or not 0 <= bps <= 10_000:
            return "REJECTED_INVALID_RECEIPT"
        same = evidence.get("self_decomposed") is True
        limit = final.dividend // (4 if same else 1)
    limit = min(limit, available)
    if limit <= 0:
        return "REJECTED_SUBTREE_CAP"
    if limit * bps < 10_000 * (1 + penalty):
        return "REJECTED_ZERO_AWARD"
    return Budget(task, effective, limit * CENT, penalty, bps)
