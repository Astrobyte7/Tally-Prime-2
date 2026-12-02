"""
TallySync - online Flask website that shows TallyPrime data from several departments.

Each department (e.g. Accounts, Purchase, Store) has its own Tally on its own PC.
A connector on each PC (TallySync.ps1 or tally_connector.py) pushes that Tally's data
to /api/v1/* over HTTPS with a bearer token, tagged with its department key.
The website keeps each department's data separate and shows a menu section per department.

Data synced per department: company, account groups, ledgers (GSTIN/address), stock groups,
stock items, godowns, voucher types, bill-wise outstanding, and ALL vouchers with their
ledger and item lines.

Run locally:   python app.py
Production:    gunicorn --workers 1 --threads 4 --bind 0.0.0.0:$PORT app:app
Helpers:       python app.py hash-password   |   python app.py generate-token
"""

import csv
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

APP_VERSION = "3.2.0"
SCHEMA_VERSION = "3"
MAX_LOG_ROWS = 5000
MAX_LIST_ROWS = 5000
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
KEY_RE = re.compile(r"^[a-z0-9_-]{1,30}$")

BASE_TYPES = [
    "Sales", "Purchase", "Purchase Order", "Sales Order", "Receipt", "Payment",
    "Journal", "Contra", "Credit Note", "Debit Note", "Delivery Note", "Receipt Note",
    "Rejections In", "Rejections Out", "Stock Journal", "Physical Stock",
    "Material In", "Material Out", "Job Work In Order", "Job Work Out Order",
    "Memorandum", "Reversing Journal", "Payroll", "Attendance",
]
ORDER_TYPES = {"Purchase Order", "Sales Order", "Job Work In Order", "Job Work Out Order"}
PARTY_LABEL = {"Sales": "Customer", "Sales Order": "Customer", "Delivery Note": "Customer",
               "Credit Note": "Customer", "Rejections In": "Customer",
               "Purchase": "Supplier", "Purchase Order": "Supplier", "Receipt Note": "Supplier",
               "Debit Note": "Supplier", "Rejections Out": "Supplier"}

# Sidebar menu for each department key. (endpoint, url args, label)
# A department key not listed here gets FULL_MENU.
FULL_MENU = [
    ("dashboard", {}, "Overview"),
    ("vouchers", {"type": "Sales"}, "Sales"),
    ("vouchers", {"type": "Purchase"}, "Purchase"),
    ("vouchers", {"type": "Purchase Order"}, "Purchase Orders"),
    ("vouchers", {}, "All Vouchers"),
    ("ledgers", {}, "Ledgers"),
    ("inventory", {}, "Inventory"),
    ("outstanding", {}, "Outstanding"),
]
DEPT_MENUS = {
    "accounts": [
        ("dashboard", {}, "Overview"),
        ("vouchers", {"type": "Sales"}, "Sales"),
        ("vouchers", {"type": "Purchase"}, "Purchase"),
        ("vouchers", {"type": "Receipt"}, "Receipts"),
        ("vouchers", {"type": "Payment"}, "Payments"),
        ("vouchers", {"type": "Journal"}, "Journals"),
        ("vouchers", {}, "All Vouchers"),
        ("ledgers", {}, "Ledgers"),
        ("outstanding", {}, "Outstanding"),
    ],
    "purchase": [
        ("dashboard", {}, "Overview"),
        ("vouchers", {"type": "Purchase Order"}, "Purchase Orders"),
        ("vouchers", {"type": "Purchase"}, "Purchases"),
        ("vouchers", {"type": "Receipt Note"}, "Receipt Notes (GRN)"),
        ("vouchers", {"type": "Debit Note"}, "Debit Notes"),
        ("vouchers", {}, "All Vouchers"),
        ("ledgers", {"group": "Sundry Creditors"}, "Suppliers"),
        ("inventory", {}, "Items"),
        ("outstanding", {"side": "payable"}, "Payables"),
    ],
    "store": [
        ("dashboard", {}, "Overview"),
        ("inventory", {}, "Stock Items"),
        ("vouchers", {"type": "Receipt Note"}, "Receipt Notes (GRN)"),
        ("vouchers", {"type": "Delivery Note"}, "Delivery Notes"),
        ("vouchers", {"type": "Stock Journal"}, "Stock Journals"),
        ("vouchers", {"type": "Material In"}, "Material In"),
        ("vouchers", {"type": "Material Out"}, "Material Out"),
        ("vouchers", {}, "All Vouchers"),
    ],
}


KNOWN_DEPT_COLOURS = {"accounts", "purchase", "store"}


def dept_class(key):
    return f"dept-{key}" if key in KNOWN_DEPT_COLOURS else "dept-other"


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def parse_departments(text):
    """'accounts:Accounts,purchase:Purchase' -> [('accounts', 'Accounts'), ...]"""
    result = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        key, _, label = part.partition(":")
        key = key.strip().lower()
        if KEY_RE.match(key) and key not in dict(result):
            result.append((key, label.strip() or key.title()))
    return result or [("accounts", "Accounts")]


def load_config():
    return {
        "SECRET_KEY": os.environ.get("SECRET_KEY", "").strip(),
        "DATABASE_PATH": os.environ.get("DATABASE_PATH", str(BASE_DIR / "data" / "tallysync.db")),
        "LOG_DIR": os.environ.get("LOG_DIR", str(BASE_DIR / "logs")),
        "CONNECTOR_API_TOKEN": os.environ.get("CONNECTOR_API_TOKEN", "").strip(),
        "ADMIN_USERNAME": os.environ.get("ADMIN_USERNAME", "admin").strip(),
        "ADMIN_PASSWORD_HASH": os.environ.get("ADMIN_PASSWORD_HASH", "").strip().strip("'\""),
        "FORCE_HTTPS": env_bool("FORCE_HTTPS", True),
        "DISPLAY_TIMEZONE": os.environ.get("DISPLAY_TIMEZONE", "Asia/Kolkata"),
        "CONNECTOR_TIMEOUT_SECONDS": env_int("CONNECTOR_TIMEOUT_SECONDS", 90),
        "SESSION_HOURS": env_int("SESSION_HOURS", 12),
        "MAX_UPLOAD_MB": env_int("MAX_UPLOAD_MB", 25),
        "RESET_ADMIN_PASSWORD": env_bool("RESET_ADMIN_PASSWORD", False),
        "DEPARTMENTS": parse_departments(os.environ.get("DEPARTMENTS",
                                                        "accounts:Accounts,purchase:Purchase,store:Store")),
    }


def validate_config(cfg):
    problems = []
    if len(cfg["SECRET_KEY"]) < 32:
        problems.append("SECRET_KEY must be set (at least 32 characters). Run: python app.py generate-token")
    if len(cfg["CONNECTOR_API_TOKEN"]) < 32:
        problems.append("CONNECTOR_API_TOKEN must be set (at least 32 characters). Run: python app.py generate-token")
    if problems:
        raise RuntimeError("TallySync configuration error:\n  - " + "\n  - ".join(problems))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def utc_now():
    return datetime.now(timezone.utc)


def now_iso():
    return utc_now().replace(microsecond=0).isoformat()


def parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def format_indian_number(value, decimals=2):
    """1234567.5 -> '12,34,567.50' (Indian digit grouping)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    negative = number < 0
    text = f"{abs(number):.{decimals}f}"
    whole, _, frac = text.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    result = whole + (f".{frac}" if frac else "")
    return f"-{result}" if negative else result


def current_fy(today=None):
    today = today or date.today()
    start_year = today.year if today.month >= 4 else today.year - 1
    return date(start_year, 4, 1), date(start_year + 1, 3, 31)


def resolve_base_type(name, parents):
    current, seen = name, set()
    while current and current not in seen:
        if current in BASE_TYPES:
            return current
        seen.add(current)
        current = parents.get(current)
    return "Other"


def fallback_base_type(name):
    if name in BASE_TYPES:
        return name
    lowered = (name or "").lower()
    for base in sorted(BASE_TYPES, key=len, reverse=True):
        if base.lower() in lowered:
            return base
    return "Other"


class LoginThrottle:
    def __init__(self, max_attempts=5, window_seconds=900):
        self.max_attempts = max_attempts
        self.window = window_seconds
        self.failures = defaultdict(deque)

    def _prune(self, key):
        q = self.failures[key]
        cutoff = time.time() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key):
        return len(self._prune(key)) >= self.max_attempts

    def fail(self, key):
        self._prune(key).append(time.time())

    def reset(self, key):
        self.failures.pop(key, None)


def clean_str(value, max_len=255):
    if value is None:
        return None
    text = str(value).strip()
    return text[:max_len] if text else None


def clean_num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number or number in (float("inf"), float("-inf")):
        return 0.0
    return round(number, 4)


def clean_date(value):
    text = clean_str(value, 10)
    if not text or not ISO_DATE_RE.match(text):
        return None
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text


CLEANERS = {
    "str": clean_str,
    "text": lambda v: clean_str(v, 1000),
    "num": clean_num,
    "bool": lambda v: 1 if v in (True, 1, "1", "true", "True", "Yes", "yes") else 0,
    "date": clean_date,
}

MASTER_SPECS = {
    "groups": ("account_groups", {"name": "str", "parent": "str"}, False),
    "ledgers": ("ledgers", {"name": "str", "parent": "str", "opening_balance": "num",
                            "closing_balance": "num", "is_debtor": "bool", "is_creditor": "bool",
                            "gstin": "str", "pan": "str", "state": "str", "address": "text",
                            "email": "str", "phone": "str"}, False),
    "stock_groups": ("stock_groups", {"name": "str", "parent": "str"}, True),
    "stock_items": ("stock_items", {"name": "str", "parent": "str", "category": "str", "unit": "str",
                                    "hsn": "str", "opening_qty": "num", "opening_value": "num",
                                    "closing_qty": "num", "closing_value": "num",
                                    "closing_rate": "num"}, True),
    "godowns": ("godowns", {"name": "str", "parent": "str"}, True),
}
DATA_TABLES = ["voucher_inventory_entries", "voucher_ledger_entries", "vouchers", "bills",
               "ledgers", "account_groups", "stock_items", "stock_groups", "godowns", "voucher_types"]


# --------------------------------------------------------------------------- #
# Application factory
# --------------------------------------------------------------------------- #
def create_app(config_overrides=None):
    cfg = load_config()
    if config_overrides:
        cfg.update(config_overrides)
    validate_config(cfg)
    departments = cfg["DEPARTMENTS"]
    dept_labels = dict(departments)
    default_dept = departments[0][0]

    app = Flask(__name__)
    app.config.update(cfg)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg["FORCE_HTTPS"],
        PERMANENT_SESSION_LIFETIME=cfg["SESSION_HOURS"] * 3600,
        MAX_CONTENT_LENGTH=cfg["MAX_UPLOAD_MB"] * 1024 * 1024,
    )
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    display_tz = ZoneInfo(cfg["DISPLAY_TIMEZONE"])
    throttle = LoginThrottle()
    DUMMY_HASH = generate_password_hash(secrets.token_hex(16))

    # ---------------- logging ---------------- #
    Path(cfg["LOG_DIR"]).mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(Path(cfg["LOG_DIR"]) / "server.log",
                                  maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    app.logger.addHandler(handler)
    app.logger.setLevel(logging.INFO)

    # ---------------- database ---------------- #
    Path(cfg["DATABASE_PATH"]).parent.mkdir(parents=True, exist_ok=True)

    def connect():
        conn = sqlite3.connect(cfg["DATABASE_PATH"], timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def init_db():
        conn = connect()
        has_kv = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv'").fetchone()
        version = conn.execute("SELECT value FROM kv WHERE key='schema_version'").fetchone() if has_kv else None
        if has_kv and (not version or version[0] != SCHEMA_VERSION):
            # Older single-company layout: rebuild. Data comes back on the next sync.
            conn.execute("PRAGMA foreign_keys = OFF")
            for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name NOT LIKE 'sqlite_%'").fetchall():
                conn.execute(f'DROP TABLE IF EXISTS "{table}"')
            conn.commit()
            conn.execute("PRAGMA foreign_keys = ON")
        with open(BASE_DIR / "schema.sql", encoding="utf-8") as fh:
            conn.executescript(fh.read())
        conn.execute("INSERT INTO kv (key, value) VALUES ('schema_version', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (SCHEMA_VERSION,))
        # First user comes from the environment; later changes are made on "My account".
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        env_hash = cfg["ADMIN_PASSWORD_HASH"]
        if users == 0:
            if not env_hash:
                conn.close()
                raise RuntimeError("TallySync configuration error:\n  - ADMIN_PASSWORD_HASH must be set for the "
                                   "first login. Run: python app.py hash-password")
            conn.execute("INSERT INTO users (username, password_hash, updated_at) VALUES (?, ?, ?)",
                         (cfg["ADMIN_USERNAME"], env_hash, now_iso()))
        elif cfg["RESET_ADMIN_PASSWORD"] and env_hash:
            # Forgotten password: set RESET_ADMIN_PASSWORD=true on Railway, redeploy, log in, then remove it.
            row = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
            conn.execute("UPDATE users SET username = ?, password_hash = ?, updated_at = ? WHERE id = ?",
                         (cfg["ADMIN_USERNAME"], env_hash, now_iso(), row[0]))
            app.logger.warning("RESET_ADMIN_PASSWORD is on: login reset to ADMIN_USERNAME / ADMIN_PASSWORD_HASH. "
                               "Remove this variable after logging in.")
        conn.commit()
        conn.close()

    init_db()

    def get_db():
        if "db" not in g:
            g.db = connect()
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def kv_get(key, dept=None, default=None):
        full = f"{key}:{dept}" if dept else key
        row = get_db().execute("SELECT value FROM kv WHERE key = ?", (full,)).fetchone()
        return row["value"] if row else default

    def kv_set(key, value, dept=None, db=None):
        full = f"{key}:{dept}" if dept else key
        (db or get_db()).execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (full, value))

    def kv_del(key, dept, db=None):
        (db or get_db()).execute("DELETE FROM kv WHERE key = ?", (f"{key}:{dept}",))

    def add_log(level, source, message, dept=None, db=None):
        conn = db or get_db()
        level = level if level in ("info", "warning", "error") else "info"
        message = str(message or "")[:2000]
        conn.execute("INSERT INTO sync_logs (created_at, level, dept, source, message) VALUES (?, ?, ?, ?, ?)",
                     (now_iso(), level, dept, source, message))
        conn.execute("DELETE FROM sync_logs WHERE id <= (SELECT MAX(id) FROM sync_logs) - ?", (MAX_LOG_ROWS,))
        if db is None:
            conn.commit()
        getattr(app.logger, "warning" if level == "warning" else level)(f"[{dept or '-'}/{source}] {message}")

    # ---------------- template filters ---------------- #
    def to_local(value, fmt="%d-%b-%Y %I:%M %p"):
        dt = parse_iso(value) if isinstance(value, str) else value
        if not dt:
            return "Never"
        return dt.astimezone(display_tz).strftime(fmt)

    def nice_date(value):
        try:
            return date.fromisoformat(value).strftime("%d-%b-%Y")
        except (TypeError, ValueError):
            return value or "-"

    def dr_cr(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "-"
        if abs(number) < 0.005:
            return "0.00"
        return f"{format_indian_number(abs(number))} {'Dr' if number < 0 else 'Cr'}"

    def qty(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "-"
        if number == int(number):
            return format_indian_number(number, 0)
        return format_indian_number(number, 3).rstrip("0").rstrip(".")

    app.jinja_env.filters.update(inr=format_indian_number, localtime=to_local,
                                 nicedate=nice_date, drcr=dr_cr, qty=qty)

    # ---------------- department in the URL: /<src>/... ---------------- #
    @app.url_value_preprocessor
    def pull_department(_endpoint, values):
        if values and "src" in values:
            src = values.pop("src")
            if src not in dept_labels:
                abort(404)
            g.src = src

    @app.url_defaults
    def add_department(endpoint, values):
        if "src" not in values and getattr(g, "src", None) and app.url_map.is_endpoint_expecting(endpoint, "src"):
            values["src"] = g.src

    # ---------------- security ---------------- #
    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    DETAIL_PARENT = {"voucher_detail": "vouchers", "ledger_detail": "ledgers", "item_detail": "inventory"}

    def nav_sections():
        current_src = getattr(g, "src", None)
        endpoint = DETAIL_PARENT.get(request.endpoint, request.endpoint)
        sections = []
        for key, label in departments:
            menu = DEPT_MENUS.get(key, FULL_MENU)
            menu_types = {a.get("type") for e, a, _ in menu if e == "vouchers" and a.get("type")}
            items = []
            for ep, args, item_label in menu:
                active = False
                if current_src == key and ep == endpoint:
                    if ep == "vouchers":
                        t = request.args.get("type")
                        active = (t == args["type"]) if args else (t not in menu_types)
                    elif ep in ("ledgers", "outstanding"):
                        k = "group" if ep == "ledgers" else "side"
                        active = (request.args.get(k) or None) == args.get(k)
                    else:
                        active = True
                items.append({"url": url_for(ep, src=key, **args), "label": item_label, "active": active})
            sections.append({"key": key, "label": label, "links": items, "current": current_src == key,
                             "cls": dept_class(key)})
        return sections

    @app.context_processor
    def inject_globals():
        src = getattr(g, "src", None)
        def export_url(fmt):
            args = request.args.to_dict()
            args["export"] = fmt
            return url_for(request.endpoint, **(request.view_args or {}), **args)

        return {"csrf_token": csrf_token, "app_version": APP_VERSION, "nav_sections": nav_sections,
                "dept": src, "dept_label": dept_labels.get(src), "departments": departments,
                "dept_class": dept_class, "export_url": export_url,
                "printed_at": datetime.now(display_tz).strftime("%d-%b-%Y %I:%M %p")}

    @app.before_request
    def security_checks():
        if request.endpoint in ("healthz", "static"):
            return None
        is_api = request.path.startswith("/api/")
        if cfg["FORCE_HTTPS"] and not request.is_secure:
            if is_api:
                return jsonify(error="HTTPS required"), 403
            return redirect(request.url.replace("http://", "https://", 1), code=301)
        if request.method == "POST" and not is_api:
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(sent, expected):
                abort(400, description="Invalid or missing CSRF token. Reload the page and try again.")
        return None

    @app.after_request
    def security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'self'")
        if cfg["FORCE_HTTPS"]:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def login_required(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not session.get("user"):
                if request.path.endswith(".json"):
                    return jsonify(error="login required"), 401
                return redirect(url_for("login", next=request.full_path.rstrip("?")))
            return view(*args, **kwargs)
        return wrapper

    def api_auth(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            header = request.headers.get("Authorization", "")
            token = header[7:].strip() if header.startswith("Bearer ") else ""
            if not token or not hmac.compare_digest(token, cfg["CONNECTOR_API_TOKEN"]):
                app.logger.warning("Rejected API call from %s (bad token)", request.remote_addr)
                return jsonify(error="unauthorized"), 401
            body = request.get_json(silent=True)
            raw = (body.get("source") if isinstance(body, dict) else None) or default_dept
            src = str(raw).strip().lower()
            if src not in dept_labels:
                return jsonify(error=f"Unknown department '{raw}'. Allowed: {', '.join(dept_labels)}. "
                                     "Set the same key in the connector and in DEPARTMENTS."), 400
            g.api_src = src
            g.api_body = body
            return view(*args, **kwargs)
        return wrapper

    # ---------------- shared queries ---------------- #
    def dept_status(src):
        last_hb = kv_get("last_heartbeat_at", src)
        hb_dt = parse_iso(last_hb)
        online = bool(hb_dt and (utc_now() - hb_dt).total_seconds() < cfg["CONNECTOR_TIMEOUT_SECONDS"])
        tally_ok = kv_get("tally_reachable", src) == "1"
        company = get_db().execute("SELECT name FROM company WHERE source = ?", (src,)).fetchone()
        return {
            "key": src, "label": dept_labels.get(src, src),
            "company": company["name"] if company else None,
            "connector_online": online,
            "tally_reachable": online and tally_ok,
            "connected": online and tally_ok,
            "last_heartbeat_at": last_hb,
            "last_heartbeat_display": to_local(last_hb),
            "last_sync_at": kv_get("last_sync_at", src),
            "last_sync_display": to_local(kv_get("last_sync_at", src)),
            "last_sync_status": kv_get("last_sync_status", src, "never"),
            "last_sync_summary": kv_get("last_sync_summary", src, ""),
            "sync_requested": bool(kv_get("sync_request_id", src)),
            "connector_version": kv_get("connector_version", src),
            "connector_host": kv_get("connector_host", src),
        }

    def get_company():
        src = getattr(g, "src", None)
        return get_db().execute("SELECT * FROM company WHERE source = ?", (src,)).fetchone() if src else None

    def groups_under(src, roots):
        marks = ",".join("?" * len(roots))
        rows = get_db().execute(f"""
            WITH RECURSIVE tree(name) AS (
                SELECT name FROM account_groups WHERE source = ? AND name IN ({marks})
                UNION SELECT a.name FROM account_groups a JOIN tree t ON a.parent = t.name AND a.source = ?)
            SELECT name FROM tree""", [src] + list(roots) + [src]).fetchall()
        return [r["name"] for r in rows] or list(roots)

    def date_args():
        return clean_date(request.args.get("from")), clean_date(request.args.get("to"))

    def dept_kpis(src):
        db = get_db()
        fy = tuple(d.isoformat() for d in current_fy())
        totals = {r["base_type"]: r for r in db.execute("""
            SELECT base_type, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM vouchers
            WHERE source = ? AND voucher_date BETWEEN ? AND ? GROUP BY base_type""", (src,) + fy)}

        def total(base, key="total"):
            return totals[base][key] if base in totals else 0

        out = db.execute("""
            SELECT COALESCE(SUM(CASE WHEN is_debtor=1 THEN -closing_balance END), 0)  AS customer,
                   COALESCE(SUM(CASE WHEN is_creditor=1 THEN closing_balance END), 0) AS supplier
            FROM ledgers WHERE source = ?""", (src,)).fetchone()
        cash_groups = groups_under(src, ["Cash-in-Hand", "Bank Accounts"])
        cash_bank = db.execute(f"SELECT COALESCE(SUM(-closing_balance), 0) FROM ledgers WHERE source = ? "
                               f"AND parent IN ({','.join('?' * len(cash_groups))})", [src] + cash_groups).fetchone()[0]
        stock = db.execute("SELECT COALESCE(SUM(closing_value), 0), COUNT(*) FROM stock_items WHERE source = ?",
                           (src,)).fetchone()
        counts = db.execute("SELECT COUNT(*) FROM vouchers WHERE source = ?", (src,)).fetchone()[0]
        return {"sales": total("Sales"), "sales_n": total("Sales", "n"),
                "purchase": total("Purchase"), "purchase_n": total("Purchase", "n"),
                "po": total("Purchase Order"), "po_n": total("Purchase Order", "n"),
                "so": total("Sales Order"), "so_n": total("Sales Order", "n"),
                "grn_n": total("Receipt Note", "n"), "dn_n": total("Delivery Note", "n"),
                "receipts": total("Receipt"), "payments": total("Payment"),
                "customer": out["customer"], "supplier": out["supplier"], "cash_bank": cash_bank,
                "stock_value": stock[0], "stock_items": stock[1], "vouchers": counts}

    # ======================================================================= #
    # Web pages
    # ======================================================================= #
    @app.route("/healthz")
    def healthz():
        get_db().execute("SELECT 1")
        return jsonify(status="ok", version=APP_VERSION)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("user"):
            return redirect(url_for("home"))
        error = None
        if request.method == "POST":
            ip = request.remote_addr or "unknown"
            if throttle.blocked(ip):
                error = "Too many failed attempts. Please wait 15 minutes and try again."
            else:
                username = request.form.get("username", "").strip()
                password = request.form.get("password", "")
                user = get_db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
                try:
                    # Always run a hash check so timing doesn't reveal whether the username exists.
                    pass_ok = check_password_hash(user["password_hash"] if user else DUMMY_HASH, password)
                except ValueError:
                    pass_ok = False
                    app.logger.error("Stored password hash is invalid. Use RESET_ADMIN_PASSWORD to reset it.")
                user_ok = user is not None
                if user_ok and pass_ok:
                    get_db().execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_iso(), user["id"]))
                    get_db().commit()
                    username = user["username"]
                    throttle.reset(ip)
                    session.clear()
                    session.permanent = True
                    session["user"] = username
                    session["uid"] = user["id"]
                    csrf_token()
                    nxt = request.args.get("next", "")
                    if not nxt.startswith("/") or nxt.startswith("//"):
                        nxt = url_for("home")
                    return redirect(nxt)
                throttle.fail(ip)
                app.logger.warning("Login failed for %r from %s", username, ip)
                error = "Invalid username or password."
        return render_template("login.html", error=error), (401 if error else 200)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def home():
        cards = [{"status": dept_status(k), "kpi": dept_kpis(k)} for k, _ in departments]
        fy_start, fy_end = current_fy()
        return render_template("home.html", cards=cards, fy_label=f"{fy_start:%d-%b-%Y} to {fy_end:%d-%b-%Y}")

    # Old single-department links keep working.
    @app.route("/vouchers")
    @app.route("/sales")
    @app.route("/purchases")
    @app.route("/ledgers")
    @app.route("/inventory")
    @app.route("/outstanding")
    @login_required
    def legacy_redirect():
        name = request.path.strip("/")
        args = dict(request.args)
        if name in ("sales", "purchases"):
            args["type"] = "Sales" if name == "sales" else "Purchase"
            name = "vouchers"
        return redirect(url_for(name, src=default_dept, **args))

    @app.route("/<src>/")
    @login_required
    def dashboard():
        db = get_db()
        src = g.src
        fy_start, fy_end = current_fy()
        fy = (fy_start.isoformat(), fy_end.isoformat())
        monthly = db.execute("""
            SELECT substr(voucher_date, 1, 7) AS month,
                   COALESCE(SUM(CASE WHEN base_type='Sales' THEN amount END), 0)    AS sales,
                   COALESCE(SUM(CASE WHEN base_type='Purchase' THEN amount END), 0) AS purchase,
                   COALESCE(SUM(CASE WHEN base_type='Purchase Order' THEN amount END), 0) AS po,
                   COALESCE(SUM(CASE WHEN base_type='Receipt' THEN amount END), 0)  AS receipts,
                   COALESCE(SUM(CASE WHEN base_type='Payment' THEN amount END), 0)  AS payments,
                   COUNT(*) AS n
            FROM vouchers WHERE source = ? AND voucher_date BETWEEN ? AND ?
            GROUP BY month ORDER BY month""", (src,) + fy).fetchall()
        type_counts = db.execute("""SELECT base_type, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total
                                    FROM vouchers WHERE source = ? AND voucher_date BETWEEN ? AND ?
                                    GROUP BY base_type ORDER BY n DESC""", (src,) + fy).fetchall()

        def recent(base):
            return db.execute("SELECT * FROM vouchers WHERE source = ? AND base_type = ? "
                              "ORDER BY voucher_date DESC, alter_id DESC LIMIT 6", (src, base)).fetchall()

        recent_lists = []
        for base, title in (("Sales", "Recent Sales"), ("Purchase", "Recent Purchases"),
                            ("Purchase Order", "Recent Purchase Orders"), ("Receipt Note", "Recent Receipt Notes (GRN)"),
                            ("Delivery Note", "Recent Delivery Notes"), ("Stock Journal", "Recent Stock Journals")):
            rows = recent(base)
            if rows:
                recent_lists.append({"title": title, "type": base, "rows": rows})
        top_debtors = db.execute(
            "SELECT name, closing_balance FROM ledgers WHERE source = ? AND is_debtor=1 AND closing_balance < 0 "
            "ORDER BY closing_balance ASC LIMIT 6", (src,)).fetchall()
        low_stock = db.execute("SELECT name, closing_qty, unit FROM stock_items WHERE source = ? AND closing_qty <= 0 "
                               "ORDER BY closing_qty LIMIT 8", (src,)).fetchall()
        return render_template("dashboard.html", company=get_company(), status=dept_status(src),
                               fy_label=f"{fy_start:%d-%b-%Y} to {fy_end:%d-%b-%Y}", kpi=dept_kpis(src),
                               monthly=monthly, type_counts=type_counts, recent_lists=recent_lists,
                               top_debtors=top_debtors, low_stock=low_stock)

    @app.route("/<src>/vouchers")
    @login_required
    def vouchers():
        db = get_db()
        src = g.src
        base = clean_str(request.args.get("type"), 50)
        vtype = clean_str(request.args.get("vtype"), 100)
        start, end = date_args()
        date_sql, date_params = [], []
        if start:
            date_sql.append("voucher_date >= ?")
            date_params.append(start)
        if end:
            date_sql.append("voucher_date <= ?")
            date_params.append(end)
        type_sql, type_params = [], []
        if base:
            type_sql.append("base_type = ?")
            type_params.append(base)
        if vtype:
            type_sql.append("voucher_type = ?")
            type_params.append(vtype)
        where = " AND ".join(["source = ?"] + type_sql + date_sql)
        limit = 500000 if wants_export() else MAX_LIST_ROWS + 1
        rows = db.execute(f"SELECT * FROM vouchers WHERE {where} ORDER BY voucher_date DESC, alter_id DESC LIMIT ?",
                          [src] + type_params + date_params + [limit]).fetchall()
        truncated = not wants_export() and len(rows) > MAX_LIST_ROWS
        if not wants_export():
            rows = rows[:MAX_LIST_ROWS]
        counts = db.execute("SELECT base_type, COUNT(*) AS n FROM vouchers WHERE " +
                            " AND ".join(["source = ?"] + date_sql) + " GROUP BY base_type ORDER BY n DESC",
                            [src] + date_params).fetchall()
        keep = {k: v for k, v in (("from", start), ("to", end)) if v}
        tabs = [{"label": "All", "count": sum(c["n"] for c in counts),
                 "url": url_for("vouchers", **keep), "active": not base}]
        for c in counts:
            tabs.append({"label": c["base_type"] or "Other", "count": c["n"], "active": base == c["base_type"],
                         "url": url_for("vouchers", type=c["base_type"], **keep)})
        type_options = [r[0] for r in db.execute(
            "SELECT DISTINCT voucher_type FROM vouchers WHERE source = ? AND (? IS NULL OR base_type = ?) ORDER BY 1",
            (src, base, base)) if r[0]]
        columns = [
            {"key": "voucher_date", "label": "Date", "type": "date"},
            {"key": "voucher_number", "label": "Invoice No." if base == "Sales" else "Voucher No.",
             "link": "voucher_detail", "link_key": "guid", "link_arg": "guid"},
            {"key": "party_name", "label": PARTY_LABEL.get(base, "Party / Particulars")},
            {"key": "amount", "label": "Amount (₹)", "type": "money"},
            {"key": "voucher_type", "label": "Voucher Type"},
            {"key": "reference", "label": "Reference"},
        ]
        title = (base + "s" if base and not base.endswith("s") else base) or "All Vouchers"
        if wants_export():
            return send_export(title, export_columns(columns) + [("Narration", lambda r: r["narration"])],
                               rows, title)
        return render_template(
            "list.html", title=title, rows=rows, columns=columns, tabs=tabs, date_filter=True,
            filter_from=start, filter_to=end,
            selects=[{"name": "vtype", "label": "Voucher type", "options": type_options, "value": vtype}],
            hidden={"type": base} if base else {}, totals={"amount": sum(r["amount"] for r in rows)},
            note=(f"Showing the latest {MAX_LIST_ROWS} vouchers. Use the date filter to see older ones."
                  if truncated else None), company=get_company())

    @app.route("/<src>/voucher/<path:guid>")
    @login_required
    def voucher_detail(guid):
        db = get_db()
        src = g.src
        v = db.execute("SELECT * FROM vouchers WHERE source = ? AND guid = ?", (src, guid)).fetchone()
        if not v:
            abort(404)
        items = db.execute("SELECT * FROM voucher_inventory_entries WHERE source = ? AND guid = ? ORDER BY id",
                           (src, guid)).fetchall()
        lines = db.execute("SELECT * FROM voucher_ledger_entries WHERE source = ? AND guid = ? ORDER BY id",
                           (src, guid)).fetchall()
        party = db.execute("SELECT * FROM ledgers WHERE source = ? AND name = ?",
                           (src, v["party_name"])).fetchone() if v["party_name"] else None
        if wants_export():
            head = [("Voucher type", lambda _r: v["voucher_type"]), ("Voucher no.", lambda _r: v["voucher_number"]),
                    ("Date", lambda _r: date.fromisoformat(v["voucher_date"])), ("Party", lambda _r: v["party_name"])]
            if items:
                return send_export(f"{v['voucher_type']} {v['voucher_number'] or ''}", head + [
                    ("Item", lambda r: r["item"]), ("Qty", lambda r: r["qty"]), ("Unit", lambda r: r["unit"]),
                    ("Rate", lambda r: r["rate"]), ("Amount", lambda r: r["amount"]), ("Godown", lambda r: r["godown"]),
                    ("Stock", lambda r: r["direction"])], items)
            return send_export(f"{v['voucher_type']} {v['voucher_number'] or ''}", head + [
                ("Ledger", lambda r: r["ledger"]), ("Debit", lambda r: -r["amount"] if r["amount"] < 0 else None),
                ("Credit", lambda r: r["amount"] if r["amount"] > 0 else None)], lines)
        return render_template("voucher_detail.html", v=v, items=items, lines=lines, party=party,
                               company=get_company(), is_order=v["base_type"] in ORDER_TYPES,
                               party_label=PARTY_LABEL.get(v["base_type"], "Party"))

    @app.route("/<src>/ledgers")
    @login_required
    def ledgers():
        db = get_db()
        src = g.src
        group = clean_str(request.args.get("group"))
        if group:
            names = groups_under(src, [group])
            rows = db.execute(f"SELECT * FROM ledgers WHERE source = ? AND parent IN ({','.join('?' * len(names))}) "
                              "ORDER BY name", [src] + names).fetchall()
        else:
            rows = db.execute("SELECT * FROM ledgers WHERE source = ? ORDER BY parent, name", (src,)).fetchall()
        groups = [r[0] for r in db.execute(
            "SELECT DISTINCT parent FROM ledgers WHERE source = ? AND parent IS NOT NULL "
            "UNION SELECT name FROM account_groups WHERE source = ? ORDER BY 1", (src, src))]
        columns = [
            {"key": "name", "label": "Ledger Name", "link": "ledger_detail", "link_key": "name", "link_arg": "name"},
            {"key": "parent", "label": "Ledger Group"},
            {"key": "opening_balance", "label": "Opening (₹)", "type": "balance"},
            {"key": "closing_balance", "label": "Closing Balance (₹)", "type": "balance"},
            {"key": "gstin", "label": "GSTIN"},
            {"key": "phone", "label": "Phone"},
        ]
        title = "Ledgers" if not group else group
        if wants_export():
            extra = [("PAN", lambda r: r["pan"]), ("State", lambda r: r["state"]), ("Email", lambda r: r["email"]),
                     ("Address", lambda r: (r["address"] or "").replace("\n", ", "))]
            return send_export(title, export_columns(columns) + extra, rows, title)
        return render_template("list.html", title=title, rows=rows, company=get_company(), columns=columns,
                               selects=[{"name": "group", "label": "Group", "options": groups, "value": group}])

    @app.route("/<src>/ledger/<path:name>")
    @login_required
    def ledger_detail(name):
        db = get_db()
        src = g.src
        ledger = db.execute("SELECT * FROM ledgers WHERE source = ? AND name = ?", (src, name)).fetchone()
        if not ledger:
            abort(404)
        start, end = date_args()
        where, params = ["e.source = ?", "e.ledger = ?"], [src, name]
        if start:
            where.append("v.voucher_date >= ?")
            params.append(start)
        if end:
            where.append("v.voucher_date <= ?")
            params.append(end)
        entries = db.execute(f"""
            SELECT v.guid, v.voucher_date, v.voucher_number, v.voucher_type, v.party_name, v.narration,
                   SUM(e.amount) AS amount
            FROM voucher_ledger_entries e JOIN vouchers v ON v.source = e.source AND v.guid = e.guid
            WHERE {' AND '.join(where)}
            GROUP BY v.guid ORDER BY v.voucher_date, v.alter_id LIMIT ?""",
                             params + [500000 if wants_export() else MAX_LIST_ROWS]).fetchall()
        total_dr = sum(-e["amount"] for e in entries if e["amount"] < 0)
        total_cr = sum(e["amount"] for e in entries if e["amount"] > 0)
        today = date.today()
        bills = [{"bill_name": b["bill_name"], "bill_date": b["bill_date"], "amount": b["amount"],
                  "age": (today - date.fromisoformat(b["bill_date"])).days if b["bill_date"] else None}
                 for b in db.execute("SELECT * FROM bills WHERE source = ? AND party = ? ORDER BY bill_date",
                                     (src, name))]
        if wants_export():
            return send_export(f"Ledger {name}", [
                ("Date", lambda e: date.fromisoformat(e["voucher_date"])),
                ("Particulars", lambda e: e["party_name"] if e["party_name"] and e["party_name"] != name else e["narration"]),
                ("Voucher type", lambda e: e["voucher_type"]), ("Voucher no.", lambda e: e["voucher_number"]),
                ("Debit", lambda e: -e["amount"] if e["amount"] < 0 else None),
                ("Credit", lambda e: e["amount"] if e["amount"] > 0 else None)], entries, f"Ledger statement: {name}")
        return render_template("ledger_detail.html", ledger=ledger, entries=entries, bills=bills,
                               total_dr=total_dr, total_cr=total_cr, filter_from=start, filter_to=end,
                               company=get_company())

    @app.route("/<src>/inventory")
    @login_required
    def inventory():
        db = get_db()
        src = g.src
        group = clean_str(request.args.get("group"))
        if group:
            rows = db.execute("SELECT * FROM stock_items WHERE source = ? AND parent = ? ORDER BY name",
                              (src, group)).fetchall()
        else:
            rows = db.execute("SELECT * FROM stock_items WHERE source = ? ORDER BY parent, name", (src,)).fetchall()
        groups = [r[0] for r in db.execute(
            "SELECT DISTINCT parent FROM stock_items WHERE source = ? AND parent IS NOT NULL "
            "UNION SELECT name FROM stock_groups WHERE source = ? ORDER BY 1", (src, src))]
        columns = [
            {"key": "name", "label": "Stock Item", "link": "item_detail", "link_key": "name", "link_arg": "name"},
            {"key": "parent", "label": "Stock Group"},
            {"key": "opening_qty", "label": "Opening Qty", "type": "qty", "unit_key": "unit"},
            {"key": "closing_qty", "label": "Available Qty", "type": "qty", "unit_key": "unit"},
            {"key": "closing_rate", "label": "Rate (₹)", "type": "money"},
            {"key": "closing_value", "label": "Closing Value (₹)", "type": "money"},
            {"key": "hsn", "label": "HSN"},
        ]
        if wants_export():
            return send_export("Inventory", export_columns(columns), rows, "Stock items")
        return render_template("list.html", title="Inventory", rows=rows, company=get_company(), columns=columns,
                               selects=[{"name": "group", "label": "Stock group", "options": groups, "value": group}],
                               totals={"closing_value": sum(r["closing_value"] for r in rows)})

    @app.route("/<src>/item/<path:name>")
    @login_required
    def item_detail(name):
        db = get_db()
        src = g.src
        item = db.execute("SELECT * FROM stock_items WHERE source = ? AND name = ?", (src, name)).fetchone()
        if not item:
            abort(404)
        moves = db.execute("""
            SELECT v.guid, v.voucher_date, v.voucher_number, v.voucher_type, v.base_type, v.party_name,
                   i.direction, i.qty, i.unit, i.rate, i.amount, i.godown
            FROM voucher_inventory_entries i JOIN vouchers v ON v.source = i.source AND v.guid = i.guid
            WHERE i.source = ? AND i.item = ? ORDER BY v.voucher_date DESC, v.alter_id DESC LIMIT ?""",
                           (src, name, MAX_LIST_ROWS)).fetchall()
        if wants_export():
            return send_export(f"Item {name}", [
                ("Date", lambda m: date.fromisoformat(m["voucher_date"])), ("Voucher type", lambda m: m["voucher_type"]),
                ("Voucher no.", lambda m: m["voucher_number"]), ("Party", lambda m: m["party_name"]),
                ("In", lambda m: m["qty"] if m["direction"] == "in" else None),
                ("Out", lambda m: m["qty"] if m["direction"] == "out" else None), ("Unit", lambda m: m["unit"]),
                ("Rate", lambda m: m["rate"]), ("Amount", lambda m: m["amount"]), ("Godown", lambda m: m["godown"]),
                ("Order (no stock effect)", lambda m: "Yes" if m["base_type"] in ORDER_TYPES else "")],
                moves, f"Item movements: {name}")
        stock_moves = [m for m in moves if m["base_type"] not in ORDER_TYPES]
        return render_template("item_detail.html", item=item, moves=moves, order_types=ORDER_TYPES,
                               total_in=sum(m["qty"] for m in stock_moves if m["direction"] == "in"),
                               total_out=sum(m["qty"] for m in stock_moves if m["direction"] == "out"),
                               company=get_company())

    @app.route("/<src>/outstanding")
    @login_required
    def outstanding():
        db = get_db()
        src = g.src
        side = "payable" if request.args.get("side") == "payable" else "receivable"
        today = date.today()
        raw = db.execute("""SELECT b.party, b.bill_name, b.bill_date, b.amount, l.is_debtor, l.is_creditor
                            FROM bills b LEFT JOIN ledgers l ON l.source = b.source AND l.name = b.party
                            WHERE b.source = ?""", (src,)).fetchall()
        bills = []
        for b in raw:
            if b["is_debtor"] is None:
                is_recv = b["amount"] < 0
            else:
                is_recv = bool(b["is_debtor"]) and not (b["is_creditor"] and b["amount"] > 0)
            if (side == "receivable") != is_recv:
                continue
            value = -b["amount"] if side == "receivable" else b["amount"]
            age = (today - date.fromisoformat(b["bill_date"])).days if b["bill_date"] else None
            bills.append({"party": b["party"], "bill_name": b["bill_name"], "bill_date": b["bill_date"],
                          "amount": value, "age": age})
        bills.sort(key=lambda x: (x["age"] is None, -(x["age"] or 0)))
        buckets = {"0-30 days": 0.0, "31-60 days": 0.0, "61-90 days": 0.0, "Over 90 days": 0.0}
        for b in bills:
            a = b["age"] or 0
            key = "0-30 days" if a <= 30 else "31-60 days" if a <= 60 else "61-90 days" if a <= 90 else "Over 90 days"
            buckets[key] += b["amount"]
        party_rows = []
        if not bills:
            flag = "is_debtor" if side == "receivable" else "is_creditor"
            sign = -1 if side == "receivable" else 1
            party_rows = [{"name": r["name"], "parent": r["parent"], "amount": sign * r["closing_balance"]}
                          for r in db.execute(f"SELECT * FROM ledgers WHERE source = ? AND {flag}=1 "
                                              "AND closing_balance <> 0 ORDER BY name", (src,))]
        if wants_export():
            label = "Receivables" if side == "receivable" else "Payables"
            if bills:
                return send_export(label, [
                    ("Party", lambda b: b["party"]), ("Bill", lambda b: b["bill_name"]),
                    ("Bill date", lambda b: date.fromisoformat(b["bill_date"]) if b["bill_date"] else None),
                    ("Age (days)", lambda b: b["age"]), ("Pending", lambda b: b["amount"])], bills, label)
            return send_export(label, [("Party", lambda p: p["name"]), ("Group", lambda p: p["parent"]),
                                       ("Balance", lambda p: p["amount"])], party_rows, label)
        return render_template("outstanding.html", side=side, bills=bills, buckets=buckets,
                               party_rows=party_rows, total=sum(b["amount"] for b in bills) or
                               sum(p["amount"] for p in party_rows), company=get_company())

    # ---------------- my account ---------------- #
    @app.route("/account", methods=["GET", "POST"])
    @login_required
    def account():
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE id = ?", (session.get("uid"),)).fetchone()
        if not user:
            session.clear()
            return redirect(url_for("login"))
        errors = {}
        if request.method == "POST":
            current = request.form.get("current_password", "")
            new_username = request.form.get("username", "").strip()
            new_pw = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            if not check_password_hash(user["password_hash"], current):
                errors["current_password"] = "Current password is wrong."
            if not new_username or len(new_username) > 50 or not re.match(r"^[A-Za-z0-9._@-]+$", new_username):
                errors["username"] = "Use 1-50 letters, numbers, dots, dashes, underscores or @."
            elif new_username.lower() != user["username"].lower() and db.execute(
                    "SELECT 1 FROM users WHERE username = ?", (new_username,)).fetchone():
                errors["username"] = "That username is already taken."
            if new_pw or confirm:
                if len(new_pw) < 10:
                    errors["new_password"] = "Use at least 10 characters."
                elif new_pw != confirm:
                    errors["confirm_password"] = "The two new passwords don't match."
            if not errors:
                pw_hash = generate_password_hash(new_pw) if new_pw else user["password_hash"]
                db.execute("UPDATE users SET username = ?, password_hash = ?, updated_at = ? WHERE id = ?",
                           (new_username, pw_hash, now_iso(), user["id"]))
                add_log("info", "server", f"Account updated for '{new_username}'"
                        + (" (password changed)" if new_pw else ""), db=db)
                db.commit()
                session["user"] = new_username
                flash("Password changed." if new_pw else "Account saved.", "success")
                return redirect(url_for("account"))
        return render_template("account.html", user=user, errors=errors,
                               form=request.form if request.method == "POST" else {})

    # ---------------- export (CSV / Excel) ---------------- #
    def export_columns(columns):
        """List-page column specs -> [(header, getter)] for export."""
        out = []
        for col in columns:
            key, label, kind = col["key"], col["label"], col.get("type")
            label = label.replace(" (₹)", "").strip()
            if kind == "balance":
                out.append((label, lambda r, k=key: abs(r[k] or 0)))
                out.append((label + " Dr/Cr", lambda r, k=key: "" if not r[k] else ("Dr" if r[k] < 0 else "Cr")))
            elif kind == "date":
                out.append((label, lambda r, k=key: date.fromisoformat(r[k]) if r[k] else None))
            elif kind == "qty" and col.get("unit_key"):
                out.append((label, lambda r, k=key: r[k]))
                out.append((label + " unit", lambda r, k=col["unit_key"]: r[k]))
            else:
                out.append((label, lambda r, k=key: r[k]))
        return out

    def send_export(name, getters, rows, title=None):
        fmt = request.args.get("export")
        company = get_company()
        stamp = datetime.now(display_tz).strftime("%Y%m%d-%H%M")
        base = re.sub(r"[^A-Za-z0-9]+", "-", f"{getattr(g, 'src', '') or 'tallysync'}-{name}").strip("-").lower()
        headers = [h for h, _ in getters]
        data = [[fn(r) for _, fn in getters] for r in rows]
        if fmt == "xlsx":
            from openpyxl import Workbook
            from openpyxl.styles import Alignment, Font, PatternFill
            from openpyxl.utils import get_column_letter
            wb = Workbook()
            ws = wb.active
            ws.title = re.sub(r"[\[\]:*?/\\]", "", name)[:31] or "Data"
            heading = " - ".join(x for x in [company["name"] if company else None, dept_labels.get(getattr(g, "src", None)), title or name] if x)
            ws.append([heading])
            ws["A1"].font = Font(bold=True, size=13)
            ws.append([f"Exported {datetime.now(display_tz):%d-%b-%Y %I:%M %p}"])
            ws["A2"].font = Font(italic=True, color="666666")
            ws.append([])
            ws.append(headers)
            for cell in ws[4]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="0E3B43")
                cell.alignment = Alignment(vertical="center")
            for row in data:
                ws.append(row)
            for idx, header in enumerate(headers, start=1):
                letter = get_column_letter(idx)
                values = [header] + [row[idx - 1] for row in data[:500]]
                width = max(len(str(v)) if v is not None else 0 for v in values)
                ws.column_dimensions[letter].width = min(max(10, width + 2), 50)
                sample = next((row[idx - 1] for row in data if row[idx - 1] is not None), None)
                if isinstance(sample, date):
                    for cell in ws[letter][4:]:
                        cell.number_format = "DD-MMM-YYYY"
                elif isinstance(sample, float):
                    for cell in ws[letter][4:]:
                        cell.number_format = "#,##,##0.00"
            ws.freeze_panes = "A5"
            if data:
                ws.auto_filter.ref = f"A4:{get_column_letter(len(headers))}{len(data) + 4}"
            buf = io.BytesIO()
            wb.save(buf)
            return Response(buf.getvalue(), headers={
                "Content-Disposition": f'attachment; filename="{base}-{stamp}.xlsx"',
                "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(headers)
        for row in data:
            writer.writerow([v.isoformat() if isinstance(v, date) else ("" if v is None else v) for v in row])
        # UTF-8 with BOM so Excel shows names and the rupee sign correctly
        return Response("\ufeff" + buf.getvalue(), headers={
            "Content-Disposition": f'attachment; filename="{base}-{stamp}.csv"',
            "Content-Type": "text/csv; charset=utf-8"})

    def wants_export():
        return request.args.get("export") in ("csv", "xlsx")

    # ---------------- synchronization ---------------- #
    def table_counts(src):
        db = get_db()
        return [(label, db.execute(f"SELECT COUNT(*) FROM {table} WHERE source = ?", (src,)).fetchone()[0])
                for label, table in [("Vouchers", "vouchers"), ("Item lines", "voucher_inventory_entries"),
                                     ("Ledger lines", "voucher_ledger_entries"), ("Ledgers", "ledgers"),
                                     ("Stock items", "stock_items"), ("Pending bills", "bills")]]

    @app.route("/sync")
    @login_required
    def sync_page():
        logs = get_db().execute("SELECT * FROM sync_logs ORDER BY id DESC LIMIT 200").fetchall()
        boxes = [{"status": dept_status(k), "counts": table_counts(k)} for k, _ in departments]
        return render_template("sync.html", boxes=boxes, logs=logs, dept_labels=dept_labels)

    @app.route("/sync/request", methods=["POST"])
    @login_required
    def request_sync():
        src = (request.form.get("src") or request.args.get("src") or "").strip()
        if src not in dept_labels:
            abort(400, description="Unknown department.")
        db = get_db()
        online = dept_status(src)["connector_online"]
        kv_set("sync_request_id", secrets.token_hex(8), src)
        kv_set("sync_requested_at", now_iso(), src)
        add_log("info", "server", f"Manual sync requested by {session['user']}", dept=src, db=db)
        db.commit()
        label = dept_labels[src]
        msg = (f"{label}: sync requested. The connector will pick it up within about 15 seconds." if online else
               f"{label}: sync requested, but its connector is offline. It will run when it reconnects.")
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify(ok=True, message=msg)
        flash(msg, "info")
        return redirect(url_for("sync_page"))

    @app.route("/status.json")
    @login_required
    def status_json():
        statuses = [dept_status(k) for k, _ in departments]
        data = {"departments": statuses, "connected_count": sum(1 for s in statuses if s["connected"]),
                "total": len(statuses)}
        if request.args.get("logs"):
            rows = get_db().execute("SELECT * FROM sync_logs ORDER BY id DESC LIMIT 200").fetchall()
            data["logs"] = [{"time": to_local(r["created_at"], "%d-%b %I:%M:%S %p"), "level": r["level"],
                             "dept": dept_labels.get(r["dept"], r["dept"] or "-"),
                             "source": r["source"], "message": r["message"]} for r in rows]
        return jsonify(data)

    # ======================================================================= #
    # Connector API  (every call carries "source": department key)
    # ======================================================================= #
    def begin_batch(body):
        if not isinstance(body, dict):
            return None, (jsonify(error="JSON object expected"), 400)
        batch_id = clean_str(body.get("batch_id"), 64)
        if not batch_id:
            return None, (jsonify(error="batch_id is required"), 400)
        if get_db().execute("SELECT 1 FROM sync_batches WHERE batch_id = ?", (batch_id,)).fetchone():
            return None, (jsonify(ok=True, duplicate=True), 200)
        return batch_id, None

    def end_batch(db, batch_id, summary, stamp):
        db.execute("INSERT INTO sync_batches (batch_id, received_at, summary) VALUES (?, ?, ?)",
                   (batch_id, stamp, json.dumps(summary)))
        db.execute("DELETE FROM sync_batches WHERE received_at < ?",
                   ((utc_now().replace(microsecond=0) - timedelta(days=30)).isoformat(),))

    def run_ingest(fn):
        db = get_db()
        stamp = now_iso()
        src = g.api_src
        try:
            db.execute("BEGIN IMMEDIATE")
            result = fn(db, stamp, src)
            db.commit()
            return jsonify(ok=True, summary=result)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            app.logger.exception("Ingest failed")
            add_log("error", "server", f"Failed to store data: {exc}", dept=src)
            kv_set("last_sync_status", "error", src)
            db.commit()
            return jsonify(error="failed to store data"), 500

    @app.route("/api/v1/heartbeat", methods=["POST"])
    @api_auth
    def api_heartbeat():
        body = g.api_body or {}
        src = g.api_src
        db = get_db()
        previous = kv_get("tally_reachable", src)
        reachable = "1" if body.get("tally_reachable") else "0"
        kv_set("last_heartbeat_at", now_iso(), src)
        kv_set("tally_reachable", reachable, src)
        kv_set("connector_version", clean_str(body.get("version"), 20) or "", src)
        kv_set("connector_host", clean_str(body.get("hostname"), 100) or "", src)
        if previous is not None and previous != reachable:
            add_log("info" if reachable == "1" else "warning", "connector",
                    "TallyPrime is reachable again" if reachable == "1"
                    else "Connector cannot reach TallyPrime on port 9000", dept=src, db=db)
        db.commit()
        stats = db.execute("SELECT COALESCE(MAX(alter_id), 0) AS max_alter, COUNT(*) AS n FROM vouchers "
                           "WHERE source = ?", (src,)).fetchone()
        company = db.execute("SELECT name FROM company WHERE source = ?", (src,)).fetchone()
        return jsonify(ok=True, sync_request_id=kv_get("sync_request_id", src), server_time=now_iso(),
                       company=company["name"] if company else None, max_alter_id=stats["max_alter"],
                       voucher_count=stats["n"], department=src, department_label=dept_labels[src],
                       api_version=3)

    @app.route("/api/v1/logs", methods=["POST"])
    @api_auth
    def api_logs():
        body = g.api_body or {}
        entries = body.get("entries") if isinstance(body.get("entries"), list) else [body]
        db = get_db()
        for entry in entries[:100]:
            if isinstance(entry, dict) and entry.get("message"):
                add_log(clean_str(entry.get("level"), 10) or "info", "connector",
                        clean_str(entry.get("message"), 2000), dept=g.api_src, db=db)
        db.commit()
        return jsonify(ok=True)

    @app.route("/api/v1/masters", methods=["POST"])
    @api_auth
    def api_masters():
        body = g.api_body
        batch_id, early = begin_batch(body)
        if early:
            return early

        def ingest(db, stamp, src):
            summary = {}
            company = body.get("company") or {}
            name = clean_str(company.get("name"))
            if name:
                old = db.execute("SELECT name FROM company WHERE source = ?", (src,)).fetchone()
                if old and old["name"] and old["name"] != name:
                    for table in DATA_TABLES:
                        db.execute(f"DELETE FROM {table} WHERE source = ?", (src,))
                    add_log("warning", "server", f"Company changed from '{old['name']}' to '{name}'. "
                                                 "Old data of this department cleared.", dept=src, db=db)
            db.execute("""INSERT INTO company (source, name, books_from, from_date, to_date, updated_at)
                          VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(source) DO UPDATE SET
                          name=COALESCE(excluded.name, company.name), books_from=excluded.books_from,
                          from_date=excluded.from_date, to_date=excluded.to_date, updated_at=excluded.updated_at""",
                       (src, name, clean_date(company.get("books_from")), clean_date(company.get("from_date")),
                        clean_date(company.get("to_date")), stamp))

            for key, (table, fields, allow_empty) in MASTER_SPECS.items():
                rows = body.get(key)
                if not isinstance(rows, list) or (not rows and not allow_empty):
                    continue
                cols = list(fields)
                sql = (f"INSERT INTO {table} (source, {', '.join(cols)}, synced_at) "
                       f"VALUES ({', '.join('?' * (len(cols) + 2))}) ON CONFLICT(source, name) DO UPDATE SET " +
                       ", ".join(f"{c}=excluded.{c}" for c in cols[1:] + ["synced_at"]))
                seen = set()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    values = [CLEANERS[t](row.get(c)) for c, t in fields.items()]
                    if not values[0] or values[0] in seen:
                        continue
                    seen.add(values[0])
                    db.execute(sql, [src] + values + [stamp])
                db.execute(f"DELETE FROM {table} WHERE source = ? AND synced_at <> ?", (src, stamp))
                summary[key] = len(seen)

            vtypes = body.get("voucher_types")
            if isinstance(vtypes, list) and vtypes:
                parents = {clean_str(r.get("name")): clean_str(r.get("parent"))
                           for r in vtypes if isinstance(r, dict) and clean_str(r.get("name"))}
                for vname, parent in parents.items():
                    db.execute("""INSERT INTO voucher_types (source, name, parent, base_type, synced_at)
                                  VALUES (?, ?, ?, ?, ?) ON CONFLICT(source, name) DO UPDATE SET
                                  parent=excluded.parent, base_type=excluded.base_type, synced_at=excluded.synced_at""",
                               (src, vname, parent, resolve_base_type(vname, parents), stamp))
                db.execute("DELETE FROM voucher_types WHERE source = ? AND synced_at <> ?", (src, stamp))
                db.execute("""UPDATE vouchers SET base_type = (SELECT base_type FROM voucher_types t
                              WHERE t.source = vouchers.source AND t.name = vouchers.voucher_type)
                              WHERE source = ? AND voucher_type IN (SELECT name FROM voucher_types WHERE source = ?)""",
                           (src, src))
                summary["voucher_types"] = len(parents)

            bills = body.get("bills")
            if isinstance(bills, list):
                db.execute("DELETE FROM bills WHERE source = ?", (src,))
                n = 0
                for b in bills:
                    party = clean_str(b.get("party")) if isinstance(b, dict) else None
                    if party:
                        db.execute("INSERT INTO bills (source, party, bill_name, bill_date, amount, synced_at) "
                                   "VALUES (?, ?, ?, ?, ?, ?)", (src, party, clean_str(b.get("name")),
                                                                 clean_date(b.get("date")),
                                                                 clean_num(b.get("amount")), stamp))
                        n += 1
                summary["bills"] = n
            end_batch(db, batch_id, summary, stamp)
            return summary

        return run_ingest(ingest)

    @app.route("/api/v1/vouchers", methods=["POST"])
    @api_auth
    def api_vouchers():
        body = g.api_body
        batch_id, early = begin_batch(body)
        if early:
            return early

        def ingest(db, stamp, src):
            items = body.get("vouchers")
            if not isinstance(items, list):
                raise ValueError("'vouchers' list missing")
            base_map = {r["name"]: r["base_type"] for r in
                        db.execute("SELECT name, base_type FROM voucher_types WHERE source = ?", (src,))}
            stored = skipped = 0
            for v in items:
                if not isinstance(v, dict):
                    skipped += 1
                    continue
                guid = clean_str(v.get("guid"), 100)
                vdate = clean_date(v.get("date"))
                if not guid or not vdate:
                    skipped += 1
                    continue
                vtype = clean_str(v.get("type"), 100)
                base = base_map.get(vtype) or fallback_base_type(vtype)
                db.execute("""
                    INSERT INTO vouchers (source, guid, master_id, alter_id, voucher_date, voucher_type, base_type,
                        voucher_number, reference, party_name, amount, narration, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source, guid) DO UPDATE SET master_id=excluded.master_id,
                        alter_id=excluded.alter_id, voucher_date=excluded.voucher_date,
                        voucher_type=excluded.voucher_type, base_type=excluded.base_type,
                        voucher_number=excluded.voucher_number, reference=excluded.reference,
                        party_name=excluded.party_name, amount=excluded.amount,
                        narration=excluded.narration, synced_at=excluded.synced_at""",
                           (src, guid, int(clean_num(v.get("master_id"))), int(clean_num(v.get("alter_id"))),
                            vdate, vtype, base, clean_str(v.get("number"), 100), clean_str(v.get("reference"), 200),
                            clean_str(v.get("party")), abs(clean_num(v.get("amount"))),
                            clean_str(v.get("narration"), 1000), stamp))
                db.execute("DELETE FROM voucher_ledger_entries WHERE source = ? AND guid = ?", (src, guid))
                db.execute("DELETE FROM voucher_inventory_entries WHERE source = ? AND guid = ?", (src, guid))
                for line in (v.get("ledger_entries") or [])[:1000]:
                    ledger = clean_str(line.get("ledger")) if isinstance(line, dict) else None
                    if ledger:
                        db.execute("INSERT INTO voucher_ledger_entries (source, guid, ledger, amount) "
                                   "VALUES (?, ?, ?, ?)", (src, guid, ledger, clean_num(line.get("amount"))))
                for line in (v.get("inventory_entries") or [])[:1000]:
                    item = clean_str(line.get("item")) if isinstance(line, dict) else None
                    if item:
                        direction = line.get("direction") if line.get("direction") in ("in", "out") else None
                        db.execute("""INSERT INTO voucher_inventory_entries
                                      (source, guid, item, direction, qty, unit, rate, amount, godown)
                                      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                   (src, guid, item, direction, abs(clean_num(line.get("qty"))),
                                    clean_str(line.get("unit"), 50), abs(clean_num(line.get("rate"))),
                                    abs(clean_num(line.get("amount"))), clean_str(line.get("godown"))))
                stored += 1
            summary = {"vouchers": stored}
            if skipped:
                summary["skipped_invalid"] = skipped
            end_batch(db, batch_id, summary, stamp)
            return summary

        return run_ingest(ingest)

    @app.route("/api/v1/reconcile", methods=["POST"])
    @api_auth
    def api_reconcile():
        body = g.api_body
        batch_id, early = begin_batch(body)
        if early:
            return early

        def ingest(db, stamp, src):
            start, end = clean_date(body.get("from_date")), clean_date(body.get("to_date"))
            guids = body.get("guids")
            if not start or not end or not isinstance(guids, list):
                raise ValueError("from_date, to_date and guids are required")
            incoming = {clean_str(x, 100) for x in guids if clean_str(x, 100)}
            existing = {r[0] for r in db.execute(
                "SELECT guid FROM vouchers WHERE source = ? AND voucher_date BETWEEN ? AND ?", (src, start, end))}
            stale = list(existing - incoming)
            if not incoming and len(existing) > 50:
                add_log("warning", "server", "Reconcile skipped: Tally returned no vouchers for the period.",
                        dept=src, db=db)
                stale = []
            for i in range(0, len(stale), 500):
                chunk = stale[i:i + 500]
                db.execute(f"DELETE FROM vouchers WHERE source = ? AND guid IN ({','.join('?' * len(chunk))})",
                           [src] + chunk)
            in_db = {r[0] for r in db.execute("SELECT guid FROM vouchers WHERE source = ?", (src,))}
            summary = {"removed": len(stale), "missing": len(incoming - in_db)}
            end_batch(db, batch_id, summary, stamp)
            return summary

        return run_ingest(ingest)

    @app.route("/api/v1/finish", methods=["POST"])
    @api_auth
    def api_finish():
        body = g.api_body or {}
        src = g.api_src
        db = get_db()
        summary = body.get("summary") if isinstance(body.get("summary"), dict) else {}
        warnings = [clean_str(w, 1000) for w in (body.get("warnings") or [])[:20] if clean_str(w, 1000)]
        reason = clean_str(body.get("reason"), 20) or "auto"
        text = ", ".join(f"{str(k).replace('_', ' ')}: {v}" for k, v in summary.items()
                         if isinstance(v, (int, float))) or "no changes"
        for w in warnings:
            add_log("warning", "connector", w, dept=src, db=db)
        kv_set("last_sync_at", now_iso(), src, db=db)
        kv_set("last_sync_status", "partial" if warnings else "success", src, db=db)
        kv_set("last_sync_summary", text, src, db=db)
        pending = kv_get("sync_request_id", src)
        if pending and (reason == "manual" or body.get("sync_request_id") == pending):
            kv_del("sync_request_id", src, db)
            kv_del("sync_requested_at", src, db)
        add_log("warning" if warnings else "info", "server", f"Sync complete ({reason}) - {text}", dept=src, db=db)
        db.commit()
        return jsonify(ok=True)

    # ---------------- errors ---------------- #
    @app.errorhandler(400)
    def bad_request(err):
        if request.path.startswith("/api/"):
            return jsonify(error=str(err.description)), 400
        return render_template("error.html", code=400, message=err.description), 400

    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify(error="not found"), 404
        return render_template("error.html", code=404, message="Page not found."), 404

    @app.errorhandler(413)
    def too_large(_err):
        return jsonify(error=f"Payload larger than {cfg['MAX_UPLOAD_MB']} MB"), 413

    return app


# --------------------------------------------------------------------------- #
# CLI helpers
# --------------------------------------------------------------------------- #
def _cli():
    command = sys.argv[1]
    if command == "hash-password":
        import getpass
        pw = getpass.getpass("New admin password: ")
        if len(pw) < 10:
            sys.exit("Use at least 10 characters.")
        if pw != getpass.getpass("Repeat password: "):
            sys.exit("Passwords do not match.")
        print("\nUse this value for ADMIN_PASSWORD_HASH (without quotes on Railway):\n")
        print(generate_password_hash(pw))
    elif command == "generate-token":
        print(secrets.token_urlsafe(48))
    else:
        sys.exit(f"Unknown command: {command}. Use hash-password or generate-token.")


if __name__ == "__main__" and len(sys.argv) > 1:
    _cli()
    sys.exit(0)

try:
    app = create_app()
except RuntimeError as config_error:
    if __name__ == "__main__":
        sys.exit(str(config_error))
    raise

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=env_int("PORT", 5000), debug=env_bool("FLASK_DEBUG", False))
