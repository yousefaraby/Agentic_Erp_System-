"""Unit tests for Abdelrahman's Procurement AI Agent and tools."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from agents.tool_context import ToolContext

from ai_agents.contracts import AgentOutcome, ERPContext
from ai_agents.procurement_agent import (
    build_procurement_agent,
    get_order_shortages_and_supplier_options,
    get_overdue_purchase_orders,
    propose_overdue_supplier_followups,
    propose_purchase_orders,
)
from erp_agents.procurement import place_purchase_order
from erp_agents.sales import OrderIntent, RequestedLine, create_order
from storage import bootstrap, connect, transaction


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKBOOK = PROJECT_ROOT / "database" / "Cedarline_ERP.xlsx"


async def _invoke_tool(tool, ctx: ERPContext, args: dict):
    payload = json.dumps(args)
    return await tool.on_invoke_tool(
        ToolContext(context=ctx, tool_name=tool.name, tool_call_id="test-call", tool_arguments=payload),
        payload,
    )


class ProcurementAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmpdir = tempfile.TemporaryDirectory()
        cls._template_db = Path(cls._class_tmpdir.name) / "template.sqlite3"
        bootstrap(cls._template_db, DEFAULT_WORKBOOK)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_tmpdir.cleanup()

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "proc_test.sqlite3"
        shutil.copy2(self._template_db, self.db_path)
        self.db = connect(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmpdir.cleanup()

    def _create_short_order(self, sku: str = "HC-12", qty: int = 39) -> str:
        with transaction(self.db):
            res = create_order(
                self.db,
                "juniper-row-coffee@accounts.example",
                OrderIntent("Juniper Row Coffee", "ATL", (RequestedLine(sku, qty, "CASE"),)),
            )
        self.assertEqual(res["status"], "awaiting_stock")
        return res["order_number"]

    def test_supplier_options_and_purchase_draft_compatibility(self) -> None:
        order_number = self._create_short_order("HC-12", 39)
        ctx = ERPContext(
            db=self.db,
            as_of="2026-07-01",
            event_key=f"mail:{order_number}",
            event_kind="email.received",
            facts={"order_number": order_number},
        )
        import asyncio

        options = asyncio.run(
            _invoke_tool(
                get_order_shortages_and_supplier_options,
                ctx,
                {"order_number": order_number, "as_of": "2026-07-01"},
            )
        )
        self.assertEqual(options["order_number"], order_number)
        self.assertTrue(options["options_by_sku"]["HC-12"])

        proposals = asyncio.run(
            _invoke_tool(
                propose_purchase_orders,
                ctx,
                {
                    "order_number": order_number,
                    "as_of": "2026-07-01",
                    "rationale": "Lowest landed cost and valid lead time.",
                },
            )
        )
        self.assertEqual(len(proposals), 1)
        self.assertEqual(len(ctx.collected_drafts), 1)
        draft = ctx.collected_drafts[0]
        self.assertEqual(draft.kind, "place_purchase_order")

        # Verify canonical payload executes cleanly through the deterministic handler
        with transaction(self.db):
            self.db.execute(
                "INSERT INTO company_events (event_key, kind, payload) VALUES (?, 'email.received', '{}')",
                (ctx.event_key,),
            )
            approval_id = self.db.execute(
                """
                INSERT INTO approvals (event_key, agent, kind, target, summary, payload, status, decision)
                VALUES (?, 'Procurement', ?, ?, ?, ?, 'pending', 'approve')
                """,
                (ctx.event_key, draft.kind, draft.target, draft.summary, json.dumps(draft.payload)),
            ).lastrowid
            approval = self.db.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            outcome = place_purchase_order(self.db, approval, draft.payload)
        self.assertTrue(outcome["purchase_order"].startswith("DEMO-PO-"))

    def test_overdue_purchase_orders_and_agent_builder(self) -> None:
        ctx = ERPContext(
            db=self.db,
            as_of="2026-07-01",
            event_key="scan:2026-07-01",
            event_kind="company.scan",
            facts={"as_of": "2026-07-01"},
        )
        import asyncio

        scan = asyncio.run(_invoke_tool(get_overdue_purchase_orders, ctx, {"as_of": "2026-07-01"}))
        self.assertIn("overdue_count", scan)
        followups = asyncio.run(
            _invoke_tool(
                propose_overdue_supplier_followups,
                ctx,
                {"as_of": "2026-07-01", "rationale": "Follow up on past-due POs."},
            )
        )
        self.assertEqual(len(followups), scan["overdue_count"])

        agent = build_procurement_agent("gpt-test")
        self.assertEqual(agent.output_type, AgentOutcome)
        self.assertEqual(
            [t.name for t in agent.tools],
            [
                "get_order_shortages_and_supplier_options",
                "get_overdue_purchase_orders",
                "propose_purchase_orders",
                "propose_overdue_supplier_followups",
            ],
        )


if __name__ == "__main__":
    unittest.main()
