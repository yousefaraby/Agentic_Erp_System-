"""Shared context, Pydantic output schemas, and deterministic guardrails for ai_agents."""

from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from typing import Any, Literal

from pydantic import BaseModel, Field

from storage import Draft, connect


VALID_DRAFT_KINDS: frozenset[str] = frozenset({
    "dispatch_order",
    "confirm_delivery",
    "start_transfer",
    "post_goods_receipt",
    "replenish_stock",
    "post_stock_receipt",
    "request_order_details",
    "notify_customer",
    "send_order_confirmation",
    "review_intake_exception",
    "place_purchase_order",
    "follow_up_supplier",
    "record_refund",
    "publish_roster",
    "post_payroll",
})

_POSITIVE_INT_FIELDS = ("quantity", "order_quantity", "requested", "count")
_NON_NEGATIVE_INT_FIELDS = ("amount_minor", "unit_price_minor", "total_minor", "gross_minor")
_WAREHOUSE_CODE_FIELDS = (
    "warehouse",
    "origin_wh",
    "dest_wh",
    "origin_warehouse",
    "destination_warehouse",
)


@dataclass
class ERPContext:
    """Runtime context injected into every specialist agent and tool via RunContextWrapper."""

    db: sqlite3.Connection
    as_of: str
    event_key: str
    event_kind: str
    facts: dict[str, Any]
    collected_drafts: list[Draft] = field(default_factory=list)
    agent_notes: dict[str, str] = field(default_factory=dict)


class DraftProposal(BaseModel):
    """Structured record of a validated draft queued during tool execution."""

    kind: str
    target: str
    summary: str
    rationale: str = Field(description="Short business justification for the manager.")


class AgentOutcome(BaseModel):
    """Standardized output returned by every specialist agent and the orchestrator."""

    agent: str
    summary: str = Field(description="Concise 1-2 sentence operational summary.")
    reasoning: str = Field(description="Evidence-backed explanation referencing DB facts.")
    risk_flags: list[str] = Field(default_factory=list)
    draft_ids: list[str] = Field(
        default_factory=list,
        description="Targets/references of drafts registered in ctx.collected_drafts.",
    )
    recommended_next_step: Literal[
        "await_approval",
        "escalate_procurement",
        "no_action",
        "review_exception",
    ] = "await_approval"


def open_agent_db(path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection configured like storage.connect() for agent tool calls."""
    connect(path)  # Validate schema initialization via storage.connect first.
    connection = sqlite3.connect(path, timeout=30, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _require_int(value: Any, field_name: str) -> int:
    """Reject booleans and non-integer numeric values before bounds checks."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Draft {field_name} must be an integer.")
    return value


def validate_draft(db: sqlite3.Connection, draft: Draft) -> Draft:
    """Validate draft fields and DB references before queueing for manager approval."""
    if draft.kind not in VALID_DRAFT_KINDS:
        raise ValueError(f"Unsupported draft kind: {draft.kind}")
    if not isinstance(draft.target, str) or not draft.target.strip():
        raise ValueError("Draft target must be non-empty.")
    if not isinstance(draft.summary, str) or not draft.summary.strip():
        raise ValueError("Draft summary must be non-empty.")
    if not isinstance(draft.payload, dict):
        raise ValueError("Draft payload must be a dict.")

    payload = draft.payload
    for qty_field in _POSITIVE_INT_FIELDS:
        if qty_field in payload and payload[qty_field] is not None:
            if _require_int(payload[qty_field], qty_field) <= 0:
                raise ValueError(f"Draft {qty_field} must be positive.")

    for money_field in _NON_NEGATIVE_INT_FIELDS:
        if money_field in payload and payload[money_field] is not None:
            if _require_int(payload[money_field], money_field) < 0:
                raise ValueError(f"Draft {money_field} cannot be negative.")

    if "sku" in payload and payload["sku"] is not None:
        exists = db.execute(
            "SELECT 1 FROM products WHERE sku = ? AND active = 1",
            (payload["sku"],),
        ).fetchone()
        if not exists:
            raise ValueError(f"Unknown or inactive SKU: {payload['sku']}")

    for wh_field in _WAREHOUSE_CODE_FIELDS:
        if wh_field in payload and payload[wh_field] is not None:
            exists = db.execute(
                "SELECT 1 FROM warehouses WHERE code = ?",
                (payload[wh_field],),
            ).fetchone()
            if not exists:
                raise ValueError(f"Unknown warehouse code in {wh_field}: {payload[wh_field]}")

    return draft


def register_draft(ctx: ERPContext, draft: Draft, rationale: str = "") -> DraftProposal:
    """Validate and deduplicate a Draft by (kind, target) in ERPContext."""
    validated = validate_draft(ctx.db, draft)
    if not any(
        existing.kind == validated.kind and existing.target == validated.target
        for existing in ctx.collected_drafts
    ):
        ctx.collected_drafts.append(validated)
    return DraftProposal(
        kind=validated.kind,
        target=validated.target,
        summary=validated.summary,
        rationale=rationale.strip() or validated.summary,
    )
