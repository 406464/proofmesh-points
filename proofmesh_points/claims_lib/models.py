"""Claim and receipt validation, monetary constants and retryable shortfalls."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from ..quotes import TargetKey

Identifier = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512, pattern=r"^[^\x00]+$"),
]
RequestKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1800, pattern=r"^[^\x00]+$"),
]
CENT = Decimal("0.01")
ZERO = Decimal(0)


class Reversal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_type: Literal["REVERSAL"]
    idempotency_key: RequestKey
    original_idempotency_key: RequestKey | None = None
    original_ledger_id: Identifier | None = Field(default=None, pattern=r"^[^\x00]+$")

    @model_validator(mode="after")
    def validate_reference(self):
        if (self.original_idempotency_key is None) == (self.original_ledger_id is None):
            raise ValueError("Supply exactly one original reference")
        return self


class SplitInvalidated(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_type: Literal["SPLIT_INVALIDATED"]
    idempotency_key: RequestKey
    task_id: Identifier
    node_id: Identifier
    node_version: int = Field(strict=True, ge=0, le=2**31 - 1)
    user_id: Identifier
    member_login: Identifier
    reason: Literal["REPLAN", "TAUTOLOGICAL_SPLIT"]
    root_budget_difficulty: Literal["chore", "normal", "hard"] | None = None


class PoolShortfall(HTTPException):
    def __init__(self, pool_id: str, detail: str):
        super().__init__(503, detail)
        self.pool_id = pool_id


class RetryableClockSkew(HTTPException):
    def __init__(self, pool_id: str):
        super().__init__(
            503,
            {
                "code": "RETRYABLE_CLOCK_SKEW",
                "retryable": True,
                "message": "Receipt timestamp is ahead of the Points database clock",
            },
        )
        self.pool_id = pool_id


class Claim(BaseModel):
    idempotency_key: RequestKey
    user_id: Identifier
    member_login: Identifier
    claim_type: Literal["PROOF_SOLVED", "DECOMP_ACCEPTED", "VERIFIER_UPTIME_30M"]
    target_key: TargetKey
    difficulty: Literal["chore", "normal", "hard"] = "normal"
    evidence: dict[str, Any]

    @field_validator("evidence")
    @classmethod
    def validate_ids(cls, evidence):
        # The replay check casts the request to jsonb before adjudication.
        stack = [evidence]
        while stack:
            item = stack.pop()
            if isinstance(item, str) and "\x00" in item:
                raise ValueError("Invalid evidence text")
            if isinstance(item, dict):
                stack.extend(item.keys())
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
        return evidence


class WorkerReceipt(BaseModel):
    worker_id: Identifier
    user_id: Identifier
    member_login: Identifier | None = None
    uptime_ratio: Decimal = Field(ge=0, le=1)
    env_fault_count: int = Field(ge=0)
    timeout_reject_count: int = Field(ge=0)
    verified_jobs_weighted: Decimal = Field(ge=0, max_digits=12, decimal_places=4)
    sandbox_ok: bool
    lcas_warm: bool

    def rejection(self) -> str | None:
        if self.env_fault_count:
            return "REJECTED_ENV_FAULT_IN_WINDOW"
        if self.timeout_reject_count:
            return "REJECTED_TIMEOUT_IN_WINDOW"
        if self.uptime_ratio < Decimal("0.9") or not (self.sandbox_ok and self.lcas_warm):
            return "REJECTED_VERIFIER_HEALTH"
        return None


class WindowReceipt(BaseModel):
    window_start: datetime
    worker_id: Identifier
    workers: list[WorkerReceipt] = Field(min_length=1, max_length=2000)
