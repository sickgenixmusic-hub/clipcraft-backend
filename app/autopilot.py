"""24x7 Channel Watcher, Auto-Clipper & Passive Income Monitor for ClipRaag AI."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

log = logging.getLogger("creator_studio.autopilot")

YT_FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}
PLAN_INR_VALUE = {"mini": 299, "music_pro": 499, "starter": 599, "pro": 1199, "scale": 1499}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not str(value).strip():
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def resolve_youtube_channel(channel_input: str, timeout: int = 12) -> tuple[str, str]:
    """Resolve a YouTube channel URL, @handle, or UC... ID into (channel_id, channel_name)."""
    raw = (channel_input or "").strip()
    if not raw:
        raise ValueError("Enter a YouTube channel URL, @handle, or UC... Channel ID.")

    # Direct UC... channel ID
    if re.fullmatch(r"UC[a-zA-Z0-9_-]{20,26}", raw):
        return raw, raw

    # URL containing /channel/UC...
    m_chan = re.search(r"youtube\.com/channel/(UC[a-zA-Z0-9_-]{20,26})", raw, flags=re.I)
    if m_chan:
        cid = m_chan.group(1)
        return cid, cid

    # URL containing feed channel_id=UC...
    m_feed = re.search(r"channel_id=(UC[a-zA-Z0-9_-]{20,26})", raw, flags=re.I)
    if m_feed:
        cid = m_feed.group(1)
        return cid, cid

    # Normalize handle or custom URL
    target_url = raw
    if not raw.startswith(("http://", "https://")):
        handle = raw if raw.startswith("@") else f"@{raw.lstrip('/')}"
        target_url = f"https://www.youtube.com/{handle}"

    if not re.search(r"(?:youtube\.com|youtu\.be)/", target_url, flags=re.I):
        raise ValueError("Only valid YouTube channel URLs, @handles, or UC... IDs are supported.")

    resp = requests.get(
        target_url,
        timeout=timeout,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    resp.raise_for_status()
    html = resp.text

    cid = ""
    for pat in (
        r'itemprop="channelId"\s+content="(UC[a-zA-Z0-9_-]{20,26})"',
        r'"channelId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,26})"',
        r'"externalId"\s*:\s*"(UC[a-zA-Z0-9_-]{20,26})"',
        r'https://www\.youtube\.com/channel/(UC[a-zA-Z0-9_-]{20,26})',
    ):
        m = re.search(pat, html)
        if m:
            cid = m.group(1)
            break

    if not cid:
        raise ValueError("Could not detect YouTube Channel ID from that URL. Paste the UC... Channel ID directly.")

    name = cid
    m_title = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
    if not m_title:
        m_title = re.search(r'<title>([^<]+)</title>', html)
    if m_title:
        name = m_title.group(1).replace(" - YouTube", "").strip() or cid
    return cid, name[:80]


def fetch_latest_rss_entries(channel_id: str, limit: int = 5, timeout: int = 12) -> tuple[str, list[dict[str, str]]]:
    """Fetch recent uploads from YouTube's free public XML feed (no API key or quota required)."""
    url = YT_FEED_URL.format(channel_id=channel_id.strip())
    resp = requests.get(url, timeout=timeout, headers={"User-Agent": "ClipRaag-Autopilot/1.0"})
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    title_el = root.find("atom:title", ATOM_NS)
    channel_title = (title_el.text or "").strip() if title_el is not None else channel_id

    entries: list[dict[str, str]] = []
    for entry in root.findall("atom:entry", ATOM_NS)[: max(1, limit)]:
        vid_el = entry.find("yt:videoId", ATOM_NS)
        t_el = entry.find("atom:title", ATOM_NS)
        pub_el = entry.find("atom:published", ATOM_NS)
        link_el = entry.find("atom:link", ATOM_NS)
        vid = (vid_el.text or "").strip() if vid_el is not None else ""
        if not vid:
            continue
        href = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
        if not href:
            href = f"https://www.youtube.com/watch?v={vid}"
        # Skip YouTube Shorts if link indicates /shorts/ so we only clip full videos
        if "/shorts/" in href.lower():
            continue
        entries.append(
            {
                "video_id": vid,
                "title": ((t_el.text or "YouTube Video").strip() if t_el is not None else "YouTube Video")[:140],
                "url": href,
                "published": ((pub_el.text or "").strip() if pub_el is not None else ""),
            }
        )
    return channel_title, entries


class AutopilotEngine:
    """Watches YouTube channels, auto-queues viral clips, and auto-schedules/publishes Shorts."""

    def __init__(
        self,
        db_path: Path,
        jobs_dir: Path,
        enqueue_cb: Callable[[dict[str, Any]], str],
        social_publisher: Any,
        billing_ready_fn: Callable[[], bool] | None = None,
    ):
        self.db_path = db_path
        self.jobs_dir = jobs_dir
        self.enqueue_cb = enqueue_cb
        self.social_publisher = social_publisher
        self.billing_ready_fn = billing_ready_fn
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._tick_lock = threading.Lock()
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

    def _init_tables(self) -> None:
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS autopilot_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    poll_interval_minutes INTEGER NOT NULL DEFAULT 60,
                    default_stagger_hours INTEGER NOT NULL DEFAULT 4,
                    auto_traffic_cta TEXT DEFAULT 'Edited in 30s with @clipraag_ai — Free Shorts AI: https://clipcraft-ai-studio.pages.dev',
                    last_tick_at TEXT DEFAULT ''
                )
            """)
            db.execute("INSERT OR IGNORE INTO autopilot_settings (id, enabled) VALUES (1, 0)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS autopilot_channels (
                    id TEXT PRIMARY KEY,
                    channel_input TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    channel_name TEXT DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    viral_template TEXT NOT NULL DEFAULT 'pro_cinema',
                    ultra_quality INTEGER NOT NULL DEFAULT 1,
                    auto_silence_cut INTEGER NOT NULL DEFAULT 1,
                    voice_boost INTEGER NOT NULL DEFAULT 1,
                    caption_size TEXT NOT NULL DEFAULT 'large',
                    max_clips INTEGER NOT NULL DEFAULT 2,
                    target_clip_seconds INTEGER NOT NULL DEFAULT 35,
                    watermark_text TEXT DEFAULT '@clipraag_ai',
                    platforms_json TEXT NOT NULL DEFAULT '["youtube"]',
                    auto_publish INTEGER NOT NULL DEFAULT 1,
                    last_video_id TEXT DEFAULT '',
                    last_checked_at TEXT DEFAULT '',
                    last_error TEXT DEFAULT '',
                    target_social_id TEXT DEFAULT '',
                    target_instagram_id TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
            """)
            cols = {r["name"] for r in db.execute("PRAGMA table_info(autopilot_channels)").fetchall()}
            if "target_social_id" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN target_social_id TEXT DEFAULT ''")
            if "target_instagram_id" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN target_instagram_id TEXT DEFAULT ''")
            s_cols = {r["name"] for r in db.execute("PRAGMA table_info(autopilot_settings)").fetchall()}
            if "night_window_only" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN night_window_only INTEGER NOT NULL DEFAULT 1")
            if "shorts_per_day" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN shorts_per_day INTEGER NOT NULL DEFAULT 3")
            if "short_slots_ist" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN short_slots_ist TEXT NOT NULL DEFAULT '09:00,14:00,20:00'")
            db.execute("""
                CREATE TABLE IF NOT EXISTS autopilot_runs (
                    id TEXT PRIMARY KEY,
                    channel_row_id TEXT NOT NULL,
                    channel_name TEXT DEFAULT '',
                    video_id TEXT NOT NULL,
                    video_title TEXT DEFAULT '',
                    video_url TEXT NOT NULL,
                    job_id TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    published_count INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(channel_row_id, video_id)
                )
            """)

    def start(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._loop,
            name="autopilot-engine",
            daemon=True,
        )
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop_event.wait(45.0):
            try:
                self.tick(force=False)
            except Exception as exc:
                log.warning("Autopilot tick error: %s", exc)

    @staticmethod
    def _parse_short_slots_ist(raw_slots: str | None, shorts_per_day: int = 3) -> list[tuple[int, int]]:
        default_slots = [(9, 0), (14, 0), (20, 0)]
        parsed: list[tuple[int, int]] = []
        for token in str(raw_slots or "").split(","):
            part = token.strip()
            if not part:
                continue
            m = re.fullmatch(r"(\d{1,2})(?::(\d{1,2}))?", part)
            if not m:
                continue
            hh = int(m.group(1))
            mm = int(m.group(2) or 0)
            if 0 <= hh <= 23 and 0 <= mm <= 59 and (hh, mm) not in parsed:
                parsed.append((hh, mm))
        slots = sorted(parsed) if parsed else list(default_slots)
        cap = max(1, min(5, int(shorts_per_day or 3)))
        if len(slots) >= cap:
            return slots[:cap]
        for fallback in [(9, 0), (12, 30), (16, 0), (19, 30), (21, 30)]:
            if len(slots) >= cap:
                break
            if fallback not in slots:
                slots.append(fallback)
        return sorted(slots)[:cap]

    @staticmethod
    def _normalize_slots_str(raw_slots: str | None, shorts_per_day: int = 3) -> str:
        slots = AutopilotEngine._parse_short_slots_ist(raw_slots, shorts_per_day)
        return ",".join(f"{h:02d}:{m:02d}" for h, m in slots)

    def get_settings(self) -> dict[str, Any]:
        with self._connect() as db:
            row = db.execute("SELECT * FROM autopilot_settings WHERE id = 1").fetchone()
        if not row:
            return {
                "enabled": False,
                "poll_interval_minutes": 60,
                "default_stagger_hours": 4,
                "auto_traffic_cta": "Edited in 30s with @clipraag_ai — Free Shorts AI: https://clipcraft-ai-studio.pages.dev",
                "last_tick_at": "",
                "night_window_only": True,
                "shorts_per_day": 3,
                "short_slots_ist": "09:00,14:00,20:00",
            }
        keys = set(row.keys())
        shorts_per_day = max(1, min(5, int(row["shorts_per_day"] or 3))) if "shorts_per_day" in keys else 3
        raw_slots = row["short_slots_ist"] if "short_slots_ist" in keys else "09:00,14:00,20:00"
        return {
            "enabled": bool(row["enabled"]),
            "poll_interval_minutes": int(row["poll_interval_minutes"] or 60),
            "default_stagger_hours": int(row["default_stagger_hours"] or 4),
            "auto_traffic_cta": row["auto_traffic_cta"] or "",
            "last_tick_at": row["last_tick_at"] or "",
            "night_window_only": bool(row["night_window_only"]) if "night_window_only" in keys else True,
            "shorts_per_day": shorts_per_day,
            "short_slots_ist": self._normalize_slots_str(raw_slots, shorts_per_day),
        }

    def update_settings(
        self,
        *,
        enabled: bool | None = None,
        poll_interval_minutes: int | None = None,
        default_stagger_hours: int | None = None,
        auto_traffic_cta: str | None = None,
        night_window_only: bool | None = None,
        shorts_per_day: int | None = None,
        short_slots_ist: str | None = None,
    ) -> dict[str, Any]:
        cur = self.get_settings()
        new_enabled = cur["enabled"] if enabled is None else bool(enabled)
        new_interval = max(15, min(1440, int(poll_interval_minutes or cur["poll_interval_minutes"])))
        new_stagger = max(1, min(48, int(default_stagger_hours or cur["default_stagger_hours"])))
        new_cta = cur["auto_traffic_cta"] if auto_traffic_cta is None else str(auto_traffic_cta).strip()[:300]
        new_night = cur["night_window_only"] if night_window_only is None else bool(night_window_only)
        new_spd = max(1, min(5, int(shorts_per_day or cur["shorts_per_day"])))
        raw_slots = cur["short_slots_ist"] if short_slots_ist is None else short_slots_ist
        new_slots = self._normalize_slots_str(raw_slots, new_spd)
        with self._connect() as db:
            db.execute(
                """UPDATE autopilot_settings
                   SET enabled = ?, poll_interval_minutes = ?, default_stagger_hours = ?,
                       auto_traffic_cta = ?, night_window_only = ?, shorts_per_day = ?, short_slots_ist = ?
                   WHERE id = 1""",
                (1 if new_enabled else 0, new_interval, new_stagger, new_cta, 1 if new_night else 0, new_spd, new_slots),
            )
        return self.get_settings()

    @staticmethod
    def _serialize_channel(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d.get("enabled"))
        d["ultra_quality"] = bool(d.get("ultra_quality"))
        d["auto_silence_cut"] = bool(d.get("auto_silence_cut"))
        d["voice_boost"] = bool(d.get("voice_boost"))
        d["auto_publish"] = bool(d.get("auto_publish"))
        try:
            d["platforms"] = json.loads(d.pop("platforms_json", '["youtube"]'))
        except Exception:
            d["platforms"] = ["youtube"]
        return d

    def list_channels(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM autopilot_channels ORDER BY created_at DESC").fetchall()
        return [self._serialize_channel(r) for r in rows]

    def add_channel(self, payload: dict[str, Any]) -> dict[str, Any]:
        channel_input = str(payload.get("channel_input", "")).strip()
        channel_id, detected_name = resolve_youtube_channel(channel_input)
        channel_name = str(payload.get("channel_name", "")).strip() or detected_name
        platforms = [
            p for p in (payload.get("platforms") or ["youtube"])
            if str(p).lower() in ("youtube", "instagram")
        ] or ["youtube"]

        row_id = uuid.uuid4().hex[:12]
        target_social_id = str(payload.get("target_social_id") or "").strip()[:64]
        target_instagram_id = str(payload.get("target_instagram_id") or "").strip()[:64]
        now_iso = _now_iso()
        with self._connect() as db:
            existing = db.execute(
                "SELECT id FROM autopilot_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if existing:
                raise ValueError(f"Channel {channel_name} ({channel_id}) is already in your Autopilot watchlist.")
            db.execute(
                """INSERT INTO autopilot_channels (
                       id, channel_input, channel_id, channel_name, enabled,
                       viral_template, ultra_quality, auto_silence_cut, voice_boost,
                       caption_size, max_clips, target_clip_seconds, watermark_text,
                       platforms_json, auto_publish, target_social_id, target_instagram_id, created_at
                   ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row_id,
                    channel_input[:240],
                    channel_id,
                    channel_name[:80],
                    payload.get("viral_template") if payload.get("viral_template") in ("none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema") else "rounded_cinema",
                    1 if payload.get("ultra_quality", True) else 0,
                    1 if payload.get("auto_silence_cut", True) else 0,
                    1 if payload.get("voice_boost", True) else 0,
                    payload.get("caption_size") if payload.get("caption_size") in ("small", "medium", "large", "xlarge") else "large",
                    max(1, min(5, int(payload.get("max_clips", 2) or 2))),
                    max(15, min(60, int(payload.get("target_clip_seconds", 35) or 35))),
                    str(payload.get("watermark_text", "@clipraag_ai") or "@clipraag_ai").strip()[:48],
                    json.dumps(platforms),
                    1 if payload.get("auto_publish", True) else 0,
                    target_social_id,
                    target_instagram_id,
                    now_iso,
                ),
            )
            row = db.execute("SELECT * FROM autopilot_channels WHERE id = ?", (row_id,)).fetchone()
        return self._serialize_channel(row)

    def update_channel_target(
        self,
        row_id: str,
        target_social_id: str | None = None,
        target_instagram_id: str | None = None,
    ) -> dict[str, Any] | None:
        updates: list[str] = []
        params: list[str] = []
        if target_social_id is not None:
            updates.append("target_social_id = ?")
            params.append(target_social_id.strip()[:64])
        if target_instagram_id is not None:
            updates.append("target_instagram_id = ?")
            params.append(target_instagram_id.strip()[:64])
        if not updates:
            with self._connect() as db:
                row = db.execute("SELECT * FROM autopilot_channels WHERE id = ?", (row_id,)).fetchone()
            return self._serialize_channel(row) if row else None
        params.append(row_id)
        with self._connect() as db:
            cur = db.execute(f"UPDATE autopilot_channels SET {', '.join(updates)} WHERE id = ?", params)
            if cur.rowcount == 0:
                return None
            row = db.execute("SELECT * FROM autopilot_channels WHERE id = ?", (row_id,)).fetchone()
        return self._serialize_channel(row) if row else None

    def toggle_channel(self, row_id: str, enabled: bool) -> dict[str, Any] | None:
        with self._connect() as db:
            cur = db.execute(
                "UPDATE autopilot_channels SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, row_id),
            )
            if cur.rowcount == 0:
                return None
            row = db.execute("SELECT * FROM autopilot_channels WHERE id = ?", (row_id,)).fetchone()
        return self._serialize_channel(row) if row else None

    def delete_channel(self, row_id: str) -> bool:
        with self._connect() as db:
            cnt = db.execute("DELETE FROM autopilot_channels WHERE id = ?", (row_id,)).rowcount
        return cnt > 0

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM autopilot_runs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(100, limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def _enqueue_video_for_channel(self, channel: dict[str, Any], entry: dict[str, str]) -> dict[str, Any]:
        run_id = uuid.uuid4().hex[:14]
        now_iso = _now_iso()
        job_id = self.enqueue_cb(
            {
                "url": entry["url"],
                "max_clips": int(channel.get("max_clips") or 2),
                "target_clip_seconds": int(channel.get("target_clip_seconds") or 35),
                "viral_template": channel.get("viral_template") or "pro_cinema",
                "ultra_quality": bool(channel.get("ultra_quality", True)),
                "auto_silence_cut": bool(channel.get("auto_silence_cut", True)),
                "voice_boost": bool(channel.get("voice_boost", True)),
                "caption_size": channel.get("caption_size") or "large",
                "watermark_text": channel.get("watermark_text") or "@clipraag_ai",
            }
        )
        with self._connect() as db:
            db.execute(
                """INSERT INTO autopilot_runs (
                       id, channel_row_id, channel_name, video_id, video_title,
                       video_url, job_id, status, published_count, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, 'rendering', 0, ?, ?)""",
                (
                    run_id,
                    channel["id"],
                    channel.get("channel_name", ""),
                    entry["video_id"],
                    entry["title"],
                    entry["url"],
                    job_id,
                    now_iso,
                    now_iso,
                ),
            )
            db.execute(
                "UPDATE autopilot_channels SET last_video_id = ?, last_checked_at = ?, last_error = '' WHERE id = ?",
                (entry["video_id"], now_iso, channel["id"]),
            )
            row = db.execute("SELECT * FROM autopilot_runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row)

    def run_channel_now(self, row_id: str) -> dict[str, Any]:
        """Check a channel RSS feed immediately and enqueue its latest unclipped video."""
        with self._connect() as db:
            ch_row = db.execute("SELECT * FROM autopilot_channels WHERE id = ?", (row_id,)).fetchone()
        if not ch_row:
            raise LookupError("Autopilot channel not found.")
        channel = self._serialize_channel(ch_row)
        try:
            feed_name, entries = fetch_latest_rss_entries(channel["channel_id"], limit=5)
            now_iso = _now_iso()
            if feed_name and channel["channel_name"] == channel["channel_id"]:
                with self._connect() as db:
                    db.execute("UPDATE autopilot_channels SET channel_name = ? WHERE id = ?", (feed_name[:80], row_id))
                channel["channel_name"] = feed_name[:80]

            with self._connect() as db:
                db.execute(
                    "UPDATE autopilot_channels SET last_checked_at = ?, last_error = '' WHERE id = ?",
                    (now_iso, row_id),
                )
            for entry in entries:
                with self._connect() as db:
                    seen = db.execute(
                        "SELECT id FROM autopilot_runs WHERE channel_row_id = ? AND video_id = ?",
                        (row_id, entry["video_id"]),
                    ).fetchone()
                if not seen:
                    run = self._enqueue_video_for_channel(channel, entry)
                    return {"status": "queued", "run": run}
            return {"status": "up_to_date", "message": "Latest videos from this channel are already clipped."}
        except Exception as exc:
            with self._connect() as db:
                db.execute(
                    "UPDATE autopilot_channels SET last_checked_at = ?, last_error = ? WHERE id = ?",
                    (_now_iso(), str(exc)[:200], row_id),
                )
            raise

    def _safe_youtube_schedule_dt(self, desired_dt: datetime, max_daily_uploads: int = 10) -> datetime:
        """Advance scheduled date by 24h if a UTC day already hits the safe YouTube API quota limit."""
        if not self.social_publisher or not hasattr(self.social_publisher, "count_youtube_uploads_for_date"):
            return desired_dt
        candidate = desired_dt
        for _ in range(14):
            date_key = candidate.astimezone(timezone.utc).strftime("%Y-%m-%d")
            if self.social_publisher.count_youtube_uploads_for_date(date_key) < max_daily_uploads:
                return candidate
            candidate += timedelta(days=1)
        return candidate

    def _next_short_slot_utc(
        self,
        min_dt: datetime,
        settings: dict[str, Any],
        *,
        dest_account_id: str = "",
        reserve_youtube: bool = False,
    ) -> datetime:
        """Find the next open IST daily Short upload slot per destination channel (default 3/day/channel)."""
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        shorts_per_day = max(1, min(5, int(settings.get("shorts_per_day") or 3)))
        slots = self._parse_short_slots_ist(settings.get("short_slots_ist"), shorts_per_day)

        day_clips: dict[str, set[tuple[str, int]]] = {}
        taken_utc: list[datetime] = []
        dest_id = (dest_account_id or "").strip()
        try:
            with self._connect() as db:
                rows = db.execute(
                    """SELECT job_id, clip_number, scheduled_at, target_account_id
                       FROM scheduled_posts
                       WHERE created_by = 'autopilot'
                         AND status IN ('scheduled', 'publishing', 'published')"""
                ).fetchall()
            for r in rows:
                row_acc = str(r["target_account_id"] or "").strip()
                if dest_id and row_acc and row_acc != dest_id:
                    continue
                dt = _parse_iso(r["scheduled_at"])
                if not dt:
                    continue
                taken_utc.append(dt)
                day_key = dt.astimezone(ist_tz).strftime("%Y-%m-%d")
                day_clips.setdefault(day_key, set()).add((str(r["job_id"] or ""), int(r["clip_number"] or 1)))
        except sqlite3.OperationalError:
            pass

        start_date = min_dt.astimezone(ist_tz).date()
        for offset in range(30):
            cur_date = start_date + timedelta(days=offset)
            day_key = cur_date.strftime("%Y-%m-%d")
            if len(day_clips.get(day_key, set())) >= shorts_per_day:
                continue
            for hh, mm in slots:
                slot_ist = datetime(cur_date.year, cur_date.month, cur_date.day, hh, mm, 0, tzinfo=ist_tz)
                slot_utc = slot_ist.astimezone(timezone.utc)
                if slot_utc < min_dt:
                    continue
                if any(abs((slot_utc - existing).total_seconds()) < 2700 for existing in taken_utc):
                    continue
                if reserve_youtube and self.social_publisher and hasattr(self.social_publisher, "count_youtube_uploads_for_date"):
                    if self.social_publisher.count_youtube_uploads_for_date(slot_utc.strftime("%Y-%m-%d")) >= 10:
                        continue
                return slot_utc
        return self._safe_youtube_schedule_dt(min_dt) if reserve_youtube else min_dt

    def _finalize_rendering_runs(self, settings: dict[str, Any]) -> None:
        with self._connect() as db:
            pending = db.execute(
                """SELECT r.*, c.channel_input, c.platforms_json, c.auto_publish, c.auto_silence_cut, c.target_social_id, c.target_instagram_id
                   FROM autopilot_runs r
                   LEFT JOIN autopilot_channels c ON c.id = r.channel_row_id
                   WHERE r.status IN ('queued', 'rendering')"""
            ).fetchall()

        if not pending:
            return

        accounts = self.social_publisher.get_accounts_summary() if self.social_publisher else {}
        stagger_hours = max(1, int(settings.get("default_stagger_hours") or 4))
        cta_line = (settings.get("auto_traffic_cta") or "").strip()

        for row in pending:
            job_id = row["job_id"]
            if not job_id:
                continue
            job_dir = self.jobs_dir / job_id
            err_file = job_dir / "error.txt"
            res_file = job_dir / "result.json"

            if err_file.is_file():
                err_msg = err_file.read_text(encoding="utf-8", errors="replace").strip()[:300]
                with self._connect() as db:
                    db.execute(
                        "UPDATE autopilot_runs SET status = 'failed', error_message = ?, updated_at = ? WHERE id = ?",
                        (err_msg or "Render failed", _now_iso(), row["id"]),
                    )
                continue

            if not res_file.is_file():
                continue

            try:
                res_data = json.loads(res_file.read_text(encoding="utf-8"))
            except Exception:
                continue

            if res_data.get("status") == "failed":
                with self._connect() as db:
                    db.execute(
                        "UPDATE autopilot_runs SET status = 'failed', error_message = ?, updated_at = ? WHERE id = ?",
                        (str(res_data.get("message") or "Render failed")[:300], _now_iso(), row["id"]),
                    )
                continue

            clips = res_data.get("clips") or []
            if res_data.get("status") not in ("completed", "success") or not clips:
                continue

            try:
                desired = json.loads(row["platforms_json"] or '["youtube"]')
            except Exception:
                desired = ["youtube"]
            target_yt_id = str(row["target_social_id"] or "").strip() if "target_social_id" in row.keys() else ""
            target_ig_id = str(row["target_instagram_id"] or "").strip() if "target_instagram_id" in row.keys() else ""
            yt_list = accounts.get("youtube_channels") or []
            ig_list = accounts.get("instagram_channels") or []
            if not target_yt_id and yt_list:
                ch_hint = f"{row['channel_name'] or ''} {row['video_title'] or ''}".lower()
                if any(k in ch_hint for k in ("music", "atronix", "mashup", "lofi", "remix")):
                    m_ch = next(
                        (
                            c for c in yt_list
                            if c.get("connected") and any(m in str(c.get("account_name") or "").lower() for m in ("music", "choursh", "atronix"))
                        ),
                        None,
                    )
                    if m_ch:
                        target_yt_id = str(m_ch.get("id") or "").strip()
            yt_ok = bool(accounts.get("youtube", {}).get("connected"))
            if target_yt_id and yt_list:
                yt_match = next((c for c in yt_list if c.get("id") == target_yt_id), None)
                yt_ok = bool(yt_match and yt_match.get("connected")) if yt_match else yt_ok
            ig_ok = bool(accounts.get("instagram", {}).get("connected"))
            if target_ig_id and ig_list:
                ig_match = next((c for c in ig_list if c.get("id") == target_ig_id), None)
                ig_ok = bool(ig_match and ig_match.get("connected")) if ig_match else ig_ok
            connected = [
                p for p in desired
                if (yt_ok if p == "youtube" else (ig_ok if p == "instagram" else accounts.get(p, {}).get("connected")))
            ]
            target_accounts = {k: v for k, v in (("youtube", target_yt_id), ("instagram", target_ig_id)) if v}
            auto_publish = bool(row["auto_publish"]) and bool(connected)

            if not auto_publish:
                with self._connect() as db:
                    db.execute(
                        "UPDATE autopilot_runs SET status = 'ready', updated_at = ? WHERE id = ?",
                        (_now_iso(), row["id"]),
                    )
                continue

            scheduled_cnt = 0
            last_err = ""
            next_min_dt = _now_utc() + timedelta(minutes=5)
            for idx, clip in enumerate(clips):
                clip_no = int(clip.get("clip_number") or clip.get("number") or (idx + 1))
                seo = clip.get("seo") or {}
                yt_seo = seo.get("youtube") or {}
                ig_seo = seo.get("instagram") or {}
                raw_source_title = (row["video_title"] or "Viral Mix").strip()
                title_and_ch = f"{raw_source_title} {row['channel_name'] or ''}".lower()
                is_music_mode = (row["auto_silence_cut"] == 0) or any(
                    kw in title_and_ch
                    for kw in ("music", "mashup", "chillout", "lofi", "lo-fi", "remix", "song", "beats", "mix ")
                )
                clean_music_title = f"🎧 {raw_source_title[:68].strip()} (Part {clip_no}) #Shorts"
                raw_spoken_title = (
                    clip.get("title")
                    or yt_seo.get("title")
                    or clip.get("hook_title")
                    or raw_source_title
                    or f"Viral Clip #{clip_no}"
                ).strip()
                if not is_music_mode and not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", raw_spoken_title):
                    low_t = raw_spoken_title.lower()
                    em = (
                        "💯" if any(k in low_t for k in ("fail", "win", "success", "mindset", "trust", "respect"))
                        else "💰" if any(k in low_t for k in ("money", "paid", "pay", "billion", "million", "rich", "salary"))
                        else "🤯" if any(k in low_t for k in ("secret", "hidden", "shock", "crazy", "never"))
                        else "🎙️" if any(k in low_t for k in ("podcast", "interview", "asked", "truth"))
                        else "🔥"
                    )
                    if "#shorts" in low_t:
                        raw_spoken_title = re.sub(r"\s*#shorts\b", f" {em} #Shorts", raw_spoken_title, flags=re.I)
                    else:
                        raw_spoken_title = f"{raw_spoken_title[:88].strip()} {em}"
                clip_title = (clean_music_title if is_music_mode else raw_spoken_title).strip()
                if is_music_mode:
                    base_desc = (
                        yt_seo.get("description")
                        or f"{raw_source_title} — Studio Bass & Cinema Audio Cut."
                    ).strip()
                    src_name = (row["channel_name"] or "Atronix Music").strip()
                    ch_inp = str(row["channel_input"] or "") if "channel_input" in row.keys() else ""
                    m_handle = re.search(r"(@[A-Za-z0-9_.-]+)", ch_inp)
                    handle_str = f" ({m_handle.group(1)})" if m_handle else ""
                    credit_lines = [f"🎵 Original Song & Credit: {src_name}{handle_str}"]
                    if row["video_url"]:
                        credit_lines.append(f"🔗 Watch Full Track: {row['video_url']}")
                    desc_parts = [base_desc, "\n".join(credit_lines)]
                    if cta_line:
                        desc_parts.append(cta_line)
                    desc_parts.append("Separate Vocals & Instrumental with AI Acapella: https://clipcraft-ai-studio.pages.dev/acapella")
                else:
                    base_desc = (
                        clip.get("summary")
                        or yt_seo.get("description")
                        or row["video_title"]
                        or clip_title
                    ).strip()
                    desc_parts = [base_desc]
                    if cta_line:
                        desc_parts.append(cta_line)
                    desc_parts.append("Turn long podcasts into viral Shorts automatically: https://clipcraft-ai-studio.pages.dev")
                full_desc = "\n\n".join(desc_parts)
                dest_yt = target_yt_id
                if not dest_yt and yt_list:
                    def_yt = next((c for c in yt_list if c.get("connected") and c.get("is_default")), None) or next(
                        (c for c in yt_list if c.get("connected")), None
                    )
                    dest_yt = str((def_yt or {}).get("id") or "").strip()
                sched_dt = self._next_short_slot_utc(
                    next_min_dt,
                    settings,
                    dest_account_id=dest_yt or target_ig_id,
                    reserve_youtube=("youtube" in connected),
                )
                next_min_dt = sched_dt + timedelta(minutes=1)
                default_tags = (
                    ["shorts", "atronix music", "chourshmusic", "hindi mashup", "bollywood lofi", "music", "acapella"]
                    if is_music_mode
                    else ["shorts", "podcastclips", "broadcast", "castvaulthq", "clipraag"]
                )
                yt_tags = yt_seo.get("tags") or default_tags
                hashtag_str = "#Shorts #AtronixMusic #ChourshMusic #Mashup #Acapella" if is_music_mode else "#Shorts #Podcast #Reels #CastVaultHQ"
                ig_cap = (ig_seo.get("caption") or f"{clip_title}\n\n{hashtag_str}").strip()
                if cta_line and cta_line not in ig_cap:
                    ig_cap = f"{ig_cap}\n\n{cta_line}"
                try:
                    created = self.social_publisher.create_or_publish(
                        job_id=job_id,
                        clip_number=clip_no,
                        platforms=connected,
                        title=clip_title[:95],
                        description=full_desc,
                        tags=yt_tags,
                        hashtags=hashtag_str,
                        instagram_caption=ig_cap,
                        scheduled_at=sched_dt.isoformat(),
                        created_by="autopilot",
                        target_accounts=target_accounts or None,
                    )
                    scheduled_cnt += len(created)
                except Exception as exc:
                    last_err = str(exc)[:200]

            final_status = "scheduled" if scheduled_cnt > 0 else "ready"
            with self._connect() as db:
                db.execute(
                    """UPDATE autopilot_runs
                       SET status = ?, published_count = ?, error_message = ?, updated_at = ?
                       WHERE id = ?""",
                    (final_status, scheduled_cnt, last_err, _now_iso(), row["id"]),
                )

    def tick(self, force: bool = False) -> dict[str, Any]:
        """Advance pending renders -> scheduled posts and poll due channels when enabled."""
        if not self._tick_lock.acquire(blocking=False):
            return {"status": "busy"}
        try:
            settings = self.get_settings()
            self._finalize_rendering_runs(settings)

            if not settings["enabled"] and not force:
                return {"status": "paused"}

            now = _now_utc()
            ist_now = now + timedelta(hours=5, minutes=30)
            if not force and settings.get("night_window_only", True) and not (2 <= ist_now.hour < 4):
                return {"status": "night_standby", "ist_hour": ist_now.hour, "window": "02:00-04:00 IST"}

            interval = timedelta(minutes=settings["poll_interval_minutes"])
            enqueued = 0
            checked = 0

            for ch in self.list_channels():
                if not ch["enabled"]:
                    continue
                last_dt = _parse_iso(ch.get("last_checked_at"))
                if not force and last_dt and (now - last_dt) < interval:
                    continue
                checked += 1
                try:
                    res = self.run_channel_now(ch["id"])
                    if res.get("status") == "queued":
                        enqueued += 1
                        # Queue at most 1 new video per background tick to protect VPS CPU/RAM
                        if not force:
                            break
                except Exception as exc:
                    log.warning("Autopilot channel %s check failed: %s", ch.get("channel_name"), exc)

            with self._connect() as db:
                db.execute("UPDATE autopilot_settings SET last_tick_at = ? WHERE id = 1", (_now_iso(),))
            return {"status": "ok", "checked": checked, "enqueued": enqueued}
        finally:
            self._tick_lock.release()

    def get_overview(self) -> dict[str, Any]:
        """Compute unified passive-income, monetization readiness, and Autopilot monitor snapshot."""
        now = _now_utc()
        month_prefix = now.strftime("%Y-%m")
        soon_cutoff = now + timedelta(days=7)

        active_paid = 0
        expiring_soon = 0
        est_mrr_inr = 0
        total_inr = 0
        month_inr = 0
        receipts_count = 0

        with self._connect() as db:
            # Accounts table for live subscriptions & MRR
            try:
                acc_rows = db.execute("SELECT plan, pro_until FROM accounts WHERE plan != 'free'").fetchall()
                for plan, pro_until in acc_rows:
                    dt = _parse_iso(pro_until)
                    if dt and dt > now:
                        active_paid += 1
                        est_mrr_inr += PLAN_INR_VALUE.get(plan, 0)
                        if dt <= soon_cutoff:
                            expiring_soon += 1
            except sqlite3.OperationalError:
                pass

            # Payment receipts ledger
            try:
                rec_rows = db.execute("SELECT amount, created_at FROM payment_receipts").fetchall()
                receipts_count = len(rec_rows)
                for amt, created_at in rec_rows:
                    val = int(amt or 0)
                    # Rough distinction: INR plan prices >= 99, USD < 99
                    if val >= 99:
                        total_inr += val
                        if str(created_at or "").startswith(month_prefix):
                            month_inr += val
            except sqlite3.OperationalError:
                pass

            # Scheduled social counts
            sched_pending = 0
            sched_published = 0
            try:
                sched_pending = db.execute("SELECT COUNT(*) FROM scheduled_posts WHERE status = 'scheduled'").fetchone()[0]
                sched_published = db.execute("SELECT COUNT(*) FROM scheduled_posts WHERE status = 'published'").fetchone()[0]
            except sqlite3.OperationalError:
                pass

            # Active campaigns count
            campaigns_count = 0
            try:
                campaigns_count = db.execute("SELECT COUNT(*) FROM cr_campaigns").fetchone()[0]
            except sqlite3.OperationalError:
                pass

        accounts = self.social_publisher.get_accounts_summary() if self.social_publisher else {}
        yt_channels = accounts.get("youtube_channels") or []
        ig_channels = accounts.get("instagram_channels") or []
        yt_by_id = {c.get("id"): c for c in yt_channels}
        ig_by_id = {c.get("id"): c for c in ig_channels}
        channels = self.list_channels()
        for ch in channels:
            tid = ch.get("target_social_id") or ""
            matched = yt_by_id.get(tid) if tid else next((c for c in yt_channels if c.get("is_default")), None)
            ch["target_social_name"] = (matched or {}).get("account_name") or accounts.get("youtube", {}).get("account_name") or "Default YouTube"
            ig_tid = ch.get("target_instagram_id") or ""
            ig_matched = ig_by_id.get(ig_tid) if ig_tid else next((c for c in ig_channels if c.get("is_default")), None)
            ch["target_instagram_name"] = (ig_matched or {}).get("account_name") or accounts.get("instagram", {}).get("account_name") or "Default Instagram"
        runs = self.list_runs(limit=25)
        settings = self.get_settings()

        return {
            "settings": settings,
            "revenue": {
                "estimated_mrr_inr": est_mrr_inr,
                "active_paid_users": active_paid,
                "expiring_soon_users": expiring_soon,
                "month_inr_collected": month_inr,
                "total_inr_collected": total_inr,
                "receipts_count": receipts_count,
                "razorpay_auto_ready": bool(self.billing_ready_fn()) if self.billing_ready_fn else False,
            },
            "social": {
                "youtube_connected": bool(accounts.get("youtube", {}).get("connected")),
                "youtube_connected_count": int(accounts.get("youtube", {}).get("connected_count") or 0),
                "youtube_channels": yt_channels,
                "instagram_connected": bool(accounts.get("instagram", {}).get("connected")),
                "instagram_connected_count": int(accounts.get("instagram", {}).get("connected_count") or 0),
                "instagram_channels": ig_channels,
                "scheduled_pending": int(sched_pending),
                "published_total": int(sched_published),
            },
            "traffic": {
                "active_campaigns": int(campaigns_count),
                "seo_pages_ready": 38,
            },
            "channels": channels,
            "runs": runs,
        }
