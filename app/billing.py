"""Razorpay hosted checkout for ClipRaag's one-time 30-day passes."""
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

PLANS = {"pro": (79900, "Creator"), "scale": (149900, "Agency")}
PLAN_RANK = {"free": 0, "pro": 1, "scale": 2}
PUBLIC_SITE = "https://clipcraft-ai-studio.pages.dev"
LINKS_API = "https://api.razorpay.com/v1/payment_links"


class CheckoutRequest(BaseModel):
    plan: Literal["pro", "scale"]
    currency: Literal["INR", "USD"] = "INR"


def _credentials():
    return (
        os.getenv("RAZORPAY_KEY_ID", "").strip(),
        os.getenv("RAZORPAY_KEY_SECRET", "").strip(),
        os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip(),
    )


def _billing_ready():
    key, secret, webhook = _credentials()
    return bool(os.getenv("CLIPRAAG_ENABLE_PAYMENTS") == "1" and key.startswith("rzp_live_") and secret and webhook)


def _usd_prices():
    if os.getenv("CLIPRAAG_ENABLE_USD") != "1":
        return {}
    prices = {}
    for plan in PLANS:
        value = os.getenv(f"CLIPRAAG_{plan.upper()}_USD_CENTS", "")
        if not value.isascii() or not value.isdecimal() or len(value) > 8 or int(value) <= 0:
            return {}
        prices[plan] = int(value)
    return prices


def _provider(method, link_id="", **kwargs):
    key, secret, _ = _credentials()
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
            expires INTEGER NOT NULL, paid_at TEXT, currency TEXT NOT NULL DEFAULT 'INR'
        )
    """)
    columns = "PRAGMA table_info(billing_orders)"
    if not any(row[1] == "currency" for row in db.execute(columns)):
        try:
            db.execute("ALTER TABLE billing_orders ADD COLUMN currency TEXT NOT NULL DEFAULT 'INR'")
        except sqlite3.OperationalError:
            if not any(row[1] == "currency" for row in db.execute(columns)):
                raise


def _activate(db, entity, owner=None):
    reference = entity.get("reference_id")
    if not isinstance(reference, str):
        return False
    row = db.execute(
        "SELECT user_id,plan,amount,link_id,paid_at,currency FROM billing_orders WHERE reference=?", (reference,)
    ).fetchone()
    if not row:
        return False
    user_id, plan, amount, link_id, paid_at, currency = row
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
            if PLAN_RANK.get(account[0], 0) > PLAN_RANK[plan]:
                plan = account[0]
    expiry += timedelta(days=30)
    db.execute(
        """INSERT INTO accounts (user_id,plan,pro_until) VALUES (?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,pro_until=excluded.pro_until""",
        (user_id, plan, expiry.isoformat()),
    )
    db.execute("UPDATE billing_orders SET paid_at=? WHERE reference=?", (now.isoformat(), reference))
    return True


def install_billing(app, current_user, plan_connection):
    @app.get("/api/billing/status")
    def billing_status():
        enabled = _billing_ready()
        return {"enabled": enabled, "usd_prices": _usd_prices() if enabled else {}}

    @app.post("/api/billing/checkout")
    def checkout(body: CheckoutRequest, request: Request, user=Depends(current_user)):
        if request.headers.get("origin") != PUBLIC_SITE:
            raise HTTPException(403, "Open checkout from the ClipRaag Pricing page.")
        if not _billing_ready():
            raise HTTPException(503, "Payments are not available yet.")
        user_id = user["sub"]
        amount, name = PLANS[body.plan]
        if body.currency == "USD":
            amount = _usd_prices().get(body.plan)
            if amount is None:
                raise HTTPException(400, "USD checkout is not available yet.")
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
                raise HTTPException(409, "You already have a pending checkout. Complete it or wait for it to expire.")
            db.execute("INSERT INTO billing_orders (reference,user_id,plan,amount,expires,currency) VALUES (?,?,?,?,?,?)",
                       (reference, user_id, body.plan, amount, expires, body.currency))
        link = _provider("POST", json={
            "amount": amount, "currency": body.currency, "accept_partial": False,
            "reference_id": reference, "expire_by": expires, "description": f"ClipRaag {name} - 30 days",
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
        if not _billing_ready():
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
        link = _provider("GET", "/" + row[0])
        with plan_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            paid = _activate(db, link, user["sub"])
        return {"status": "paid" if paid else "expired" if link.get("status") in {"expired","cancelled"} else "pending"}

    @app.post("/api/billing/webhook")
    async def webhook(request: Request):
        if not _billing_ready():
            raise HTTPException(503, "Payments are not available yet.")
        raw = await request.body()
        expected = hmac.new(_credentials()[2].encode(), raw, hashlib.sha256).hexdigest()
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
