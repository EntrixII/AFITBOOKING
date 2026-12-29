from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, session, g, abort, jsonify,
)
import mysql.connector
from mysql.connector import Error
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from email.message import EmailMessage
from functools import wraps
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request

import receipts

# --- load .env from the folder that contains app.py ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "afit-secret-key-change-me")

# Cookies: not readable by JS, not sent on cross-site POSTs.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

VERIFY_TOKEN_MAX_AGE = 60 * 60 * 24        # verification links last 24h
RESEND_COOLDOWN_SECONDS = 60
CODE_TTL_MINUTES = 15                       # 6-digit code lifetime
CODE_MAX_ATTEMPTS = 5                       # wrong guesses before the code is burned
NIN_MAX_ATTEMPTS = 5                        # paid lookups a vendor may try in total
VERIFY_TABLES = {"vendor": "vendors", "customer": "customers"}   # whitelist for SQL
REQUIRE_NIN_TO_LIST = os.getenv("REQUIRE_NIN_TO_LIST", "0") == "1"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PAYMENT_METHODS = {                         # labels (bank_transfer is legacy: old orders only)
    "pay_on_inspection": "Pay on inspection",
    "paystack": "Paid online (Paystack)",
    "bank_transfer": "Bank transfer",
}
CHECKOUT_METHODS = ("pay_on_inspection", "paystack")   # what the checkout form offers
PAYSTACK_API = "https://api.paystack.co"


def _env_int(name, default):
    try:
        return int(str(os.getenv(name, "")).strip().replace(",", "") or default)
    except ValueError:
        return default


# Vendor subscription plans. Prices and listing limits can be changed in .env
# (PLAN_BASIC_MONTHLY_PRICE, PLAN_PLUS_YEARLY_PRICE, PLAN_BASIC_MAX_LISTINGS, ...).
# "Plus" = bigger listing limit + ranking: its listings are shown first on the site.
_BASIC_MAX = _env_int("PLAN_BASIC_MAX_LISTINGS", 5)
_PLUS_MAX = _env_int("PLAN_PLUS_MAX_LISTINGS", 15)
PLANS = {
    "basic_monthly": dict(key="basic_monthly", tier="basic", name="Basic", period="Monthly", days=30,
                          price=_env_int("PLAN_BASIC_MONTHLY_PRICE", 5000),
                          max_listings=_BASIC_MAX, priority=False),
    "plus_monthly":  dict(key="plus_monthly", tier="plus", name="Plus", period="Monthly", days=30,
                          price=_env_int("PLAN_PLUS_MONTHLY_PRICE", 10000),
                          max_listings=_PLUS_MAX, priority=True),
    "basic_yearly":  dict(key="basic_yearly", tier="basic", name="Basic", period="Yearly", days=365,
                          price=_env_int("PLAN_BASIC_YEARLY_PRICE", 50000),
                          max_listings=_BASIC_MAX, priority=False),
    "plus_yearly":   dict(key="plus_yearly", tier="plus", name="Plus", period="Yearly", days=365,
                          price=_env_int("PLAN_PLUS_YEARLY_PRICE", 100000),
                          max_listings=_PLUS_MAX, priority=True),
}
MAX_SPLIT_VENDORS = 5      # one online payment can be split between at most this many vendors
MESSAGE_MAX_LEN = 1000
MESSAGES_PER_MINUTE = 15
PAGE_SIZE = 9

# --- Media uploads (cover photo from device + gallery photos/videos) ---
UPLOAD_ROOT = os.path.join(BASE_DIR, "static", "uploads", "properties")
UPLOAD_URL_PREFIX = "/static/uploads/properties/"
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif"}
VIDEO_EXTS = {"mp4", "webm", "mov", "m4v"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024           # 8 MB per photo
MAX_VIDEO_BYTES = 60 * 1024 * 1024          # 60 MB per video
app.config["MAX_CONTENT_LENGTH"] = 250 * 1024 * 1024   # whole request cap


# ============================================================
# DB HELPERS
# ============================================================
def get_db():
    """Return a fresh MySQL connection."""
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", 3306)),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "afit"),
    )


def fetch_all(sql, params=None):
    """Run a SELECT and return a list of dicts."""
    conn = get_db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def fetch_one(sql, params=None):
    """Run a SELECT and return a single dict (or None)."""
    conn = get_db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params or ())
        row = cur.fetchone()
        cur.close()
        return row
    finally:
        conn.close()


def execute(sql, params=None):
    """Run INSERT/UPDATE/DELETE, commit, return lastrowid (or rowcount for UPDATE/DELETE)."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(sql, params or ())
        conn.commit()
        last_id = cur.lastrowid
        rowcount = cur.rowcount
        cur.close()
        return last_id if last_id else rowcount
    finally:
        conn.close()


# ============================================================
# MEDIA UPLOAD HELPERS
# ============================================================
def _file_ext(filename):
    return filename.rsplit(".", 1)[1].lower() if filename and "." in filename else ""


def _save_upload(file_storage, allowed_exts, max_bytes):
    """Save one uploaded file under static/uploads/properties/.
    Returns (public_url, ext) or raises ValueError with a friendly message."""
    ext = _file_ext(file_storage.filename)
    if ext not in allowed_exts:
        raise ValueError(f"\"{file_storage.filename}\" is not an allowed file type.")
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size > max_bytes:
        raise ValueError(
            f"\"{file_storage.filename}\" is too large (max {max_bytes // (1024 * 1024)} MB)."
        )
    os.makedirs(UPLOAD_ROOT, exist_ok=True)
    name = f"{secrets.token_hex(12)}.{ext}"
    file_storage.save(os.path.join(UPLOAD_ROOT, name))
    return UPLOAD_URL_PREFIX + name, ext


def _delete_upload(url):
    """Remove a file we stored. Ignores external links and anything outside our folder."""
    if not url or not url.startswith(UPLOAD_URL_PREFIX):
        return
    path = os.path.join(UPLOAD_ROOT, os.path.basename(url))
    try:
        os.remove(path)
    except OSError:
        pass


def _save_gallery(property_id, files, existing_count=0):
    """Save gallery photos/videos for a property. Returns (saved, skipped_messages)."""
    saved, problems = 0, []
    for f in files:
        if not f or not f.filename:
            continue
        ext = _file_ext(f.filename)
        if ext in IMAGE_EXTS:
            kind, exts, cap = "image", IMAGE_EXTS, MAX_IMAGE_BYTES
        elif ext in VIDEO_EXTS:
            kind, exts, cap = "video", VIDEO_EXTS, MAX_VIDEO_BYTES
        else:
            problems.append(f"\"{f.filename}\" is not a supported photo or video.")
            continue
        try:
            url, _ = _save_upload(f, exts, cap)
        except ValueError as e:
            problems.append(str(e))
            continue
        execute(
            "INSERT INTO property_media (property_id, media_type, file_url) VALUES (%s, %s, %s)",
            (property_id, kind, url),
        )
        saved += 1
    return saved, problems


def _property_media(property_id):
    return fetch_all(
        "SELECT id, media_type, file_url FROM property_media "
        "WHERE property_id = %s ORDER BY id", (property_id,))


@contextmanager
def transaction():
    """One connection, many statements, all-or-nothing.

    with transaction() as cur:
        cur.execute(...)
        cur.execute(...)
    Commits on success, rolls back if anything raises.
    """
    conn = get_db()
    try:
        cur = conn.cursor(dictionary=True)
        yield cur
        conn.commit()
        cur.close()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ============================================================
# EMAIL HELPERS
# ============================================================
def mail_configured():
    return bool(os.getenv("MAIL_HOST"))


def send_email(to, subject, body, attachments=()):
    """Send a plain-text email. Returns True if it was handed to the SMTP server.

    Needs MAIL_HOST (+ MAIL_PORT, MAIL_USER, MAIL_PASSWORD, MAIL_FROM) in .env.
    With no MAIL_HOST set, the message is printed to the console instead so
    you can develop without an email provider.
    """
    if not mail_configured():
        print(f"\n--- EMAIL (MAIL_HOST not set, printing instead) ---\n"
              f"To: {to}\nSubject: {subject}\n\n{body}\n--- END EMAIL ---\n")
        return False

    sender = os.getenv("MAIL_FROM") or os.getenv("MAIL_USER") or "no-reply@afit.local"
    msg = EmailMessage()
    msg["From"] = f"AFIT Property Portal <{sender}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    for filename, data in attachments:                     # PDF receipts
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=filename)

    host = os.getenv("MAIL_HOST")
    port = int(os.getenv("MAIL_PORT", 587))
    user = os.getenv("MAIL_USER")
    password = os.getenv("MAIL_PASSWORD")
    try:
        if os.getenv("MAIL_USE_SSL", "0") == "1":          # usually port 465
            server = smtplib.SMTP_SSL(host, port, timeout=10)
        else:                                               # usually port 587
            server = smtplib.SMTP(host, port, timeout=10)
            server.starttls()
        with server:
            if user:
                server.login(user, password or "")
            server.send_message(msg)
        return True
    except Exception as e:                                  # never crash a request over email
        print(f"❌ Email to {to} failed: {type(e).__name__}: {e}")
        return False


def _verify_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="afit-email-verify")


def make_verify_token(kind, account_id, email):
    return _verify_serializer().dumps({"k": kind, "id": account_id, "email": email})


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)   # naive UTC, matches DATETIME


def _code_hash(kind, account_id, code):
    msg = f"{kind}:{account_id}:{code}".encode()
    return hmac.new(app.secret_key.encode(), msg, hashlib.sha256).hexdigest()


def issue_verification(kind, account_id, full_name, email):
    """Create a fresh 6-digit code AND a link, email both.

    Returns (sent_ok, link, code). `code`/`link` are only for dev-mode display.
    Any older code for the account is discarded.
    """
    code = f"{secrets.randbelow(1_000_000):06d}"
    execute("DELETE FROM email_verifications WHERE kind = %s AND account_id = %s",
            (kind, account_id))
    execute(
        "INSERT INTO email_verifications (kind, account_id, code_hash, expires_at) "
        "VALUES (%s, %s, %s, %s)",
        (kind, account_id, _code_hash(kind, account_id, code),
         _utcnow() + timedelta(minutes=CODE_TTL_MINUTES)),
    )
    link = url_for("verify_email",
                   token=make_verify_token(kind, account_id, email), _external=True)
    body = (
        f"Hi {full_name},\n\n"
        f"Confirm your email for the AFIT Kaduna Property Portal. Use either option:\n\n"
        f"  1) Enter this code on the verification page:  {code}\n"
        f"     (valid for {CODE_TTL_MINUTES} minutes)\n\n"
        f"  2) Or click this link (valid for 24 hours):\n     {link}\n\n"
        f"If you didn't create an account, ignore this message.\n"
    )
    sent = send_email(email, f"Your AFIT Portal verification code: {code}", body)
    return sent, link, code


def mark_email_verified(kind, account_id):
    table = VERIFY_TABLES[kind]
    execute(f"UPDATE {table} SET email_verified = 1, verified_at = CURRENT_TIMESTAMP "
            f"WHERE id = %s", (account_id,))
    execute("DELETE FROM email_verifications WHERE kind = %s AND account_id = %s",
            (kind, account_id))


def flash_verification_sent(sent, link, code, email):
    """Shared flash for 'we just emailed you'. Dev mode reveals code+link on screen."""
    if sent:
        flash(f"We sent a code and a link to {email}.", "success")
    elif app.debug:
        flash(f"(Dev mode, no SMTP) Code: {code} · Link: {link}", "info")
    else:
        flash("We couldn't send the email right now. Try “Resend” in a minute.", "error")


def current_account():
    """(kind, row) for whoever is signed in, vendor first; (None, None) if nobody."""
    if g.get("vendor"):
        return "vendor", g.vendor
    if g.get("customer"):
        return "customer", g.customer
    return None, None


# ============================================================
# AUTH HELPERS
# ============================================================
def safe_next(nxt, default):
    """Only allow same-site relative redirects."""
    if nxt and nxt.startswith("/") and not nxt.startswith("//"):
        return nxt
    return default


def customer_login_required(view):
    """Redirect to customer login if no customer session."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("customer_id") or g.customer is None:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("customer_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


@app.before_request
def load_current_customer():
    """Attach logged-in customer + cart size to g for templates."""
    g.customer = None
    g.cart_count = 0
    cid = session.get("customer_id")
    if cid:
        g.customer = fetch_one(
            "SELECT id, full_name, email, phone, email_verified "
            "FROM customers WHERE id = %s AND is_active = 1",
            (cid,),
        )
        if g.customer is None:
            session.pop("customer_id", None)
        else:
            g.cart_count = fetch_one(
                "SELECT COUNT(*) AS c FROM cart_items WHERE customer_id = %s",
                (cid,),
            )["c"]
def login_required(view):
    """Redirect to login if no vendor session."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("vendor_id"):
            flash("Please log in to continue.", "error")
            return redirect(url_for("vendor_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    """Require a separately authenticated administrator session."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("admin_authenticated") or not session.get("admin_id"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def vendor_verified_required(view):
    """Use under @login_required: vendor must have a verified email (and NIN if required)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.vendor["email_verified"]:
            flash("Verify your email before listing a property.", "error")
            return redirect(url_for("verify_code"))
        if REQUIRE_NIN_TO_LIST and g.vendor["nin_status"] != "verified":
            flash("Complete ID verification (NIN) before listing a property.", "error")
            return redirect(url_for("vendor_verification"))
        if g.vendor["approval_status"] == "pending":
            flash("Your vendor account is waiting for admin approval. "
                  "You can list properties as soon as it is approved.", "info")
            return redirect(url_for("vendor_dashboard"))
        if g.vendor["approval_status"] == "rejected":
            reason = g.vendor["review_note"] or "No reason was given."
            flash(f"Your vendor application was not approved. Reason: {reason}", "error")
            return redirect(url_for("vendor_dashboard"))
        if not g.vendor["plan_active"]:
            flash("Choose a plan to start listing. Your properties are displayed while your plan is active.", "info")
            return redirect(url_for("vendor_plans"))
        return view(*args, **kwargs)
    return wrapped


# ------------------------------------------------------------
# ADMIN APPROVAL
# Vendors and listings start as 'pending'. Only an administrator can
# set them to 'approved'. The columns default to 'approved' so rows that
# already existed before this feature keep working untouched; every NEW
# vendor / listing is inserted explicitly as 'pending'.
# ------------------------------------------------------------
_approval_ready = False

# SQL fragment for anything shown publicly. Needs aliases p (properties)
# and v (vendors, LEFT JOINed on p.vendor_id).
VISIBLE_SQL = ("p.approval_status = 'approved' "
               "AND (p.vendor_id IS NULL OR (v.approval_status = 'approved' "
               "AND v.plan_expires_at > NOW()))")
# ORDER BY fragment: listings of vendors on a Plus plan come first ("lead" / ranking).
PRIORITY_SQL = "COALESCE(v.plan_key IN ('plus_monthly', 'plus_yearly'), 0) DESC"   # no % : safe with query params


def ensure_approval_columns():
    """Add approval_status / review_note / reviewed_at to vendors and properties if missing."""
    global _approval_ready
    if _approval_ready:
        return
    for table in ("vendors", "properties"):
        for col, ddl in (
            ("approval_status", "ENUM('pending','approved','rejected') NOT NULL DEFAULT 'approved'"),
            ("review_note", "VARCHAR(255) NULL"),
            ("reviewed_at", "TIMESTAMP NULL"),
        ):
            have = fetch_one(
                "SELECT COUNT(*) AS c FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
                (table, col))
            if not have["c"]:
                execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    for table, col, ddl in (
        ("vendors", "plan_key", "VARCHAR(30) NULL"),
        ("vendors", "plan_expires_at", "DATETIME NULL"),
        # where customers' online payments go (Paystack pays this account directly)
        ("vendors", "bank_name", "VARCHAR(80) NULL"),
        ("vendors", "bank_code", "VARCHAR(12) NULL"),
        ("vendors", "account_number", "VARCHAR(20) NULL"),
        ("vendors", "account_name", "VARCHAR(120) NULL"),
        ("vendors", "paystack_subaccount_code", "VARCHAR(40) NULL"),
        # a vendor marks their part of an order as completed -> counts toward earnings
        ("order_items", "completed_at", "DATETIME NULL"),
        # sign-up identity check (BVN + face). The selfie itself is never stored.
        ("vendors", "bvn_hash", "CHAR(64) NULL UNIQUE"),
        ("vendors", "bvn_last4", "CHAR(4) NULL"),
        ("vendors", "face_verified_at", "DATETIME NULL"),
    ):
        have = fetch_one(
            "SELECT COUNT(*) AS c FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s", (table, col))
        if not have["c"]:
            execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    execute("""
        CREATE TABLE IF NOT EXISTS vendor_subscriptions (
            id          INT AUTO_INCREMENT PRIMARY KEY,
            vendor_id   INT NOT NULL,
            plan_key    VARCHAR(30) NOT NULL,
            amount      BIGINT NOT NULL,
            method      ENUM('paystack','manual') NOT NULL DEFAULT 'paystack',
            reference   VARCHAR(40) NULL UNIQUE,
            status      ENUM('initiated','active','failed') NOT NULL DEFAULT 'initiated',
            starts_at   DATETIME NULL,
            ends_at     DATETIME NULL,
            paid_at     TIMESTAMP NULL,
            note        VARCHAR(255) NULL,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_sub_vendor (vendor_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    _approval_ready = True


@app.before_request
def load_current_vendor():
    """Attach logged-in vendor to g for templates."""
    g.vendor = None
    try:
        ensure_approval_columns()
    except Exception as e:                      # DB down: the page itself will report it
        print(f"⚠️  Approval columns not ready: {type(e).__name__}: {e}")
    vid = session.get("vendor_id")
    if vid:
        g.vendor = fetch_one(
            "SELECT id, full_name, email, phone, vendor_type, property_scope, "
            "email_verified, nin_status, nin_last4, nin_attempts, "
            "approval_status, review_note, plan_key, plan_expires_at, paystack_subaccount_code, "
            "(plan_expires_at IS NOT NULL AND plan_expires_at > NOW()) AS plan_active "
            "FROM vendors WHERE id = %s AND is_active = 1",
            (vid,),
        )
        if g.vendor is None:
            session.clear()  # stale session — vendor deleted/deactivated


# ============================================================
# PUBLIC ROUTES
# ============================================================
@app.route("/")
def index():
    """Home page: search + filter + featured + stat bar."""
    q = request.args.get("q", "").strip()
    listing = request.args.get("type", "").strip()  # sale | rent | ""

    sql = """
        SELECT p.*, v.full_name AS vendor_name, v.phone AS vendor_phone,
               v.nin_status AS vendor_nin_status
        FROM properties p
        LEFT JOIN vendors v ON v.id = p.vendor_id
        WHERE 1=1 AND """ + VISIBLE_SQL + """
    """
    params = []

    if q:
        sql += " AND (p.title LIKE %s OR p.location LIKE %s)"
        like = f"%{q}%"
        params.extend([like, like])
    if listing in ("sale", "rent"):
        sql += " AND p.listing_type = %s"
        params.append(listing)

    sql += " ORDER BY " + PRIORITY_SQL + ", p.created_at DESC"
    properties = fetch_all(sql, params)

    hero = fetch_all("""
        SELECT p.*, v.full_name AS vendor_name
        FROM properties p
        LEFT JOIN vendors v ON v.id = p.vendor_id
        WHERE """ + VISIBLE_SQL + """
        ORDER BY p.created_at DESC LIMIT 4
    """)

    _vis_from = ("FROM properties p LEFT JOIN vendors v ON v.id = p.vendor_id "
                 "WHERE " + VISIBLE_SQL)
    sellers_count = fetch_one(
        "SELECT COUNT(DISTINCT p.seller_name) AS c " + _vis_from
    )["c"]
    total_count = fetch_one("SELECT COUNT(*) AS c " + _vis_from)["c"]

    stats = {"sellers": sellers_count, "total": total_count}

    return render_template(
        "index.html",
        properties=properties,
        hero=hero,
        stats=stats,
        q=q,
        active_type=listing,
    )


@app.route("/property/<int:property_id>")
def property_detail(property_id):
    """Full property view with real vendor contact info."""
    prop = fetch_one("""
        SELECT p.*, v.full_name AS vendor_name, v.phone AS vendor_phone,
               v.email AS vendor_email, v.vendor_type, v.whatsapp AS vendor_whatsapp,
               v.email_verified AS vendor_email_verified,
               v.nin_status AS vendor_nin_status,
               v.approval_status AS vendor_approval_status
        FROM properties p
        LEFT JOIN vendors v ON v.id = p.vendor_id
        WHERE p.id = %s
    """, (property_id,))

    if not prop:
        abort(404)

    # Unapproved listings are visible only to their owner and to the admin.
    publicly_visible = (prop["approval_status"] == "approved" and
                        (prop["vendor_id"] is None or prop["vendor_approval_status"] == "approved"))
    is_owner = bool(g.vendor and prop["vendor_id"] == g.vendor["id"])
    is_admin = bool(session.get("admin_authenticated"))
    if not publicly_visible and not (is_owner or is_admin):
        abort(404)

    related = fetch_all("""
        SELECT p.*, v.full_name AS vendor_name
        FROM properties p
        LEFT JOIN vendors v ON v.id = p.vendor_id
        WHERE p.listing_type = %s AND p.id != %s AND """ + VISIBLE_SQL + """
        ORDER BY p.created_at DESC LIMIT 3
    """, (prop["listing_type"], property_id))

    in_cart = bool(g.customer and fetch_one(
        "SELECT id FROM cart_items WHERE customer_id = %s AND property_id = %s",
        (g.customer["id"], property_id),
    ))

    media = _property_media(property_id)

    return render_template("property_detail.html", property=prop,
                           related=related, in_cart=in_cart, media=media,
                           preview_hidden=not publicly_visible)


# ============================================================
# VENDOR AUTH
# ============================================================
@app.route("/become-vendor", methods=["GET", "POST"])
def become_vendor():
    """Register a vendor account with password."""
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email     = request.form.get("email", "").strip().lower()
        phone     = request.form.get("phone", "").strip()
        password  = request.form.get("password", "")
        vtype     = request.form.get("vendor_type", "landlord")
        scope     = request.form.get("property_scope", "").strip()

        nin    = re.sub(r"[\s-]", "", request.form.get("nin", ""))
        bvn    = re.sub(r"[\s-]", "", request.form.get("bvn", ""))
        selfie = request.form.get("selfie", "").split(",", 1)[-1]

        errors = []
        if not full_name or not email or not phone:
            errors.append("Name, email and phone are required.")
        if len(password) < 8:
            errors.append("Password must be at least 8 characters.")
        if vtype not in ("landlord", "agent", "student", "staff"):
            vtype = "landlord"

        if len(_name_tokens(full_name)) < 2:
            errors.append("Enter your first and last name as they appear on your NIN.")
        if not re.fullmatch(r"\d{11}", nin) or not re.fullmatch(r"\d{11}", bvn):
            errors.append("NIN and BVN must each be 11 digits.")
        if not selfie.startswith("/9j/") or len(selfie) > 400_000:
            errors.append("Take a photo of your face to continue.")
        if request.form.get("consent") != "yes":
            errors.append("Please tick the consent box to continue.")

        if not errors:
            # Free checks first, so we don't pay for a lookup we'd reject anyway.
            nin_hash, bvn_hash = _nin_hash(nin), _nin_hash("bvn:" + bvn)
            if fetch_one("SELECT id FROM vendors WHERE email = %s", (email,)):
                flash("That email is already registered. Try logging in instead.", "error")
                return redirect(url_for("vendor_login"))
            if fetch_one("SELECT id FROM vendors WHERE nin_hash = %s OR bvn_hash = %s",
                         (nin_hash, bvn_hash)):
                errors.append("That NIN or BVN is already linked to another vendor account.")
            elif too_many("signup"):
                errors.append("Too many verification attempts. Try again in an hour.")
            else:
                try:
                    problem = verify_identity(full_name, nin, bvn, selfie)
                except NinError as e:
                    problem = str(e)
                if problem:
                    errors.append(problem)

        if errors:
            for e in errors:
                flash(e, "error")
            # Re-render so the form keeps what they typed.
            return _vendor_signup_page(), 400

        try:
            new_id = execute("""
                INSERT INTO vendors
                    (full_name, email, phone, password_hash, vendor_type, property_scope,
                     approval_status, nin_status, nin_hash, nin_last4, nin_verified_at,
                     bvn_hash, bvn_last4, face_verified_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'pending', 'verified', %s, %s, CURRENT_TIMESTAMP,
                        %s, %s, CURRENT_TIMESTAMP)
            """, (
                full_name, email, phone,
                generate_password_hash(password),
                vtype, scope,
                nin_hash, nin[-4:], bvn_hash, bvn[-4:],
            ))
        except Error as e:
            if "Duplicate entry" in str(e):
                flash("Those details are already registered. Try logging in instead.", "error")
                return redirect(url_for("vendor_login"))
            flash(f"Database error: {e}", "error")
            return redirect(url_for("become_vendor"))

        sent, link, code = issue_verification("vendor", new_id, full_name, email)

        session.clear()
        session["vendor_id"] = new_id
        session["last_verify_sent"] = int(time.time())
        flash(f"Welcome, {full_name}! Your vendor account has been created and is waiting "
              f"for admin approval. Verify your email while you wait.", "success")
        flash_verification_sent(sent, link, code, email)
        return redirect(url_for("verify_code"))

    return _vendor_signup_page()


def _vendor_signup_page():
    row = fetch_one("SELECT COUNT(*) AS c FROM vendors")
    vendor_count = row["c"] if row else 0
    return render_template("become_vendor.html", vendor_count=vendor_count,
                           monthly_fee=os.getenv("MONTHLY_LISTING_FEE", "").strip())


@app.route("/login", methods=["GET", "POST"])
def vendor_login():
    """Vendor login."""
    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        vendor = fetch_one(
            "SELECT id, full_name, password_hash FROM vendors "
            "WHERE email = %s AND is_active = 1",
            (email,),
        )
        if not vendor or not vendor["password_hash"] or \
           not check_password_hash(vendor["password_hash"], password):
            flash("Invalid email or password.", "error")
            return redirect(url_for("vendor_login"))

        session.clear()
        session["vendor_id"] = vendor["id"]
        flash(f"Welcome back, {vendor['full_name']}!", "success")

        nxt = request.args.get("next", "")
        if nxt.startswith("/") and not nxt.startswith("//"):
            return redirect(nxt)
        return redirect(url_for("vendor_dashboard"))

    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def vendor_logout():
    session.clear()
    flash("You've been logged out.", "success")
    return redirect(url_for("index"))


@app.context_processor
def inject_plans():
    return {"PLANS": PLANS}


# ============================================================
# ADMIN ACCOUNT SETUP + DASHBOARD
# The first administrator creates the account at /admin/setup.
# Once an admin exists, public setup is permanently closed.
# ============================================================
def ensure_admin_table():
    """Create the administrator table if it does not already exist."""
    execute("""
        CREATE TABLE IF NOT EXISTS admins (
            id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            full_name VARCHAR(120) NOT NULL,
            email VARCHAR(255) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            is_active TINYINT(1) NOT NULL DEFAULT 1,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)


def admin_count():
    ensure_admin_table()
    row = fetch_one("SELECT COUNT(*) AS total FROM admins")
    return int(row["total"] if row else 0)


@app.route("/admin/setup", methods=["GET", "POST"])
def admin_setup():
    """One-time first administrator registration."""
    if admin_count() > 0:
        flash("Administrator setup is already complete. Please sign in.", "info")
        return redirect(url_for("admin_login"))

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not full_name or not EMAIL_RE.match(email):
            flash("Enter your full name and a valid email address.", "error")
        elif len(password) < 12:
            flash("Use a password with at least 12 characters.", "error")
        elif password != confirm_password:
            flash("The passwords do not match.", "error")
        else:
            try:
                admin_id = execute(
                    "INSERT INTO admins (full_name, email, password_hash) "
                    "VALUES (%s, %s, %s)",
                    (full_name, email, generate_password_hash(password)),
                )
                session.clear()
                session["admin_id"] = admin_id
                session["admin_authenticated"] = True
                session["admin_email"] = email
                session["admin_name"] = full_name
                flash("Your administrator account has been created.", "success")
                return redirect(url_for("admin_dashboard"))
            except Error:
                # Also prevents two simultaneous first-time setup requests.
                flash("An administrator account was created already. Please sign in.", "error")
                return redirect(url_for("admin_login"))

    return render_template("admin_setup.html")


@app.route("/admin", methods=["GET", "POST"])
def admin_login():
    ensure_admin_table()
    if session.get("admin_authenticated"):
        return redirect(url_for("admin_dashboard"))

    if admin_count() == 0:
        return redirect(url_for("admin_setup"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        admin = fetch_one(
            "SELECT id, full_name, email, password_hash FROM admins "
            "WHERE email = %s AND is_active = 1",
            (email,),
        )
        if admin and check_password_hash(admin["password_hash"], password):
            session.clear()
            session["admin_id"] = admin["id"]
            session["admin_authenticated"] = True
            session["admin_email"] = admin["email"]
            session["admin_name"] = admin["full_name"]
            return redirect(safe_next(request.args.get("next"), url_for("admin_dashboard")))

        flash("Invalid email or password.", "error")

    return render_template("admin_login.html")


@app.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    stats = {
        "vendors": fetch_one("SELECT COUNT(*) AS total FROM vendors")["total"],
        "active_vendors": fetch_one("SELECT COUNT(*) AS total FROM vendors WHERE is_active = 1")["total"],
        "customers": fetch_one("SELECT COUNT(*) AS total FROM customers")["total"],
        "properties": fetch_one("SELECT COUNT(*) AS total FROM properties")["total"],
        "orders": fetch_one("SELECT COUNT(*) AS total FROM orders")["total"],
        "pending_vendors": fetch_one("SELECT COUNT(*) AS total FROM vendors WHERE approval_status = 'pending'")["total"],
        "pending_properties": fetch_one("SELECT COUNT(*) AS total FROM properties WHERE approval_status = 'pending'")["total"],
        "revenue": fetch_one("SELECT COALESCE(SUM(total), 0) AS total FROM orders WHERE payment_status = 'paid'")["total"],
    }
    vendors = fetch_all("""
        SELECT v.id, v.full_name, v.email, v.phone, v.vendor_type,
               v.email_verified, v.nin_status, v.is_active, v.created_at,
               v.approval_status, COUNT(p.id) AS listing_count
        FROM vendors v LEFT JOIN properties p ON p.vendor_id = v.id
        GROUP BY v.id
        ORDER BY (v.approval_status = 'pending') DESC, v.created_at DESC LIMIT 100
    """)
    listings = fetch_all("""
        SELECT p.id, p.title, p.location, p.price, p.listing_type, p.image_url,
               p.created_at, p.approval_status,
               v.full_name AS vendor_name, v.email AS vendor_email
        FROM properties p LEFT JOIN vendors v ON v.id = p.vendor_id
        ORDER BY (p.approval_status = 'pending') DESC, p.created_at DESC LIMIT 100
    """)
    orders = fetch_all("""
        SELECT o.id, o.reference, o.total, o.status, o.payment_status,
               o.payment_method, o.created_at, o.contact_phone,
               c.full_name AS customer_name
        FROM orders o LEFT JOIN customers c ON c.id = o.customer_id
        ORDER BY o.created_at DESC LIMIT 50
    """)
    pending_vendor_rows = [v for v in vendors if v["approval_status"] == "pending"]
    pending_listing_rows = [p for p in listings if p["approval_status"] == "pending"]
    return render_template("admin_dashboard.html", stats=stats,
                           pending_vendor_rows=pending_vendor_rows,
                           pending_listing_rows=pending_listing_rows,
                           vendors=vendors, listings=listings, orders=orders)


@app.route("/admin/vendor/<int:vendor_id>/toggle", methods=["POST"])
@admin_required
def admin_toggle_vendor(vendor_id):
    vendor = fetch_one("SELECT id, is_active FROM vendors WHERE id = %s", (vendor_id,))
    if not vendor:
        abort(404)
    new_status = 0 if vendor["is_active"] else 1
    execute("UPDATE vendors SET is_active = %s WHERE id = %s", (new_status, vendor_id))
    flash("Vendor account " + ("activated." if new_status else "deactivated."), "success")
    return redirect(url_for("admin_dashboard") + "#vendors")


@app.route("/admin/property/<int:property_id>/delete", methods=["POST"])
@admin_required
def admin_delete_property(property_id):
    prop = fetch_one("SELECT image_url FROM properties WHERE id = %s", (property_id,))
    if not prop:
        abort(404)
    gallery = _property_media(property_id)
    execute("DELETE FROM properties WHERE id = %s", (property_id,))
    _delete_upload(prop["image_url"])
    for item in gallery:
        _delete_upload(item["file_url"])
    flash("Listing removed.", "success")
    return redirect(url_for("admin_dashboard") + "#listings")


MONTHLY_FEE_NOTICE = ("\n\nTo keep your properties on display, a monthly listing fee is payable to the "
                      "school once your account is approved. The admin will tell you how to pay.")


def _notify_vendor_decision(email, name, what, approved, note):
    """Tell the vendor the outcome. Never lets an email problem break the admin's click."""
    try:
        subject = f"Your {what} was {'approved' if approved else 'not approved'} · AFIT Property Portal"
        body = (f"Hello {name},\n\n"
                + (f"Good news: your {what} has been approved."
                   + (MONTHLY_FEE_NOTICE if what == "vendor account" else "")
                   if approved else f"Your {what} was not approved.")
                + (f"\n\nNote from the admin: {note}" if note else "")
                + "\n\nSign in to your dashboard to continue.\n\n— AFIT Property Portal")
        send_email(email, subject, body)
    except Exception as e:
        print(f"⚠️  Could not email vendor: {type(e).__name__}: {e}")


@app.route("/admin/vendor/<int:vendor_id>")
@admin_required
def admin_vendor_detail(vendor_id):
    """Everything the portal knows about one vendor, plus approve / reject."""
    vendor = fetch_one("SELECT * FROM vendors WHERE id = %s", (vendor_id,))
    if not vendor:
        abort(404)
    vendor.pop("password_hash", None)           # never shown, not even to the admin
    vendor.pop("nin_hash", None)
    listings = fetch_all("""
        SELECT id, title, location, price, listing_type, image_url,
               approval_status, created_at
        FROM properties WHERE vendor_id = %s ORDER BY created_at DESC
    """, (vendor_id,))
    money = fetch_one("""
        SELECT COUNT(*) AS sales, COALESCE(SUM(price), 0) AS total
        FROM order_items WHERE vendor_id = %s AND completed_at IS NOT NULL
    """, (vendor_id,))
    plan_active = bool(vendor.get("plan_expires_at") and vendor["plan_expires_at"] > datetime.now())
    subs = fetch_all("SELECT plan_key, amount, method, status, starts_at, ends_at, note "
                     "FROM vendor_subscriptions WHERE vendor_id = %s AND status = 'active' "
                     "ORDER BY id DESC LIMIT 10", (vendor_id,))
    return render_template("admin_vendor_detail.html", v=vendor, listings=listings,
                           money=money, plan_active=plan_active, subs=subs)


@app.route("/admin/vendor/<int:vendor_id>/review/<action>", methods=["POST"])
@admin_required
def admin_review_vendor(vendor_id, action):
    if action not in ("approve", "reject"):
        abort(404)
    vendor = fetch_one("SELECT id, full_name, email FROM vendors WHERE id = %s", (vendor_id,))
    if not vendor:
        abort(404)
    note = request.form.get("review_note", "").strip()[:255] or None
    if action == "reject" and not note:
        flash("Please give a reason so the vendor knows why they were rejected.", "error")
        return redirect(url_for("admin_vendor_detail", vendor_id=vendor_id))
    status = "approved" if action == "approve" else "rejected"
    execute("UPDATE vendors SET approval_status = %s, review_note = %s, "
            "reviewed_at = CURRENT_TIMESTAMP WHERE id = %s", (status, note, vendor_id))
    _notify_vendor_decision(vendor["email"], vendor["full_name"], "vendor account",
                            status == "approved", note)
    flash(f"{vendor['full_name']} has been {status}.", "success")
    return redirect(safe_next(request.form.get("next", ""),
                              url_for("admin_vendor_detail", vendor_id=vendor_id)))


@app.route("/admin/property/<int:property_id>")
@admin_required
def admin_property_detail(property_id):
    """Full view of one listing (even if hidden from the public), plus approve / reject."""
    prop = fetch_one("""
        SELECT p.*, v.full_name AS vendor_name, v.email AS vendor_email,
               v.phone AS vendor_phone, v.whatsapp AS vendor_whatsapp,
               v.vendor_type, v.email_verified AS vendor_email_verified,
               v.nin_status AS vendor_nin_status,
               v.approval_status AS vendor_approval_status
        FROM properties p LEFT JOIN vendors v ON v.id = p.vendor_id
        WHERE p.id = %s
    """, (property_id,))
    if not prop:
        abort(404)
    return render_template("admin_property_detail.html", p=prop,
                           media=_property_media(property_id))


@app.route("/admin/property/<int:property_id>/review/<action>", methods=["POST"])
@admin_required
def admin_review_property(property_id, action):
    if action not in ("approve", "reject"):
        abort(404)
    prop = fetch_one("""
        SELECT p.id, p.title, v.full_name AS vendor_name, v.email AS vendor_email
        FROM properties p LEFT JOIN vendors v ON v.id = p.vendor_id WHERE p.id = %s
    """, (property_id,))
    if not prop:
        abort(404)
    note = request.form.get("review_note", "").strip()[:255] or None
    if action == "reject" and not note:
        flash("Please give a reason so the vendor can fix the listing.", "error")
        return redirect(url_for("admin_property_detail", property_id=property_id))
    status = "approved" if action == "approve" else "rejected"
    execute("UPDATE properties SET approval_status = %s, review_note = %s, "
            "reviewed_at = CURRENT_TIMESTAMP WHERE id = %s", (status, note, property_id))
    if prop["vendor_email"]:
        _notify_vendor_decision(prop["vendor_email"], prop["vendor_name"],
                                f"listing \u201c{prop['title']}\u201d", status == "approved", note)
    flash(f"Listing \u201c{prop['title']}\u201d has been {status}.", "success")
    return redirect(safe_next(request.form.get("next", ""),
                              url_for("admin_property_detail", property_id=property_id)))


@app.route("/admin/logout", methods=["POST"])
@admin_required
def admin_logout():
    session.clear()
    flash("Administrator signed out.", "success")
    return redirect(url_for("admin_login"))


# ============================================================
# VENDOR DASHBOARD + PROPERTY CRUD
# ============================================================
@app.route("/dashboard")
@login_required
def vendor_dashboard():
    """Vendor's own listings with edit/delete."""
    properties = fetch_all("""
        SELECT * FROM properties
        WHERE vendor_id = %s
        ORDER BY created_at DESC
    """, (g.vendor["id"],))

    return render_template(
        "dashboard.html",
        properties=properties,
        vendor=g.vendor,
    )


@app.route("/add", methods=["GET", "POST"])
@login_required
@vendor_verified_required
def add_property():
    """Create a listing — bound to the logged-in vendor."""
    DEFAULT_IMG = "https://images.unsplash.com/photo-1560518883-ce09059eeffa?w=600&auto=format&fit=crop&q=60"
    plan = PLANS.get(g.vendor["plan_key"])
    used = fetch_one("SELECT COUNT(*) AS c FROM properties WHERE vendor_id = %s "
                     "AND approval_status != 'rejected'", (g.vendor["id"],))["c"]
    if plan and used >= plan["max_listings"]:
        flash(f"Your {plan['name']} plan allows up to {plan['max_listings']} listings and you have "
              f"{used}. Upgrade your plan to add more.", "error")
        return redirect(url_for("vendor_plans"))
    if request.method == "POST":
        title        = request.form.get("title", "").strip()
        location     = request.form.get("location", "").strip()
        listing_type = request.form.get("listing_type", "sale")
        price_raw    = request.form.get("price", "").strip()
        image_url    = request.form.get("image_url", "").strip()
        cover_file   = request.files.get("cover_file")
        gallery      = [f for f in request.files.getlist("gallery") if f and f.filename]

        if not title or not location or not price_raw.isdigit():
            flash("Title, location and a numeric price are required.", "error")
            return redirect(url_for("add_property"))
        if listing_type not in ("sale", "rent"):
            listing_type = "sale"

        # Cover photo: a file from the device wins over a pasted link.
        if cover_file and cover_file.filename:
            try:
                image_url, _ = _save_upload(cover_file, IMAGE_EXTS, MAX_IMAGE_BYTES)
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for("add_property"))
        image_url = image_url or DEFAULT_IMG

        try:
            new_id = execute("""
                INSERT INTO properties
                    (vendor_id, title, location, price, listing_type,
                     bedrooms, bathrooms, sqft, image_url, seller_name, approval_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
            """, (
                g.vendor["id"],
                title,
                location,
                int(price_raw),
                listing_type,
                int(request.form.get("bedrooms") or 1),
                int(request.form.get("bathrooms") or 1),
                int(request.form.get("sqft") or 0),
                image_url,
                g.vendor["full_name"],
            ))
        except Error as e:
            _delete_upload(image_url)
            flash(f"Database error: {e}", "error")
            return redirect(url_for("add_property"))

        try:
            saved, problems = _save_gallery(new_id, gallery)
        except Error as e:
            saved, problems = 0, [f"Gallery could not be saved: {e}"]
        flash("Property submitted! It will appear on the site once an admin approves it.", "success")
        for msg in problems:
            flash(msg, "error")
        return redirect(url_for("vendor_dashboard"))

    return render_template("add_property.html", vendor=g.vendor)


@app.route("/property/<int:property_id>/edit", methods=["GET", "POST"])
@login_required
def edit_property(property_id):
    """Edit — must own the property."""
    prop = fetch_one(
        "SELECT * FROM properties WHERE id = %s AND vendor_id = %s",
        (property_id, g.vendor["id"]),
    )
    if not prop:
        abort(404)

    if request.method == "POST":
        title        = request.form.get("title", "").strip()
        location     = request.form.get("location", "").strip()
        listing_type = request.form.get("listing_type", "sale")
        price_raw    = request.form.get("price", "").strip()
        image_url    = request.form.get("image_url", "").strip() or prop["image_url"]
        cover_file   = request.files.get("cover_file")
        gallery      = [f for f in request.files.getlist("gallery") if f and f.filename]

        if not title or not location or not price_raw.isdigit():
            flash("Title, location and a numeric price are required.", "error")
            return redirect(url_for("edit_property", property_id=property_id))
        if listing_type not in ("sale", "rent"):
            listing_type = "sale"

        if cover_file and cover_file.filename:
            try:
                image_url, _ = _save_upload(cover_file, IMAGE_EXTS, MAX_IMAGE_BYTES)
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for("edit_property", property_id=property_id))

        try:
            execute("""
                UPDATE properties
                SET title=%s, location=%s, price=%s, listing_type=%s,
                    bedrooms=%s, bathrooms=%s, sqft=%s, image_url=%s,
                    approval_status='pending', review_note=NULL, reviewed_at=NULL
                WHERE id=%s AND vendor_id=%s
            """, (
                title, location, int(price_raw), listing_type,
                int(request.form.get("bedrooms") or 1),
                int(request.form.get("bathrooms") or 1),
                int(request.form.get("sqft") or 0),
                image_url,
                property_id, g.vendor["id"],
            ))
        except Error as e:
            if image_url != prop["image_url"]:
                _delete_upload(image_url)
            flash(f"Database error: {e}", "error")
            return redirect(url_for("edit_property", property_id=property_id))

        # Old cover file is no longer used -> clean it up.
        if image_url != prop["image_url"]:
            _delete_upload(prop["image_url"])

        problems = []
        try:
            # Remove gallery items the vendor ticked.
            for mid in request.form.getlist("remove_media"):
                if not mid.isdigit():
                    continue
                row = fetch_one(
                    "SELECT file_url FROM property_media WHERE id = %s AND property_id = %s",
                    (int(mid), property_id))
                if row:
                    execute("DELETE FROM property_media WHERE id = %s", (int(mid),))
                    _delete_upload(row["file_url"])
            existing = len(_property_media(property_id))
            _, problems = _save_gallery(property_id, gallery, existing_count=existing)
        except Error as e:
            problems = [f"Gallery could not be updated: {e}"]

        flash("Listing updated and sent back to the admin for re-approval. "
              "It stays hidden from the public until approved.", "success")
        for msg in problems:
            flash(msg, "error")
        return redirect(url_for("vendor_dashboard"))

    return render_template("edit_property.html", property=prop, vendor=g.vendor,
                           media=_property_media(property_id))


@app.route("/property/<int:property_id>/delete", methods=["POST"])
@login_required
def delete_property(property_id):
    """Delete — must own it."""
    try:
        owned = fetch_one(
            "SELECT image_url FROM properties WHERE id = %s AND vendor_id = %s",
            (property_id, g.vendor["id"]),
        )
        files = [m["file_url"] for m in _property_media(property_id)] if owned else []
        execute(
            "DELETE FROM properties WHERE id = %s AND vendor_id = %s",
            (property_id, g.vendor["id"]),
        )
        if owned:
            _delete_upload(owned["image_url"])
            for u in files:
                _delete_upload(u)
        flash("Listing deleted.", "success")
    except Error as e:
        flash(f"Database error: {e}", "error")
    return redirect(url_for("vendor_dashboard"))


# ============================================================
# VENDOR VERIFICATION: EMAIL STATUS + NIN
# ============================================================
class NinError(Exception):
    """Raised with a vendor-safe message when a lookup can't be completed."""


_TITLES = {"alhaji", "alhaja", "hajia", "mr", "mrs", "ms", "miss", "dr", "engr",
           "chief", "prof", "mallam", "malam", "barr", "sir"}


def _name_tokens(text):
    return [t for t in re.findall(r"[a-z]+", (text or "").lower()) if t not in _TITLES]


def names_match(typed, record_parts):
    """Every word the vendor typed must appear in the NIN record (any order).

    Needs at least two words so a single common first name can't pass alone.
    """
    typed_t = set(_name_tokens(typed))
    record_t = set(_name_tokens(" ".join(p for p in record_parts if p)))
    return len(typed_t) >= 2 and typed_t <= record_t


def nin_provider():
    return os.getenv("NIN_PROVIDER", "").strip().lower()    # "", "dojah" or "mock"


def nin_lookup(nin, typed_name):
    """Return [first, middle, last] from the NIN record, or None if the NIN isn't found.

    Raises NinError if the check can't be done (provider off / down / misconfigured).
    The NIN is sent to the provider and then discarded: only a keyed hash and the
    last 4 digits are ever stored.
    """
    provider = nin_provider()

    if provider == "mock":
        # Dev only. Ends in 0000 -> "not found"; ends in 1111 -> a different person;
        # anything else -> the record matches whatever name was typed.
        if nin.endswith("0000"):
            return None
        if nin.endswith("1111"):
            return ["Someone", "", "Else"]
        return typed_name.split()

    if provider == "dojah":
        secret, app_id = os.getenv("DOJAH_SECRET_KEY"), os.getenv("DOJAH_APP_ID")
        if not secret or not app_id:
            raise NinError("ID verification isn't configured yet. Please contact support.")
        req = urllib.request.Request(
            "https://api.dojah.io/api/v1/kyc/nin?" + urllib.parse.urlencode({"nin": nin}),
            headers={"Authorization": secret, "AppId": app_id, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                entity = (json.loads(resp.read().decode("utf-8")) or {}).get("entity") or {}
        except urllib.error.HTTPError as e:
            if e.code in (400, 404, 422):
                return None                          # NIN not found / invalid
            print(f"❌ Dojah NIN lookup HTTP {e.code}")  # 401/403 = bad keys, 5xx = provider down
            raise NinError("The ID verification service is unavailable right now. "
                           "Please try again later.")
        except Exception as e:
            print(f"❌ Dojah NIN lookup failed: {type(e).__name__}")
            raise NinError("The ID verification service is unavailable right now. "
                           "Please try again later.")
        if not entity.get("first_name") and not entity.get("last_name"):
            return None
        return [entity.get("first_name"), entity.get("middle_name"), entity.get("last_name")]

    raise NinError("ID verification isn't available yet.")


def _nin_hash(nin):
    return hmac.new(app.secret_key.encode(), f"nin:{nin}".encode(), hashlib.sha256).hexdigest()


@app.route("/dashboard/verification")
@login_required
def vendor_verification():
    """Checklist: email + ID (NIN)."""
    return render_template(
        "vendor_verification.html",
        vendor=g.vendor,
        nin_enabled=bool(nin_provider()),
        nin_max=NIN_MAX_ATTEMPTS,
        require_nin=REQUIRE_NIN_TO_LIST,
    )


@app.route("/dashboard/verification/nin", methods=["POST"])
@login_required
def vendor_verify_nin():
    v = g.vendor
    back = redirect(url_for("vendor_verification"))

    if not v["email_verified"]:
        flash("Verify your email first.", "error")
        return redirect(url_for("verify_code"))
    if v["nin_status"] == "verified":
        flash("Your ID is already verified.", "success")
        return back
    if not nin_provider():
        flash("ID verification isn't available yet.", "error")
        return back
    if v["nin_attempts"] >= NIN_MAX_ATTEMPTS:
        flash("You've used all your ID verification attempts. Please contact support.", "error")
        return back

    nin = re.sub(r"\s|-", "", request.form.get("nin", ""))
    typed_name = request.form.get("name_on_nin", "").strip()
    if not re.fullmatch(r"\d{11}", nin):
        flash("A NIN is exactly 11 digits.", "error")
        return back
    if len(_name_tokens(typed_name)) < 2:
        flash("Enter your name exactly as it appears on your NIN (at least two names).", "error")
        return back
    if request.form.get("consent") != "yes":
        flash("Please tick the consent box to continue.", "error")
        return back

    nin_hash = _nin_hash(nin)
    taken = fetch_one("SELECT id FROM vendors WHERE nin_hash = %s AND id != %s",
                      (nin_hash, v["id"]))
    if taken:
        flash("That NIN is already linked to another vendor account.", "error")
        return back

    try:
        record = nin_lookup(nin, typed_name)
    except NinError as e:
        flash(str(e), "error")                     # not the vendor's fault: no attempt used
        return back

    if record is None or not names_match(typed_name, record):
        execute("UPDATE vendors SET nin_status = 'failed', nin_attempts = nin_attempts + 1 "
                "WHERE id = %s", (v["id"],))
        flash("We couldn't match that NIN to that name. Check both and try again.", "error")
        return back

    try:
        execute("""
            UPDATE vendors
            SET nin_status = 'verified', nin_hash = %s, nin_last4 = %s,
                nin_attempts = nin_attempts + 1, nin_verified_at = CURRENT_TIMESTAMP
            WHERE id = %s
        """, (nin_hash, nin[-4:], v["id"]))
    except Error as e:
        if "Duplicate entry" in str(e) or "UNIQUE" in str(e):
            flash("That NIN is already linked to another vendor account.", "error")
            return back
        raise
    flash("ID verified. Your listings now show the Verified badge.", "success")
    return back


# ============================================================
# SIGN-UP IDENTITY CHECK  (NIN + face, BVN)
# ============================================================
FACE_MIN_CONFIDENCE = 90
_hits = {}          # in memory: resets on restart, counted per server process


def too_many(bucket, limit=5, window=3600):
    """True if this visitor has used up `limit` tries of `bucket` within `window` seconds."""
    now = time.time()
    key = (bucket, request.remote_addr)
    recent = [t for t in _hits.get(key, []) if now - t < window]
    limited = len(recent) >= limit
    if not limited:
        recent.append(now)
    _hits[key] = recent
    return limited


def _dojah(path, payload=None, query=None):
    """Call Dojah. Returns the record, or None if the number/photo was rejected."""
    secret, app_id = os.getenv("DOJAH_SECRET_KEY"), os.getenv("DOJAH_APP_ID")
    if not secret or not app_id:
        raise NinError("ID verification isn't configured yet. Please contact support.")
    url = "https://api.dojah.io/api/v1/kyc/" + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = {"Authorization": secret, "AppId": app_id, "Accept": "application/json"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers),
                                    timeout=30) as resp:
            return (json.loads(resp.read().decode("utf-8")) or {}).get("entity") or None
    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 422):
            return None
        print(f"❌ Dojah {path} HTTP {e.code}")
    except Exception as e:
        print(f"❌ Dojah {path} failed: {type(e).__name__}")
    raise NinError("The ID verification service is unavailable right now. Please try again later.")


def _record_names(entity):
    return [entity.get(k) for k in ("first_name", "firstname", "middle_name",
                                    "middlename", "last_name", "lastname", "surname")]


def verify_identity(full_name, nin, bvn, selfie):
    """Return an error message, or None if NIN + face + BVN all pass."""
    provider = nin_provider()

    if provider == "mock" and app.debug:
        # Testing only. NIN ending 1111 = face doesn't match; BVN ending 0000 = not found.
        if nin.endswith("1111"):
            return "Your face doesn't match the photo on that NIN."
        if bvn.endswith("0000"):
            return "We couldn't match that BVN to your name."
        return None

    if provider != "dojah":
        raise NinError("Sign-up verification isn't switched on yet. Please contact support.")

    person = _dojah("nin/verify", payload={"nin": nin, "selfie_image": selfie})
    if not person:
        return "We couldn't check that NIN. Check the number and retake your photo."
    face = person.get("selfie_verification") or {}
    if face.get("match") is not True or float(face.get("confidence_value") or 0) < FACE_MIN_CONFIDENCE:
        return "Your face doesn't match the photo on that NIN. Retake it in good light."
    if not names_match(full_name, _record_names(person)):
        return "Your full name doesn't match the name on that NIN."

    record = _dojah("bvn/full", query={"bvn": bvn})
    if not record or not names_match(full_name, _record_names(record)):
        return "We couldn't match that BVN to your name."
    return None


# ============================================================
# FORGOT PASSWORD  (vendors and customers)
# ============================================================
RESET_MAX_AGE = 60 * 30      # 30 minutes


def _reset_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="afit-password-reset")


def _password_stamp(password_hash):
    """Changes when the password changes, so each reset link works only once."""
    return hmac.new(app.secret_key.encode(), (password_hash or "").encode(),
                    hashlib.sha256).hexdigest()[:20]


@app.route("/forgot-password/<kind>", methods=["GET", "POST"])
def forgot_password(kind):
    if kind not in VERIFY_TABLES:
        abort(404)
    login = "vendor_login" if kind == "vendor" else "customer_login"
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if too_many("reset"):
            flash("Too many requests. Try again in an hour.", "error")
            return redirect(url_for("forgot_password", kind=kind))
        acct = fetch_one(f"SELECT id, full_name, password_hash FROM {VERIFY_TABLES[kind]} "
                         f"WHERE email = %s AND is_active = 1", (email,))
        if acct:
            token = _reset_serializer().dumps(
                {"k": kind, "id": acct["id"], "p": _password_stamp(acct["password_hash"])})
            path = url_for("reset_password", token=token)
            base = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
            link = base + path if base else url_for("reset_password", token=token, _external=True)
            sent = send_email(email, "Reset your AFIT Portal password",
                              f"Hi {acct['full_name']},\n\nSet a new password here "
                              f"(valid for 30 minutes):\n{link}\n\n"
                              f"If you didn't ask for this, ignore this message.\n")
            if not sent and app.debug:
                flash(f"(Dev mode, no SMTP) Reset link: {link}", "info")
        # Same answer either way, so nobody can test which emails are registered.
        flash("If that email has an account, we've sent it a reset link.", "success")
        return redirect(url_for(login))
    return render_template("forgot_password.html", kind=kind, login=login)


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    try:
        data = _reset_serializer().loads(token, max_age=RESET_MAX_AGE)
        kind = data["k"]
        table = VERIFY_TABLES[kind]
    except (BadSignature, SignatureExpired, KeyError):
        data = acct = None
    else:
        acct = fetch_one(f"SELECT id, password_hash FROM {table} WHERE id = %s AND is_active = 1",
                         (data["id"],))
    if not acct or data["p"] != _password_stamp(acct["password_hash"]):
        flash("That reset link is invalid or has expired. Request a new one from the sign-in page.",
              "error")
        return redirect(url_for("index"))

    if request.method == "POST":
        password = request.form.get("password", "")
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
        elif password != request.form.get("confirm_password", ""):
            flash("Passwords do not match.", "error")
        else:
            execute(f"UPDATE {table} SET password_hash = %s WHERE id = %s",
                    (generate_password_hash(password), acct["id"]))
            session.clear()
            flash("Password changed. Sign in with your new password.", "success")
            return redirect(url_for("vendor_login" if kind == "vendor" else "customer_login"))
    return render_template("reset_password.html")


# ============================================================
# BUY PAGE
# ============================================================
def _int_arg(name):
    """Read a non-negative int from the query string, or None."""
    raw = request.args.get(name, "").strip()
    return int(raw) if raw.isdigit() else None


@app.route("/buy")
def buy():
    """Properties for sale: search, price/bedroom filters, sort, pagination."""
    q         = request.args.get("q", "").strip()
    min_price = _int_arg("min_price")
    max_price = _int_arg("max_price")
    beds      = _int_arg("beds")
    sort      = request.args.get("sort", "new")
    page      = max(_int_arg("page") or 1, 1)

    where = ["p.listing_type = 'sale'", VISIBLE_SQL]
    params = []
    if q:
        where.append("(p.title LIKE %s OR p.location LIKE %s)")
        params.extend([f"%{q}%", f"%{q}%"])
    if min_price is not None:
        where.append("p.price >= %s")
        params.append(min_price)
    if max_price is not None:
        where.append("p.price <= %s")
        params.append(max_price)
    if beds:
        where.append("p.bedrooms >= %s")
        params.append(beds)
    where_sql = " AND ".join(where)

    order_sql = {
        "price_asc":  "p.price ASC, p.id DESC",
        "price_desc": "p.price DESC, p.id DESC",
    }.get(sort, PRIORITY_SQL + ", p.created_at DESC, p.id DESC")
    if sort not in ("price_asc", "price_desc"):
        sort = "new"

    total = fetch_one(
        f"SELECT COUNT(*) AS c FROM properties p "
        f"LEFT JOIN vendors v ON v.id = p.vendor_id WHERE {where_sql}", params
    )["c"]
    pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = min(page, pages)

    properties = fetch_all(
        f"SELECT p.*, v.nin_status AS vendor_nin_status FROM properties p "
        f"LEFT JOIN vendors v ON v.id = p.vendor_id WHERE {where_sql} "
        f"ORDER BY {order_sql} LIMIT %s OFFSET %s",
        params + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
    )

    # Which of these are already in this customer's cart?
    in_cart = set()
    if g.customer:
        in_cart = {r["property_id"] for r in fetch_all(
            "SELECT property_id FROM cart_items WHERE customer_id = %s",
            (g.customer["id"],),
        )}

    # Keep filters when paging: every arg except `page`.
    keep = {k: v for k, v in request.args.items() if k != "page" and v}

    return render_template(
        "buy.html",
        properties=properties, total=total, page=page, pages=pages,
        q=q, min_price=min_price, max_price=max_price, beds=beds, sort=sort,
        in_cart=in_cart, keep=keep,
    )


# ============================================================
# CUSTOMER AUTH + EMAIL VERIFICATION
# ============================================================
@app.route("/customer/register", methods=["GET", "POST"])
def customer_register():
    """Create a customer account and email a verification link."""
    if g.customer:
        return redirect(url_for("customer_account"))

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email     = request.form.get("email", "").strip().lower()
        phone     = request.form.get("phone", "").strip()
        password  = request.form.get("password", "")
        confirm   = request.form.get("confirm_password", "")

        errors = []
        if not full_name or not phone:
            errors.append("Name and phone are required.")
        if not EMAIL_RE.match(email):
            errors.append("Enter a valid email address.")
        if len(password) < 8:
            errors.append("Password must be at least 8 characters.")
        if password != confirm:
            errors.append("Passwords do not match.")

        if errors:
            for e in errors:
                flash(e, "error")
            # Re-render (not redirect) so the form keeps what they typed.
            return render_template("customer_register.html"), 400

        try:
            new_id = execute("""
                INSERT INTO customers (full_name, email, phone, password_hash)
                VALUES (%s, %s, %s, %s)
            """, (full_name, email, phone, generate_password_hash(password)))
        except Error as e:
            if "Duplicate entry" in str(e) or "UNIQUE" in str(e):
                flash("That email is already registered. Try signing in.", "error")
                return redirect(url_for("customer_login"))
            flash(f"Database error: {e}", "error")
            return render_template("customer_register.html"), 500

        sent, link, code = issue_verification("customer", new_id, full_name, email)

        session.clear()
        session["customer_id"] = new_id
        session["last_verify_sent"] = int(time.time())
        flash_verification_sent(sent, link, code, email)
        return redirect(url_for("verify_code",
                                next=safe_next(request.args.get("next", ""), "")))

    return render_template("customer_register.html")


@app.route("/customer/login", methods=["GET", "POST"])
def customer_login():
    if g.customer:
        return redirect(url_for("customer_account"))

    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        customer = fetch_one(
            "SELECT id, full_name, password_hash FROM customers "
            "WHERE email = %s AND is_active = 1",
            (email,),
        )
        if not customer or not check_password_hash(customer["password_hash"], password):
            flash("Invalid email or password.", "error")
            return render_template("customer_login.html"), 401

        session.clear()
        session["customer_id"] = customer["id"]
        flash(f"Welcome back, {customer['full_name']}!", "success")
        return redirect(safe_next(request.args.get("next", ""),
                                  url_for("customer_account")))

    return render_template("customer_login.html")


@app.route("/customer/logout", methods=["POST"])
def customer_logout():
    session.clear()
    flash("You've been signed out.", "success")
    return redirect(url_for("index"))


def _after_verified(kind):
    """Where to send someone who has just verified their email."""
    if kind == "vendor":
        return url_for("vendor_verification")
    return safe_next(request.values.get("next", ""), url_for("customer_account"))


@app.route("/verify/<token>")
def verify_email(token):
    """The link in the verification email (works for vendors and customers)."""
    try:
        data = _verify_serializer().loads(token, max_age=VERIFY_TOKEN_MAX_AGE)
    except SignatureExpired:
        flash("That verification link has expired. Sign in and request a new one.", "error")
        return redirect(url_for("index"))
    except BadSignature:
        flash("That verification link is invalid.", "error")
        return redirect(url_for("index"))

    kind = data.get("k")
    if kind not in VERIFY_TABLES:
        flash("That verification link is invalid.", "error")
        return redirect(url_for("index"))

    acct = fetch_one(
        f"SELECT id, email, email_verified FROM {VERIFY_TABLES[kind]} WHERE id = %s",
        (data.get("id"),),
    )
    # The token is bound to the email it was issued for.
    if not acct or acct["email"] != data.get("email"):
        flash("That verification link is invalid.", "error")
        return redirect(url_for("index"))

    if not acct["email_verified"]:
        mark_email_verified(kind, acct["id"])
    flash("Email verified. Thank you!", "success")

    signed_in_here = (g.vendor if kind == "vendor" else g.customer)
    if signed_in_here and signed_in_here["id"] == acct["id"]:
        return redirect(_after_verified(kind))
    return redirect(url_for("vendor_login") if kind == "vendor"
                    else url_for("customer_login"))


@app.route("/verify-email", methods=["GET", "POST"])
def verify_code():
    """Type the 6-digit code from the email (vendors and customers)."""
    kind, acct = current_account()
    if not acct:
        flash("Please sign in to verify your email.", "error")
        return redirect(url_for("customer_login"))
    if acct["email_verified"]:
        return redirect(_after_verified(kind))

    if request.method == "POST":
        code = re.sub(r"\D", "", request.form.get("code", ""))   # tolerate spaces/dashes
        row = fetch_one(
            "SELECT id, code_hash, attempts, expires_at FROM email_verifications "
            "WHERE kind = %s AND account_id = %s ORDER BY id DESC LIMIT 1",
            (kind, acct["id"]),
        )
        error = None
        if not row:
            error = "No active code. Press “Send a new code”."
        elif row["expires_at"] < _utcnow():
            error = "That code has expired. Press “Send a new code”."
        elif row["attempts"] >= CODE_MAX_ATTEMPTS:
            error = "Too many wrong attempts. Press “Send a new code”."
        elif len(code) != 6 or not hmac.compare_digest(
                row["code_hash"], _code_hash(kind, acct["id"], code)):
            execute("UPDATE email_verifications SET attempts = attempts + 1 WHERE id = %s",
                    (row["id"],))
            left = CODE_MAX_ATTEMPTS - row["attempts"] - 1
            error = ("That code isn't right. "
                     + (f"{left} attempt(s) left." if left > 0 else "Request a new code."))

        if error:
            flash(error, "error")
            return render_template("verify_email.html", kind=kind, account=acct,
                                   ttl=CODE_TTL_MINUTES), 400

        mark_email_verified(kind, acct["id"])
        flash("Email verified. Thank you!", "success")
        return redirect(_after_verified(kind))

    return render_template("verify_email.html", kind=kind, account=acct,
                           ttl=CODE_TTL_MINUTES)


@app.route("/verify-email/resend", methods=["POST"])
def resend_verification():
    kind, acct = current_account()
    if not acct:
        flash("Please sign in first.", "error")
        return redirect(url_for("customer_login"))
    if acct["email_verified"]:
        flash("Your email is already verified.", "success")
        return redirect(_after_verified(kind))

    wait = RESEND_COOLDOWN_SECONDS - (int(time.time()) - session.get("last_verify_sent", 0))
    if wait > 0:
        flash(f"Please wait {wait}s before requesting another code.", "error")
        return redirect(url_for("verify_code"))

    sent, link, code = issue_verification(kind, acct["id"], acct["full_name"], acct["email"])
    session["last_verify_sent"] = int(time.time())
    flash_verification_sent(sent, link, code, acct["email"])
    return redirect(url_for("verify_code"))


@app.route("/account")
@customer_login_required
def customer_account():
    orders = fetch_all("""
        SELECT o.*, (SELECT COUNT(*) FROM order_items oi WHERE oi.order_id = o.id) AS item_count
        FROM orders o
        WHERE o.customer_id = %s
        ORDER BY o.created_at DESC, o.id DESC
    """, (g.customer["id"],))
    return render_template("customer_account.html", orders=orders)


@app.route("/orders/<reference>")
@customer_login_required
def order_detail(reference):
    order = fetch_one(
        "SELECT * FROM orders WHERE reference = %s AND customer_id = %s",
        (reference, g.customer["id"]),
    )
    if not order:
        abort(404)
    items = fetch_all("""
        SELECT oi.*, v.full_name AS vendor_name, v.phone AS vendor_phone
        FROM order_items oi
        LEFT JOIN vendors v ON v.id = oi.vendor_id
        WHERE oi.order_id = %s
    """, (order["id"],))
    return render_template("order_detail.html", order=order, items=items,
                           payment_methods=PAYMENT_METHODS,
                           paystack_enabled=paystack_enabled())


@app.route("/orders/<reference>/item/<int:item_id>/paid", methods=["POST"])
@customer_login_required
def customer_confirm_paid(reference, item_id):
    """Pay on inspection: the customer confirms payment, so it counts toward the vendor's earnings."""
    recorded = False
    with transaction() as cur:
        cur.execute("""
            SELECT oi.id, oi.order_id, oi.completed_at, o.status, o.payment_method
            FROM order_items oi JOIN orders o ON o.id = oi.order_id
            WHERE oi.id = %s AND o.reference = %s AND o.customer_id = %s FOR UPDATE
        """, (item_id, reference, g.customer["id"]))
        row = cur.fetchone()
        if not row or row["payment_method"] != "pay_on_inspection":
            abort(404)
        if row["status"] == "cancelled":
            flash("That order was cancelled.", "error")
        elif row["completed_at"]:
            flash("Payment for this item is already recorded.", "info")
        else:
            cur.execute("UPDATE order_items SET completed_at = CURRENT_TIMESTAMP WHERE id = %s", (item_id,))
            cur.execute("SELECT COUNT(*) AS n FROM order_items WHERE order_id = %s AND completed_at IS NULL",
                        (row["order_id"],))
            if cur.fetchone()["n"] == 0:
                cur.execute("UPDATE orders SET status = 'completed' WHERE id = %s", (row["order_id"],))
            flash("Thank you. Your payment has been recorded.", "success")
            recorded = True
    if recorded:                                   # after the transaction has been saved
        receipts.email_item_receipts(item_id=item_id)
    return redirect(url_for("order_detail", reference=reference))


# ============================================================
# CART
# ============================================================
@app.route("/cart")
@customer_login_required
def cart():
    items = fetch_all("""
        SELECT p.*, c.added_at
        FROM cart_items c
        JOIN properties p ON p.id = c.property_id
        LEFT JOIN vendors v ON v.id = p.vendor_id
        WHERE c.customer_id = %s AND """ + VISIBLE_SQL + """
        ORDER BY c.added_at DESC, c.id DESC
    """, (g.customer["id"],))
    total = sum(i["price"] for i in items)
    return render_template("cart.html", items=items, total=total)


@app.route("/cart/add/<int:property_id>", methods=["POST"])
def cart_add(property_id):
    back = safe_next(request.form.get("next", ""),
                     url_for("property_detail", property_id=property_id))

    if not g.customer:
        flash("Sign in or create an account to add properties to your cart.", "error")
        return redirect(url_for("customer_login", next=back))

    if not fetch_one("SELECT p.id FROM properties p LEFT JOIN vendors v ON v.id = p.vendor_id "
                     "WHERE p.id = %s AND " + VISIBLE_SQL, (property_id,)):
        abort(404)

    already = fetch_one(
        "SELECT id FROM cart_items WHERE customer_id = %s AND property_id = %s",
        (g.customer["id"], property_id),
    )
    if already:
        flash("That property is already in your cart.", "info")
    else:
        try:
            execute("INSERT INTO cart_items (customer_id, property_id) VALUES (%s, %s)",
                    (g.customer["id"], property_id))
            flash("Added to your cart.", "success")
        except Error:
            # Double-click race: the unique key caught it. Same outcome.
            flash("That property is already in your cart.", "info")

    if request.form.get("go") == "cart":
        return redirect(url_for("cart"))
    return redirect(back)


@app.route("/cart/remove/<int:property_id>", methods=["POST"])
@customer_login_required
def cart_remove(property_id):
    execute("DELETE FROM cart_items WHERE customer_id = %s AND property_id = %s",
            (g.customer["id"], property_id))
    flash("Removed from your cart.", "success")
    return redirect(url_for("cart"))


# ============================================================
# CHECKOUT
# ============================================================
def _cart_for_checkout(customer_id):
    return fetch_all("""
        SELECT p.id, p.vendor_id, p.title, p.location, p.listing_type, p.price
        FROM cart_items c
        JOIN properties p ON p.id = c.property_id
        LEFT JOIN vendors v ON v.id = p.vendor_id
        WHERE c.customer_id = %s AND """ + VISIBLE_SQL + """
        ORDER BY c.added_at, c.id
    """, (customer_id,))


def _checkout_ctx(items, total):
    online_ok = online_payment_problem([i["vendor_id"] for i in items]) is None
    return dict(items=items, total=total, payment_methods=PAYMENT_METHODS,
                checkout_methods=CHECKOUT_METHODS, paystack_enabled=online_ok)


@app.route("/checkout", methods=["GET", "POST"])
@customer_login_required
def checkout():
    if not g.customer["email_verified"]:
        flash("Please verify your email before checking out.", "error")
        return redirect(url_for("cart"))

    items = _cart_for_checkout(g.customer["id"])
    if not items:
        flash("Your cart is empty.", "error")
        return redirect(url_for("cart"))
    total = sum(i["price"] for i in items)

    if request.method == "POST":
        phone  = request.form.get("phone", "").strip()
        method = request.form.get("payment_method", "")
        note   = request.form.get("note", "").strip()[:500]

        errors = []
        if not phone:
            errors.append("A contact phone number is required.")
        if method not in CHECKOUT_METHODS:
            errors.append("Choose a payment method.")
        elif method == "paystack" and online_payment_problem([i["vendor_id"] for i in items]):
            errors.append("Online payment isn't available for this order. Choose pay on inspection.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("checkout.html", **_checkout_ctx(items, total)), 400

        reference = "AFT-" + secrets.token_hex(4).upper()
        pay_status = "awaiting" if method == "paystack" else "unpaid"
        with transaction() as cur:
            # Re-read the cart inside the transaction so we charge what's really there.
            cur.execute("""
                SELECT p.id, p.vendor_id, p.title, p.location, p.listing_type, p.price
                FROM cart_items c JOIN properties p ON p.id = c.property_id
                LEFT JOIN vendors v ON v.id = p.vendor_id
                WHERE c.customer_id = %s AND """ + VISIBLE_SQL + """
            """, (g.customer["id"],))
            items = cur.fetchall()
            if not items:
                flash("Your cart is empty.", "error")
                return redirect(url_for("cart"))
            total = sum(i["price"] for i in items)

            cur.execute("""
                INSERT INTO orders (reference, customer_id, contact_phone, note,
                                    payment_method, payment_status, total)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (reference, g.customer["id"], phone, note, method, pay_status, total))
            order_id = cur.lastrowid

            for i in items:
                cur.execute("""
                    INSERT INTO order_items
                        (order_id, property_id, vendor_id, title, location,
                         listing_type, price)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (order_id, i["id"], i["vendor_id"], i["title"],
                      i["location"], i["listing_type"], i["price"]))

            cur.execute("DELETE FROM cart_items WHERE customer_id = %s",
                        (g.customer["id"],))

        if method == "paystack":
            # Vendors are told only once the money is confirmed (see settle_payment).
            try:
                return redirect(start_paystack_payment(order_id))
            except PaystackError as e:
                flash(f"Order {reference} saved, but we couldn't open the payment page: {e} "
                      f"Press “Pay now” to try again.", "error")
                return redirect(url_for("order_detail", reference=reference))

        notify_order(order_id)
        flash(f"Order {reference} placed!", "success")
        return redirect(url_for("order_detail", reference=reference))

    return render_template("checkout.html", **_checkout_ctx(items, total))


# ============================================================
# PAYSTACK
# ============================================================
class PaystackError(Exception):
    """Vendor-safe message about why a Paystack call couldn't be completed."""


def paystack_enabled():
    return bool(os.getenv("PAYSTACK_SECRET_KEY"))


def _paystack_call(method, path, payload=None):
    key = os.getenv("PAYSTACK_SECRET_KEY")
    if not key:
        raise PaystackError("Online payment isn't configured.")
    req = urllib.request.Request(
        PAYSTACK_API + path,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        method=method,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 # Python's default User-Agent can be blocked with HTTP 403
                 "User-Agent": "AFIT-Property-Portal/1.0", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"❌ Paystack {method} {path.split('?')[0]} -> HTTP {e.code}: "
              f"{e.read().decode('utf-8', 'replace')[:300]}")
        raise PaystackError("The payment service rejected the request.")
    except Exception as e:
        print(f"❌ Paystack {method} {path.split('?')[0]} failed: {type(e).__name__}")
        raise PaystackError("The payment service is unreachable right now.")


_bank_cache = {"at": 0, "banks": []}


def paystack_banks():
    """[(name, code), ...] of Nigerian banks from Paystack, cached for 6 hours."""
    if _bank_cache["banks"] and time.time() - _bank_cache["at"] < 6 * 3600:
        return _bank_cache["banks"]
    try:
        data = (_paystack_call("GET", "/bank?country=nigeria&perPage=200&use_cursor=false") or {}).get("data") or []
    except PaystackError:
        return _bank_cache["banks"]
    seen, banks = set(), []
    for b in data:
        if b.get("code") and b.get("name") and b["code"] not in seen:
            seen.add(b["code"])
            banks.append((b["name"], b["code"]))
    banks.sort(key=lambda x: x[0].lower())
    if banks:
        _bank_cache.update(at=time.time(), banks=banks)
    return banks


def online_payment_problem(vendor_ids):
    """None if the cart can be paid online (money goes straight to each vendor), else a short,
    customer-safe reason. Customers are never told how vendors are paid."""
    if not paystack_enabled():
        return "Online payment isn't available right now."
    ids = set(vendor_ids)
    if None in ids or not ids:
        return "Online payment isn't available for this order."
    if len(ids) > MAX_SPLIT_VENDORS:
        return "Online payment isn't available for orders with this many sellers."
    marks = ", ".join(["%s"] * len(ids))
    ready = fetch_all(f"SELECT id FROM vendors WHERE id IN ({marks}) AND paystack_subaccount_code IS NOT NULL",
                      tuple(ids))
    if len(ready) != len(ids):
        return "Online payment isn't available for this order."
    return None


def start_paystack_payment(order_id):
    """Create a payment attempt and return Paystack's checkout URL.

    The amount always comes from OUR order total, never from the browser. The money is
    split by Paystack straight into each vendor's own bank account (no vendor's money
    passes through the portal). Paystack's normal fee comes out of the vendors' share.
    """
    order = fetch_one("""
        SELECT o.id, o.reference, o.total, c.email
        FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.id = %s
    """, (order_id,))
    lines = fetch_all("""
        SELECT oi.vendor_id, SUM(oi.price) AS amount, v.paystack_subaccount_code AS code
        FROM order_items oi LEFT JOIN vendors v ON v.id = oi.vendor_id
        WHERE oi.order_id = %s GROUP BY oi.vendor_id, v.paystack_subaccount_code
    """, (order_id,))
    problem = online_payment_problem([l["vendor_id"] for l in lines])
    if problem:
        raise PaystackError(problem)
    amount_kobo = int(order["total"]) * 100
    if sum(int(l["amount"]) for l in lines) * 100 != amount_kobo:
        raise PaystackError("Online payment isn't available for this order.")
    reference = "PS-" + secrets.token_hex(8).upper()
    execute("INSERT INTO payments (order_id, reference, amount_kobo) VALUES (%s, %s, %s)",
            (order["id"], reference, amount_kobo))
    payload = {
        "email": order["email"],
        "amount": amount_kobo,
        "currency": "NGN",
        "reference": reference,
        "callback_url": url_for("paystack_callback", _external=True),
        "metadata": {"order_reference": order["reference"]},
    }
    if len(lines) == 1:                       # one seller: plain subaccount, the seller bears the fee
        payload["subaccount"] = lines[0]["code"]
        payload["bearer"] = "subaccount"
    else:                                     # several sellers: each gets exactly their listings' total
        payload["split"] = {
            "name": order["reference"],
            "type": "flat",
            "currency": "NGN",
            "bearer_type": "all-proportional",
            "subaccounts": [{"subaccount": l["code"], "share": int(l["amount"]) * 100} for l in lines],
        }
    try:
        result = _paystack_call("POST", "/transaction/initialize", payload)
        url = ((result or {}).get("data") or {}).get("authorization_url")
        if not (result or {}).get("status") or not url:
            raise PaystackError("The payment service didn't return a payment page.")
    except PaystackError:
        execute("UPDATE payments SET status = 'failed' WHERE reference = %s", (reference,))
        raise
    execute("UPDATE orders SET payment_status = 'awaiting' WHERE id = %s AND payment_status != 'paid'",
            (order["id"],))
    return url


def settle_payment(reference, data):
    """Apply a Paystack result to our records. Safe to call many times (callback + webhook).

    Returns (outcome, order_reference) where outcome is
    'paid' | 'failed' | 'pending' | 'mismatch' | 'unknown'.
    """
    row = fetch_one("""
        SELECT p.id, p.status, p.amount_kobo, o.id AS order_id, o.reference AS order_ref
        FROM payments p JOIN orders o ON o.id = p.order_id
        WHERE p.reference = %s
    """, (reference,))
    if not row:
        return "unknown", None

    status = (data or {}).get("status")
    if status == "success":
        try:
            amount = int(data.get("amount"))
        except (TypeError, ValueError):
            amount = -1
        if data.get("currency", "NGN") != "NGN" or amount != row["amount_kobo"]:
            print(f"⚠️  Paystack amount/currency mismatch for {reference}: "
                  f"got {amount} {data.get('currency')}, expected {row['amount_kobo']} NGN kobo")
            return "mismatch", row["order_ref"]

        with transaction() as cur:
            cur.execute("UPDATE payments SET status = 'paid', paid_at = CURRENT_TIMESTAMP "
                        "WHERE id = %s AND status != 'paid'", (row["id"],))
            first_time = cur.rowcount == 1
            if first_time:
                cur.execute("UPDATE orders SET payment_status = 'paid', paid_at = CURRENT_TIMESTAMP "
                            "WHERE id = %s", (row["order_id"],))
                # Paid online -> add to the vendors' earnings automatically
                cur.execute("UPDATE order_items SET completed_at = CURRENT_TIMESTAMP "
                            "WHERE order_id = %s AND completed_at IS NULL AND EXISTS "
                            "(SELECT 1 FROM orders WHERE id = %s AND status != 'cancelled')",
                            (row["order_id"], row["order_id"]))
                cur.execute("UPDATE orders SET status = 'completed' "
                            "WHERE id = %s AND status != 'cancelled'", (row["order_id"],))
        if first_time:
            notify_order(row["order_id"])        # only the first confirmation emails anyone
            receipts.email_item_receipts(order_id=row["order_id"])
        return "paid", row["order_ref"]

    if status in ("failed", "abandoned", "reversed"):
        execute("UPDATE payments SET status = 'failed' WHERE id = %s AND status = 'initiated'",
                (row["id"],))
        execute("UPDATE orders SET payment_status = 'failed' "
                "WHERE id = %s AND payment_status = 'awaiting'", (row["order_id"],))
        return "failed", row["order_ref"]

    return "pending", row["order_ref"]


@app.route("/paystack/callback")
def paystack_callback():
    """Where Paystack sends the buyer's browser back. We re-verify with Paystack ourselves."""
    ref = request.args.get("reference") or request.args.get("trxref") or ""
    if not ref:
        return redirect(url_for("index"))
    try:
        data = (_paystack_call("GET", "/transaction/verify/" + urllib.parse.quote(ref, safe=""))
                or {}).get("data") or {}
        outcome, order_ref = settle_payment(ref, data)
    except PaystackError:
        outcome, order_ref = "pending", None
        row = fetch_one("SELECT o.reference FROM payments p JOIN orders o ON o.id = p.order_id "
                        "WHERE p.reference = %s", (ref,))
        order_ref = row["reference"] if row else None

    flash({
        "paid": "Payment received. Thank you!",
        "failed": "The payment didn't go through. You can try again below.",
        "pending": "We're still confirming your payment. This page will update shortly.",
        "mismatch": "We received a payment that doesn't match this order. Please contact support.",
        "unknown": "We couldn't find that payment.",
    }[outcome], "success" if outcome == "paid" else "error")
    if order_ref:
        return redirect(url_for("order_detail", reference=order_ref))
    return redirect(url_for("index"))


@app.route("/paystack/webhook", methods=["POST"])
def paystack_webhook():
    """Server-to-server confirmation from Paystack (works even if the buyer closes the tab)."""
    key = os.getenv("PAYSTACK_SECRET_KEY")
    if not key:
        return "", 503
    raw = request.get_data()                       # the signature covers the RAW bytes
    expected = hmac.new(key.encode(), raw, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("x-paystack-signature", "")):
        return "", 401
    try:
        event = json.loads(raw.decode("utf-8"))
    except ValueError:
        return "", 400
    if event.get("event") == "charge.success":
        data = event.get("data") or {}
        ref = data.get("reference", "")
        if ref.startswith("SUB-"):
            settle_subscription(ref, data)
        else:
            settle_payment(ref, data)
    return "", 200


@app.route("/orders/<reference>/pay", methods=["POST"])
@customer_login_required
def order_pay(reference):
    """Retry (or finish) online payment for an order that isn't paid yet."""
    order = fetch_one(
        "SELECT id, payment_method, payment_status FROM orders "
        "WHERE reference = %s AND customer_id = %s",
        (reference, g.customer["id"]),
    )
    if not order:
        abort(404)
    if order["payment_method"] != "paystack" or order["payment_status"] not in ("awaiting", "failed"):
        flash("This order doesn't need a payment.", "info")
        return redirect(url_for("order_detail", reference=reference))
    try:
        return redirect(start_paystack_payment(order["id"]))
    except PaystackError as e:
        flash(f"We couldn't open the payment page: {e}", "error")
        return redirect(url_for("order_detail", reference=reference))


def notify_order(order_id):
    """Best-effort emails: confirmation to the customer, a heads-up to each vendor.

    Pay-on-inspection orders call this at checkout; Paystack orders call it
    when the payment is confirmed.
    """
    order = fetch_one("""
        SELECT o.*, c.full_name AS customer_name, c.email AS customer_email
        FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.id = %s
    """, (order_id,))
    if not order:
        return
    items = fetch_all("SELECT * FROM order_items WHERE order_id = %s", (order_id,))
    paid = order["payment_status"] == "paid"
    pay_line = "Paid online with Paystack" if paid else PAYMENT_METHODS[order["payment_method"]]
    lines = "\n".join(
        f"  - {i['title']} ({i['location']}) — ₦{i['price']:,}"
        f"{'/month' if i['listing_type'] == 'rent' else ''}" for i in items)
    ref = order["reference"]

    send_email(
        order["customer_email"], f"AFIT Portal order {ref}",
        f"Hi {order['customer_name']},\n\nWe've received your order {ref}.\n\n{lines}\n\n"
        f"Total: ₦{order['total']:,}\nPayment: {pay_line}\n\n"
        f"The vendor(s) will contact you on {order['contact_phone']} or in chat. "
        f"Follow your order at {url_for('order_detail', reference=ref, _external=True)}\n",
    )

    for vid in {i["vendor_id"] for i in items if i["vendor_id"]}:
        v = fetch_one("SELECT full_name, email FROM vendors WHERE id = %s", (vid,))
        if not v:
            continue
        mine = "\n".join(f"  - {i['title']} — ₦{i['price']:,}" for i in items if i["vendor_id"] == vid)
        send_email(
            v["email"], f"New order request {ref}" + (" (PAID)" if paid else ""),
            f"Hi {v['full_name']},\n\n{order['customer_name']} ({order['contact_phone']}, "
            f"{order['customer_email']}) placed order {ref} for:\n\n{mine}\n\n"
            f"Payment: {pay_line}\n"
            + ("Note: the customer paid online, and the payment goes straight to your bank account. "
               "It has been added to your earnings.\n" if paid else
               "It is added to your earnings when the customer confirms payment, "
               "or when you mark it Completed in Orders.\n")
            + (f"Note from customer: {order['note']}\n" if order["note"] else "")
            + "\nPlease contact them to arrange the next step.\n",
        )


# ============================================================
# VENDOR: ORDERS RECEIVED
# ============================================================
@app.route("/dashboard/orders")
@login_required
def vendor_orders():
    """Order lines for this vendor's properties, with buyer contact details."""
    rows = fetch_all("""
        SELECT oi.id AS item_id, oi.title, oi.location, oi.listing_type, oi.price, oi.completed_at,
               o.reference, o.status, o.payment_method, o.payment_status, o.note,
               o.contact_phone, o.created_at,
               c.full_name AS customer_name, c.email AS customer_email
        FROM order_items oi
        JOIN orders o ON o.id = oi.order_id
        LEFT JOIN customers c ON c.id = o.customer_id
        WHERE oi.vendor_id = %s
          AND NOT (o.payment_method = 'paystack' AND o.payment_status != 'paid')
        ORDER BY o.created_at DESC, oi.id DESC
    """, (g.vendor["id"],))
    return render_template("vendor_orders.html", rows=rows,
                           payment_methods=PAYMENT_METHODS)


# ============================================================
# VENDOR PLANS (monthly / yearly subscription to have properties displayed)
# ============================================================
def activate_subscription(cur, vendor_id, plan_key, sub_id):
    """Start (or extend) a plan. Runs inside a transaction. Renewing early adds to the time left."""
    plan = PLANS[plan_key]
    cur.execute("SELECT plan_expires_at FROM vendors WHERE id = %s FOR UPDATE", (vendor_id,))
    row = cur.fetchone()
    now = datetime.now()
    current = row["plan_expires_at"] if row else None
    base = current if current and current > now else now
    ends = base + timedelta(days=plan["days"])
    cur.execute("UPDATE vendor_subscriptions SET status = 'active', starts_at = %s, ends_at = %s, "
                "paid_at = CURRENT_TIMESTAMP WHERE id = %s", (base, ends, sub_id))
    cur.execute("UPDATE vendors SET plan_key = %s, plan_expires_at = %s WHERE id = %s",
                (plan_key, ends, vendor_id))
    return ends


@app.route("/dashboard/plans")
@login_required
def vendor_plans():
    history = fetch_all("""
        SELECT plan_key, amount, method, status, starts_at, ends_at, created_at
        FROM vendor_subscriptions WHERE vendor_id = %s AND status = 'active'
        ORDER BY id DESC LIMIT 20
    """, (g.vendor["id"],))
    return render_template("vendor_plans.html", history=history,
                           paystack_enabled=paystack_enabled(),
                           current=PLANS.get(g.vendor["plan_key"]))


@app.route("/dashboard/plans/<plan_key>/buy", methods=["POST"])
@login_required
def vendor_buy_plan(plan_key):
    plan = PLANS.get(plan_key)
    if not plan:
        abort(404)
    if g.vendor["approval_status"] != "approved":
        flash("You can pay for a plan once the admin has approved your vendor account.", "info")
        return redirect(url_for("vendor_plans"))
    if not paystack_enabled():
        flash("Online payment isn't set up yet. Please contact the admin to activate your plan.", "error")
        return redirect(url_for("vendor_plans"))
    reference = "SUB-" + secrets.token_hex(8).upper()
    execute("INSERT INTO vendor_subscriptions (vendor_id, plan_key, amount, method, reference, status) "
            "VALUES (%s, %s, %s, 'paystack', %s, 'initiated')",
            (g.vendor["id"], plan_key, plan["price"], reference))
    try:
        result = _paystack_call("POST", "/transaction/initialize", {
            "email": g.vendor["email"],
            "amount": plan["price"] * 100,
            "currency": "NGN",
            "reference": reference,
            "callback_url": url_for("subscription_callback", _external=True),
            "metadata": {"vendor_id": g.vendor["id"], "plan": plan_key},
        })
        url = ((result or {}).get("data") or {}).get("authorization_url")
        if not (result or {}).get("status") or not url:
            raise PaystackError("No payment page returned.")
    except PaystackError:
        execute("UPDATE vendor_subscriptions SET status = 'failed' WHERE reference = %s", (reference,))
        flash("We couldn't reach the payment service. Please try again in a moment.", "error")
        return redirect(url_for("vendor_plans"))
    return redirect(url)


def settle_subscription(reference, data):
    """Apply a Paystack result to a plan payment. Safe to call repeatedly (callback + webhook).
    Returns 'active' | 'failed' | 'pending' | 'mismatch' | 'unknown'."""
    row = fetch_one("SELECT id, vendor_id, plan_key, amount, status FROM vendor_subscriptions "
                    "WHERE reference = %s", (reference,))
    if not row or row["plan_key"] not in PLANS:
        return "unknown"
    if row["status"] == "active":
        return "active"
    status = (data or {}).get("status")
    if status == "success":
        try:
            amount = int(data.get("amount"))
        except (TypeError, ValueError):
            amount = -1
        if data.get("currency", "NGN") != "NGN" or amount != int(row["amount"]) * 100:
            print(f"⚠️  Plan payment mismatch for {reference}: got {amount}, expected {int(row['amount']) * 100}")
            return "mismatch"
        first_time = False
        with transaction() as cur:
            cur.execute("SELECT status FROM vendor_subscriptions WHERE id = %s FOR UPDATE", (row["id"],))
            if cur.fetchone()["status"] != "active":
                activate_subscription(cur, row["vendor_id"], row["plan_key"], row["id"])
                first_time = True
        if first_time:
            receipts.email_subscription_receipt(row["id"])
        return "active"
    if status in ("failed", "abandoned", "reversed"):
        execute("UPDATE vendor_subscriptions SET status = 'failed' WHERE id = %s AND status = 'initiated'",
                (row["id"],))
        return "failed"
    return "pending"


@app.route("/subscription/callback")
def subscription_callback():
    """Where Paystack sends the vendor back after paying for a plan."""
    ref = request.args.get("reference") or request.args.get("trxref") or ""
    if not ref.startswith("SUB-"):
        return redirect(url_for("vendor_plans"))
    try:
        data = (_paystack_call("GET", "/transaction/verify/" + urllib.parse.quote(ref, safe=""))
                or {}).get("data") or {}
        outcome = settle_subscription(ref, data)
    except PaystackError:
        outcome = "pending"
    flash({
        "active": "Payment received. Your plan is active, and your properties can now be displayed.",
        "failed": "The payment didn't go through. You can try again below.",
        "pending": "We're still confirming your payment. Refresh this page in a minute.",
        "mismatch": "We received a payment that doesn't match this plan. Please contact the admin.",
        "unknown": "We couldn't find that payment.",
    }[outcome], "success" if outcome == "active" else "error")
    return redirect(url_for("vendor_plans"))


@app.route("/admin/vendor/<int:vendor_id>/grant-plan", methods=["POST"])
@admin_required
def admin_grant_plan(vendor_id):
    """Activate a plan by hand, e.g. after the vendor paid the school in cash or by transfer."""
    plan_key = request.form.get("plan_key", "")
    vendor = fetch_one("SELECT id, full_name FROM vendors WHERE id = %s", (vendor_id,))
    if not vendor or plan_key not in PLANS:
        abort(404)
    note = request.form.get("note", "").strip()[:255] or "Activated by admin"
    with transaction() as cur:
        cur.execute("INSERT INTO vendor_subscriptions (vendor_id, plan_key, amount, method, status, note) "
                    "VALUES (%s, %s, %s, 'manual', 'initiated', %s)",
                    (vendor_id, plan_key, PLANS[plan_key]["price"], note))
        activate_subscription(cur, vendor_id, plan_key, cur.lastrowid)
    flash(f"{PLANS[plan_key]['name']} {PLANS[plan_key]['period'].lower()} plan activated for {vendor['full_name']}.", "success")
    return redirect(url_for("admin_vendor_detail", vendor_id=vendor_id))


# ============================================================
# VENDOR: EARNINGS (completed orders) + PAYMENT ACCOUNT
# Customers pay online straight into the vendor's bank account (Paystack subaccount).
# "Earnings" is simply the running total of orders the vendor marked as completed.
# ============================================================
@app.route("/dashboard/earnings")
@login_required
def vendor_earnings():
    vid = g.vendor["id"]
    rows = fetch_all("""
        SELECT oi.id, oi.title, oi.location, oi.listing_type, oi.price, oi.completed_at,
               o.reference, o.payment_method
        FROM order_items oi JOIN orders o ON o.id = oi.order_id
        WHERE oi.vendor_id = %s AND oi.completed_at IS NOT NULL
        ORDER BY oi.completed_at DESC, oi.id DESC
    """, (vid,))
    waiting = fetch_one("""
        SELECT COUNT(*) AS n, COALESCE(SUM(oi.price), 0) AS amount
        FROM order_items oi JOIN orders o ON o.id = oi.order_id
        WHERE oi.vendor_id = %s AND oi.completed_at IS NULL AND o.status != 'cancelled'
          AND NOT (o.payment_method = 'paystack' AND o.payment_status != 'paid')
    """, (vid,))
    total = sum(int(r["price"]) for r in rows)
    bank = fetch_one("SELECT bank_name, bank_code, account_number, account_name, paystack_subaccount_code "
                     "FROM vendors WHERE id = %s", (vid,))
    return render_template("vendor_earnings.html", rows=rows, total=total, waiting=waiting,
                           bank=bank, banks=paystack_banks() if paystack_enabled() else [],
                           paystack_enabled=paystack_enabled())


@app.route("/dashboard/earnings/bank", methods=["POST"])
@login_required
def vendor_save_bank():
    """Save the bank account customers' online payments are paid into, via a Paystack subaccount."""
    back = url_for("vendor_earnings") + "#payout-account"
    if not paystack_enabled():
        flash("Online payment isn't switched on yet, so a payment account can't be saved.", "error")
        return redirect(back)
    bank_code = request.form.get("bank_code", "").strip()
    account_number = re.sub(r"\s+", "", request.form.get("account_number", ""))
    banks = dict((code, name) for name, code in paystack_banks())
    if bank_code not in banks or not re.fullmatch(r"\d{10}", account_number):
        flash("Choose your bank and enter your 10-digit account number.", "error")
        return redirect(back)
    try:
        resolved = (_paystack_call("GET", "/bank/resolve?account_number=" + account_number
                                   + "&bank_code=" + urllib.parse.quote(bank_code)) or {}).get("data") or {}
        account_name = (resolved.get("account_name") or "").strip()
        if not account_name:
            raise PaystackError("not found")
    except PaystackError:
        flash("We couldn't verify that account. Check the bank and account number and try again.", "error")
        return redirect(back)
    sub_payload = {"business_name": g.vendor["full_name"], "settlement_bank": bank_code,
                   "account_number": account_number, "percentage_charge": 0}
    try:
        code = g.vendor["paystack_subaccount_code"]
        if code:
            _paystack_call("PUT", "/subaccount/" + urllib.parse.quote(code, safe=""), sub_payload)
        else:
            created = (_paystack_call("POST", "/subaccount", sub_payload) or {}).get("data") or {}
            code = created.get("subaccount_code")
            if not code:
                raise PaystackError("no code")
    except PaystackError:
        flash("We couldn't link that account to the payment service. Please try again in a moment.", "error")
        return redirect(back)
    execute("UPDATE vendors SET bank_name = %s, bank_code = %s, account_number = %s, account_name = %s, "
            "paystack_subaccount_code = %s WHERE id = %s",
            (banks[bank_code], bank_code, account_number, account_name, code, g.vendor["id"]))
    flash(f"Payment account saved: {banks[bank_code]} · {account_number} · {account_name}. "
          f"Customers' online payments now go straight to it.", "success")
    return redirect(back)


@app.route("/dashboard/orders/item/<int:item_id>/complete", methods=["POST"])
@login_required
def vendor_complete_order_item(item_id):
    """The vendor says this order is done; its amount is added to their total earnings."""
    with transaction() as cur:
        cur.execute("""
            SELECT oi.id, oi.order_id, oi.completed_at, o.status, o.payment_method, o.payment_status
            FROM order_items oi JOIN orders o ON o.id = oi.order_id
            WHERE oi.id = %s AND oi.vendor_id = %s FOR UPDATE
        """, (item_id, g.vendor["id"]))
        row = cur.fetchone()
        if not row:
            abort(404)
        if row["completed_at"]:
            flash("That order is already marked as completed.", "info")
            return redirect(url_for("vendor_orders"))
        if row["status"] == "cancelled":
            flash("That order was cancelled.", "error")
            return redirect(url_for("vendor_orders"))
        if row["payment_method"] == "paystack" and row["payment_status"] != "paid":
            flash("That order hasn't been paid yet.", "error")
            return redirect(url_for("vendor_orders"))
        cur.execute("UPDATE order_items SET completed_at = CURRENT_TIMESTAMP WHERE id = %s", (item_id,))
        cur.execute("SELECT COUNT(*) AS n FROM order_items WHERE order_id = %s AND completed_at IS NULL",
                    (row["order_id"],))
        if cur.fetchone()["n"] == 0:                       # every vendor on the order has finished
            cur.execute("UPDATE orders SET status = 'completed' WHERE id = %s AND status != 'cancelled'",
                        (row["order_id"],))
    if row["payment_method"] != "paystack":
        receipts.email_item_receipts(item_id=item_id)
    flash("Order marked as completed. Its amount has been added to your earnings.", "success")
    return redirect(url_for("vendor_orders"))


# ============================================================
# VENDOR CONTACT NUMBERS (call / WhatsApp)
# ============================================================
def ng_intl(number):
    """Normalise a Nigerian mobile number to 234XXXXXXXXXX, or None if it isn't one."""
    digits = re.sub(r"\D", "", number or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("234") and len(digits) == 13:
        return digits
    if digits.startswith("0") and len(digits) == 11:
        return "234" + digits[1:]
    if len(digits) == 10 and digits[0] in "789":
        return "234" + digits
    return None


@app.template_global()
def tel_link(number):
    intl = ng_intl(number)
    return f"tel:+{intl}" if intl else None


@app.template_global()
def wa_link(number, text=""):
    intl = ng_intl(number)
    if not intl:
        return None
    return f"https://wa.me/{intl}" + (f"?text={urllib.parse.quote(text)}" if text else "")


@app.template_filter("local_time")
def local_time(dt):
    """Messages are stored in UTC; show them in the portal's local time (default WAT, UTC+1)."""
    if not dt:
        return ""
    off = int(os.getenv("APP_UTC_OFFSET", "1"))
    return (dt + timedelta(hours=off)).strftime("%d %b, %H:%M")


@app.route("/dashboard/contact", methods=["GET", "POST"])
@login_required
def vendor_contact():
    """Where a vendor sets the phone / WhatsApp number buyers use to reach them."""
    if request.method == "POST":
        phone_raw = request.form.get("phone", "").strip()
        wa_raw    = request.form.get("whatsapp", "").strip()
        same      = request.form.get("same_as_phone") == "yes"

        phone = ng_intl(phone_raw)
        if not phone:
            flash("Enter a valid Nigerian phone number, e.g. 0803 000 0000.", "error")
            return render_template("vendor_contact.html", vendor=g.vendor), 400

        if same:
            wa = phone
        elif wa_raw:
            wa = ng_intl(wa_raw)
            if not wa:
                flash("That WhatsApp number isn't a valid Nigerian number.", "error")
                return render_template("vendor_contact.html", vendor=g.vendor), 400
        else:
            wa = None

        local = lambda n: "0" + n[3:]
        execute("UPDATE vendors SET phone = %s, whatsapp = %s WHERE id = %s",
                (local(phone), local(wa) if wa else None, g.vendor["id"]))
        flash("Contact details saved. Buyers will see them on your listings.", "success")
        return redirect(url_for("vendor_dashboard"))

    row = fetch_one("SELECT whatsapp FROM vendors WHERE id = %s", (g.vendor["id"],))
    return render_template("vendor_contact.html", vendor=g.vendor,
                           whatsapp=(row or {}).get("whatsapp"))


# ============================================================
# CHAT (buyer <-> vendor, per property)
# ============================================================
def chat_login_required(view):
    """Any signed-in vendor or customer."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not (g.get("vendor") or g.get("customer")):
            flash("Please sign in to use chat.", "error")
            return redirect(url_for("customer_login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


@app.context_processor
def inject_unread():
    """Unread-chat count for the nav badge (one cheap query per page render)."""
    kind, acct = current_account()
    if not acct:
        return {"unread_count": 0}
    if "unread_count" not in g:
        col = "vendor_id" if kind == "vendor" else "customer_id"
        other = "customer" if kind == "vendor" else "vendor"
        g.unread_count = fetch_one(
            f"SELECT COUNT(*) AS c FROM messages m JOIN conversations c ON c.id = m.conversation_id "
            f"WHERE c.{col} = %s AND m.sender_kind = %s AND m.read_at IS NULL",
            (acct["id"], other),
        )["c"]
    return {"unread_count": g.unread_count}


def _my_conversation(conversation_id):
    """The conversation if (and only if) the signed-in account is one of its two people."""
    kind, acct = current_account()
    if not acct:
        return None, None, None
    col = "vendor_id" if kind == "vendor" else "customer_id"
    conv = fetch_one(f"""
        SELECT c.*, cu.full_name AS customer_name, cu.email AS customer_email,
               v.full_name AS vendor_name, v.email AS vendor_email,
               p.image_url AS property_image, p.price AS property_price,
               p.listing_type AS property_type
        FROM conversations c
        JOIN customers cu ON cu.id = c.customer_id
        JOIN vendors v ON v.id = c.vendor_id
        LEFT JOIN properties p ON p.id = c.property_id
        WHERE c.id = %s AND c.{col} = %s
    """, (conversation_id, acct["id"]))
    return kind, acct, conv


def _mark_read(conversation_id, my_kind):
    execute("UPDATE messages SET read_at = %s WHERE conversation_id = %s "
            "AND sender_kind != %s AND read_at IS NULL",
            (_utcnow(), conversation_id, my_kind))


def _msg_json(m, my_kind):
    return {"id": m["id"], "mine": m["sender_kind"] == my_kind, "body": m["body"],
            "time": local_time(m["created_at"])}


@app.route("/chat/start/<int:property_id>", methods=["POST"])
def chat_start(property_id):
    """'Chat with vendor' button: open (or reuse) the thread for this property."""
    back = url_for("property_detail", property_id=property_id)
    if g.vendor:
        flash("Vendors can't start chats. Buyers message you from your listings.", "info")
        return redirect(back)
    if not g.customer:
        flash("Sign in or create an account to chat with the vendor.", "error")
        return redirect(url_for("customer_login", next=back))
    if not g.customer["email_verified"]:
        flash("Verify your email to chat with vendors.", "error")
        return redirect(url_for("verify_code"))

    prop = fetch_one("SELECT p.id, p.title, p.vendor_id FROM properties p "
                     "LEFT JOIN vendors v ON v.id = p.vendor_id "
                     "WHERE p.id = %s AND " + VISIBLE_SQL, (property_id,))
    if not prop:
        abort(404)
    if not prop["vendor_id"]:
        flash("This listing has no vendor account to chat with.", "error")
        return redirect(back)

    conv = fetch_one("SELECT id FROM conversations WHERE property_id = %s AND customer_id = %s",
                     (property_id, g.customer["id"]))
    if conv:
        conv_id = conv["id"]
    else:
        now = _utcnow()
        try:
            conv_id = execute("""
                INSERT INTO conversations
                    (property_id, property_title, customer_id, vendor_id, created_at, last_message_at)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (property_id, prop["title"], g.customer["id"], prop["vendor_id"], now, now))
        except Error:                                   # double-click race: unique key caught it
            conv_id = fetch_one("SELECT id FROM conversations WHERE property_id = %s "
                                "AND customer_id = %s", (property_id, g.customer["id"]))["id"]
    return redirect(url_for("chat_thread", conversation_id=conv_id))


@app.route("/messages")
@chat_login_required
def inbox():
    kind, acct = current_account()
    if kind == "vendor":
        who_join, who_col, mine_col, other = "customers", "customer_id", "vendor_id", "customer"
    else:
        who_join, who_col, mine_col, other = "vendors", "vendor_id", "customer_id", "vendor"
    convs = fetch_all(f"""
        SELECT c.id, c.property_id, c.property_title, c.last_message_at,
               w.full_name AS other_name,
               (SELECT m.body FROM messages m WHERE m.conversation_id = c.id
                ORDER BY m.id DESC LIMIT 1) AS last_body,
               (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id
                AND m.sender_kind = %s AND m.read_at IS NULL) AS unread
        FROM conversations c JOIN {who_join} w ON w.id = c.{who_col}
        WHERE c.{mine_col} = %s
        ORDER BY c.last_message_at DESC, c.id DESC
    """, (other, acct["id"]))
    return render_template("inbox.html", convs=convs, kind=kind)


@app.route("/chat/<int:conversation_id>")
@chat_login_required
def chat_thread(conversation_id):
    kind, acct, conv = _my_conversation(conversation_id)
    if not conv:
        abort(404)
    _mark_read(conversation_id, kind)
    g.unread_count = fetch_one(                         # refresh the nav badge after reading
        "SELECT COUNT(*) AS c FROM messages m JOIN conversations c ON c.id = m.conversation_id "
        f"WHERE c.{'vendor_id' if kind == 'vendor' else 'customer_id'} = %s "
        "AND m.sender_kind = %s AND m.read_at IS NULL",
        (acct["id"], "customer" if kind == "vendor" else "vendor"))["c"]
    msgs = fetch_all("SELECT * FROM messages WHERE conversation_id = %s ORDER BY id DESC LIMIT 200",
                     (conversation_id,))[::-1]
    return render_template(
        "chat.html", conv=conv, kind=kind, messages=msgs,
        other_name=conv["customer_name"] if kind == "vendor" else conv["vendor_name"],
        last_id=msgs[-1]["id"] if msgs else 0, max_len=MESSAGE_MAX_LEN,
    )


@app.route("/chat/<int:conversation_id>/send", methods=["POST"])
@chat_login_required
def chat_send(conversation_id):
    kind, acct, conv = _my_conversation(conversation_id)
    if not conv:
        abort(404)
    wants_json = request.headers.get("X-Requested-With") == "fetch"

    def fail(msg, code=400):
        if wants_json:
            return jsonify(error=msg), code
        flash(msg, "error")
        return redirect(url_for("chat_thread", conversation_id=conversation_id))

    body = request.form.get("body", "").strip()
    if not body:
        return fail("Type a message first.")
    if len(body) > MESSAGE_MAX_LEN:
        return fail(f"Messages can be at most {MESSAGE_MAX_LEN} characters.")

    now = _utcnow()
    recent = fetch_one(
        "SELECT COUNT(*) AS c FROM messages WHERE conversation_id = %s AND sender_kind = %s "
        "AND created_at > %s", (conversation_id, kind, now - timedelta(minutes=1)))["c"]
    if recent >= MESSAGES_PER_MINUTE:
        return fail("You're sending messages too fast. Wait a moment.", 429)

    # Email the other person only at the START of a burst, not for every line.
    burst_open = fetch_one(
        "SELECT id FROM messages WHERE conversation_id = %s AND sender_kind = %s "
        "AND read_at IS NULL LIMIT 1", (conversation_id, kind))

    msg_id = execute(
        "INSERT INTO messages (conversation_id, sender_kind, body, created_at) VALUES (%s, %s, %s, %s)",
        (conversation_id, kind, body, now))
    execute("UPDATE conversations SET last_message_at = %s WHERE id = %s", (now, conversation_id))

    if not burst_open:
        to_email = conv["vendor_email"] if kind == "customer" else conv["customer_email"]
        to_name = conv["vendor_name"] if kind == "customer" else conv["customer_name"]
        from_name = acct["full_name"]
        send_email(
            to_email, f"New message about “{conv['property_title']}”",
            f"Hi {to_name},\n\n{from_name} sent you a message about “{conv['property_title']}”:\n\n"
            f"  {body[:200]}{'…' if len(body) > 200 else ''}\n\n"
            f"Reply here: {url_for('chat_thread', conversation_id=conversation_id, _external=True)}\n")

    if wants_json:
        return jsonify(message={"id": msg_id, "mine": True, "body": body,
                                "time": local_time(now)})
    return redirect(url_for("chat_thread", conversation_id=conversation_id))


@app.route("/chat/<int:conversation_id>/poll")
@chat_login_required
def chat_poll(conversation_id):
    """New messages since ?after=<id>. The page calls this every few seconds."""
    kind, acct, conv = _my_conversation(conversation_id)
    if not conv:
        abort(404)
    after = request.args.get("after", "0")
    after = int(after) if after.isdigit() else 0
    msgs = fetch_all("SELECT * FROM messages WHERE conversation_id = %s AND id > %s ORDER BY id LIMIT 100",
                     (conversation_id, after))
    if any(m["sender_kind"] != kind for m in msgs):
        _mark_read(conversation_id, kind)
    return jsonify(messages=[_msg_json(m, kind) for m in msgs])


# ============================================================
# ERROR HANDLERS
# ============================================================
@app.errorhandler(413)
def too_large(e):
    flash("Those files are too big. Keep photos under 8 MB, videos under 60 MB, "
          "and the whole upload under 250 MB.", "error")
    return redirect(request.referrer or url_for("vendor_dashboard"))


@app.errorhandler(404)
def not_found(e):
    return render_template(
        "index.html",
        properties=[], hero=[],
        stats={"sellers": 0, "total": 0},
        q="", active_type="",
    ), 404


# ============================================================
# MAIN
# ============================================================
try:
    ensure_approval_columns()
except Exception as e:                     # DB not reachable yet: columns are added on the first request instead
    print(f"⚠️  Database setup deferred: {type(e).__name__}: {e}")


receipts.register(app, fetch_all, fetch_one, send_email, PLANS)


if __name__ == "__main__":
    try:
        test = fetch_one("SELECT COUNT(*) AS c FROM properties")
        print(f"✅ Connected to MySQL · {test['c']} properties in DB")
    except Exception as e:
        print(f"❌ DB ERROR: {type(e).__name__}: {e}")
        print("   → check .env + did you run schema.sql?")

    app.run(debug=True, host="127.0.0.1", port=5000)