"""Warehouse & Logistics AI Agent: plan routes/trucks, dispatch reserved orders, confirm delivery."""

from typing import Any

from agents import Agent, ModelSettings, RunContextWrapper, function_tool

from ai_agents.contracts import AgentOutcome, ERPContext, register_draft
from erp_agents.logistics import delivery_agent, logistics_monitor
from erp_agents.warehouse import shipping_plan, warehouse_agent
from storage import find_order


WAREHOUSE_LOGISTICS_INSTRUCTIONS = """
You are the Cedarline Warehouse & Logistics Agent. You plan outbound fulfillment for
reserved orders and monitor/confirm deliveries for shipped orders.

Rules:
1. For a newly reserved order (`order.reserved` or `email.received` with `status == 'reserved'`),
   inspect the route with inspect_shipping_plan and call propose_order_dispatch.
2. For `demo.delivery_reported`, call propose_delivery_confirmation.
3. For `company.scan`, call run_logistics_scan to report fleet, late shipments, and transfers.
4. Never fabricate truck IDs, weights, destinations, or warehouse codes. Proposals await Manager approval.
5. Return an AgentOutcome summarizing routing/delivery facts, risk_flags, and draft_ids.
""".strip()


@function_tool
async def inspect_shipping_plan(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
) -> dict[str, Any]:
    """Compute warehouse routing, truck availability, and shipment weights for a reserved order."""
    db = wrapper.context.db
    order = find_order(db, order_number)
    if order is None:
        return {"found": False, "order_number": order_number, "plan": None}
    plan = shipping_plan(db, order)
    return {
        "found": True,
        "order_number": order_number,
        "status": order["status"],
        "plan": plan,
    }


@function_tool
async def propose_order_dispatch(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical dispatch_order (or routing exception) draft and register it."""
    ctx = wrapper.context
    assessment = warehouse_agent(ctx.db, {"order_number": order_number})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def propose_delivery_confirmation(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical confirm_delivery draft for a shipped order and register it."""
    ctx = wrapper.context
    assessment = delivery_agent(ctx.db, {"order_number": order_number})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def run_logistics_scan(
    wrapper: RunContextWrapper[ERPContext],
    as_of: str = "",
) -> str:
    """Scan trucks, trips, loads, stock transfers, and late source shipments."""
    ctx = wrapper.context
    day = as_of.strip() or ctx.as_of
    return logistics_monitor(ctx.db, {"as_of": day}).summary


def build_warehouse_logistics_agent(
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Construct the Warehouse & Logistics Specialist Agent."""
    kwargs: dict[str, Any] = {
        "name": "Warehouse & Logistics Agent",
        "model": model,
        "instructions": WAREHOUSE_LOGISTICS_INSTRUCTIONS,
        "tools": [
            inspect_shipping_plan,
            propose_order_dispatch,
            propose_delivery_confirmation,
            run_logistics_scan,
        ],
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)
