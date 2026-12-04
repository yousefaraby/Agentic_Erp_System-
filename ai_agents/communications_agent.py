"""Communications Specialist AI Agent: draft grounded customer and supplier emails."""

from typing import Any, Literal

from agents import Agent, ModelSettings, RunContextWrapper, function_tool

from ai_agents.contracts import AgentOutcome, ERPContext, register_draft
from erp_agents.communications import customer_agent, plan_confirmation
from storage import Draft, find_order, source


COMMUNICATIONS_INSTRUCTIONS = """
You are the Cedarline Communications Agent. Your job is to prepare clear, accurate,
professional customer or supplier emails based strictly on database facts.

Rules:
1. Always call get_order_communication_facts before writing any custom order email prose.
2. For order confirmations (`order.confirmation_requested` or `email.received` after booking),
   call propose_order_confirmation. You may provide a polite, tailored `custom_message` that
   includes every exact SKU, quantity, unit price, total, currency, and stock status from DB.
3. For delivered orders (`order.delivered`), call propose_delivery_notice.
4. For missing details or supplier follow-ups when asked directly, call propose_custom_email_draft.
5. Never invent prices, totals, SKUs, dates, or email addresses. Never claim an email was
   already sent—drafts await Manager approval in Cedarline Manager.xlsx.
6. Return an AgentOutcome summarizing drafted communications and registered draft_ids.
""".strip()


@function_tool
async def get_order_communication_facts(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
) -> dict[str, Any]:
    """Read customer contact, branch, status, itemized lines, and totals for a sales order."""
    db = wrapper.context.db
    order = find_order(db, order_number)
    if order is None:
        return {"found": False, "order_number": order_number}
    customer = db.execute(
        "SELECT name, email, active FROM customers WHERE id = ?",
        (order["customer_id"],),
    ).fetchone()
    branch = db.execute("SELECT code FROM branches WHERE id = ?", (order["branch_id"],)).fetchone()
    lines = db.execute(
        """
        SELECT p.sku, p.unit, i.quantity, i.unit_price_minor
        FROM sales_order_items AS i
        JOIN products AS p ON p.id = i.product_id
        WHERE i.order_id = ?
        ORDER BY i.id
        """,
        (order["id"],),
    ).fetchall()
    return {
        "found": True,
        "order_number": order["order_number"],
        "status": order["status"],
        "branch": branch["code"] if branch else None,
        "currency": order["currency"],
        "total_minor": order["total_minor"],
        "customer_name": customer["name"] if customer else None,
        "customer_email": customer["email"] if customer else None,
        "customer_active": bool(customer["active"]) if customer else False,
        "items": [dict(r) for r in lines],
    }


@function_tool
async def get_supplier_contact(
    wrapper: RunContextWrapper[ERPContext],
    supplier_id: int,
) -> dict[str, Any]:
    """Look up active supplier name and email address from source records."""
    suppliers = source(wrapper.context.db, "suppliers")
    match = next((s for s in suppliers if s["supplier_id"] == supplier_id), None)
    if not match:
        return {"found": False, "supplier_id": supplier_id}
    return {
        "found": True,
        "supplier_id": match["supplier_id"],
        "name": match["name"],
        "email": match["email"],
        "is_active": bool(match["is_active"]),
    }


@function_tool
async def propose_order_confirmation(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
    custom_subject: str = "",
    custom_message: str = "",
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Prepare a canonical order confirmation draft (with optional AI prose) and register it."""
    ctx = wrapper.context
    event_facts = dict(ctx.facts)
    if "intake" not in event_facts or event_facts["intake"].get("order_number") != order_number:
        order = find_order(ctx.db, order_number)
        if order is None:
            return []
        customer = ctx.db.execute(
            "SELECT email FROM customers WHERE id = ?", (order["customer_id"],)
        ).fetchone()
        event_facts = {
            "sender": customer["email"] if customer else "",
            "intake": {
                "order_number": order_number,
                "status": order["status"],
                "shortages": event_facts.get("intake", {}).get("shortages", []),
            },
        }
    assessment = plan_confirmation(ctx.db, event_facts)
    proposals = []
    for draft in assessment.drafts:
        payload = dict(draft.payload)
        if custom_subject.strip():
            payload["subject"] = " ".join(custom_subject.splitlines()).strip()
        if custom_message.strip():
            payload["message"] = custom_message.strip()
        updated = Draft(draft.kind, draft.target, draft.summary, payload)
        prop = register_draft(ctx, updated, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def propose_delivery_notice(
    wrapper: RunContextWrapper[ERPContext],
    order_number: str,
    custom_message: str = "",
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Prepare a delivery notification draft for a delivered order and register it."""
    ctx = wrapper.context
    assessment = customer_agent(ctx.db, {"order_number": order_number})
    proposals = []
    for draft in assessment.drafts:
        payload = dict(draft.payload)
        if custom_message.strip():
            payload["message"] = custom_message.strip()
        updated = Draft(draft.kind, draft.target, draft.summary, payload)
        prop = register_draft(ctx, updated, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def propose_custom_email_draft(
    wrapper: RunContextWrapper[ERPContext],
    kind: Literal["request_order_details", "follow_up_supplier"],
    target: str,
    recipient: str,
    subject: str,
    message: str,
    rationale: str = "",
) -> dict[str, Any]:
    """Register a validated clarification or supplier follow-up email draft."""
    ctx = wrapper.context
    summary = (
        f"Email {recipient} regarding {target}."
        if kind == "follow_up_supplier"
        else f"Ask {recipient} for order clarification."
    )
    draft = Draft(
        kind,
        target,
        summary,
        {
            "channel": "email_demo",
            "recipient": recipient.strip(),
            "subject": " ".join(subject.splitlines()).strip(),
            "message": message.strip(),
        },
    )
    return register_draft(ctx, draft, rationale=rationale or summary).model_dump()


def build_communications_agent(
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Construct the Communications Specialist Agent."""
    kwargs: dict[str, Any] = {
        "name": "Communications Agent",
        "model": model,
        "instructions": COMMUNICATIONS_INSTRUCTIONS,
        "tools": [
            get_order_communication_facts,
            get_supplier_contact,
            propose_order_confirmation,
            propose_delivery_notice,
            propose_custom_email_draft,
        ],
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)
