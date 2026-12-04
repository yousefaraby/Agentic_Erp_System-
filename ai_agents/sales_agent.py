"""Sales & Smart Intake AI Agent: validate order emails (including free-form text) and book orders."""

import json
import re
from typing import Any

from agents import Agent, ModelSettings, RunContextWrapper, function_tool

from ai_agents.contracts import AgentOutcome, ERPContext, register_draft
from erp_agents.sales import NeedsReview, OrderIntent, RequestedLine, create_order, sales_agent
from storage import Draft, normalize, source, transaction


SALES_INTAKE_INSTRUCTIONS = """
You are the Cedarline Sales & Smart Intake Agent. You handle incoming customer order events
(either structured Excel-parsed intake results in facts, or raw/free-form order email text).

Rules:
1. If facts already contain a booked `intake` dict (`status` is `reserved` or `awaiting_stock`),
   summarize the booked order and confirm its stock reservation/shortage status.
2. If `intake.status` is `needs_review`, inspect whether the email has free-form text or
   lookup issues using lookup_customer, search_products, and check_branch_stock.
   - Only call book_freeform_order if you find an active registered customer email, valid active
     branch code, and unambiguous positive whole-number SKUs/quantities.
   - Otherwise call evaluate_email_intake to register the appropriate request_order_details or
     review_intake_exception draft for Manager approval.
3. Never invent SKUs, customer emails, branch codes, or prices.
4. Return an AgentOutcome with clear reasoning, any risk_flags, and registered draft_ids.
""".strip()


@function_tool
async def lookup_customer(wrapper: RunContextWrapper[ERPContext], query: str) -> list[dict[str, Any]]:
    """Search active customers by exact or partial email or company/customer name."""
    db = wrapper.context.db
    needle = f"%{normalize(query)}%"
    rows = db.execute(
        """
        SELECT id, email, name, active
        FROM customers
        WHERE active = 1 AND (lower(coalesce(email, '')) LIKE ? OR lower(name) LIKE ?)
        ORDER BY id
        LIMIT 10
        """,
        (needle, needle),
    ).fetchall()
    return [dict(row) for row in rows]


@function_tool
async def search_products(wrapper: RunContextWrapper[ERPContext], query: str) -> list[dict[str, Any]]:
    """Search active catalog products by SKU or product name substring."""
    db = wrapper.context.db
    needle = normalize(query)
    catalog_names = {
        r["product_id"]: r.get("product_name") or r.get("name") or ""
        for r in source(db, "products")
    }
    rows = db.execute(
        "SELECT id, sku, unit, unit_price_minor FROM products WHERE active = 1 ORDER BY id"
    ).fetchall()
    matches = []
    for row in rows:
        name = str(catalog_names.get(row["id"], ""))
        if not needle or needle in normalize(row["sku"]) or needle in normalize(name):
            matches.append(
                {
                    "id": row["id"],
                    "sku": row["sku"],
                    "name": name,
                    "unit": row["unit"],
                    "unit_price_minor": row["unit_price_minor"],
                }
            )
    return matches[:15]


@function_tool
async def check_branch_stock(
    wrapper: RunContextWrapper[ERPContext],
    branch_code: str,
    sku: str,
) -> dict[str, Any]:
    """Check available inventory across warehouses that fulfill a given branch code."""
    db = wrapper.context.db
    branch = db.execute(
        "SELECT id, code FROM branches WHERE code = ? AND active = 1",
        (branch_code.strip().upper(),),
    ).fetchone()
    product = db.execute(
        "SELECT id, sku, unit, unit_price_minor FROM products WHERE sku = ? AND active = 1",
        (sku.strip().upper(),),
    ).fetchone()
    if branch is None or product is None:
        return {
            "found": False,
            "branch_code": branch_code,
            "sku": sku,
            "warehouses": [],
            "total_available": 0,
        }
    rows = db.execute(
        """
        SELECT w.code AS warehouse, bw.is_primary, i.on_hand, i.reserved,
               (i.on_hand - i.reserved) AS available
        FROM branch_warehouses AS bw
        JOIN warehouses AS w ON w.id = bw.warehouse_id
        JOIN inventory AS i ON i.warehouse_id = w.id
        WHERE bw.branch_id = ? AND i.product_id = ?
        ORDER BY bw.is_primary DESC, w.id
        """,
        (branch["id"], product["id"]),
    ).fetchall()
    warehouses = [dict(r) for r in rows]
    return {
        "found": True,
        "branch_code": branch["code"],
        "sku": product["sku"],
        "unit": product["unit"],
        "unit_price_minor": product["unit_price_minor"],
        "total_available": sum(max(0, w["available"]) for w in warehouses),
        "warehouses": warehouses,
    }


@function_tool
async def book_freeform_order(
    wrapper: RunContextWrapper[ERPContext],
    sender_email: str,
    customer_name: str,
    branch_code: str,
    items_json: str,
) -> dict[str, Any]:
    """Book and stock-check a free-form text order using validated SKUs and positive integer quantities."""
    ctx = wrapper.context
    try:
        raw_items = json.loads(items_json)
        if not isinstance(raw_items, list) or not raw_items:
            return {"status": "needs_review", "reason": "Provide a non-empty JSON list of order items."}
        parsed_lines = []
        for entry in raw_items:
            sku = normalize(entry.get("sku")).upper()
            qty = entry.get("quantity")
            if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
                return {"status": "needs_review", "reason": f"Invalid quantity for SKU {sku}."}
            unit = normalize(entry.get("unit", "")).upper()
            parsed_lines.append(RequestedLine(sku=sku, quantity=qty, unit=unit))

        intent = OrderIntent(
            customer_name=customer_name.strip(),
            branch_code=branch_code.strip().upper(),
            lines=tuple(parsed_lines),
        )
        sender = normalize(sender_email)
        if ctx.db.in_transaction:
            result = create_order(ctx.db, sender, intent)
        else:
            with transaction(ctx.db):
                result = create_order(ctx.db, sender, intent)
        ctx.facts["intake"] = result
        ctx.facts["order_number"] = result.get("order_number")
        return result
    except (json.JSONDecodeError, NeedsReview, TypeError, ValueError) as exc:
        return {"status": "needs_review", "reason": str(exc)}


@function_tool
async def evaluate_email_intake(
    wrapper: RunContextWrapper[ERPContext],
    rationale: str = "",
) -> dict[str, Any]:
    """Evaluate existing email intake facts and register any exception/clarification draft."""
    ctx = wrapper.context
    intake = ctx.facts.get("intake")
    if not intake:
        sender = str(ctx.facts.get("sender", "")).strip()
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", sender):
            draft = Draft(
                "request_order_details",
                sender,
                "Ask the sender for structured order details.",
                {
                    "recipient": sender,
                    "channel": "email_demo",
                    "reason": "Order details could not be extracted automatically.",
                    "message": (
                        "Please resend your order from your registered email with your company name, "
                        "branch code, and an Excel list of SKU and quantity."
                    ),
                },
            )
        else:
            draft = Draft(
                "review_intake_exception",
                "inbox",
                "Review an order email with incomplete intake data.",
                {"reason": "Missing structured intake facts and usable sender address."},
            )
        prop = register_draft(ctx, draft, rationale=rationale or draft.summary)
        return {"summary": draft.summary, "drafts": [prop.model_dump()]}

    assessment = sales_agent(ctx.db, ctx.facts)
    registered = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        registered.append(prop.model_dump())
    return {"summary": assessment.summary, "drafts": registered}


def build_sales_intake_agent(
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Construct the Sales & Smart Intake Specialist Agent."""
    kwargs: dict[str, Any] = {
        "name": "Sales & Intake Agent",
        "model": model,
        "instructions": SALES_INTAKE_INSTRUCTIONS,
        "tools": [
            lookup_customer,
            search_products,
            check_branch_stock,
            book_freeform_order,
            evaluate_email_intake,
        ],
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)
