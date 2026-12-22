"""PDF receipts: a Transactions page, downloads, and emailed copies.

Receipts are built from the existing database rows, so no new table is needed
and older transactions get receipts too.
  item-<id> : a property payment (paid online, or pay-on-inspection recorded as paid)
  sub-<id>  : a vendor plan paid through Paystack
"""
import io
from xml.sax.saxutils import escape

from flask import abort, flash, g, redirect, render_template, send_file, url_for
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

_app = _fetch_all = _fetch_one = _send_email = _plans = None

ITEM_SQL = """
    SELECT oi.id, oi.title, oi.location, oi.listing_type, oi.price, oi.completed_at, oi.vendor_id,
           o.reference, o.customer_id, o.payment_method, o.payment_status, o.paid_at,
           c.full_name AS customer_name, c.email AS customer_email,
           v.full_name AS vendor_name, v.email AS vendor_email
    FROM order_items oi
    JOIN orders o ON o.id = oi.order_id
    LEFT JOIN customers c ON c.id = o.customer_id
    LEFT JOIN vendors v ON v.id = oi.vendor_id
    WHERE (o.payment_status = 'paid'
           OR (o.payment_method != 'paystack' AND oi.completed_at IS NOT NULL))
"""

SUB_SQL = """
    SELECT s.id, s.vendor_id, s.plan_key, s.amount, s.reference, s.paid_at,
           v.full_name AS vendor_name, v.email AS vendor_email
    FROM vendor_subscriptions s JOIN vendors v ON v.id = s.vendor_id
    WHERE s.status = 'active' AND s.method = 'paystack'
"""


def _item_receipt(r):
    online = r["payment_method"] == "paystack"
    return {
        "key": f"item-{r['id']}", "number": f"RCP-{r['reference']}-{r['id']}",
        "date": r["paid_at"] or r["completed_at"], "amount": int(r["price"]),
        "description": f"{r['title']} ({r['location']})"
                       + (" - rent" if r["listing_type"] == "rent" else " - sale"),
        "method": "Paid online (Paystack)" if online else "Pay on inspection (recorded on the portal)",
        "reference": r["reference"],
        "payer": r["customer_name"] or "Customer", "payee": r["vendor_name"] or "Vendor",
        "emails": [r["customer_email"], r["vendor_email"]],
    }


def _sub_receipt(r):
    plan = _plans.get(r["plan_key"])
    name = f"{plan['name']} {plan['period'].lower()} plan" if plan else r["plan_key"]
    return {
        "key": f"sub-{r['id']}", "number": f"RCP-SUB-{r['id']}",
        "date": r["paid_at"], "amount": int(r["amount"]),
        "description": f"Vendor subscription: {name}",
        "method": "Paid online (Paystack)", "reference": r["reference"] or "-",
        "payer": r["vendor_name"], "payee": "AFIT Property Portal",
        "emails": [r["vendor_email"]],
    }


def build_pdf(rc):
    """Return the receipt as PDF bytes. 'NGN' is used because the built-in fonts have no Naira sign."""
    styles = getSampleStyleSheet()
    cell = styles["BodyText"]
    rows = [
        ("Receipt number", rc["number"]),
        ("Date", rc["date"].strftime("%d %b %Y, %H:%M") if rc["date"] else "-"),
        ("Paid by", rc["payer"]),
        ("Paid to", rc["payee"]),
        ("Description", rc["description"]),
        ("Payment method", rc["method"]),
        ("Reference", rc["reference"]),
        ("Amount", f"NGN {rc['amount']:,}"),
    ]
    table = Table([[Paragraph(f"<b>{k}</b>", cell), Paragraph(escape(str(v)), cell)] for k, v in rows],
                  colWidths=[130, 340])
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ("BACKGROUND", (0, 0), (0, -1), colors.whitesmoke),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, title=rc["number"]).build([
        Paragraph("AFIT Kaduna Property Portal", styles["Title"]),
        Paragraph("Payment Receipt", styles["Heading2"]),
        Spacer(1, 12), table, Spacer(1, 18),
        Paragraph("This is a computer-generated receipt.", styles["Italic"]),
    ])
    return buf.getvalue()


def _email(rc):
    pdf = build_pdf(rc)
    for to in filter(None, rc["emails"]):
        _send_email(to, f"Receipt {rc['number']}",
                    f"Your receipt for {rc['description']} (NGN {rc['amount']:,}) is attached.\n"
                    "You can also download it from the Transactions page.\n",
                    attachments=[(f"{rc['number']}.pdf", pdf)])


def email_item_receipts(order_id=None, item_id=None):
    """Email receipts for one item, or every paid item on an order. Never breaks the payment."""
    try:
        if item_id is not None:
            rows = _fetch_all(ITEM_SQL + " AND oi.id = %s", (item_id,))
        else:
            rows = _fetch_all(ITEM_SQL + " AND o.id = %s", (order_id,))
        for r in rows:
            _email(_item_receipt(r))
    except Exception as e:
        print(f"❌ Receipt email failed: {type(e).__name__}: {e}")


def email_subscription_receipt(sub_id):
    try:
        r = _fetch_one(SUB_SQL + " AND s.id = %s", (sub_id,))
        if r:
            _email(_sub_receipt(r))
    except Exception as e:
        print(f"❌ Receipt email failed: {type(e).__name__}: {e}")


def _my_receipts():
    """Only the signed-in vendor's or customer's own receipts."""
    found = []
    if g.vendor:
        found += [_item_receipt(r) for r in _fetch_all(ITEM_SQL + " AND oi.vendor_id = %s", (g.vendor["id"],))]
        found += [_sub_receipt(r) for r in _fetch_all(SUB_SQL + " AND s.vendor_id = %s", (g.vendor["id"],))]
    if g.customer:
        seen = {r["key"] for r in found}
        found += [rc for rc in (_item_receipt(r) for r in _fetch_all(
            ITEM_SQL + " AND o.customer_id = %s", (g.customer["id"],))) if rc["key"] not in seen]
    return sorted(found, key=lambda r: str(r["date"] or ""), reverse=True)


def _need_login():
    if g.vendor or g.customer:
        return None
    flash("Please sign in to see your transactions.", "error")
    return redirect(url_for("customer_login"))


def transactions():
    return _need_login() or render_template("transactions.html", rows=_my_receipts())


def download_receipt(key):
    blocked = _need_login()
    if blocked:
        return blocked
    rc = next((r for r in _my_receipts() if r["key"] == key), None)
    if not rc:
        abort(404)
    return send_file(io.BytesIO(build_pdf(rc)), mimetype="application/pdf",
                     as_attachment=True, download_name=f"{rc['number']}.pdf")


def register(app, fetch_all, fetch_one, send_email, plans):
    global _app, _fetch_all, _fetch_one, _send_email, _plans
    _app, _fetch_all, _fetch_one, _send_email, _plans = app, fetch_all, fetch_one, send_email, plans
    app.add_url_rule("/transactions", "transactions", transactions)
    app.add_url_rule("/transactions/<key>.pdf", "download_receipt", download_receipt)
