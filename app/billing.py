"""Razorpay, PayPal, Stripe & Wise global checkout for ClipRaag's 30-day & annual passes."""
import hashlib
import hmac
import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit

import requests
from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel

PLANS = {
    "mini": (29900, "Mini"),
    "music_pro": (49900, "Acapella Music Pro"),
    "starter": (59900, "Starter"),
    "pro": (119900, "Pro"),
    "scale": (149900, "Agency"),
}
YEARLY_INR = {
    "mini": 286800,
    "music_pro": 478800,
    "starter": 574800,
    "pro": 1198800,
    "scale": 1498800,
}
DEFAULT_USD_CENTS = {
    "mini": 400,      # $4/mo
    "music_pro": 600, # $6/mo
    "starter": 700,   # $7/mo
    "pro": 1400,      # $14/mo
    "scale": 1900,    # $19/mo
}
YEARLY_USD_CENTS = {
    "mini": 3600,     # $36/yr ($3/mo)
    "music_pro": 5400,# $54/yr ($4.5/mo)
    "starter": 7200,  # $72/yr ($6/mo)
    "pro": 13200,     # $132/yr ($11/mo)
    "scale": 18000,   # $180/yr ($15/mo)
}
PLAN_RANK = {"free": 0, "mini": 1, "music_pro": 2, "starter": 2, "pro": 3, "scale": 4}
PUBLIC_SITE = "https://clipcraft-ai-studio.pages.dev"
LINKS_API = "https://api.razorpay.com/v1/payment_links"


class CheckoutRequest(BaseModel):
    plan: Literal["mini", "music_pro", "starter", "pro", "scale"]
    currency: Literal["INR", "USD"] = "INR"
    cycle: Literal["monthly", "yearly"] = "monthly"


class PaymentConfigUpdate(BaseModel):
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""
    enable_razorpay_intl: bool = True
    paypal_me: str = ""
    paypal_email: str = ""
    stripe_link_mini: str = ""
    stripe_link_starter: str = ""
    stripe_link_pro: str = ""
    wise_details: str = ""


def _ensure_payment_settings_table(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS payment_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            razorpay_key_id TEXT DEFAULT '',
            razorpay_key_secret TEXT DEFAULT '',
            razorpay_webhook_secret TEXT DEFAULT '',
            enable_razorpay_intl INTEGER NOT NULL DEFAULT 1,
            paypal_me TEXT DEFAULT '',
            paypal_email TEXT DEFAULT '',
            stripe_link_mini TEXT DEFAULT '',
            stripe_link_starter TEXT DEFAULT '',
            stripe_link_pro TEXT DEFAULT '',
            wise_details TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        )
    """)


def _load_payment_settings(plan_connection) -> dict:
    try:
        with plan_connection() as db:
            _ensure_payment_settings_table(db)
            row = db.execute("SELECT * FROM payment_settings WHERE id = 1").fetchone()
            if not row:
                return {}
            cols = [d[0] for d in db.execute("SELECT * FROM payment_settings WHERE id = 1").description]
            return dict(zip(cols, row))
    except Exception:
        return {}


def _credentials(plan_connection=None):
    saved = _load_payment_settings(plan_connection) if plan_connection else {}
    return (
        (saved.get("razorpay_key_id") or os.getenv("RAZORPAY_KEY_ID", "")).strip(),
        (saved.get("razorpay_key_secret") or os.getenv("RAZORPAY_KEY_SECRET", "")).strip(),
        (saved.get("razorpay_webhook_secret") or os.getenv("RAZORPAY_WEBHOOK_SECRET", "")).strip(),
    )


def _billing_ready(plan_connection=None):
    key, secret, webhook = _credentials(plan_connection)
    env_flag = os.getenv("CLIPRAAG_ENABLE_PAYMENTS") == "1"
    has_db_creds = bool(key.startswith("rzp_") and secret and webhook)
    return bool((env_flag and key.startswith("rzp_live_") and secret and webhook) or has_db_creds)


def _usd_prices(plan_connection=None):
    saved = _load_payment_settings(plan_connection) if plan_connection else {}
    prices = {}
    for plan, default_cents in DEFAULT_USD_CENTS.items():
        value = os.getenv(f"CLIPRAAG_{plan.upper()}_USD_CENTS", "")
        if value.isascii() and value.isdecimal() and 0 < len(value) <= 8 and int(value) > 0:
            prices[plan] = int(value)
        else:
            prices[plan] = default_cents
    return prices


def _provider(method, link_id="", creds=None, **kwargs):
    key, secret, _ = creds or _credentials()
    try:
        response = requests.request(method, f"{LINKS_API}{link_id}", auth=(key, secret), timeout=(4, 12), **kwargs)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Unexpected payment provider response")
        return data
    except (requests.RequestException, ValueError) as exc:
        raise HTTPException(502, "Could not contact the payment provider. Try again shortly.") from exc


def _ensure_table(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS billing_orders (
            reference TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan TEXT NOT NULL,
            amount INTEGER NOT NULL, link_id TEXT UNIQUE, checkout_url TEXT,
            expires INTEGER NOT NULL, paid_at TEXT, currency TEXT NOT NULL DEFAULT 'INR',
            cycle TEXT NOT NULL DEFAULT 'monthly'
        )
    """)
    columns = "PRAGMA table_info(billing_orders)"
    col_names = {row[1] for row in db.execute(columns)}
    if "currency" not in col_names:
        try:
            db.execute("ALTER TABLE billing_orders ADD COLUMN currency TEXT NOT NULL DEFAULT 'INR'")
        except sqlite3.OperationalError:
            if not any(row[1] == "currency" for row in db.execute(columns)):
                raise
    if "cycle" not in col_names:
        try:
            db.execute("ALTER TABLE billing_orders ADD COLUMN cycle TEXT NOT NULL DEFAULT 'monthly'")
        except sqlite3.OperationalError:
            if not any(row[1] == "cycle" for row in db.execute(columns)):
                raise


def _activate(db, entity, owner=None):
    reference = entity.get("reference_id")
    if not isinstance(reference, str):
        return False
    row = db.execute(
        "SELECT user_id,plan,amount,link_id,paid_at,currency,COALESCE(cycle,'monthly') FROM billing_orders WHERE reference=?", (reference,)
    ).fetchone()
    if not row:
        return False
    user_id, plan, amount, link_id, paid_at, currency, cycle = row
    if owner is not None and owner != user_id:
        return False
    if not (
        link_id and entity.get("id") == link_id and entity.get("status") == "paid"
        and entity.get("currency") == currency and entity.get("amount") == amount
        and entity.get("amount_paid") == amount
    ):
        return False
    if paid_at:
        return True
    now = datetime.now(timezone.utc)
    account = db.execute("SELECT plan,pro_until FROM accounts WHERE user_id=?", (user_id,)).fetchone()
    expiry = now
    if account and account[1]:
        old_expiry = datetime.fromisoformat(account[1])
        if old_expiry > now:
            expiry = old_expiry
            if PLAN_RANK.get(account[0], 0) > PLAN_RANK.get(plan, 0):
                plan = account[0]
    expiry += timedelta(days=365 if str(cycle).lower() == "yearly" else 30)
    db.execute(
        """INSERT INTO accounts (user_id,plan,pro_until) VALUES (?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,pro_until=excluded.pro_until""",
        (user_id, plan, expiry.isoformat()),
    )
    db.execute("UPDATE billing_orders SET paid_at=? WHERE reference=?", (now.isoformat(), reference))
    return True


def _allowed_checkout_origin(origin: str) -> bool:
    if not origin:
        return True
    parsed = urlsplit(origin)
    host = (parsed.hostname or "").lower()
    return (
        origin == PUBLIC_SITE
        or host.endswith(".pages.dev")
        or host in {"127.0.0.1", "localhost", "203.174.18.94"}
    )


def install_billing(app, current_user, plan_connection, admin_user=None):
    @app.get("/api/billing/status")
    def billing_status():
        enabled = _billing_ready(plan_connection)
        return {"enabled": enabled, "usd_prices": _usd_prices(plan_connection)}

    @app.get("/api/billing/international-config")
    def international_billing_config():
        saved = _load_payment_settings(plan_connection)
        paypal_me = (saved.get("paypal_me") or os.getenv("PAYPAL_ME_HANDLE", "")).strip().lstrip("@")
        paypal_email = (saved.get("paypal_email") or os.getenv("PAYPAL_BUSINESS_EMAIL", "")).strip()
        stripe_links = {
            "mini": (saved.get("stripe_link_mini") or os.getenv("STRIPE_LINK_MINI", "")).strip(),
            "starter": (saved.get("stripe_link_starter") or os.getenv("STRIPE_LINK_STARTER", "")).strip(),
            "pro": (saved.get("stripe_link_pro") or os.getenv("STRIPE_LINK_PRO", "")).strip(),
        }
        return {
            "razorpay_ready": _billing_ready(plan_connection),
            "enable_razorpay_intl": bool(saved.get("enable_razorpay_intl", 1)),
            "paypal_enabled": bool(paypal_me or paypal_email),
            "paypal_me": paypal_me,
            "paypal_email": paypal_email,
            "stripe_links": {k: v for k, v in stripe_links.items() if v},
            "wise_details": (saved.get("wise_details") or os.getenv("WISE_PAYMENT_DETAILS", "")).strip(),
            "usd_prices": _usd_prices(plan_connection),
            "yearly_usd_prices": YEARLY_USD_CENTS,
        }

    if admin_user is not None:
        @app.get("/api/admin/billing/config")
        def get_admin_billing_config(_: dict = Depends(admin_user)):
            saved = _load_payment_settings(plan_connection)
            key = saved.get("razorpay_key_id") or os.getenv("RAZORPAY_KEY_ID", "")
            return {
                "razorpay_key_id": key,
                "has_razorpay_secret": bool(saved.get("razorpay_key_secret") or os.getenv("RAZORPAY_KEY_SECRET", "")),
                "has_webhook_secret": bool(saved.get("razorpay_webhook_secret") or os.getenv("RAZORPAY_WEBHOOK_SECRET", "")),
                "enable_razorpay_intl": bool(saved.get("enable_razorpay_intl", 1)),
                "paypal_me": saved.get("paypal_me") or "",
                "paypal_email": saved.get("paypal_email") or "",
                "stripe_link_mini": saved.get("stripe_link_mini") or "",
                "stripe_link_starter": saved.get("stripe_link_starter") or "",
                "stripe_link_pro": saved.get("stripe_link_pro") or "",
                "wise_details": saved.get("wise_details") or "",
            }

        @app.post("/api/admin/billing/config")
        def save_admin_billing_config(body: PaymentConfigUpdate, _: dict = Depends(admin_user)):
            now_iso = datetime.now(timezone.utc).isoformat()
            with plan_connection() as db:
                _ensure_payment_settings_table(db)
                old = _load_payment_settings(plan_connection)
                db.execute(
                    """INSERT INTO payment_settings (
                           id, razorpay_key_id, razorpay_key_secret, razorpay_webhook_secret,
                           enable_razorpay_intl, paypal_me, paypal_email,
                           stripe_link_mini, stripe_link_starter, stripe_link_pro, wise_details, updated_at
                       ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                           razorpay_key_id=excluded.razorpay_key_id,
                           razorpay_key_secret=excluded.razorpay_key_secret,
                           razorpay_webhook_secret=excluded.razorpay_webhook_secret,
                           enable_razorpay_intl=excluded.enable_razorpay_intl,
                           paypal_me=excluded.paypal_me,
                           paypal_email=excluded.paypal_email,
                           stripe_link_mini=excluded.stripe_link_mini,
                           stripe_link_starter=excluded.stripe_link_starter,
                           stripe_link_pro=excluded.stripe_link_pro,
                           wise_details=excluded.wise_details,
                           updated_at=excluded.updated_at""",
                    (
                        body.razorpay_key_id.strip() or old.get("razorpay_key_id", ""),
                        body.razorpay_key_secret.strip() or old.get("razorpay_key_secret", ""),
                        body.razorpay_webhook_secret.strip() or old.get("razorpay_webhook_secret", ""),
                        int(bool(body.enable_razorpay_intl)),
                        body.paypal_me.strip().lstrip("@"),
                        body.paypal_email.strip(),
                        body.stripe_link_mini.strip(),
                        body.stripe_link_starter.strip(),
                        body.stripe_link_pro.strip(),
                        body.wise_details.strip(),
                        now_iso,
                    ),
                )
            return {"status": "saved"}

    @app.post("/api/billing/checkout")
    def checkout(body: CheckoutRequest, request: Request, user=Depends(current_user)):
        if not _allowed_checkout_origin(request.headers.get("origin", "")):
            raise HTTPException(403, "Open checkout from the ClipRaag Pricing page.")
        if not _billing_ready(plan_connection):
            raise HTTPException(503, "Card gateway keys are not configured in Admin yet. Use PayPal / Wise or add Razorpay keys in Admin.")
        user_id = user["sub"]
        _, name = PLANS[body.plan]
        if body.currency == "USD":
            amount = YEARLY_USD_CENTS.get(body.plan) if body.cycle == "yearly" else _usd_prices(plan_connection).get(body.plan)
            if amount is None:
                raise HTTPException(400, "USD checkout is not available for this plan.")
        else:
            amount = YEARLY_INR.get(body.plan) if body.cycle == "yearly" else PLANS[body.plan][0]

        reference = uuid.uuid4().hex
        expires = int(time.time()) + 1800
        with plan_connection() as db:
            _ensure_table(db)
            db.execute("BEGIN IMMEDIATE")
            account = db.execute("SELECT plan,pro_until FROM accounts WHERE user_id=?", (user_id,)).fetchone()
            if account and account[1] and datetime.fromisoformat(account[1]) > datetime.now(timezone.utc):
                if PLAN_RANK.get(account[0], 0) > PLAN_RANK[body.plan]:
                    raise HTTPException(409, "Your current plan is higher than this plan.")
            pending = db.execute(
                "SELECT plan,checkout_url,currency FROM billing_orders WHERE user_id=? AND paid_at IS NULL AND expires>? ORDER BY expires DESC LIMIT 1",
                (user_id, int(time.time())),
            ).fetchone()
            if pending:
                if pending[0] == body.plan and pending[1] and pending[2] == body.currency:
                    return {"checkout_url": pending[1]}
            db.execute("INSERT INTO billing_orders (reference,user_id,plan,amount,expires,currency,cycle) VALUES (?,?,?,?,?,?,?)",
                       (reference, user_id, body.plan, amount, expires, body.currency, body.cycle))

        creds = _credentials(plan_connection)
        duration_label = "365 days" if body.cycle == "yearly" else "30 days"
        link = _provider("POST", creds=creds, json={
            "amount": amount, "currency": body.currency, "accept_partial": False,
            "reference_id": reference, "expire_by": expires, "description": f"ClipRaag {name} - {duration_label}",
            "notify": {"sms": False, "email": False}, "reminder_enable": False,
            "callback_url": f"{PUBLIC_SITE}/pricing?payment={reference}", "callback_method": "get",
        })
        checkout_url = link.get("short_url") or ""
        parsed = urlsplit(checkout_url)
        if not (parsed.scheme == "https" and parsed.hostname in {"rzp.io", "razorpay.com", "pay.razorpay.com"}
                and isinstance(link.get("id"), str) and link["id"].startswith("plink_")):
            raise HTTPException(502, "The payment provider returned an invalid checkout link.")
        with plan_connection() as db:
            db.execute("UPDATE billing_orders SET link_id=?,checkout_url=? WHERE reference=?",
                       (link["id"], checkout_url, reference))
        return {"checkout_url": checkout_url}

    @app.get("/api/billing/orders/{reference}")
    def order_status(reference: str, user=Depends(current_user)):
        if not _billing_ready(plan_connection):
            raise HTTPException(503, "Payments are not available yet.")
        with plan_connection() as db:
            _ensure_table(db)
            row = db.execute("SELECT link_id,paid_at,expires FROM billing_orders WHERE reference=? AND user_id=?",
                             (reference, user["sub"])).fetchone()
        if not row:
            raise HTTPException(404, "Checkout not found.")
        if row[1]:
            return {"status": "paid"}
        if not row[0]:
            return {"status": "expired" if row[2] <= int(time.time()) else "pending"}
        link = _provider("GET", "/" + row[0], creds=_credentials(plan_connection))
        with plan_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            paid = _activate(db, link, user["sub"])
        return {"status": "paid" if paid else "expired" if link.get("status") in {"expired","cancelled"} else "pending"}

    @app.post("/api/billing/webhook")
    async def webhook(request: Request):
        if not _billing_ready(plan_connection):
            raise HTTPException(503, "Payments are not available yet.")
        raw = await request.body()
        wh_secret = _credentials(plan_connection)[2]
        if not wh_secret:
            raise HTTPException(503, "Webhook secret is not configured.")
        expected = hmac.new(wh_secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, request.headers.get("x-razorpay-signature", "")):
            raise HTTPException(401, "Invalid webhook signature.")
        try:
            message = json.loads(raw)
            if message["event"] != "payment_link.paid":
                return {"received": True}
            entity = message["payload"]["payment_link"]["entity"]
            if not isinstance(entity, dict):
                raise TypeError
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(400, "Invalid payment webhook.") from exc
        with plan_connection() as db:
            _ensure_table(db)
            db.execute("BEGIN IMMEDIATE")
            _activate(db, entity)
        return {"received": True}
