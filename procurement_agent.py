"""Procurement Specialist AI Agent: compare suppliers, flag overdue POs, and draft purchases."""

from typing import Any

from agents import Agent, ModelSettings, RunContextWrapper, function_tool

from ai_agents.contracts import AgentOutcome, ERPContext, register_draft
from erp_agents.inventory import open_shortages
from erp_agents.procurement import active_suppliers, overdue_supplier_agent, purchase_agent
from storage import minor_units, source


PROCUREMENT_INSTRUCTIONS = """
You are the Cedarline Procurement Agent. Your job is to investigate uncovered order
shortages and overdue purchase orders using your tools, compare eligible suppliers on
cost, minimum order quantity (MOQ), and lead time, and prepare canonical drafts for
Manager approval.

Rules:
1. Always inspect supplier options with get_order_shortages_and_supplier_options before
   calling propose_purchase_orders when handling an awaiting_stock order.
2. When scanning company operations or overdue supply, call get_overdue_purchase_orders
   and propose_overdue_supplier_followups when follow-ups are needed.
3. Never invent supplier names, unit costs, MOQs, lead times, or PO numbers.
4. Never claim a purchase order was placed or emailed—proposals await Manager approval.
5. Return an AgentOutcome summarizing options compared, reasoning, any risk_flags, and draft_ids.
""".strip()


@function_tool
async def get_order_shortages_and_supplier_options(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
    as_of: str = "",
) -> dict[str, Any]:
    """Return uncovered shortages for an order along with all valid supplier quotes."""
    ctx = wrapper.context
    day = as_of.strip() or ctx.as_of
    order, destination, shortages = open_shortages(ctx.db, order_number)
    if order is None or destination is None or not shortages:
        return {
            "order_number": order_number,
            "destination": destination["code"] if destination else None,
            "shortages": [],
            "options_by_sku": {},
        }

    suppliers = active_suppliers(ctx.db)
    offers = source(ctx.db, "supplier_products")
    options_by_sku: dict[str, list[dict[str, Any]]] = {}

    for item in shortages:
        quotes = []
        for offer in offers:
            if (
                offer["product_id"] != item["product_id"]
                or offer["supplier_id"] not in suppliers
                or offer["valid_from"][:10] > day
                or (offer["valid_to"] and offer["valid_to"][:10] < day)
            ):
                continue
            supplier = suppliers[offer["supplier_id"]]
            qty = max(item["missing"], offer["min_order_qty"])
            cost = minor_units(offer["unit_cost"])
            quotes.append(
                {
                    "supplier_id": supplier["supplier_id"],
                    "supplier": supplier["name"],
                    "supplier_sku": offer["supplier_sku"],
                    "min_order_qty": offer["min_order_qty"],
                    "order_quantity": qty,
                    "unit_cost_minor": cost,
                    "total_minor": cost * qty,
                    "currency": "USD",
                    "lead_days": offer["lead_time_days"],
                    "is_preferred": bool(offer["is_preferred"]),
                }
            )
        quotes.sort(
            key=lambda q: (
                q["total_minor"],
                q["lead_days"],
                not q["is_preferred"],
                q["supplier_id"],
            )
        )
        options_by_sku[item["sku"]] = quotes

    return {
        "order_number": order_number,
        "destination": destination["code"],
        "shortages": shortages,
        "options_by_sku": options_by_sku,
    }


@function_tool
async def get_overdue_purchase_orders(
    wrapper: RunContextWrapper[ERPContext],
    as_of: str = "",
) -> dict[str, Any]:
    """Inspect overdue purchase orders and source receipt discrepancies."""
    ctx = wrapper.context
    day = as_of.strip() or ctx.as_of
    assessment = overdue_supplier_agent(ctx.db, {"as_of": day})
    return {
        "summary": assessment.summary,
        "overdue_count": len(assessment.drafts),
        "overdue_pos": [
            {
                "po_number": draft.target,
                "recipient": draft.payload.get("recipient"),
                "expected_date": draft.payload.get("expected_date"),
                "message": draft.payload.get("message"),
            }
            for draft in assessment.drafts
        ],
    }


@function_tool
async def propose_purchase_orders(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
    as_of: str = "",
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical purchase order drafts for uncovered order shortages and register them."""
    ctx = wrapper.context
    day = as_of.strip() or ctx.as_of
    assessment = purchase_agent(ctx.db, {"order_number": order_number, "as_of": day})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or draft.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def propose_overdue_supplier_followups(
    wrapper: RunContextWrapper[ERPContext],
    as_of: str = "",
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical supplier follow-up drafts for overdue POs and register them."""
    ctx = wrapper.context
    day = as_of.strip() or ctx.as_of
    assessment = overdue_supplier_agent(ctx.db, {"as_of": day})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or draft.summary)
        proposals.append(prop.model_dump())
    return proposals


def build_procurement_agent(
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Construct the Procurement Specialist Agent."""
    kwargs: dict[str, Any] = {
        "name": "Procurement Agent",
        "model": model,
        "instructions": PROCUREMENT_INSTRUCTIONS,
        "tools": [
            get_order_shortages_and_supplier_options,
            get_overdue_purchase_orders,
            propose_purchase_orders,
            propose_overdue_supplier_followups,
        ],
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)
