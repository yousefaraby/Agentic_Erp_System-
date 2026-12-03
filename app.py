"""Run Cedarline's agents, process approvals, and export the Excel report."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from contextvars import copy_context
from datetime import date, timedelta
from email.message import EmailMessage
from hashlib import sha256
import imaplib
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4
from zipfile import BadZipFile

from openpyxl import Workbook

from storage import DEFAULT_WORKBOOK, Blocked, Draft, bootstrap, connect, encode, enqueue, log, synchronize_email, transaction
from erp_agents import analytics, communications, finance, hr, inventory, logistics, procurement, sales, warehouse
from erp_agents.analytics import action_key, export_excel, workbook_decisions
from erp_agents.communications import outbound_email
from erp_agents.hr import seed_demo_attendance
from erp_agents.sales import poll_imap, process_folder

ROOT = Path(__file__).resolve().parent
REPORT_NAME = "Cedarline Manager.xlsx"


META_API_URL = "https://api.meta.ai/v1"
MUSE_MODEL = "muse-spark-1.3"


class Intelligence:
    """Send only operation categories to the model and keep execution local."""

    def __init__(self, model_enabled=False, tracing_enabled=False):
        self.tracing_enabled = tracing_enabled
        self.sdk = self.client_class = self.reasoning = self.model_key = None
        if not (model_enabled or tracing_enabled):
            return
        model_key = os.getenv("MODEL_API_KEY", "").strip()
        trace_key = os.getenv("OPENAI_API_KEY", "").strip()
        if model_enabled and not model_key:
            raise ValueError("Set MODEL_API_KEY in .env before enabling Muse Spark.")
        if tracing_enabled and not trace_key:
            raise ValueError("Set OPENAI_API_KEY in .env before enabling OpenAI tracing.")
        try:
            import agents
            from openai import AsyncOpenAI
            from openai.types.shared import Reasoning
        except ImportError as exc:
            raise ValueError("Install requirements.txt for Muse Spark and OpenAI tracing.") from exc
        self.sdk = agents
        if tracing_enabled:
            self.sdk.set_tracing_export_api_key(trace_key)
        if model_enabled:
            self.client_class = AsyncOpenAI
            self.model_key = model_key
            self.reasoning = Reasoning(effort="minimal")

    def trace(self, kind):
        if self.tracing_enabled:
            trace = self.sdk.trace("Cedarline company demo", metadata={"event_kind": kind})
            return trace.trace_id, trace
        return f"local_{uuid4().hex}", nullcontext()

    def assessment_span(self, name):
        return self.sdk.custom_span(name) if self.tracing_enabled else nullcontext()

    async def explain(self, name, kind, assessment, model):
        facts = {"event": kind, "proposal_types": [draft.kind for draft in assessment.drafts]}
        try:
            agent = self.sdk.Agent(
                name=name, model=model,
                instructions="Summarize the provided operation categories in one short sentence. "
                             "Use only these facts. Do not claim a proposal was executed.",
                model_settings=self.sdk.ModelSettings(reasoning=self.reasoning),
            )
            response = await self.sdk.Runner.run(
                agent, encode(facts), max_turns=1,
                run_config=self.sdk.RunConfig(
                    tracing_disabled=not self.tracing_enabled, trace_include_sensitive_data=False,
                ),
            )
            return str(response.final_output)[:300]
        except Exception as exc:
            return f"Model note unavailable ({type(exc).__name__})."

    def model_notes(self, assessments, kind):
        if not self.client_class:
            return [None] * len(assessments)

        async def collect():
            # Each batch owns its HTTP connection pool and closes it on the same event loop.
            async with self.client_class(base_url=META_API_URL, api_key=self.model_key, timeout=30) as client:
                model = self.sdk.OpenAIChatCompletionsModel(model=MUSE_MODEL, openai_client=client)
                return await asyncio.gather(*(self.explain(name, kind, result, model) for name, result in assessments))

        return asyncio.run(collect())

    def flush(self):
        if self.tracing_enabled:
            self.sdk.flush_traces()


def acknowledge_exception(db, approval, payload):
    return {"status": "reviewed", "reason": payload["reason"]}


HANDLERS = {
    "dispatch_order": warehouse.dispatch_order,
    "confirm_delivery": logistics.confirm_delivery,
    "start_transfer": inventory.start_transfer,
    "post_goods_receipt": inventory.post_goods_receipt,
    "replenish_stock": inventory.replenish_stock,
    "post_stock_receipt": inventory.post_stock_receipt,
    "request_order_details": communications.send_demo_message,
    "notify_customer": communications.send_demo_message,
    "send_order_confirmation": communications.send_confirmation,
    "review_intake_exception": acknowledge_exception,
    "place_purchase_order": procurement.place_purchase_order,
    "follow_up_supplier": communications.send_demo_message,
    "record_refund": finance.record_refund,
    "publish_roster": hr.publish_roster,
    "post_payroll": hr.post_payroll,
}


class Orchestrator:
    def __init__(self, path, as_of, intelligence=None):
        self.path = path
        self.as_of = as_of
        self.intelligence = intelligence or Intelligence()

    def specialists(self, kind, facts):
        if kind == "email.received":
            tasks = [("Sales", sales.sales_agent)]
            if facts["intake"]["status"] == "reserved":
                tasks.append(("Warehouse", warehouse.warehouse_agent))
            elif facts["intake"]["status"] == "awaiting_stock":
                tasks.extend([("Inventory", inventory.transfer_agent), ("Procurement", procurement.purchase_agent)])
            return tasks
        routes = {
            "order.reserved": [("Warehouse", warehouse.warehouse_agent)],
            "order.confirmation_requested": [("Communications", communications.plan_confirmation)],
            "demo.delivery_reported": [("Logistics", logistics.delivery_agent)],
            "order.delivered": [("Communications", communications.customer_agent)],
            "demo.receipt_reported": [("Receiving", inventory.receipt_agent)],
            "demo.return_received": [("Finance", finance.refund_agent)],
            "hr.period_due": [("HR scheduling", hr.roster_agent), ("HR payroll", hr.payroll_agent)],
            "inventory.startup_review": [("Inventory", inventory.stock_review_agent)],
            "demo.stock_receipt": [("Inventory", inventory.stock_receipt_agent)],
            "company.scan": [
                ("Procurement", procurement.overdue_supplier_agent),
                ("Logistics", logistics.logistics_monitor),
                ("Finance", finance.reconciliation_agent),
                ("Analytics", analytics.analytics_agent),
                ("Inventory", inventory.stock_reconciliation_agent),
            ],
        }
        return routes[kind]

    def read_assessment(self, name, planner, facts):
        with closing(connect(self.path)) as db, self.intelligence.assessment_span(name):
            db.execute("BEGIN")
            return name, planner(db, facts)

    def selected_drafts(self, event, facts, outcomes):
        drafts = [(name, draft) for name, assessment, _ in outcomes for draft in assessment.drafts]
        if event["kind"] != "email.received" or facts["intake"]["status"] != "awaiting_stock":
            return drafts

        transfer_targets = {draft.target for _, draft in drafts if draft.kind == "start_transfer"}
        selected = [
            (name, draft) for name, draft in drafts
            if draft.kind != "place_purchase_order" or draft.target not in transfer_targets
        ]
        planned = {draft.target for _, draft in selected}
        order_number = facts["order_number"]
        with closing(connect(self.path)) as db:
            _, _, shortages = inventory.open_shortages(db, order_number)
        for item in shortages:
            target = f"{order_number}/{item['sku']}"
            if target not in planned:
                selected.append(("Inventory", Draft(
                    "review_intake_exception", target, f"Review the shortage for {target}.",
                    {"reason": f"No eligible route or supplier for {item['missing']} {item['unit']}."},
                )))
        return selected

    def plan(self, db, event):
        kind = event["kind"]
        facts = {"as_of": self.as_of, **json.loads(event["payload"])}
        if kind == "email.received":
            facts["order_number"] = facts["intake"].get("order_number")
        trace_id, scope = self.intelligence.trace(kind)
        try:
            with scope:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [
                        pool.submit(copy_context().run, self.read_assessment, name, planner, facts)
                        for name, planner in self.specialists(kind, facts)
                    ]
                    assessments = [future.result() for future in futures]
                notes = self.intelligence.model_notes(assessments, kind)
                outcomes = [(name, result, note) for (name, result), note in zip(assessments, notes, strict=True)]
            drafts = self.selected_drafts(event, facts, outcomes)
        except Exception as exc:
            with transaction(db):
                if db.execute("""
                    UPDATE company_events SET attempts = attempts + 1,
                        status = CASE WHEN attempts + 1 >= 3 THEN 'failed' ELSE 'queued' END
                    WHERE event_key = ? AND status = 'queued'
                """, (event["event_key"],)).rowcount:
                    log(db, event["event_key"], "Orchestrator", "error",
                        f"{kind} planning failed ({type(exc).__name__}).", trace_id)
            return False

        with transaction(db):
            if not db.execute("""
                UPDATE company_events SET status = 'planned' WHERE event_key = ? AND status = 'queued'
            """, (event["event_key"],)).rowcount:
                return False
            for name, assessment, note in outcomes:
                status = "planned" if assessment.drafts else "observed"
                if name == "Sales" and facts["intake"]["status"] in {"reserved", "awaiting_stock"}:
                    status = "automatic"
                log(db, event["event_key"], name, status, assessment.summary, trace_id, note)
            for name, draft in drafts:
                self.save_draft(db, event, facts, name, draft, trace_id)
        return True

    def save_draft(self, db, event, facts, name, draft, trace_id):
        root = facts.get("_root_key", event["event_key"])
        payload = encode(draft.payload)
        previous = db.execute("""
            SELECT 1 FROM approvals AS a JOIN company_events AS e ON e.event_key = a.event_key
            WHERE (e.event_key = ? OR json_extract(e.payload, '$._root_key') = ?)
            AND a.kind = ? AND a.target = ? AND a.payload = ?
        """, (root, root, draft.kind, draft.target, payload)).fetchone()
        if draft.kind == "replenish_stock" and not previous:
            previous = db.execute("""
                SELECT 1 FROM approvals WHERE kind = ? AND target = ? AND payload = ?
                AND status <> 'blocked'
            """, (draft.kind, draft.target, payload)).fetchone()
        if previous:
            return
        approval_id = db.execute("""
            INSERT INTO approvals (event_key, agent, kind, target, summary, payload) VALUES (?, ?, ?, ?, ?, ?)
        """, (event["event_key"], name, draft.kind, draft.target, draft.summary, payload)).lastrowid
        log(db, event["event_key"], name, "awaiting_approval", f"Approval {approval_id} · {draft.summary}", trace_id)

    def review_startup_stock(self):
        with closing(connect(self.path)) as db:
            with transaction(db):
                proposals = inventory.startup_stock_plan(db, self.as_of)
                fingerprint = sha256(encode([draft.payload for draft in proposals]).encode()).hexdigest()
                key = f"stock-replenishment:{fingerprint}"
                enqueue(db, key, "inventory.startup_review", {})
            event = db.execute("SELECT * FROM company_events WHERE event_key = ?", (key,)).fetchone()
            if event["status"] == "queued":
                self.plan(db, event)

    def retire_stock_count_requests(self, db):
        with transaction(db):
            for approval in db.execute("""
                SELECT * FROM approvals WHERE kind = 'request_stock_count' AND status = 'pending'
            """).fetchall():
                self.finish_action(db, approval, "blocked", {
                    "reason": "Stock availability is now checked automatically.",
                })

    def run(self):
        with closing(connect(self.path)) as db:
            self.retire_stock_count_requests(db)
            synchronize_email(db)
            for row in db.execute("""
                SELECT id FROM approvals WHERE status = 'pending' AND decision = 'approve'
                ORDER BY id LIMIT 100
            """).fetchall():
                self.execute_approved(db, row["id"])
            events = db.execute("SELECT * FROM company_events WHERE status = 'queued' ORDER BY rowid LIMIT 100").fetchall()
            results = [self.plan(db, event) for event in events]
            return sum(results)

    def decide(self, action_id, decision, *, workbook_key=None):
        if decision not in {"approve", "reject"}:
            raise ValueError("Choose Approve or Decline.")
        with closing(connect(self.path)) as db, transaction(db):
            approval = db.execute("SELECT * FROM approvals WHERE id = ?", (action_id,)).fetchone()
            if workbook_key is not None:
                workbook_id = db.execute("SELECT value FROM company_meta WHERE key = 'manager_workbook'").fetchone()[0]
                if approval is None or action_key(workbook_id, approval) != workbook_key:
                    return "stale"
            if approval is None:
                raise ValueError("Approval not found.")
            if approval["status"] != "pending":
                return approval["status"]
            if approval["decision"] == "approve":
                return "approved"
            db.execute("""
                UPDATE approvals SET decision = ?, decided_at = CURRENT_TIMESTAMP WHERE id = ?
            """, (decision, action_id))
            if decision == "approve":
                log(db, approval["event_key"], approval["agent"], "approved",
                    f"Approval {action_id} · {approval['summary']}")
                return "approved"
            self.finish_action(db, approval, "rejected", {"decision": "Manager declined the proposal."})
            return "rejected"

    def execute_approved(self, db, action_id):
        with transaction(db):
            approval = db.execute("""
                SELECT * FROM approvals WHERE id = ? AND status = 'pending' AND decision = 'approve'
            """, (action_id,)).fetchone()
            if approval:
                status, result = self.execute(db, approval)
                self.finish_action(db, approval, status, result)

    def finish_action(self, db, approval, status, result):
        action_id = approval["id"]
        db.execute("UPDATE approvals SET status = ?, result = ? WHERE id = ?", (status, encode(result), action_id))
        log(db, approval["event_key"], approval["agent"], status, f"Approval {action_id} · {approval['summary']}")

    def execute(self, db, approval):
        payload = json.loads(approval["payload"])
        db.execute("SAVEPOINT action")
        try:
            result = HANDLERS[approval["kind"]](db, approval, payload)
        except Blocked as exc:
            db.execute("ROLLBACK TO action")
            db.execute("RELEASE action")
            event = db.execute("SELECT * FROM company_events WHERE event_key = ?", (approval["event_key"],)).fetchone()
            facts = json.loads(event["payload"])
            facts.setdefault("_root_key", event["event_key"])
            enqueue(db, f"replan:{approval['id']}", event["kind"], facts)
            return "blocked", {"reason": str(exc)}
        db.execute("RELEASE action")
        return "executed", result


EXAMPLES = (
    ("01-stock-available", "juniper-row-coffee@accounts.example", "Juniper Row Coffee", "HC-08", 6),
    ("02-transfer-needed", "riley-chen@accounts.example", "Riley Chen", "HC-08", 32),
    ("03-purchase-needed", "juniper-row-coffee@accounts.example", "Juniper Row Coffee", "HC-12", 39),
    ("04-unknown-sender", "demo-sender@example.invalid", "Unknown buyer", "HC-08", 2),
)


def make_email(reference, sender, name, sku, count):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Order"
    sheet.append(["Customer Name", name])
    sheet.append(["Branch", "ATL"])
    sheet.append(["SKU", "Quantity", "Unit"])
    sheet.append([sku, count, "CASE"])
    attachment = BytesIO()
    workbook.save(attachment)
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "orders@cedarline.example"
    message["Subject"] = f"Cedarline demo order {reference}"
    message["Message-ID"] = f"<{reference}@cedarline.example>"
    message.set_content("Please find our order in the attached workbook.")
    message.add_attachment(
        attachment.getvalue(), maintype="application",
        subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="Order.xlsx",
    )
    return message.as_bytes()


def atomic_write(path, content):
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temp.write_bytes(content)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def seed_demo(db, folder, as_of, *, include_examples=True):
    folder.mkdir(parents=True, exist_ok=True)
    with transaction(db):
        if include_examples and not db.execute("SELECT 1 FROM company_meta WHERE key = 'demo_seeded'").fetchone():
            for reference, sender, name, sku, count in EXAMPLES:
                target = folder / f"{reference}.eml"
                if not target.exists():
                    atomic_write(target, make_email(reference, sender, name, sku, count))
            enqueue(db, "demo:return:1", "demo.return_received", {
                "return_reference": "DEMO-RETURN-001", "order_item_id": 1, "payment_id": 9,
                "quantity": 1, "restock": True,
            })
            db.execute("INSERT INTO company_meta VALUES ('demo_seeded', 'yes')")
        monday = as_of - timedelta(days=as_of.weekday())
        previous_week = (monday - timedelta(days=7)).isoformat()
        next_week = (monday + timedelta(days=7)).isoformat()
        seed_demo_attendance(db, previous_week)
        enqueue(db, f"scan:{as_of}", "company.scan", {"as_of": as_of.isoformat()})
        enqueue(db, f"hr:{previous_week}:{next_week}", "hr.period_due",
                {"payroll_start": previous_week, "roster_start": next_week})


class Worker:
    def __init__(self, orchestrator, folder, use_imap, branch):
        self.orchestrator = orchestrator
        self.folder = folder
        self.use_imap = use_imap
        self.branch = branch
        self.seen = {}
        self.next_imap = 0
        self.mail_error = None
        self.report_revision = -1

    def poll_mail(self, db):
        if not self.use_imap or time.monotonic() < self.next_imap:
            return
        self.next_imap = time.monotonic() + 30
        try:
            poll_imap(db, self.branch)
            error = None
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            error = type(exc).__name__
        if error != self.mail_error:
            with transaction(db):
                enqueue(db, "service:imap", "service.status", {})
                db.execute("UPDATE company_events SET status = 'planned' WHERE event_key = 'service:imap'")
                log(db, "service:imap", "Email inbox", "error" if error else "observed",
                    f"IMAP poll failed ({error})." if error else "IMAP polling recovered.")
            self.mail_error = error

    def cycle(self):
        report = self.folder / REPORT_NAME
        try:
            saved = report.read_bytes() if report.exists() else None
            for action_id, decision, key in workbook_decisions(saved):
                self.orchestrator.decide(action_id, decision, workbook_key=key)
        except (BadZipFile, ValueError, OSError) as exc:
            print(f"Could not read saved manager decisions: {exc}", file=sys.stderr)
            return
        with closing(connect(self.orchestrator.path)) as db:
            process_folder(db, self.orchestrator.path.parent / "inbox", self.branch, self.seen)
            self.poll_mail(db)
        self.orchestrator.run()
        with closing(connect(self.orchestrator.path)) as db:
            version = db.execute("SELECT coalesce(max(id), 0) FROM agent_activity").fetchone()[0]
            if version != self.report_revision or saved is None:
                try:
                    if any(self.folder.glob("~$*Manager.xlsx")):
                        return
                    content = export_excel(db)
                    if (report.read_bytes() if report.exists() else None) != saved:
                        return
                    atomic_write(report, content)
                except PermissionError:
                    # Retry on the next cycle if Excel has the file open.
                    return
                self.report_revision = version

    def loop(self):
        while True:
            time.sleep(2)
            try:
                self.cycle()
            except (OSError, sqlite3.Error) as exc:
                print(f"Worker will retry after {type(exc).__name__}.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=ROOT / "database")
    parser.add_argument("--workbook", type=Path, default=DEFAULT_WORKBOOK)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 7, 1))
    parser.add_argument("--once", action="store_true", help="Prepare the demo and report, then exit")
    parser.add_argument("--demo-orders", action="store_true", help="Add the sample order emails and return")
    parser.add_argument("--muse", action="store_true", help="Use Meta Muse Spark 1.3 for agent notes")
    parser.add_argument("--trace-openai", action="store_true", help="Export workflow traces to OpenAI")
    parser.add_argument("--imap", action="store_true", help="Poll the configured IMAP test folder")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--show-action", type=int, metavar="ID", help="Show proposal details and exit")
    actions.add_argument("--approve", type=int, metavar="ID", help="Record approval by report ID and exit")
    actions.add_argument("--decline", type=int, metavar="ID", help="Record a decline by report ID and exit")
    actions.add_argument("--export-email", type=int, metavar="ID", help="Export an approved demo email and exit")
    args = parser.parse_args()

    intelligence = None
    try:
        path = args.state / "cedarline.sqlite3"
        legacy_path = args.state / ".data" / "cedarline.sqlite3"
        if not path.is_file() and legacy_path.is_file():
            path = legacy_path
        if any(value is not None for value in (args.show_action, args.approve, args.decline, args.export_email)):
            if not path.is_file():
                raise ValueError("Start the worker once to initialize this state directory.")
            if args.show_action is not None:
                with closing(connect(path)) as db:
                    row = db.execute("""
                        SELECT id, agent, summary, status, decision, payload, result
                        FROM approvals WHERE id = ?
                    """, (args.show_action,)).fetchone()
                if row is None:
                    raise ValueError("Approval not found.")
                details = dict(row)
                for field in ("payload", "result"):
                    details[field] = json.loads(details[field]) if details[field] is not None else None
                print(json.dumps(details, indent=2))
            elif args.export_email is not None:
                with closing(connect(path)) as db:
                    content = outbound_email(db, args.export_email)
                if content is None:
                    raise ValueError("No approved demo email found for this ID.")
                target = path.parent / f"Cedarline-{args.export_email}.eml"
                atomic_write(target, content)
                print(target.resolve())
            else:
                workflow = Orchestrator(path, args.as_of.isoformat())
                decision = "approve" if args.approve is not None else "reject"
                action_id = args.approve if args.approve is not None else args.decline
                print(workflow.decide(action_id, decision))
            return 0
        if args.muse or args.trace_openai or args.imap:
            try:
                from dotenv import load_dotenv
            except ImportError as exc:
                raise ValueError("Install requirements.txt before enabling integrations.") from exc
            load_dotenv(ROOT / ".env")
        intelligence = Intelligence(model_enabled=args.muse, tracing_enabled=args.trace_openai)
        path.parent.mkdir(parents=True, exist_ok=True)
        bootstrap(path, args.workbook)
        with closing(connect(path)) as db:
            with transaction(db):
                db.execute("INSERT OR IGNORE INTO company_meta VALUES ('manager_workbook', ?)", (uuid4().hex,))
            seed_demo(db, path.parent / "inbox", args.as_of, include_examples=args.demo_orders)
        orchestrator = Orchestrator(path, args.as_of.isoformat(), intelligence)
        orchestrator.review_startup_stock()
        worker = Worker(orchestrator, args.state, args.imap, os.getenv("ORDER_DEFAULT_BRANCH") or "ATL")
        worker.cycle()
        print(f"Excel report: {args.state.resolve() / REPORT_NAME}", flush=True)
        if args.once:
            return 0
        print("Cedarline worker running. Press Ctrl+C to stop.", flush=True)
        worker.loop()
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        if intelligence:
            intelligence.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
