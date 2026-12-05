"""Unit tests for Youssef's Inventory Strategist and Warehouse & Logistics AI Agents."""

import asyncio
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from agents.tool_context import ToolContext

from ai_agents.contracts import AgentOutcome, ERPContext
from ai_agents.inventory_agent import (
    build_inventory_strategist_agent,
    get_low_stock_report,
    inspect_order_shortages_and_donors,
    propose_order_transfers,
    propose_startup_replenishments,
    run_stock_reconciliation,
)
from ai_agents.warehouse_logistics_agent import (
    build_warehouse_logistics_agent,
    inspect_shipping_plan,
    propose_delivery_confirmation,
    propose_order_dispatch,
    run_logistics_scan,
)
from erp_agents.inventory import start_transfer
from erp_agents.logistics import confirm_delivery
from erp_agents.sales import OrderIntent, RequestedLine, create_order
from erp_agents.warehouse import dispatch_order
from storage import bootstrap, connect, transaction


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKBOOK = PROJECT_ROOT / "database" / "Cedarline_ERP.xlsx"


async def _invoke_tool(tool, ctx: ERPContext, args: dict):
    payload = json.dumps(args)
    return await tool.on_invoke_tool(
        ToolContext(context=ctx, tool_name=tool.name, tool_call_id="test-call", tool_arguments=payload),
        payload,
    )


class InventoryAndWarehouseAgentTests(unittest.TestCase):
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
        self.db_path = Path(self._tmpdir.name) / "inv_wh.sqlite3"
        shutil.copy2(self._template_db, self.db_path)
        self.db = connect(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmpdir.cleanup()

    def _ctx(self, kind: str, event_key: str, facts: dict) -> ERPContext:
        return ERPContext(
            db=self.db,
            as_of="2026-07-01",
            event_key=event_key,
            event_kind=kind,
            facts=facts,
        )

    def test_startup_low_stock_and_reconciliation(self) -> None:
        ctx = self._ctx("inventory.startup_review", "startup:2026-07-01", {"as_of": "2026-07-01"})
        report = asyncio.run(_invoke_tool(get_low_stock_report, ctx, {}))
        self.assertTrue(report["metrics"])
        self.assertIsInstance(report["low_stock"], list)

        proposals = asyncio.run(
            _invoke_tool(
                propose_startup_replenishments,
                ctx,
                {"as_of": "2026-07-01", "rationale": "Replenish SKUs below reorder point."},
            )
        )
        self.assertEqual(len(proposals), len(ctx.collected_drafts))
        recon = asyncio.run(_invoke_tool(run_stock_reconciliation, ctx, {}))
        self.assertIn("Source stock reconciliation", recon)

    def test_shortage_donor_analysis_and_transfer_execution(self) -> None:
        with transaction(self.db):
            res = create_order(
                self.db,
                "riley-chen@accounts.example",
                OrderIntent("Riley Chen", "ATL", (RequestedLine("HC-08", 39, "CASE"),)),
            )
        self.assertEqual(res["status"], "awaiting_stock")
        order_number = res["order_number"]

        ctx = self._ctx("email.received", f"email:{order_number}", {"order_number": order_number})
        donor_info = asyncio.run(_invoke_tool(inspect_order_shortages_and_donors, ctx, {"order_number": order_number}))
        self.assertEqual(donor_info["order_number"], order_number)
        self.assertTrue(any(d["can_cover"] for d in donor_info["donors_by_sku"]["HC-08"]))

        proposals = asyncio.run(
            _invoke_tool(
                propose_order_transfers,
                ctx,
                {"order_number": order_number, "rationale": "Donor warehouse covers shortage safely."},
            )
        )
        self.assertEqual(len(proposals), 1)
        draft = ctx.collected_drafts[0]
        self.assertEqual(draft.kind, "start_transfer")

        with transaction(self.db):
            self.db.execute(
                "INSERT INTO company_events (event_key, kind, payload) VALUES (?, 'email.received', '{}')",
                (ctx.event_key,),
            )
            aid = self.db.execute(
                """
                INSERT INTO approvals (event_key, agent, kind, target, summary, payload, status, decision)
                VALUES (?, 'Inventory', ?, ?, ?, ?, 'pending', 'approve')
                """,
                (ctx.event_key, draft.kind, draft.target, draft.summary, json.dumps(draft.payload)),
            ).lastrowid
            approval = self.db.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
            tx_res = start_transfer(self.db, approval, draft.payload)
        self.assertEqual(tx_res["transfer_status"], "in_transit")

    def test_dispatch_and_delivery_flow(self) -> None:
        with transaction(self.db):
            res = create_order(
                self.db,
                "juniper-row-coffee@accounts.example",
                OrderIntent("Juniper Row Coffee", "ATL", (RequestedLine("HC-08", 6, "CASE"),)),
            )
        self.assertEqual(res["status"], "reserved")
        order_number = res["order_number"]

        ctx = self._ctx("order.reserved", f"reserved:{order_number}", {"order_number": order_number})
        plan_res = asyncio.run(_invoke_tool(inspect_shipping_plan, ctx, {"order_number": order_number}))
        self.assertTrue(plan_res["found"])
        self.assertIsNotNone(plan_res["plan"])

        dispatch_props = asyncio.run(
            _invoke_tool(
                propose_order_dispatch,
                ctx,
                {"order_number": order_number, "rationale": "Assigned fleet route."},
            )
        )
        self.assertEqual(len(dispatch_props), 1)
        dispatch_draft = ctx.collected_drafts[0]
        self.assertEqual(dispatch_draft.kind, "dispatch_order")

        with transaction(self.db):
            self.db.execute(
                "INSERT INTO company_events (event_key, kind, payload) VALUES (?, 'order.reserved', '{}')",
                (ctx.event_key,),
            )
            aid = self.db.execute(
                """
                INSERT INTO approvals (event_key, agent, kind, target, summary, payload, status, decision)
                VALUES (?, 'Warehouse', ?, ?, ?, ?, 'pending', 'approve')
                """,
                (
                    ctx.event_key,
                    dispatch_draft.kind,
                    dispatch_draft.target,
                    dispatch_draft.summary,
                    json.dumps(dispatch_draft.payload),
                ),
            ).lastrowid
            approval = self.db.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
            disp_out = dispatch_order(self.db, approval, dispatch_draft.payload)
        self.assertEqual(disp_out["order_status"], "shipped")

        deliv_ctx = self._ctx("demo.delivery_reported", f"delivery:{order_number}", {"order_number": order_number})
        deliv_props = asyncio.run(
            _invoke_tool(
                propose_delivery_confirmation,
                deliv_ctx,
                {"order_number": order_number, "rationale": "Carrier confirmed drop-off."},
            )
        )
        self.assertEqual(len(deliv_props), 1)
        deliv_draft = deliv_ctx.collected_drafts[0]
        with transaction(self.db):
            self.db.execute(
                "INSERT INTO company_events (event_key, kind, payload) VALUES (?, 'demo.delivery_reported', '{}')",
                (deliv_ctx.event_key,),
            )
            aid2 = self.db.execute(
                """
                INSERT INTO approvals (event_key, agent, kind, target, summary, payload, status, decision)
                VALUES (?, 'Logistics', ?, ?, ?, ?, 'pending', 'approve')
                """,
                (
                    deliv_ctx.event_key,
                    deliv_draft.kind,
                    deliv_draft.target,
                    deliv_draft.summary,
                    json.dumps(deliv_draft.payload),
                ),
            ).lastrowid
            approval2 = self.db.execute("SELECT * FROM approvals WHERE id = ?", (aid2,)).fetchone()
            deliv_out = confirm_delivery(self.db, approval2, deliv_draft.payload)
        self.assertEqual(deliv_out["order_status"], "delivered")

        scan = asyncio.run(_invoke_tool(run_logistics_scan, ctx, {"as_of": "2026-07-01"}))
        self.assertIn("trucks", scan)

    def test_builders(self) -> None:
        inv_ag = build_inventory_strategist_agent("gpt-test")
        wh_ag = build_warehouse_logistics_agent("gpt-test")
        self.assertEqual(inv_ag.output_type, AgentOutcome)
        self.assertEqual(wh_ag.output_type, AgentOutcome)
        self.assertEqual(len(inv_ag.tools), 6)
        self.assertEqual(len(wh_ag.tools), 4)


if __name__ == "__main__":
    unittest.main()
