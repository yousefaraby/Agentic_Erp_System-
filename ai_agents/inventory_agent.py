"""Inventory Strategist AI Agent: analyze reorder gaps, donor warehouses, transfers, and receipts."""

from typing import Any

from agents import Agent, ModelSettings, RunContextWrapper, function_tool

from ai_agents.contracts import AgentOutcome, ERPContext, register_draft
from erp_agents.analytics import inventory_metrics, low_stock_rows
from erp_agents.inventory import (
    open_shortages,
    receipt_agent,
    stock_receipt_agent,
    stock_reconciliation_agent,
    stock_review_agent,
    transfer_agent,
)
from storage import source


INVENTORY_INSTRUCTIONS = """
You are the Cedarline Inventory Strategist Agent. Your job is to analyze warehouse stock
against reorder points, inbound replenishments, and customer order shortages, and decide
whether an internal warehouse transfer is safe or if the gap must be escalated to Procurement.

Rules:
1. For `inventory.startup_review`, call get_low_stock_report and propose_startup_replenishments.
2. For `email.received` with `awaiting_stock`, call inspect_order_shortages_and_donors first.
   - If a donor warehouse can cover the shortage without dropping below its own reorder_point,
     call propose_order_transfers and set recommended_next_step='await_approval'.
   - If no donor warehouse can safely cover the gap, explain the exact shortfall and set
     recommended_next_step='escalate_procurement'.
3. For `demo.receipt_reported` or `demo.stock_receipt`, call propose_receipt_posting.
4. For `company.scan`, call run_stock_reconciliation and get_low_stock_report.
5. Never invent quantities, warehouse codes, or SKUs. Proposals await Manager approval.
""".strip()


@function_tool
async def get_low_stock_report(wrapper: RunContextWrapper[ERPContext]) -> dict[str, Any]:
    """Return per-warehouse inventory metrics and all SKUs at or below reorder point."""
    db = wrapper.context.db
    return {
        "metrics": inventory_metrics(db),
        "low_stock": low_stock_rows(db),
    }


@function_tool
async def inspect_order_shortages_and_donors(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
) -> dict[str, Any]:
    """Inspect uncovered order shortages and candidate donor warehouses with safety buffers."""
    db = wrapper.context.db
    order, destination, shortages = open_shortages(db, order_number)
    if order is None or destination is None or not shortages:
        return {
            "order_number": order_number,
            "destination": destination["code"] if destination else None,
            "shortages": [],
            "donors_by_sku": {},
        }

    eligible = {r["warehouse_id"] for r in source(db, "branch_warehouse_services") if r["can_transfer"]}
    reorder_points = {(r["warehouse_id"], r["product_id"]): r["reorder_point"] for r in source(db, "inventory")}
    fulfilling = {
        row[0]
        for row in db.execute(
            "SELECT warehouse_id FROM branch_warehouses WHERE branch_id = ?",
            (order["branch_id"],),
        )
    }

    donors_by_sku: dict[str, list[dict[str, Any]]] = {}
    for item in shortages:
        rows = db.execute(
            """
            SELECT w.id, w.code, i.on_hand, i.reserved, (i.on_hand - i.reserved) AS available
            FROM inventory AS i
            JOIN warehouses AS w ON w.id = i.warehouse_id
            WHERE i.product_id = ?
            ORDER BY available DESC, w.id
            """,
            (item["product_id"],),
        ).fetchall()
        candidates = []
        for donor in rows:
            if donor["id"] in fulfilling:
                continue
            buffer = reorder_points.get((donor["id"], item["product_id"]), 0)
            safe_excess = donor["available"] - buffer
            candidates.append(
                {
                    "warehouse": donor["code"],
                    "available": donor["available"],
                    "reorder_point": buffer,
                    "safe_excess": safe_excess,
                    "transfer_eligible": donor["id"] in eligible and destination["id"] in eligible,
                    "can_cover": (donor["id"] in eligible and destination["id"] in eligible and safe_excess >= item["missing"]),
                }
            )
        donors_by_sku[item["sku"]] = candidates

    return {
        "order_number": order_number,
        "destination": destination["code"],
        "destination_transfer_eligible": destination["id"] in eligible,
        "shortages": shortages,
        "donors_by_sku": donors_by_sku,
    }


@function_tool
async def propose_startup_replenishments(
    wrapper: RunContextWrapper[ERPContext],
    as_of: str = "",
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical startup stock replenishment drafts (transfer or purchase) and register them."""
    ctx = wrapper.context
    day = as_of.strip() or ctx.as_of
    assessment = stock_review_agent(ctx.db, {"as_of": day})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def propose_order_transfers(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical inter-warehouse transfer drafts for uncovered order shortages."""
    ctx = wrapper.context
    assessment = transfer_agent(ctx.db, {"order_number": order_number})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def propose_receipt_posting(
    wrapper: RunContextWrapper[ERPContext],
    replenishment_id: int,
    is_stock_replenishment: bool = False,
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical goods/stock receipt draft for an inbound replenishment."""
    ctx = wrapper.context
    planner = stock_receipt_agent if is_stock_replenishment else receipt_agent
    assessment = planner(ctx.db, {"replenishment_id": replenishment_id})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def run_stock_reconciliation(wrapper: RunContextWrapper[ERPContext]) -> str:
    """Audit historical stock movements, reservations, and active product categories."""
    return stock_reconciliation_agent(wrapper.context.db, {}).summary


def build_inventory_strategist_agent(
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Construct the Inventory Strategist Specialist Agent."""
    kwargs: dict[str, Any] = {
        "name": "Inventory Strategist Agent",
        "model": model,
        "instructions": INVENTORY_INSTRUCTIONS,
        "tools": [
            get_low_stock_report,
            inspect_order_shortages_and_donors,
            propose_startup_replenishments,
            propose_order_transfers,
            propose_receipt_posting,
            run_stock_reconciliation,
        ],
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)
