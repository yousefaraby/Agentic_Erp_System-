"""Communications agent: prepare, export, and optionally SMTP-send customer/supplier emails."""

from email.message import EmailMessage
from email.policy import SMTP
from email.utils import make_msgid
import json
import os
import smtplib

from storage import Assessment, Blocked, Draft, find_order, save_outbound


def money(minor, currency):
    whole, cents = divmod(minor, 100)
    return f"{currency} {whole:,}.{cents:02d}"


def send_smtp_email(recipient: str, subject: str, body: str) -> str | None:
    """Send an email via SMTP when SMTP_HOST is configured; otherwise return None."""
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        return None
    port = int(os.getenv("SMTP_PORT", "587").strip() or "587")
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    sender = os.getenv("SMTP_FROM", "").strip() or user or "Cedarline Orders <orders@cedarline.example>"
    use_tls = os.getenv("SMTP_USE_TLS", "true").strip().casefold() not in {"0", "false", "no"}

    message_id = make_msgid(domain=sender.split("@")[-1].rstrip(">") if "@" in sender else None)
    email = EmailMessage(policy=SMTP)
    email["From"] = sender
    email["To"] = recipient
    email["Subject"] = " ".join(subject.splitlines()).strip() or "Cedarline ERP Update"
    email["Message-ID"] = message_id
    email.set_content(body)

    with smtplib.SMTP(host, port, timeout=20) as server:
        if use_tls:
            server.starttls()
        if user and password:
            server.login(user, password)
        server.send_message(email)
    return message_id


def _deliver_email(db, approval_id, channel, recipient, subject, body):
    """Send via SMTP when configured; otherwise save as a simulated email_demo outbound."""
    try:
        provider_ref = send_smtp_email(recipient, subject, body)
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        raise Blocked(f"SMTP delivery failed: {type(exc).__name__}: {exc}") from exc

    if provider_ref is not None:
        stored_text = f"Subject: {subject}\n\n{body}" if subject else body
        db.execute(
            """
            INSERT INTO outbound_messages
                (approval_id, channel, recipient, message, status, provider_reference)
            VALUES (?, 'email_smtp', ?, ?, 'accepted', ?)
            """,
            (approval_id, recipient, stored_text, provider_ref),
        )
        return {
            "channel": "email_smtp",
            "recipient": recipient,
            "delivery": "accepted",
            "provider_reference": provider_ref,
        }

    stored_text = f"Subject: {subject}\n\n{body}" if subject else body
    return save_outbound(db, approval_id, channel, recipient, stored_text)


def plan_confirmation(db, event):
    intake = event["intake"]
    number = intake["order_number"]
    order = find_order(db, number)
    if not order or order["status"] == "cancelled":
        return Assessment(f"{number} is unavailable for confirmation.")
    customer = db.execute(
        "SELECT name, email FROM customers WHERE id = ? AND active = 1", (order["customer_id"],),
    ).fetchone()
    if not customer or not customer["email"] or customer["email"] != event["sender"]:
        return Assessment(f"The registered address for {number} no longer matches the order email.")
    branch = db.execute("SELECT code FROM branches WHERE id = ?", (order["branch_id"],)).fetchone()
    lines = db.execute("""
        SELECT p.sku, p.unit, i.quantity, i.unit_price_minor
        FROM sales_order_items AS i JOIN products AS p ON p.id = i.product_id
        WHERE i.order_id = ? ORDER BY i.id
    """, (order["id"],)).fetchall()
    total = sum(row["quantity"] * row["unit_price_minor"] for row in lines)
    if not lines or total != order["total_minor"]:
        return Assessment(f"{number} has item totals that require reconciliation.")

    currency = order["currency"]
    items = [
        f"- {row['sku']}: {row['quantity']} {row['unit']} × {money(row['unit_price_minor'], currency)} "
        f"= {money(row['quantity'] * row['unit_price_minor'], currency)}"
        for row in lines
    ]
    if intake["status"] == "reserved":
        stock = ["Stock at booking: all requested quantities were reserved."]
    else:
        stock = ["Stock at booking: the order was placed on hold pending stock."]
        stock.extend(
            f"- {row['sku']}: {row['requested']} {row['unit']} ordered, "
            f"{row['available']} available, {row['missing']} short."
            for row in intake["shortages"]
        )
    subject = f"Cedarline order confirmation {number}"
    message = "\n".join([
        f"Hello {customer['name']},", "", "We received your Cedarline order.", "",
        f"Order: {number}", f"Branch: {branch['code']}", "", "Items and prices", *items, "",
        f"Order total at catalog prices: {money(total, currency)}", "",
        *stock, "", "Thank you,", "Cedarline Orders",
    ])
    draft = Draft("send_order_confirmation", number, f"Email the itemized confirmation for {number}.", {
        "order_number": number, "channel": "email_demo", "recipient": customer["email"],
        "subject": subject, "message": message, "currency": currency, "total_minor": total,
    })
    return Assessment(f"Prepared the order confirmation for {number}.", (draft,))


def send_confirmation(db, approval, payload):
    event = db.execute("SELECT payload FROM company_events WHERE event_key = ?", (approval["event_key"],)).fetchone()
    drafts = plan_confirmation(db, json.loads(event["payload"])).drafts if event else ()
    canonical = drafts[0].payload if drafts else None
    required_keys = ("order_number", "recipient", "currency", "total_minor")
    if not canonical or any(canonical.get(k) != payload.get(k) for k in required_keys):
        raise Blocked("The order confirmation no longer matches the order or customer.")
    receipt = _deliver_email(
        db,
        approval["id"],
        payload.get("channel", "email_demo"),
        payload["recipient"],
        payload.get("subject", canonical["subject"]),
        payload.get("message", canonical["message"]),
    )
    return {**receipt, "subject": payload.get("subject", canonical["subject"]), "order_number": payload["order_number"]}


def outbound_email(db, approval_id):
    row = db.execute("""
        SELECT o.recipient, o.message, a.summary, a.payload
        FROM outbound_messages AS o JOIN approvals AS a ON a.id = o.approval_id
        WHERE o.approval_id = ? AND o.channel = 'email_demo' AND o.status = 'simulated'
        AND a.status = 'executed'
    """, (approval_id,)).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload"])
    email = EmailMessage(policy=SMTP)
    email["From"] = "Cedarline Demo <orders@cedarline.example>"
    email["To"] = row["recipient"]
    email["Subject"] = " ".join((payload.get("subject") or row["summary"]).splitlines())
    email["X-Cedarline-Mode"] = "simulated"
    email.set_content(payload.get("message") or row["message"])
    return email.as_bytes()


def customer_agent(db, event):
    number = event["order_number"]
    order = find_order(db, number)
    if order is None or order["status"] != "delivered":
        return Assessment(f"{number} has no confirmed delivery to announce.")
    customer = db.execute("SELECT email FROM customers WHERE id = ?", (order["customer_id"],)).fetchone()
    if not customer or not customer["email"]:
        return Assessment(f"No registered contact is available for {number}.")
    payload = {"order_number": number, "channel": "email_demo", "recipient": customer["email"],
               "message": f"Cedarline order {number} has been delivered."}
    draft = Draft("notify_customer", number, f"Send a demo delivery notice for {number}.", payload)
    return Assessment(f"Prepared a delivery notice for {number}.", (draft,))


def send_demo_message(db, approval, payload):
    if approval["kind"] == "notify_customer":
        candidates = customer_agent(db, payload).drafts
        canonical = candidates[0].payload if candidates else None
        if not canonical or canonical["order_number"] != payload.get("order_number") or canonical["recipient"] != payload.get("recipient"):
            raise Blocked("The customer's delivery status or address changed.")
    if payload.get("channel") in {"email_demo", "email_smtp"} or approval["kind"] in {
        "notify_customer",
        "request_order_details",
        "follow_up_supplier",
    }:
        return _deliver_email(
            db,
            approval["id"],
            payload.get("channel", "email_demo"),
            payload["recipient"],
            payload.get("subject", approval["summary"]),
            payload["message"],
        )
    return save_outbound(db, approval["id"], payload["channel"], payload["recipient"], payload["message"])
