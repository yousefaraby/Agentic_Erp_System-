# Cedarline ERP — Multi-Agent AI Implementation Plan

This plan upgrades [Cedarline ERP](app.py) from deterministic Python functions + a single 1-sentence summarizer (`Intelligence.explain`) into a true **Hybrid Multi-Agent AI ERP** built on `openai-agents==0.22.0`, **Meta Muse Spark 1.3** (`muse-spark-1.3` via `https://api.meta.ai/v1`), and **OpenAI Tracing** (`--trace-openai`), divided cleanly across all **5 team members** with the hardest core & integration components owned by **Ziad**.

---

## 1. Architecture Overview & Safety Principles

```text
                    ┌───────────────────────────────────┐
                    │       ERP Orchestrator Agent      │
                    │  Routes events & resolves trades  │
                    └─────────────────┬─────────────────┘
                                      │ (agent.as_tool / handoffs)
      ┌───────────────┬───────────────┼───────────────┬───────────────┐
      ▼               ▼               ▼               ▼               ▼
┌───────────┐   ┌───────────┐   ┌───────────┐   ┌───────────┐   ┌───────────┐
│  Sales &  │   │ Inventory │   │Procurement│   │ Warehouse │   │  Comms    │
│  Intake   │   │Strategist │   │   Agent   │   │& Logistics│   │   Agent   │
└───────────┘   └───────────┘   └───────────┘   └───────────┘   └───────────┘
                      │                               │
                      ▼                               ▼
                ┌───────────┐                   ┌───────────┐
                │  Finance  │                   │    HR     │
                │  & Risk   │                   │Operations │
                └───────────┘                   └───────────┘
```

### Core Design Rules
1. **LLM Agents handle reasoning & drafting, never unguarded mutations:**
   - **AI Agents** own event routing, DB investigation via read-only tools, free-form email parsing, supplier/transfer tradeoff analysis, anomaly detection, and contextual email drafting.
   - **Deterministic Guardrails & Manager Gate** (`HANDLERS` in `app.py` + `Manager Approves` in `Cedarline Manager.xlsx`) remain the **only** path that mutates live inventory, creates purchase orders, dispatches shipments, posts refunds/payroll, or sends external SMTP emails.
2. **Backward Compatibility:**
   - Running `python app.py` **without** `--muse` preserves the existing fast, deterministic offline path in `erp_agents/*.py` unchanged.
   - Running with `--muse` activates the `ERP Orchestrator Agent` and the 7 specialist LLM agents.
3. **Scope:**
   - **Phase 1 (This Plan):** `ERP Orchestrator Agent` + 7 Specialist LLM Agents + `AI Reasoning` visibility in `Cedarline Manager.xlsx` + optional real SMTP sending after Manager approval + Guardrail & integration tests.
   - **Phase 2 (Deferred):** `Manager Copilot` (`--ask` / `--chat` CLI) layered on top of `orchestrator_agent.py`.

---

## 2. Target Directory Layout

```text
D:\cedarline-python\
├── app.py                                   # (Ziad) Wire --muse to orchestrator_agent
├── storage.py                               # Existing SQLite schema & helpers (no breaking changes)
├── erp_agents/
│   ├── analytics.py                         # (Ziad) Expose AI Reasoning in Cedarline Manager.xlsx
│   ├── communications.py                    # (Ahmed Khairy) Real SMTP send on approval + .eml fallback
│   └── ...                                  # Existing deterministic functions kept for --no-muse & execution handlers
├── ai_agents/                               # NEW: Multi-Agent LLM layer
│   ├── __init__.py
│   ├── runtime.py                           # (Ziad) Model client, Muse Spark / Tracing config, retries
│   ├── contracts.py                         # (Ziad — agreed by all 5 first) ERPContext, Pydantic schemas, guardrails
│   ├── orchestrator_agent.py                # (Ziad) ERP Orchestrator Agent
│   ├── procurement_agent.py                 # (Abdelrahman) Procurement Specialist Agent + tools
│   ├── sales_agent.py                       # (Ahmed Khairy) Sales & Free-Form Email Intake Agent + tools
│   ├── communications_agent.py              # (Ahmed Khairy) Contextual Email Drafting Agent + tools
│   ├── inventory_agent.py                   # (Youssef) Inventory Strategist Agent + tools
│   ├── warehouse_logistics_agent.py         # (Youssef) Warehouse & Logistics Agent + tools
│   ├── finance_agent.py                     # (Ahmed Hamdan) Finance & Risk Agent + tools
│   └── hr_agent.py                          # (Ahmed Hamdan) HR Operations Agent + tools
└── tests/                                   # NEW: Per-member & integration test suites
    ├── test_ai_core_and_integration.py      # (Ziad) Runtime, Orchestrator, Guardrails & E2E integration tests
    ├── test_ai_procurement.py               # (Abdelrahman)
    ├── test_ai_sales_comms.py               # (Ahmed Khairy)
    ├── test_ai_inventory_warehouse.py       # (Youssef)
    └── test_ai_finance_hr.py                # (Ahmed Hamdan)
```

---

## 3. Shared Contracts & Database Compatibility (Agree at Hour 0)

Before anyone writes a specialist agent, all 5 members agree on `ai_agents/contracts.py` (authored by **Ziad**) so every specialist plugs seamlessly into `orchestrator_agent.py`.

### Existing SQLite Schema Compatibility (No Breaking Migrations Needed)
- **`agent_activity`** in `storage.py` already has `trace_id TEXT` and `note TEXT`. Store each agent's AI reasoning summary in `note` and surface it in `Cedarline Manager.xlsx` without breaking `approvals` or `action_key` SHA-256 hashing.
- **`outbound_messages`** in `storage.py` already defines:
  - `status TEXT NOT NULL CHECK (status IN ('simulated', 'queued', 'sending', 'accepted', 'failed', 'uncertain'))`
  - `provider_reference TEXT`
  - Real SMTP sending records `'accepted'` with the SMTP `Message-ID` in `provider_reference` (or `'failed'` / `'uncertain'` on transport errors).
- **`HANDLERS`** in `app.py` defines the exact 15 allowed draft kinds:
  `dispatch_order`, `confirm_delivery`, `start_transfer`, `post_goods_receipt`, `replenish_stock`, `post_stock_receipt`, `request_order_details`, `notify_customer`, `send_order_confirmation`, `review_intake_exception`, `place_purchase_order`, `follow_up_supplier`, `record_refund`, `publish_roster`, `post_payroll`.

### `ai_agents/contracts.py` — Shared Interfaces

```python
"""Shared context, Pydantic output schemas, and deterministic guardrails for ai_agents."""

from dataclasses import dataclass, field
import sqlite3
from typing import Literal
from pydantic import BaseModel, Field

from storage import Draft


VALID_DRAFT_KINDS = {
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
}


@dataclass
class ERPContext:
    """Runtime context injected into every specialist agent and tool via RunContextWrapper."""
    db: sqlite3.Connection
    as_of: str
    event_key: str
    event_kind: str
    facts: dict
    collected_drafts: list[Draft] = field(default_factory=list)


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
    recommended_next_step: Literal["await_approval", "escalate_procurement", "no_action", "review_exception"] = "await_approval"


def validate_draft(db: sqlite3.Connection, draft: Draft) -> Draft:
    """Guardrail check before a tool appends a Draft to ERPContext.collected_drafts."""
    if draft.kind not in VALID_DRAFT_KINDS:
        raise ValueError(f"Unsupported draft kind: {draft.kind}")
    if not draft.target or not draft.summary.strip():
        raise ValueError("Draft target and summary must be non-empty.")

    payload = draft.payload or {}
    for qty_field in ("quantity", "order_quantity", "requested", "count"):
        if qty_field in payload and int(payload[qty_field]) <= 0:
            raise ValueError(f"Draft {qty_field} must be positive.")
    for money_field in ("amount_minor", "unit_price_minor", "total_minor", "gross_minor"):
        if money_field in payload and int(payload[money_field]) < 0:
            raise ValueError(f"Draft {money_field} cannot be negative.")
    if "sku" in payload:
        exists = db.execute("SELECT 1 FROM products WHERE sku = ? AND active = 1", (payload["sku"],)).fetchone()
        if not exists:
            raise ValueError(f"Unknown or inactive SKU: {payload['sku']}")
    return draft
```

---

## 4. Team Ownership & Deliverables (5 Members)

| Member | Owned Files | Core Scope | First Deliverable |
| --- | --- | --- | --- |
| **Ziad** *(Core & Hardest)* | `ai_agents/runtime.py`, `ai_agents/contracts.py`, `ai_agents/orchestrator_agent.py`, `app.py`, `erp_agents/analytics.py`, `tests/test_ai_core_and_integration.py` | Muse Spark 1.3 runtime, OpenAI Tracing, Pydantic contracts, `ERP Orchestrator Agent`, `app.py` `--muse` wiring, Excel `AI Reasoning`, Guardrails & E2E integration tests | Live verification that `muse-spark-1.3` supports `@function_tool` + structured outputs, `contracts.py`, and skeleton `orchestrator_agent.py` |
| **Abdelrahman** | `ai_agents/procurement_agent.py`, `tests/test_ai_procurement.py` | `Procurement Agent` (supplier optimization & overdue PO follow-up) | Supplier selection & overdue PO tests passing against local SQLite fixtures |
| **Ahmed Khairy** | `ai_agents/sales_agent.py`, `ai_agents/communications_agent.py`, `erp_agents/communications.py`, `tests/test_ai_sales_comms.py` | Free-form text order parsing, `Sales Agent`, `Communications Agent`, real SMTP after approval | Parse a free-form order email into a validated order + AI-drafted confirmation + SMTP gate test |
| **Youssef** | `ai_agents/inventory_agent.py`, `ai_agents/warehouse_logistics_agent.py`, `tests/test_ai_inventory_warehouse.py` | `Inventory Strategist Agent` + `Warehouse & Logistics Agent` | Shortage analysis (transfer vs escalate) and reserved-to-delivered workflow tests |
| **Ahmed Hamdan** | `ai_agents/finance_agent.py`, `ai_agents/hr_agent.py`, `tests/test_ai_finance_hr.py` | `Finance & Risk Agent` + `HR Operations Agent` | Refund risk audit on `DEMO-RETURN-001` + attendance anomaly & payroll tests |

---

### Member 1 — Ziad: AI Runtime, Contracts, ERP Orchestrator, `app.py` Wiring, Excel Visibility & E2E Guardrails

Ziad owns all core architectural, cross-module, and highest-risk pieces so the rest of the team works strictly inside clean specialist modules without touching `app.py`, `storage.py`, or `analytics.py`.

**Files:**
- `ai_agents/runtime.py`
- `ai_agents/contracts.py`
- `ai_agents/orchestrator_agent.py`
- `app.py`
- `erp_agents/analytics.py`
- `tests/test_ai_core_and_integration.py`

**Responsibilities:**
1. **`ai_agents/runtime.py`:**
   - Initialize `AsyncOpenAI(base_url=os.getenv("MODEL_BASE_URL", "https://api.meta.ai/v1"), api_key=model_key, timeout=30)` and `OpenAIChatCompletionsModel(model=os.getenv("MODEL_NAME", "muse-spark-1.3"), openai_client=client)`.
   - Configure OpenAI Tracing (`set_tracing_export_api_key(trace_key)`, `RunConfig(tracing_disabled=not tracing_enabled, trace_include_sensitive_data=False)`).
   - Provide `run_agent(agent, input_data, context: ERPContext, max_turns=6)` with clean timeout/exception handling and deterministic fallback hooks.
   - **First Critical Verification (Do First!):** Run a minimal live check in `.venv` verifying whether `muse-spark-1.3` on `https://api.meta.ai/v1` supports `@function_tool` tool calling and `output_type=AgentOutcome` with `openai-agents==0.22.0`. Handle any JSON/schema quirks inside `runtime.py` so teammates don't hit API edge cases.
2. **`ai_agents/contracts.py`:**
   - Own `ERPContext`, `DraftProposal`, `AgentOutcome`, and `validate_draft()` deterministic guardrails.
3. **`ai_agents/orchestrator_agent.py`:**
   - **Factory Signature:** `build_orchestrator_agent(model, specialists: dict[str, Agent] | None = None) -> Agent` (supports injecting mock specialists for unit tests).
   - **Sub-Agent Composition:** Wrap all 7 specialist domain agents via `agent.as_tool(tool_name=..., tool_description=...)`:
     - `consult_sales_intake`
     - `consult_inventory_strategist`
     - `consult_procurement`
     - `consult_warehouse_logistics`
     - `consult_communications`
     - `consult_finance_risk`
     - `consult_hr_operations`
   - **System Prompt Focus:**
     - Inspect the incoming `event_kind` and `facts`.
     - Invoke the right specialist tools in sequence (e.g., for `email.received`: `consult_sales_intake` -> if reserved, `consult_warehouse_logistics` + `consult_communications`; if `awaiting_stock`, `consult_inventory_strategist` -> if donor stock cannot cover the gap, `consult_procurement`, then `consult_communications`).
     - Resolve conflicts (prefer internal transfer over new PO if donor warehouse has safe excess; deduplicate drafts targeting the same order/SKU).
     - Return a unified `AgentOutcome` explaining all specialist actions and tradeoffs.
4. **`app.py` Integration:**
   - Wire `--muse` inside `Orchestrator.plan()` to invoke `orchestrator_agent` inside `self.intelligence.trace(kind)` and persist `ctx.collected_drafts` + AI `reasoning` into `agent_activity` and `approvals`.
   - Keep `self.specialists(kind, facts)` working identically when `--muse` is **not** set.
5. **Update `erp_agents/analytics.py`:**
   - Surface AI reasoning in `Cedarline Manager.xlsx` so the manager sees **why** each action was proposed before choosing `Approve` or `Cancel`.
   - **Important note on `DECISIONS_HEADER`:** `workbook_decisions()` currently asserts `iter_rows(min_row=5, max_col=5)` matches `DECISIONS_HEADER`. Update `DECISIONS_HEADER` and `max_col=6` together if adding an `AI Reasoning` column to `Manager Approves`, and optionally add an `AI Activity` tab pulling `(agent, status, summary, note, trace_id, created_at)` from `agent_activity`.
6. **Guardrails & E2E Integration Suite (`tests/test_ai_core_and_integration.py`):**
   - Test `validate_draft()` rejects unknown SKUs, negative/zero quantities, negative amounts, and unknown `draft.kind`.
   - Test unapproved drafts in `approvals` never execute `HANDLERS` or send SMTP emails.
   - Test non-`--muse` deterministic backward compatibility.
   - Test full Orchestrator routing, conflict resolution, and end-to-end `email.received` (`.xlsx` + free-form text) → `Cedarline Manager.xlsx` → Manager `Approve` → `HANDLERS` execution.

---

### Member 2 — Abdelrahman: Procurement Agent

**Files:**
- `ai_agents/procurement_agent.py`
- `tests/test_ai_procurement.py`

**Responsibilities:**
- **System Prompt Focus:** Select the optimal supplier balancing unit price, MOQ, and `lead_time_days`; never invent suppliers or prices; flag overdue purchase orders for manager follow-up.
- **Tools (`@function_tool`):**
  - `get_supplier_options(ctx, sku: str, needed_qty: int)` — queries `supplier_products` & `suppliers` from `source_data`.
  - `get_overdue_purchase_orders(ctx, as_of: str)` — wraps overdue PO checks from `erp_agents/procurement.py`.
  - `propose_purchase_draft(ctx, order_number: str, sku: str, supplier_id: int, quantity: int, rationale: str)` — validates via `validate_draft()` and appends a `place_purchase_order` `Draft` to `ctx.collected_drafts`.
  - `propose_supplier_followup_draft(ctx, po_number: str, supplier_id: int, message: str)` — validates and appends `follow_up_supplier`.
- **Unit Tests (`tests/test_ai_procurement.py`):**
  - Test supplier ranking/selection when multiple suppliers carry the same SKU (`HC-12`, etc.), overdue PO detection, and `validate_draft()` enforcement.

---

### Member 3 — Ahmed Khairy: Sales & Free-Form Intake + Communications + Real SMTP

**Files:**
- `ai_agents/sales_agent.py`
- `ai_agents/communications_agent.py`
- `erp_agents/communications.py`
- `tests/test_ai_sales_comms.py`

**1. `Sales & Intake Agent` (`ai_agents/sales_agent.py`):**
- **Upgrade over current `erp_agents/sales.py`:** In addition to `.xlsx` attachments, support **free-form text/HTML order emails** (e.g., *"Hi, please send 10 cases of HC-08 to our ATL branch"*), fuzzy SKU/product lookup, and smart handling of unknown senders or missing quantities.
- **Tools (`@function_tool`):**
  - `lookup_customer(ctx, email_or_name: str)` — checks `customers` table.
  - `search_products(ctx, query_or_sku: str)` — matches SKU or product name from `products` / `source_data`.
  - `check_branch_inventory(ctx, branch_code: str, sku: str)` — checks primary/fulfilling warehouse availability.
  - `book_validated_order(ctx, sender_email: str, branch_code: str, items: list[dict])` — runs deterministic booking & stock reservation into SQLite (`sales_orders`, `inventory_reservations`) only after validating all SKUs/quantities against DB.
  - `propose_intake_exception(ctx, sender_email: str, reason: str, draft_reply: str)` — appends `request_order_details` or `review_intake_exception`.

**2. `Communications Agent` (`ai_agents/communications_agent.py`):**
- **System Prompt Focus:** Write clear, polite, tailored emails (order confirmations, shortage explanations with replenishment context, delivery notices, missing-detail requests, supplier follow-ups). Every SKU, quantity, total, and currency **must** come verbatim from DB tools—never invent numbers.
- **Tools (`@function_tool`):**
  - `get_order_details(ctx, order_number: str)`
  - `get_customer_contact(ctx, order_number: str)`
  - `get_supplier_contact(ctx, supplier_id: int)`
  - `propose_email_draft(ctx, kind: Literal["send_order_confirmation", "notify_customer", "request_order_details", "follow_up_supplier"], target: str, recipient: str, subject: str, body: str)` — validates via `validate_draft()` and queues the `Draft`.

**3. Real SMTP Delivery (`erp_agents/communications.py`):**
- Add `send_smtp_email(recipient: str, subject: str, body: str) -> str | None` using Python's built-in `smtplib` + `email.message.EmailMessage`.
- Read optional `SMTP_HOST`, `SMTP_PORT` (default `587`), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS` (`true`/`false`) from `.env`.
- **Execution Gate:** Only runs inside `HANDLERS` (`send_confirmation` / `send_demo_message`) **after** the manager selects `Approve` in Excel:
  - If `SMTP_HOST` is configured: send the real email, record `status='accepted'` and `provider_reference=<Message-ID>` in `outbound_messages` (or `'failed'` if SMTP rejects).
  - If `SMTP_HOST` is blank: preserve current `email_demo` / `'simulated'` behavior so `.eml` export still works offline.

---

### Member 4 — Youssef: Inventory Strategist + Warehouse & Logistics Agents

**Files:**
- `ai_agents/inventory_agent.py`
- `ai_agents/warehouse_logistics_agent.py`
- `tests/test_ai_inventory_warehouse.py`

**1. `Inventory Strategist Agent` (`ai_agents/inventory_agent.py`):**
- **System Prompt Focus:** Analyze on-hand, reserved, inbound open replenishments, and `reorder_point`. Decide whether a donor warehouse can cover a shortage safely (preserving donor reorder buffer) or whether to recommend escalating to Procurement, and explain the exact math.
- **Tools (`@function_tool`):**
  - `get_stock_snapshot(ctx, warehouse_code: str | None = None, sku: str | None = None)`
  - `get_open_replenishments(ctx)` — inspects both `demo_replenishments` and `stock_replenishments`.
  - `find_donor_warehouses(ctx, dest_warehouse: str, sku: str, needed_qty: int)`
  - `propose_transfer_draft(ctx, order_number: str | None, sku: str, origin_wh: str, dest_wh: str, quantity: int, rationale: str)` — validates and queues `start_transfer` or `replenish_stock`.
  - `propose_stock_receipt_draft(ctx, replenishment_id: int, rationale: str)` — queues `post_goods_receipt` or `post_stock_receipt`.

**2. `Warehouse & Logistics Agent` (`ai_agents/warehouse_logistics_agent.py`):**
- **System Prompt Focus:** Review reserved orders ready for picking, plan warehouse dispatch instructions, and evaluate in-transit shipments for delivery confirmation.
- **Tools (`@function_tool`):**
  - `get_reserved_orders(ctx, order_number: str | None = None)`
  - `get_order_shipments(ctx, order_number: str)`
  - `propose_dispatch_draft(ctx, order_number: str, rationale: str)` — validates against current reservations and queues `dispatch_order`.
  - `propose_delivery_draft(ctx, order_number: str, rationale: str)` — validates `in_transit` shipment and queues `confirm_delivery`.

---

### Member 5 — Ahmed Hamdan: Finance & Risk + HR Operations Agents

**Files:**
- `ai_agents/finance_agent.py`
- `ai_agents/hr_agent.py`
- `tests/test_ai_finance_hr.py`

**1. `Finance & Risk Agent` (`ai_agents/finance_agent.py`):**
- **System Prompt Focus:** Audit return/refund requests against settled payments and prior refunds, surface any reconciliation mismatches or duplicate-refund risks, and justify refund recommendations clearly.
- **Tools (`@function_tool`):**
  - `get_order_payment_details(ctx, order_item_id: int, payment_id: int)`
  - `get_existing_refunds(ctx, order_item_id: int)`
  - `get_financial_reconciliation(ctx)` — wraps ledger discrepancy checks from `erp_agents/finance.py`.
  - `propose_refund_draft(ctx, return_reference: str, order_item_id: int, payment_id: int, quantity: int, restock: bool, rationale: str)` — validates caps and queues `record_refund`.

**2. `HR Operations Agent` (`ai_agents/hr_agent.py`):**
- **System Prompt Focus:** Review employee attendance and pay rates for the target week, flag anomalies (missing shifts, unusually high minutes, missing pay rates), and propose weekly rosters and payroll summaries.
- **Tools (`@function_tool`):**
  - `get_employees_and_rates(ctx)`
  - `get_attendance_for_period(ctx, week_start: str)`
  - `propose_roster_draft(ctx, period_start: str, notes: str)` — queues `publish_roster`.
  - `propose_payroll_draft(ctx, period_start: str, notes: str)` — queues `post_payroll`.

**3. Unit Tests (`tests/test_ai_finance_hr.py`):**
- Test refund eligibility & over-refund blocking on `DEMO-RETURN-001`, attendance anomaly flagging, and payroll total accuracy.

---

## 5. Git Branching & Execution Order (Zero-Conflict Workflow)

1. **Stage 1 — Foundation (`feat/ai-core-ziad`, Ziad):**
   - Build & verify `ai_agents/runtime.py`, `ai_agents/contracts.py`, the live `muse-spark-1.3` tool-calling smoke check, and the skeleton `ai_agents/orchestrator_agent.py` (with injectable specialist slots).
   - Merge into `main` first so all 4 teammates pull the exact same `ERPContext`, `AgentOutcome`, and `runtime` helpers.
2. **Stage 2 — Parallel Development (All 5 Simultaneously):**
   - **Abdelrahman:** `feat/ai-procurement-abdelrahman` (`procurement_agent.py`, `tests/test_ai_procurement.py`)
   - **Ahmed Khairy:** `feat/ai-sales-comms-khairy` (`sales_agent.py`, `communications_agent.py`, SMTP in `erp_agents/communications.py`, `tests/test_ai_sales_comms.py`)
   - **Youssef:** `feat/ai-inventory-warehouse-youssef` (`inventory_agent.py`, `warehouse_logistics_agent.py`, `tests/test_ai_inventory_warehouse.py`)
   - **Ahmed Hamdan:** `feat/ai-finance-hr-hamdan` (`finance_agent.py`, `hr_agent.py`, `tests/test_ai_finance_hr.py`)
   - **Ziad (in parallel):** `feat/ai-integration-ziad` (`erp_agents/analytics.py` Excel `AI Reasoning`, `app.py` `--muse` hook, and `tests/test_ai_core_and_integration.py` guardrail + E2E harness)
3. **Stage 3 — Final Integration & Verification (Ziad leads with team):**
   - Merge all 4 specialist branches into `main`.
   - Ziad wires all 7 live specialists into `orchestrator_agent.py` + `app.py`, runs the full `tests/` suite, runs `--muse --trace-openai --demo-orders --once`, tests a free-form text order email + approved SMTP delivery, and verifies the nested multi-agent trace tree in OpenAI Traces.

---

## 6. `.env` Configuration & Verification Commands

### `.env` Variables
```dotenv
# Required for --muse (Meta Muse Spark 1.3)
MODEL_API_KEY=
MODEL_NAME=muse-spark-1.3
MODEL_BASE_URL=https://api.meta.ai/v1

# Required for --trace-openai
OPENAI_API_KEY=

# Order default branch
ORDER_DEFAULT_BRANCH=ATL

# Optional IMAP intake (--imap)
# ORDER_IMAP_HOST=imap.gmail.com
# ORDER_IMAP_PORT=993
# ORDER_IMAP_USER=
# ORDER_IMAP_PASSWORD=
# ORDER_IMAP_FOLDER=INBOX

# Optional real SMTP sending (used after Manager Approve)
# SMTP_HOST=smtp.gmail.com
# SMTP_PORT=587
# SMTP_USER=
# SMTP_PASSWORD=
# SMTP_FROM=orders@cedarline.example
# SMTP_USE_TLS=true
```

### Verification Commands (Run inside `D:\cedarline-python`)
```powershell
# 1. Run full automated test suite
.\.venv\Scripts\python.exe -m unittest discover -s tests

# 2. Run one full AI cycle with demo orders, Muse Spark 1.3, and OpenAI Tracing
.\.venv\Scripts\python.exe app.py --muse --trace-openai --demo-orders --once

# 3. Run continuous worker (reads Excel approvals, processes inbox/IMAP, sends approved SMTP)
.\.venv\Scripts\python.exe app.py --muse --trace-openai
```

---

## 7. Phase 2 Preview — Manager Copilot (`--ask` / `--chat`)

Once Phase 1 is stable on `main`, **Manager Copilot** can be added cleanly as a thin CLI interface (`ai_agents/copilot.py` + `--ask` / `--chat` flags in `app.py`) that:
- Wraps the same read-only DB tools and `orchestrator_agent` in read-only mode (no DB mutations allowed during chat).
- Lets the manager ask natural-language questions such as *"Which SKUs in ATL are near reorder point?"* or *"Summarize pending approvals and their risk flags."*
