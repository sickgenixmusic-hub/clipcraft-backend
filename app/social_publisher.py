"""Social media authentication (YouTube & Instagram), 1-click sharing, and post scheduling."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

log = logging.getLogger("creator_studio.social")


def _mask_secret(value: str) -> str:
    val = (value or "").strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "*" * len(val)
    return f"{val[:4]}...{val[-4:]}"


class SocialPublisher:
    """Manages YouTube & Instagram credentials, 1-click publishing, and scheduled queue."""

    def __init__(self, db_path: Path, jobs_dir: Path):
        self.db_path = db_path
        self.jobs_dir = jobs_dir
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._init_tables()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _ensure_column(db: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        cols = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @staticmethod
    def _validate_youtube_pair(client_id: str, client_secret: str) -> tuple[str, str]:
        cid = (client_id or "").strip()
        csec = (client_secret or "").strip()
        if cid.startswith("GOCSPX-") and csec.endswith(".apps.googleusercontent.com"):
            return csec, cid
        if cid.startswith("GOCSPX-"):
            raise ValueError(
                "Looks like Client Secret (GOCSPX-...) was pasted into Client ID. "
                "Put the .apps.googleusercontent.com ID in Client ID and GOCSPX-... in Client Secret."
            )
        return cid, csec

    @staticmethod
    def _serialize_channel(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        try:
            extra = json.loads(d.get("extra_json") or "{}")
        except Exception:
            extra = {}
        has_tok = bool(d.get("access_token") or d.get("refresh_token"))
        return {
            "id": d.get("id") or "",
            "platform": d.get("platform") or "",
            "label": d.get("label") or d.get("account_name") or "",
            "connected": bool(d.get("connected")) and has_tok,
            "account_name": d.get("account_name") or "",
            "account_id": d.get("account_id") or "",
            "client_id_masked": _mask_secret(d.get("client_id") or ""),
            "has_token": has_tok,
            "redirect_uri": d.get("redirect_uri") or "",
            "is_default": bool(d.get("is_default")),
            "created_at": d.get("created_at") or "",
            "updated_at": d.get("updated_at") or "",
            "extra": extra,
        }

    def _init_tables(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS social_accounts (
                    platform TEXT PRIMARY KEY,
                    connected INTEGER NOT NULL DEFAULT 0,
                    account_name TEXT DEFAULT '',
                    account_id TEXT DEFAULT '',
                    client_id TEXT DEFAULT '',
                    client_secret TEXT DEFAULT '',
                    access_token TEXT DEFAULT '',
                    refresh_token TEXT DEFAULT '',
                    redirect_uri TEXT DEFAULT '',
                    extra_json TEXT DEFAULT '{}',
                    updated_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS social_channels (
                    id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    label TEXT DEFAULT '',
                    connected INTEGER NOT NULL DEFAULT 0,
                    account_name TEXT DEFAULT '',
                    account_id TEXT DEFAULT '',
                    client_id TEXT DEFAULT '',
                    client_secret TEXT DEFAULT '',
                    access_token TEXT DEFAULT '',
                    refresh_token TEXT DEFAULT '',
                    redirect_uri TEXT DEFAULT '',
                    extra_json TEXT DEFAULT '{}',
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_posts (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    clip_number INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    hashtags TEXT DEFAULT '',
                    instagram_caption TEXT DEFAULT '',
                    privacy_status TEXT DEFAULT 'public',
                    category_id TEXT DEFAULT '20',
                    scheduled_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    published_url TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    created_by TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            self._ensure_column(db, "scheduled_posts", "target_account_id", "TEXT DEFAULT ''")
            self._ensure_column(db, "scheduled_posts", "target_account_name", "TEXT DEFAULT ''")
            self._ensure_column(db, "scheduled_posts", "post_type", "TEXT DEFAULT 'short'")
            self._ensure_column(db, "scheduled_posts", "media_path", "TEXT DEFAULT ''")
            self._ensure_column(db, "scheduled_posts", "thumbnail_path", "TEXT DEFAULT ''")
            self._ensure_column(db, "scheduled_posts", "publish_at", "TEXT DEFAULT ''")
            self._ensure_column(db, "scheduled_posts", "first_comment", "TEXT DEFAULT ''")
            self._ensure_column(db, "scheduled_posts", "playlist_name", "TEXT DEFAULT ''")
            self._ensure_column(db, "scheduled_posts", "comment_posted", "INTEGER DEFAULT 0")
            self._ensure_column(db, "scheduled_posts", "default_language", "TEXT DEFAULT ''")

            existing_channels = db.execute("SELECT COUNT(*) FROM social_channels").fetchone()[0]
            if existing_channels == 0:
                legacy_rows = db.execute("SELECT * FROM social_accounts").fetchall()
                for leg in legacy_rows:
                    d = dict(leg)
                    plat = (d.get("platform") or "").lower().strip()
                    if plat not in ("youtube", "instagram"):
                        continue
                    has_tok = bool(d.get("access_token") or d.get("refresh_token"))
                    db.execute(
                        """INSERT OR IGNORE INTO social_channels (
                               id, platform, label, connected, account_name, account_id,
                               client_id, client_secret, access_token, refresh_token,
                               redirect_uri, extra_json, is_default, created_at, updated_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                        (
                            f"{plat}_default",
                            plat,
                            d.get("account_name") or "",
                            int(bool(d.get("connected")) and has_tok),
                            d.get("account_name") or "",
                            d.get("account_id") or "",
                            d.get("client_id") or "",
                            d.get("client_secret") or "",
                            d.get("access_token") or "",
                            d.get("refresh_token") or "",
                            d.get("redirect_uri") or "",
                            d.get("extra_json") or "{}",
                            d.get("updated_at") or now_iso,
                            d.get("updated_at") or now_iso,
                        ),
                    )

    def start_scheduler(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._scheduler_loop,
            name="social-scheduler",
            daemon=True,
        )
        self._worker_thread.start()

    def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                with self._connect() as db:
                    due = db.execute(
                        """SELECT * FROM scheduled_posts
                           WHERE status = 'scheduled' AND scheduled_at <= ?
                           ORDER BY scheduled_at ASC LIMIT 5""",
                        (now_iso,),
                    ).fetchall()
                for row in due:
                    self._execute_scheduled_row(dict(row))
                self._flush_pending_youtube_comments()
            except Exception as exc:
                log.warning("Social scheduler loop error: %s", exc)
            self._stop_event.wait(20.0)

    def _resolve_channel_row(self, db: sqlite3.Connection, platform: str, target_id: str = "") -> dict[str, Any]:
        plat = platform.lower().strip()
        tid = (target_id or "").strip()
        if tid and tid != "new":
            row = db.execute(
                "SELECT * FROM social_channels WHERE id = ? AND platform = ?",
                (tid, plat),
            ).fetchone()
            if row:
                return dict(row)
        row = db.execute(
            """SELECT * FROM social_channels
               WHERE platform = ?
               ORDER BY connected DESC, is_default DESC, created_at ASC
               LIMIT 1""",
            (plat,),
        ).fetchone()
        if row:
            return dict(row)
        leg = db.execute("SELECT * FROM social_accounts WHERE platform = ?", (plat,)).fetchone()
        return dict(leg) if leg else {}

    def _resolve_oauth_creds(self, db: sqlite3.Connection, platform: str, target_id: str = "") -> tuple[str, str]:
        """Find OAuth client_id and client_secret from target slot, sibling slots, or env."""
        plat = platform.lower().strip()
        candidates: list[dict[str, Any]] = []
        tid = (target_id or "").strip()
        if tid and tid != "new":
            row = db.execute("SELECT * FROM social_channels WHERE id = ? AND platform = ?", (tid, plat)).fetchone()
            if row:
                candidates.append(dict(row))
        for row in db.execute(
            "SELECT * FROM social_channels WHERE platform = ? ORDER BY updated_at DESC, is_default DESC, created_at DESC",
            (plat,),
        ).fetchall():
            candidates.append(dict(row))
        leg = db.execute("SELECT * FROM social_accounts WHERE platform = ?", (plat,)).fetchone()
        if leg:
            candidates.append(dict(leg))

        cid = ""
        csec = ""
        for item in candidates:
            raw_id = (item.get("client_id") or "").strip()
            raw_sec = (item.get("client_secret") or "").strip()
            if plat == "youtube" and raw_id.startswith("GOCSPX-"):
                continue
            if raw_id and not cid:
                cid = raw_id
            if raw_sec and not csec:
                csec = raw_sec
            if cid and csec:
                break

        if plat == "youtube":
            cid = cid or os.environ.get("YOUTUBE_OAUTH_CLIENT_ID") or os.environ.get("GOOGLE_CLIENT_ID") or ""
            csec = csec or os.environ.get("YOUTUBE_OAUTH_CLIENT_SECRET") or os.environ.get("GOOGLE_CLIENT_SECRET") or ""
        else:
            cid = cid or os.environ.get("INSTAGRAM_APP_ID") or os.environ.get("META_APP_ID") or ""
            csec = csec or os.environ.get("INSTAGRAM_APP_SECRET") or os.environ.get("META_APP_SECRET") or ""
        return cid.strip(), csec.strip()

    def _sync_legacy_account(self, db: sqlite3.Connection, platform: str) -> None:
        """Keep legacy social_accounts aligned with the primary channel row."""
        plat = platform.lower().strip()
        row = self._resolve_channel_row(db, plat)
        if not row:
            return
        has_tok = bool(row.get("access_token") or row.get("refresh_token"))
        now_iso = datetime.now(timezone.utc).isoformat()
        db.execute(
            """INSERT INTO social_accounts (
                   platform, connected, account_name, account_id,
                   client_id, client_secret, access_token, refresh_token,
                   redirect_uri, extra_json, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(platform) DO UPDATE SET
                   connected = excluded.connected,
                   account_name = excluded.account_name,
                   account_id = excluded.account_id,
                   client_id = excluded.client_id,
                   client_secret = excluded.client_secret,
                   access_token = excluded.access_token,
                   refresh_token = excluded.refresh_token,
                   redirect_uri = excluded.redirect_uri,
                   extra_json = excluded.extra_json,
                   updated_at = excluded.updated_at""",
            (
                plat,
                int(bool(row.get("connected")) and has_tok),
                row.get("account_name") or "",
                row.get("account_id") or "",
                row.get("client_id") or "",
                row.get("client_secret") or "",
                row.get("access_token") or "",
                row.get("refresh_token") or "",
                row.get("redirect_uri") or "",
                row.get("extra_json") or "{}",
                row.get("updated_at") or now_iso,
            ),
        )

    def get_channel(self, platform: str, target_id: str = "") -> dict[str, Any] | None:
        plat = platform.lower().strip()
        with self._connect() as db:
            row = self._resolve_channel_row(db, plat, target_id=target_id)
        return self._serialize_channel(row) if row else None

    def get_accounts_summary(self) -> dict[str, Any]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM social_channels ORDER BY is_default DESC, connected DESC, created_at ASC"
            ).fetchall()
        yt_channels = [self._serialize_channel(r) for r in rows if r["platform"] == "youtube"]
        ig_channels = [self._serialize_channel(r) for r in rows if r["platform"] == "instagram"]

        result: dict[str, Any] = {}
        for plat, items in (("youtube", yt_channels), ("instagram", ig_channels)):
            connected_items = [c for c in items if c["connected"]]
            primary = next((c for c in connected_items if c["is_default"]), None) or (
                connected_items[0] if connected_items else (items[0] if items else {})
            )
            result[plat] = {
                "platform": plat,
                "connected": bool(connected_items),
                "connected_count": len(connected_items),
                "account_name": primary.get("account_name") or "",
                "account_id": primary.get("account_id") or "",
                "default_channel_id": primary.get("id") or "",
                "client_id_masked": primary.get("client_id_masked") or "",
                "has_token": bool(connected_items),
                "redirect_uri": primary.get("redirect_uri") or "",
                "updated_at": primary.get("updated_at") or "",
                "extra": primary.get("extra") or {},
            }
        result["youtube_channels"] = yt_channels
        result["instagram_channels"] = ig_channels
        return result

    def save_account(
        self,
        platform: str,
        *,
        target_id: str = "",
        label: str = "",
        is_default: bool = False,
        account_name: str = "",
        account_id: str = "",
        client_id: str = "",
        client_secret: str = "",
        access_token: str = "",
        refresh_token: str = "",
        redirect_uri: str = "",
        extra: dict | None = None,
    ) -> dict[str, Any]:
        plat = platform.lower().strip()
        if plat not in ("youtube", "instagram"):
            raise ValueError("Unsupported platform")

        tid = (target_id or "").strip()
        acc_id_clean = account_id.strip()
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._connect() as db:
            old: dict[str, Any] = {}
            resolved_id = ""
            if tid and tid != "new":
                row = db.execute("SELECT * FROM social_channels WHERE id = ? AND platform = ?", (tid, plat)).fetchone()
                if row:
                    old = dict(row)
                resolved_id = tid
            if not resolved_id and acc_id_clean:
                row = db.execute(
                    "SELECT * FROM social_channels WHERE platform = ? AND account_id = ?",
                    (plat, acc_id_clean),
                ).fetchone()
                if row:
                    old = dict(row)
                    resolved_id = row["id"]
            if not resolved_id:
                empty_slot = db.execute(
                    """SELECT * FROM social_channels
                       WHERE platform = ? AND account_id = '' AND access_token = '' AND refresh_token = ''
                       ORDER BY is_default DESC, created_at ASC LIMIT 1""",
                    (plat,),
                ).fetchone()
                if empty_slot and (tid == "" or tid == "new" and acc_id_clean):
                    old = dict(empty_slot)
                    resolved_id = empty_slot["id"]
            if not resolved_id:
                if acc_id_clean:
                    resolved_id = f"{plat}_{re.sub(r'[^a-zA-Z0-9_-]', '', acc_id_clean)[:14].lower()}"
                else:
                    existing_cnt = db.execute("SELECT COUNT(*) FROM social_channels WHERE platform = ?", (plat,)).fetchone()[0]
                    resolved_id = f"{plat}_default" if existing_cnt == 0 else f"{plat}_{uuid.uuid4().hex[:8]}"

            if plat == "youtube":
                cid_clean, csec_clean = self._validate_youtube_pair(client_id, client_secret)
                old_cid = (old.get("client_id") or "").strip()
                if old_cid.startswith("GOCSPX-"):
                    old_cid = ""
                merged_client_id = cid_clean or old_cid
                merged_client_secret = csec_clean or (old.get("client_secret") or "")
            else:
                merged_client_id = client_id.strip() or (old.get("client_id") or "")
                merged_client_secret = client_secret.strip() or (old.get("client_secret") or "")

            merged_access = access_token.strip() or (old.get("access_token") or "")
            merged_refresh = refresh_token.strip() or (old.get("refresh_token") or "")
            merged_name = account_name.strip() or (old.get("account_name") or "")
            merged_id = acc_id_clean or (old.get("account_id") or "")
            merged_label = label.strip() or merged_name or (old.get("label") or "")
            merged_redirect = redirect_uri.strip() or (old.get("redirect_uri") or "")
            old_extra = json.loads(old.get("extra_json") or "{}")
            if extra:
                old_extra.update(extra)

            is_connected = int(bool(merged_access or merged_refresh))
            has_default = db.execute(
                "SELECT COUNT(*) FROM social_channels WHERE platform = ? AND is_default = 1 AND connected = 1",
                (plat,),
            ).fetchone()[0]
            make_default = bool(is_default or old.get("is_default") or (is_connected and has_default == 0))
            if make_default:
                db.execute("UPDATE social_channels SET is_default = 0 WHERE platform = ?", (plat,))

            created_at = old.get("created_at") or now_iso
            db.execute(
                """INSERT INTO social_channels (
                       id, platform, label, connected, account_name, account_id,
                       client_id, client_secret, access_token, refresh_token,
                       redirect_uri, extra_json, is_default, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       label = excluded.label,
                       connected = excluded.connected,
                       account_name = excluded.account_name,
                       account_id = excluded.account_id,
                       client_id = excluded.client_id,
                       client_secret = excluded.client_secret,
                       access_token = excluded.access_token,
                       refresh_token = excluded.refresh_token,
                       redirect_uri = excluded.redirect_uri,
                       extra_json = excluded.extra_json,
                       is_default = excluded.is_default,
                       updated_at = excluded.updated_at""",
                (
                    resolved_id,
                    plat,
                    merged_label[:80],
                    is_connected,
                    merged_name,
                    merged_id,
                    merged_client_id,
                    merged_client_secret,
                    merged_access,
                    merged_refresh,
                    merged_redirect,
                    json.dumps(old_extra),
                    1 if make_default else 0,
                    created_at,
                    now_iso,
                ),
            )
            # Keep sibling unconnected OAuth slots & legacy account synced with latest saved credentials
            if plat == "youtube" and csec_clean:
                db.execute(
                    """UPDATE social_channels SET client_id = COALESCE(NULLIF(?, ''), client_id), client_secret = ?, updated_at = ?
                       WHERE platform = 'youtube' AND connected = 0""",
                    (cid_clean, csec_clean, now_iso),
                )
            self._sync_legacy_account(db, plat)
            saved_row = db.execute("SELECT * FROM social_channels WHERE id = ?", (resolved_id,)).fetchone()
        return self._serialize_channel(saved_row)

    def set_default_channel(self, channel_row_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM social_channels WHERE id = ?", (channel_row_id,)).fetchone()
            if not row:
                return None
            plat = row["platform"]
            db.execute("UPDATE social_channels SET is_default = 0 WHERE platform = ?", (plat,))
            db.execute(
                "UPDATE social_channels SET is_default = 1, updated_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), channel_row_id),
            )
            self._sync_legacy_account(db, plat)
            updated = db.execute("SELECT * FROM social_channels WHERE id = ?", (channel_row_id,)).fetchone()
        return self._serialize_channel(updated)

    def disconnect_account(self, platform_or_id: str, delete_row: bool = False) -> dict[str, Any]:
        key = (platform_or_id or "").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as db:
            row = db.execute("SELECT * FROM social_channels WHERE id = ?", (key,)).fetchone()
            if row:
                plat = row["platform"]
                if delete_row:
                    db.execute("DELETE FROM social_channels WHERE id = ?", (key,))
                else:
                    db.execute(
                        """UPDATE social_channels
                           SET connected = 0, account_name = '', account_id = '',
                               client_id = '', client_secret = '',
                               access_token = '', refresh_token = '', updated_at = ?
                           WHERE id = ?""",
                        (now_iso, key),
                    )
                rem = db.execute("SELECT COUNT(*) FROM social_channels WHERE platform = ?", (plat,)).fetchone()[0]
                if rem == 0:
                    db.execute(
                        """UPDATE social_accounts
                           SET connected = 0, account_name = '', account_id = '',
                               client_id = '', client_secret = '',
                               access_token = '', refresh_token = '', updated_at = ?
                           WHERE platform = ?""",
                        (now_iso, plat),
                    )
                self._sync_legacy_account(db, plat)
                return self.get_accounts_summary().get(plat, {"platform": plat, "connected": False})

            plat = key.lower()
            db.execute(
                """UPDATE social_channels
                   SET connected = 0, account_name = '', account_id = '',
                       access_token = '', refresh_token = '', updated_at = ?
                   WHERE platform = ?""",
                (now_iso, plat),
            )
            self._sync_legacy_account(db, plat)
        return self.get_accounts_summary().get(plat, {"platform": plat, "connected": False})

    def build_oauth_url(self, platform: str, redirect_uri: str, state: str, target_id: str = "") -> str:
        plat = platform.lower().strip()
        with self._connect() as db:
            client_id, _ = self._resolve_oauth_creds(db, plat, target_id=target_id)

        if plat == "youtube":
            if client_id.startswith("GOCSPX-"):
                raise ValueError(
                    "Client Secret (GOCSPX-...) is saved in Client ID. "
                    "Open API / Token Config and enter the .apps.googleusercontent.com Client ID first."
                )
            if not client_id:
                raise ValueError("YouTube OAuth Client ID is not configured yet.")
            params = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": (
                    "https://www.googleapis.com/auth/youtube.upload "
                    "https://www.googleapis.com/auth/youtube.readonly "
                    "https://www.googleapis.com/auth/youtube.force-ssl"
                ),
                "access_type": "offline",
                "prompt": "select_account consent",
                "state": state,
            }
            return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"

        if plat == "instagram":
            if not client_id:
                raise ValueError("Instagram / Meta App ID is not configured yet.")
            params = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "instagram_basic,instagram_content_publish,pages_show_list,pages_read_engagement",
                "state": state,
            }
            return f"https://www.facebook.com/v21.0/dialog/oauth?{urlencode(params)}"

        raise ValueError("Unsupported platform")

    def exchange_oauth_code(self, platform: str, code: str, redirect_uri: str, target_id: str = "") -> dict[str, Any]:
        plat = platform.lower().strip()
        with self._connect() as db:
            client_id, client_secret = self._resolve_oauth_creds(db, plat, target_id=target_id)

        if plat == "youtube":
            if not client_id or not client_secret:
                raise ValueError("YouTube OAuth Client ID and Client Secret are required for OAuth exchange.")

            token_res = requests.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
                timeout=15,
            )
            token_data = token_res.json()
            if not token_res.ok or "access_token" not in token_data:
                raise ValueError(token_data.get("error_description") or "YouTube OAuth token exchange failed")

            access_token = token_data["access_token"]
            refresh_token = token_data.get("refresh_token", "")
            channel_title = "YouTube Channel"
            channel_id = ""
            try:
                ch_res = requests.get(
                    "https://www.googleapis.com/youtube/v3/channels",
                    params={"part": "snippet", "mine": "true"},
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=10,
                )
                if ch_res.ok:
                    items = ch_res.json().get("items") or []
                    if items:
                        channel_id = items[0].get("id", "")
                        channel_title = items[0].get("snippet", {}).get("title") or channel_title
            except Exception as exc:
                log.warning("YouTube channel profile fetch failed: %s", exc)

            return self.save_account(
                "youtube",
                target_id=target_id,
                account_name=channel_title,
                account_id=channel_id,
                client_id=client_id,
                client_secret=client_secret,
                access_token=access_token,
                refresh_token=refresh_token,
                redirect_uri=redirect_uri,
            )

        if plat == "instagram":
            if not client_id or not client_secret:
                raise ValueError("Instagram App ID and App Secret are required for OAuth exchange.")

            token_res = requests.get(
                "https://graph.facebook.com/v21.0/oauth/access_token",
                params={
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "client_secret": client_secret,
                    "code": code,
                },
                timeout=15,
            )
            token_data = token_res.json()
            if not token_res.ok or "access_token" not in token_data:
                raise ValueError(token_data.get("error", {}).get("message") or "Instagram OAuth failed")

            access_token = token_data["access_token"]
            ig_id = ""
            ig_username = "Instagram Creator"
            try:
                pages = requests.get(
                    "https://graph.facebook.com/v21.0/me/accounts",
                    params={"fields": "instagram_business_account{id,username}", "access_token": access_token},
                    timeout=10,
                ).json()
                for page in pages.get("data", []):
                    ig_acc = page.get("instagram_business_account")
                    if ig_acc:
                        ig_id = ig_acc.get("id", "")
                        ig_username = ig_acc.get("username") or ig_username
                        break
            except Exception as exc:
                log.warning("Instagram page lookup failed: %s", exc)

            return self.save_account(
                "instagram",
                target_id=target_id,
                account_name=ig_username,
                account_id=ig_id,
                client_id=client_id,
                client_secret=client_secret,
                access_token=access_token,
                redirect_uri=redirect_uri,
            )

        raise ValueError("Unsupported platform")

    def _clip_file(self, job_id: str, clip_number: int) -> Path | None:
        job_dir = self.jobs_dir / job_id
        for candidate in (
            job_dir / "clips_with_captions" / f"clip_{clip_number}_captioned.mp4",
            job_dir / "clips" / f"clip_{clip_number}.mp4",
        ):
            if candidate.is_file():
                return candidate
        return None

    def _build_youtube_client(self, acc: dict[str, Any]) -> Any:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from googleapiclient.discovery import build

        access_token = (acc.get("access_token") or "").strip()
        refresh_token = (acc.get("refresh_token") or "").strip()
        client_id = (acc.get("client_id") or os.environ.get("YOUTUBE_OAUTH_CLIENT_ID") or "").strip()
        client_secret = (acc.get("client_secret") or os.environ.get("YOUTUBE_OAUTH_CLIENT_SECRET") or "").strip()

        if not access_token and not refresh_token:
            raise RuntimeError("YouTube account has no OAuth token. Connect YouTube in Admin first.")

        creds = Credentials(
            token=access_token or None,
            refresh_token=refresh_token or None,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id or None,
            client_secret=client_secret or None,
        )
        if (not creds.valid) and creds.refresh_token:
            creds.refresh(GoogleAuthRequest())
            self.save_account(
                "youtube",
                target_id=str(acc.get("id") or ""),
                access_token=creds.token or "",
            )
        return build("youtube", "v3", credentials=creds)

    def _attach_youtube_playlist(self, youtube: Any, vid_id: str, playlist_name: str) -> None:
        title = (playlist_name or "").strip()[:120]
        if not title or not vid_id:
            return
        try:
            pl_id = ""
            res = youtube.playlists().list(part="snippet", mine=True, maxResults=50).execute()
            for item in res.get("items") or []:
                snip = item.get("snippet") or {}
                if str(snip.get("title") or "").strip().lower() == title.lower():
                    pl_id = str(item.get("id") or "")
                    break
            if not pl_id:
                created = youtube.playlists().insert(
                    part="snippet,status",
                    body={"snippet": {"title": title}, "status": {"privacyStatus": "public"}},
                ).execute()
                pl_id = str(created.get("id") or "")
            if pl_id:
                youtube.playlistItems().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "playlistId": pl_id,
                            "resourceId": {"kind": "youtube#video", "videoId": vid_id},
                        }
                    },
                ).execute()
        except Exception as exc:
            log.info("YouTube playlist attach skipped (%s -> %s): %s", vid_id, title, exc)

    def _post_youtube_comment(self, youtube: Any, vid_id: str, comment_text: str) -> str:
        """Post top-level comment on a public YouTube video. Returns 'ok', 'retry', or 'skip'."""
        txt = (comment_text or "").strip()[:1500]
        if not txt or not vid_id:
            return "skip"
        try:
            youtube.commentThreads().insert(
                part="snippet",
                body={
                    "snippet": {
                        "videoId": vid_id,
                        "topLevelComment": {"snippet": {"textOriginal": txt}},
                    }
                },
            ).execute()
            return "ok"
        except Exception as exc:
            msg = str(exc).lower()
            if "insufficient" in msg or "forbidden" in msg or "scope" in msg or "401" in msg:
                log.info("YouTube auto-comment skipped (%s — reconnect YouTube for youtube.force-ssl): %s", vid_id, exc)
                return "skip"
            log.info("YouTube auto-comment deferred (%s): %s", vid_id, exc)
            return "retry"

    def _flush_pending_youtube_comments(self) -> None:
        now = datetime.now(timezone.utc)
        with self._connect() as db:
            rows = db.execute(
                """SELECT * FROM scheduled_posts
                   WHERE platform = 'youtube'
                     AND status = 'published'
                     AND COALESCE(comment_posted, 0) = 0
                     AND COALESCE(first_comment, '') != ''
                     AND COALESCE(published_url, '') != ''
                   ORDER BY updated_at ASC LIMIT 5"""
            ).fetchall()
        for r in rows:
            row = dict(r)
            pub_raw = (row.get("publish_at") or "").strip()
            if pub_raw:
                try:
                    dt_pub = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                    if dt_pub.tzinfo is None:
                        dt_pub = dt_pub.replace(tzinfo=timezone.utc)
                    if dt_pub + timedelta(minutes=1) > now:
                        continue
                except Exception:
                    pass
            m_vid = re.search(r"(?:v=|/shorts/)([A-Za-z0-9_-]{6,})", str(row.get("published_url") or ""))
            if not m_vid:
                with self._connect() as db:
                    db.execute("UPDATE scheduled_posts SET comment_posted = -1 WHERE id = ?", (row["id"],))
                continue
            try:
                with self._connect() as db:
                    acc = self._resolve_channel_row(db, "youtube", target_id=(row.get("target_account_id") or "").strip())
                youtube = self._build_youtube_client(acc)
                res = self._post_youtube_comment(youtube, m_vid.group(1), str(row.get("first_comment") or ""))
                if res in ("ok", "skip"):
                    with self._connect() as db:
                        db.execute(
                            "UPDATE scheduled_posts SET comment_posted = ? WHERE id = ?",
                            (1 if res == "ok" else -1, row["id"]),
                        )
            except Exception as exc:
                log.info("Deferred comment check skipped for %s: %s", row["id"], exc)

    def _publish_youtube(self, row: dict[str, Any], acc: dict[str, Any], clip_path: Path) -> str:
        from googleapiclient.http import MediaFileUpload

        youtube = self._build_youtube_client(acc)
        tags = json.loads(row.get("tags_json") or "[]")
        hashtags = (row.get("hashtags") or "").strip()
        desc = (row.get("description") or "").strip()
        if hashtags and hashtags not in desc:
            desc = f"{desc}\n\n{hashtags}".strip()

        is_long = (row.get("post_type") or "short").lower() == "long"
        title = (row.get("title") or ("Unseen Tech Mystery" if is_long else "Viral Clip #Shorts")).strip()
        if (not is_long) and "#shorts" not in title.lower() and len(title) <= 92:
            title = f"{title} #Shorts"

        default_cat = "28" if is_long else "20"
        status_body: dict[str, Any] = {
            "privacyStatus": row.get("privacy_status") or "public",
            "selfDeclaredMadeForKids": False,
        }
        pub_at_raw = (row.get("publish_at") or "").strip()
        if pub_at_raw:
            try:
                dt_pub = datetime.fromisoformat(pub_at_raw.replace("Z", "+00:00"))
                if dt_pub.tzinfo is None:
                    dt_pub = dt_pub.replace(tzinfo=timezone.utc)
                if dt_pub > datetime.now(timezone.utc) + timedelta(minutes=2):
                    status_body["privacyStatus"] = "private"
                    status_body["publishAt"] = dt_pub.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception as exc:
                log.warning("Invalid publish_at %r: %s", pub_at_raw, exc)
        snippet_body: dict[str, Any] = {
            "title": title[:100],
            "description": desc[:5000],
            "tags": [str(t)[:40] for t in tags[:15]],
            "categoryId": row.get("category_id") or default_cat,
        }
        def_lang = str(row.get("default_language") or "").strip().lower()
        if def_lang in ("en", "hi", "gu"):
            snippet_body["defaultLanguage"] = def_lang
            snippet_body["defaultAudioLanguage"] = def_lang
        body = {
            "snippet": snippet_body,
            "status": status_body,
        }
        chunk_bytes = 8 * 1024 * 1024 if is_long else -1
        media = MediaFileUpload(str(clip_path), chunksize=chunk_bytes, resumable=True)
        req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        resp = req.execute()
        vid_id = resp.get("id", "")
        thumb_str = (row.get("thumbnail_path") or "").strip()
        if vid_id and thumb_str and Path(thumb_str).is_file():
            try:
                t_mime = "image/jpeg" if thumb_str.lower().endswith((".jpg", ".jpeg")) else "image/png"
                youtube.thumbnails().set(
                    videoId=vid_id,
                    media_body=MediaFileUpload(thumb_str, mimetype=t_mime),
                ).execute()
            except Exception as thumb_exc:
                log.warning("Custom thumbnail upload skipped (%s): %s", vid_id, thumb_exc)
        if not vid_id:
            return ""
        pl_name = (row.get("playlist_name") or "").strip()
        if pl_name:
            self._attach_youtube_playlist(youtube, vid_id, pl_name)
        first_comment = (row.get("first_comment") or "").strip()
        if first_comment and status_body.get("privacyStatus") == "public":
            c_res = self._post_youtube_comment(youtube, vid_id, first_comment)
            if c_res in ("ok", "skip"):
                with self._connect() as db:
                    db.execute(
                        "UPDATE scheduled_posts SET comment_posted = ? WHERE id = ?",
                        (1 if c_res == "ok" else -1, row["id"]),
                    )
        return f"https://www.youtube.com/watch?v={vid_id}" if is_long else f"https://youtube.com/shorts/{vid_id}"

    def _publish_instagram(self, row: dict[str, Any], acc: dict[str, Any], public_base_url: str = "") -> str:
        ig_id = (acc.get("account_id") or "").strip()
        token = (acc.get("access_token") or "").strip()
        if not ig_id or not token:
            raise RuntimeError("Instagram Business ID and Access Token are required in Admin Social Login.")

        base = (
            public_base_url
            or os.environ.get("PUBLIC_API_URL")
            or os.environ.get("PUBLIC_SITE_URL")
            or "https://clipcraft-ai-studio.pages.dev"
        ).rstrip("/")
        if not base.startswith("http"):
            raise RuntimeError("PUBLIC_API_URL must be an HTTPS URL for Instagram Graph API Reels ingestion.")

        video_url = f"{base}/api/jobs/{row['job_id']}/clips/{row['clip_number']}"
        caption_parts = [
            (row.get("instagram_caption") or row.get("description") or row.get("title") or "").strip(),
            (row.get("hashtags") or "").strip(),
        ]
        caption = "\n\n".join(p for p in caption_parts if p)[:2200]

        create_res = requests.post(
            f"https://graph.facebook.com/v21.0/{ig_id}/media",
            data={
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "share_to_feed": "true",
                "access_token": token,
            },
            timeout=25,
        )
        create_data = create_res.json()
        if not create_res.ok or "id" not in create_data:
            err_msg = create_data.get("error", {}).get("message") or create_res.text[:300]
            raise RuntimeError(f"Instagram container creation failed: {err_msg}")

        creation_id = create_data["id"]
        # Wait briefly for IG media container readiness
        for _ in range(10):
            status_res = requests.get(
                f"https://graph.facebook.com/v21.0/{creation_id}",
                params={"fields": "status_code", "access_token": token},
                timeout=10,
            ).json()
            code = status_res.get("status_code")
            if code == "FINISHED":
                break
            if code == "ERROR":
                raise RuntimeError("Instagram failed to process the video container.")
            time.sleep(3)

        pub_res = requests.post(
            f"https://graph.facebook.com/v21.0/{ig_id}/media_publish",
            data={"creation_id": creation_id, "access_token": token},
            timeout=25,
        )
        pub_data = pub_res.json()
        if not pub_res.ok or "id" not in pub_data:
            err_msg = pub_data.get("error", {}).get("message") or pub_res.text[:300]
            raise RuntimeError(f"Instagram publish failed: {err_msg}")
        return f"https://www.instagram.com/reel/{pub_data['id']}/"

    def count_youtube_uploads_for_date(self, utc_date_prefix: str, target_account_id: str = "") -> int:
        """Count scheduled or published YouTube posts for a YYYY-MM-DD date to protect daily API quota."""
        with self._connect() as db:
            if target_account_id:
                row = db.execute(
                    """SELECT COUNT(*) FROM scheduled_posts
                       WHERE platform = 'youtube'
                         AND target_account_id = ?
                         AND status IN ('scheduled', 'publishing', 'published')
                         AND substr(scheduled_at, 1, 10) = ?""",
                    (target_account_id.strip(), utc_date_prefix[:10]),
                ).fetchone()
            else:
                row = db.execute(
                    """SELECT COUNT(*) FROM scheduled_posts
                       WHERE platform = 'youtube'
                         AND status IN ('scheduled', 'publishing', 'published')
                         AND substr(scheduled_at, 1, 10) = ?""",
                    (utc_date_prefix[:10],),
                ).fetchone()
        return int(row[0] if row else 0)

    def _execute_scheduled_row(self, row: dict[str, Any], public_base_url: str = "") -> dict[str, Any]:
        post_id = row["id"]
        plat = row["platform"]
        target_acc_id = (row.get("target_account_id") or "").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as db:
            db.execute(
                "UPDATE scheduled_posts SET status = 'publishing', updated_at = ? WHERE id = ?",
                (now_iso, post_id),
            )
            acc = self._resolve_channel_row(db, plat, target_id=target_acc_id)
        explicit_media = (row.get("media_path") or "").strip()
        clip_path = Path(explicit_media) if explicit_media and Path(explicit_media).is_file() else self._clip_file(row["job_id"], int(row["clip_number"]))

        try:
            has_tok = bool(acc.get("access_token") or acc.get("refresh_token"))
            if not acc or not acc.get("connected") or not has_tok:
                raise RuntimeError(f"{plat.title()} account is not logged in. Connect it in Admin -> Social Login.")
            if clip_path is None:
                raise RuntimeError("Clip MP4 file no longer exists on server.")

            if plat == "youtube":
                published_url = self._publish_youtube(row, acc, clip_path)
            elif plat == "instagram":
                published_url = self._publish_instagram(row, acc, public_base_url=public_base_url)
            else:
                raise RuntimeError(f"Unsupported platform: {plat}")

            done_iso = datetime.now(timezone.utc).isoformat()
            with self._connect() as db:
                db.execute(
                    """UPDATE scheduled_posts
                       SET status = 'published', published_url = ?, error_message = '', updated_at = ?
                       WHERE id = ?""",
                    (published_url, done_iso, post_id),
                )
        except Exception as exc:
            err_iso = datetime.now(timezone.utc).isoformat()
            with self._connect() as db:
                db.execute(
                    """UPDATE scheduled_posts
                       SET status = 'failed', error_message = ?, updated_at = ?
                       WHERE id = ?""",
                    (str(exc)[:1000], err_iso, post_id),
                )
        return self.get_post(post_id) or row

    def create_or_publish(
        self,
        *,
        job_id: str,
        clip_number: int,
        platforms: list[str],
        title: str,
        description: str = "",
        tags: list[str] | None = None,
        hashtags: str = "",
        instagram_caption: str = "",
        privacy_status: str = "public",
        category_id: str = "20",
        scheduled_at: str | None = None,
        created_by: str = "",
        public_base_url: str = "",
        target_accounts: dict[str, str] | None = None,
        post_type: str = "short",
        media_path: str = "",
        thumbnail_path: str = "",
        publish_at: str = "",
        first_comment: str = "",
        playlist_name: str = "",
        default_language: str = "",
    ) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        publish_now = True
        target_iso = now_iso

        if scheduled_at and scheduled_at.strip():
            parsed = datetime.fromisoformat(scheduled_at.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            target_iso = parsed.astimezone(timezone.utc).isoformat()
            publish_now = parsed.astimezone(timezone.utc) <= now

        results = []
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:20]
        target_map = target_accounts or {}
        for plat in platforms:
            p = plat.lower().strip()
            if p not in ("youtube", "instagram"):
                continue
            requested_acc = str(target_map.get(p) or "").strip()
            with self._connect() as db:
                resolved_acc = self._resolve_channel_row(db, p, target_id=requested_acc)
            resolved_id = str(resolved_acc.get("id") or requested_acc or "")
            resolved_name = str(resolved_acc.get("account_name") or resolved_acc.get("label") or "")
            post_id = uuid.uuid4().hex[:16]
            with self._connect() as db:
                db.execute(
                    """INSERT INTO scheduled_posts (
                           id, job_id, clip_number, platform, title, description,
                           tags_json, hashtags, instagram_caption, privacy_status,
                           category_id, scheduled_at, status, created_by,
                           target_account_id, target_account_name,
                           post_type, media_path, thumbnail_path, publish_at, first_comment, playlist_name, default_language, created_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        post_id,
                        job_id,
                        int(clip_number),
                        p,
                        title[:100],
                        description[:5000],
                        json.dumps(clean_tags, ensure_ascii=False),
                        hashtags[:500],
                        (instagram_caption or description)[:2200],
                        privacy_status,
                        category_id,
                        target_iso,
                        created_by,
                        resolved_id,
                        resolved_name[:80],
                        "long" if (post_type or "").lower() == "long" else "short",
                        media_path[:400],
                        thumbnail_path[:400],
                        (publish_at or "").strip()[:64],
                        (first_comment or "").strip()[:1500],
                        (playlist_name or "").strip()[:120],
                        (default_language or "").strip().lower()[:8],
                        now_iso,
                        now_iso,
                    ),
                )
            row = self.get_post(post_id)
            if row and publish_now:
                row = self._execute_scheduled_row(row, public_base_url=public_base_url)
            if row:
                results.append(row)
        return results

    def get_post(self, post_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM scheduled_posts WHERE id = ?", (post_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["tags"] = json.loads(d.pop("tags_json", "[]"))
        except Exception:
            d["tags"] = []
        return d

    def list_posts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM scheduled_posts ORDER BY scheduled_at DESC, created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["tags"] = json.loads(d.pop("tags_json", "[]"))
            except Exception:
                d["tags"] = []
            out.append(d)
        return out

    def delete_post(self, post_id: str) -> bool:
        with self._connect() as db:
            cnt = db.execute("DELETE FROM scheduled_posts WHERE id = ?", (post_id,)).rowcount
        return cnt > 0

    def retry_post(self, post_id: str, public_base_url: str = "") -> dict[str, Any] | None:
        row = self.get_post(post_id)
        if not row:
            return None
        with self._connect() as db:
            row_raw = dict(db.execute("SELECT * FROM scheduled_posts WHERE id = ?", (post_id,)).fetchone())
        return self._execute_scheduled_row(row_raw, public_base_url=public_base_url)
