"""Finance & Risk AI Agent: audit return/refund eligibility, reconciliation, and risk flags."""

from typing import Any

from agents import Agent, ModelSettings, RunContextWrapper, function_tool

from ai_agents.contracts import AgentOutcome, ERPContext, register_draft
from erp_agents.finance import reconciliation_agent, refund_agent
from storage import minor_units, source


FINANCE_INSTRUCTIONS = """
You are the Cedarline Finance & Risk Agent. Your job is to audit payment reconciliation,
inspect return/refund requests against settled payments and prior refunds, flag anomalies
or over-refund risks, and prepare valid `record_refund` drafts for Manager approval.

Rules:
1. For `demo.return_received`, call inspect_return_context first to examine the order,
   settled payment, prior refunds, and remaining refundable quantity/amount, then call
   audit_and_propose_refund to register any valid `record_refund` draft.
2. For `company.scan`, call run_financial_reconciliation and report pending settlements or
   return-to-refund discrepancies.
3. Never invent payment IDs, amounts, or currency codes. Proposals await Manager approval.
4. Return an AgentOutcome with risk_flags (if any) and registered draft_ids.
""".strip()


@function_tool
async def run_financial_reconciliation(wrapper: RunContextWrapper[ERPContext]) -> str:
    """Audit pending payments, historical refunds, and return-to-refund ledger differences."""
    return reconciliation_agent(wrapper.context.db, {}).summary


@function_tool
async def inspect_return_context(
    wrapper: RunContextWrapper[ERPContext],
    return_reference: str,
    order_item_id: int,
    payment_id: int,
) -> dict[str, Any]:
    """Read order item, settled payment, and prior refunds for a return request."""
    db = wrapper.context.db
    already_recorded = bool(
        db.execute("SELECT 1 FROM demo_refunds WHERE return_reference = ?", (return_reference,)).fetchone()
    )
    item = next(
        (r for r in source(db, "sales_order_items") if r["sales_order_item_id"] == order_item_id),
        None,
    )
    if not item:
        return {"found": False, "return_reference": return_reference, "already_recorded": already_recorded}

    order = db.execute("SELECT * FROM sales_orders WHERE id = ?", (item["sales_order_id"],)).fetchone()
    payment = next(
        (
            r
            for r in source(db, "payments")
            if r["payment_id"] == payment_id and order and r["sales_order_id"] == order["id"]
        ),
        None,
    )
    prior_units = sum(
        row["quantity"]
        for row in source(db, "return_items")
        if row["sales_order_item_id"] == order_item_id
    )
    prior_units += db.execute(
        "SELECT coalesce(sum(quantity), 0) FROM demo_refunds WHERE order_item_id = ?",
        (order_item_id,),
    ).fetchone()[0]
    prior_paid = sum(
        minor_units(row["amount"])
        for row in source(db, "payment_refunds")
        if row["payment_id"] == payment_id and row["status"] == "completed"
    )
    prior_paid += db.execute(
        "SELECT coalesce(sum(amount_minor), 0) FROM demo_refunds WHERE payment_id = ?",
        (payment_id,),
    ).fetchone()[0]

    return {
        "found": True,
        "return_reference": return_reference,
        "already_recorded": already_recorded,
        "order_number": order["order_number"] if order else None,
        "order_status": order["status"] if order else None,
        "currency": order["currency"] if order else None,
        "quantity_ordered": item["quantity"],
        "quantity_fulfilled": item["quantity_fulfilled"],
        "prior_returned_units": prior_units,
        "remaining_returnable_units": max(0, item["quantity_fulfilled"] - prior_units),
        "payment_status": payment["status"] if payment else None,
        "payment_amount_minor": minor_units(payment["amount"]) if payment else 0,
        "prior_refunded_minor": prior_paid,
    }


@function_tool
async def audit_and_propose_refund(
    wrapper: RunContextWrapper[ERPContext],
    return_reference: str,
    order_item_id: int,
    payment_id: int,
    quantity: int,
    restock: bool,
    rationale: str = "",
) -> dict[str, Any]:
    """Validate refund eligibility and register a canonical record_refund draft if eligible."""
    ctx = wrapper.context
    assessment = refund_agent(
        ctx.db,
        {
            "return_reference": return_reference,
            "order_item_id": order_item_id,
            "payment_id": payment_id,
            "quantity": quantity,
            "restock": restock,
        },
    )
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return {
        "eligible": bool(proposals),
        "summary": assessment.summary,
        "drafts": proposals,
    }


def build_finance_risk_agent(
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Construct the Finance & Risk Specialist Agent."""
    kwargs: dict[str, Any] = {
        "name": "Finance & Risk Agent",
        "model": model,
        "instructions": FINANCE_INSTRUCTIONS,
        "tools": [
            run_financial_reconciliation,
            inspect_return_context,
            audit_and_propose_refund,
        ],
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)
