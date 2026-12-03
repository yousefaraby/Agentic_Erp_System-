"""ERP Orchestrator Agent coordinating Cedarline's 7 specialist AI agents."""

import asyncio
from typing import Any, Callable

from agents import Agent, ModelSettings, RunConfig, Runner

from ai_agents.contracts import AgentOutcome, ERPContext
from ai_agents.runtime import AIRuntime
from storage import encode


SPECIALIST_SPECS: dict[str, tuple[str, str, str]] = {
    "sales_intake": (
        "Sales & Intake Agent",
        "consult_sales_intake",
        "Validate customer/order emails (including free-form text), check branch stock, "
        "and book orders or flag intake exceptions.",
    ),
    "inventory_strategist": (
        "Inventory Strategist Agent",
        "consult_inventory_strategist",
        "Analyze warehouse stock levels, reorder points, inbound replenishments, donor "
        "warehouses, and propose internal transfers or stock receipts.",
    ),
    "procurement": (
        "Procurement Agent",
        "consult_procurement",
        "Compare supplier options (price, MOQ, lead time), review overdue purchase orders, "
        "and propose purchase orders or supplier follow-ups.",
    ),
    "warehouse_logistics": (
        "Warehouse & Logistics Agent",
        "consult_warehouse_logistics",
        "Review reserved orders and in-transit shipments to propose dispatch instructions "
        "or delivery confirmations.",
    ),
    "communications": (
        "Communications Agent",
        "consult_communications",
        "Draft grounded, tailored customer or supplier emails (order confirmations, "
        "shortage updates, delivery notices, follow-ups).",
    ),
    "finance_risk": (
        "Finance & Risk Agent",
        "consult_finance_risk",
        "Audit returns against settled payments and prior refunds, flag discrepancies, "
        "and propose refunds.",
    ),
    "hr_operations": (
        "HR Operations Agent",
        "consult_hr_operations",
        "Review attendance and pay rates, flag anomalies, and propose weekly rosters "
        "and payroll.",
    ),
}

ORCHESTRATOR_INSTRUCTIONS = """
You are the Cedarline ERP Orchestrator Agent. Your job is to coordinate the 7 domain
specialist tools to analyze incoming ERP events and prepare accurate, evidence-backed
proposals for the manager to approve or cancel in Excel.

Routing rules by event_kind:
- email.received: Always consult_sales_intake first.
  * If stock was reserved, consult_warehouse_logistics (and consult_communications if
    no separate order.confirmation_requested event handles it).
  * If awaiting_stock, consult_inventory_strategist to check donor warehouses; if donor
    stock cannot safely cover the gap, consult_procurement.
  * If intake has an exception or missing details, let consult_sales_intake register the
    clarification/exception draft and avoid duplicate drafts.
- order.reserved: consult_warehouse_logistics.
- order.confirmation_requested: consult_communications.
- demo.delivery_reported: consult_warehouse_logistics.
- order.delivered: consult_communications.
- inventory.startup_review: consult_inventory_strategist (it handles startup transfers and purchases).
- demo.receipt_reported or demo.stock_receipt: consult_inventory_strategist.
- demo.return_received: consult_finance_risk.
- hr.period_due: consult_hr_operations.
- company.scan: consult_procurement (overdue POs), consult_inventory_strategist (stock review),
  consult_warehouse_logistics (logistics scan), and consult_finance_risk (reconciliation).

Decision & safety rules:
1. Prefer safe internal warehouse transfers over new purchase orders when a donor warehouse
   can cover the gap without dropping below its own safety stock.
2. Never invent SKUs, quantities, warehouse codes, prices, or customer/supplier facts; rely
   strictly on specialist tool outputs.
3. Avoid proposing duplicate drafts for the same target.
4. Never claim any proposal has been executed or emailed—all proposals wait for Manager
   approval in Cedarline Manager.xlsx.
5. Return a concise AgentOutcome summarizing what each consulted specialist found, the
   combined reasoning, any risk_flags, and the draft_ids produced.
""".strip()


def build_default_specialists(
    model: Any,
    model_settings: ModelSettings | None = None,
) -> dict[str, Agent[ERPContext]]:
    """Build all 7 live domain specialist agents."""
    from ai_agents.communications_agent import build_communications_agent
    from ai_agents.finance_agent import build_finance_risk_agent
    from ai_agents.hr_agent import build_hr_operations_agent
    from ai_agents.inventory_agent import build_inventory_strategist_agent
    from ai_agents.procurement_agent import build_procurement_agent
    from ai_agents.sales_agent import build_sales_intake_agent
    from ai_agents.warehouse_logistics_agent import build_warehouse_logistics_agent

    return {
        "sales_intake": build_sales_intake_agent(model, model_settings=model_settings),
        "inventory_strategist": build_inventory_strategist_agent(model, model_settings=model_settings),
        "procurement": build_procurement_agent(model, model_settings=model_settings),
        "warehouse_logistics": build_warehouse_logistics_agent(model, model_settings=model_settings),
        "communications": build_communications_agent(model, model_settings=model_settings),
        "finance_risk": build_finance_risk_agent(model, model_settings=model_settings),
        "hr_operations": build_hr_operations_agent(model, model_settings=model_settings),
    }


def build_placeholder_specialist(
    key: str,
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Create a stub specialist agent for tests that inject only a subset of specialists."""
    if key not in SPECIALIST_SPECS:
        raise ValueError(f"Unknown specialist key: {key}")
    agent_name, _, description = SPECIALIST_SPECS[key]
    kwargs: dict[str, Any] = {
        "name": agent_name,
        "model": model,
        "instructions": (
            f"You are the placeholder for {agent_name} ({description}). "
            "This specialist module is not yet plugged in. Do not fabricate data or drafts. "
            "Return an AgentOutcome with agent set to your name, a brief summary stating "
            "the specialist is a placeholder, empty draft_ids, and recommended_next_step='no_action'."
        ),
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)


def build_orchestrator_agent(
    model: Any,
    specialists: dict[str, Agent[ERPContext]] | None = None,
    *,
    model_settings: ModelSettings | None = None,
    run_config: RunConfig | None = None,
) -> Agent[ERPContext]:
    """Build the ERP Orchestrator Agent wrapping all 7 specialist agents as tools."""
    provided = specialists or {}
    unknown = set(provided) - set(SPECIALIST_SPECS)
    if unknown:
        raise ValueError(f"Unknown specialist keys: {', '.join(sorted(unknown))}")

    tools = []
    for key, (_, tool_name, tool_description) in SPECIALIST_SPECS.items():
        specialist = provided.get(key)
        if specialist is None:
            specialist = build_placeholder_specialist(key, model, model_settings=model_settings)
        tools.append(
            specialist.as_tool(
                tool_name=tool_name,
                tool_description=tool_description,
                max_turns=6,
                run_config=run_config,
            )
        )

    kwargs: dict[str, Any] = {
        "name": "ERP Orchestrator Agent",
        "model": model,
        "instructions": ORCHESTRATOR_INSTRUCTIONS,
        "tools": tools,
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)


def format_event_prompt(context: ERPContext) -> str:
    """Serialize ERP event details cleanly as input for the orchestrator agent."""
    payload = {
        "event_key": context.event_key,
        "event_kind": context.event_kind,
        "as_of": context.as_of,
        "facts": context.facts,
    }
    return f"Process this Cedarline ERP event:\n{encode(payload)}"


async def run_orchestrator_async(
    runtime: AIRuntime,
    context: ERPContext,
    *,
    specialists_factory: Callable[[Any, ModelSettings], dict[str, Agent[ERPContext]]] | None = None,
    max_turns: int = 12,
) -> tuple[str, AgentOutcome]:
    """Run the ERP Orchestrator Agent for one ERPContext inside a managed model/trace session."""
    trace_id, scope = runtime.trace(context.event_kind)
    settings = runtime.model_settings()
    run_cfg = runtime.run_config()
    factory = specialists_factory or build_default_specialists

    with scope:
        async with runtime.model_session() as model:
            specialists = factory(model, settings)
            orchestrator = build_orchestrator_agent(
                model,
                specialists=specialists,
                model_settings=settings,
                run_config=run_cfg,
            )
            result = await Runner.run(
                orchestrator,
                format_event_prompt(context),
                context=context,
                max_turns=max_turns,
                run_config=run_cfg,
            )

    outcome: AgentOutcome = result.final_output
    context.agent_notes["Orchestrator"] = outcome.reasoning
    return trace_id, outcome


def run_orchestrator(
    runtime: AIRuntime,
    context: ERPContext,
    *,
    specialists_factory: Callable[[Any, ModelSettings], dict[str, Agent[ERPContext]]] | None = None,
    max_turns: int = 12,
) -> tuple[str, AgentOutcome]:
    """Synchronous wrapper around run_orchestrator_async."""
    return asyncio.run(
        run_orchestrator_async(
            runtime,
            context,
            specialists_factory=specialists_factory,
            max_turns=max_turns,
        )
    )
