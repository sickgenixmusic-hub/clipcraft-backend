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


def _extract_video_id(url: str) -> str | None:
    raw = (url or "").strip()
    if not raw:
        return None
    for pat in (
        r"(?:v=|youtu\.be/|youtube\.com/live/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
        r"clips\.twitch\.tv/([A-Za-z0-9_-]+)",
        r"twitch\.tv/videos/(\d+)",
    ):
        m = re.search(pat, raw, flags=re.I)
        if m:
            return m.group(1)
    return None


def _is_single_video_url(url: str) -> bool:
    raw = (url or "").strip().lower()
    if not raw.startswith(("http://", "https://")):
        return False
    return bool(
        re.search(
            r"(?:youtube\.com/watch\?.*v=|youtu\.be/[a-z0-9_-]{6,}|youtube\.com/live/[a-z0-9_-]{6,}|youtube\.com/shorts/[a-z0-9_-]{6,}|clips\.twitch\.tv/|twitch\.tv/videos/)",
            raw,
            flags=re.I,
        )
    )


def _fetch_video_title_fast(url: str, fallback: str = "", timeout: int = 10) -> str:
    try:
        resp = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": url, "format": "json"},
            timeout=timeout,
            headers={"User-Agent": "ClipRaag-Autopilot/1.0"},
        )
        if resp.ok:
            title = str((resp.json() or {}).get("title") or "").strip()
            if title:
                return title[:140]
    except Exception:
        pass
    return (fallback or _extract_video_id(url) or "Viral Source Video")[:140]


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
            added_channel_mode = "channel_mode" not in cols
            if added_channel_mode:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN channel_mode TEXT NOT NULL DEFAULT 'clipping'")
                db.execute("UPDATE autopilot_channels SET channel_mode = 'music' WHERE auto_silence_cut = 0")
            if "target_social_id" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN target_social_id TEXT DEFAULT ''")
            if "target_instagram_id" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN target_instagram_id TEXT DEFAULT ''")
            if "required_hashtags" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN required_hashtags TEXT DEFAULT ''")
            if "required_mention" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN required_mention TEXT DEFAULT ''")
            if "hook_title" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN hook_title TEXT DEFAULT ''")
            if "min_clip_seconds" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN min_clip_seconds INTEGER NOT NULL DEFAULT 0")
            if "max_clip_seconds" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN max_clip_seconds INTEGER NOT NULL DEFAULT 0")
            if "campaign_id" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN campaign_id TEXT DEFAULT ''")
            if "logo_data_url" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN logo_data_url TEXT DEFAULT ''")
            if "logo_position" not in cols:
                db.execute("ALTER TABLE autopilot_channels ADD COLUMN logo_position TEXT DEFAULT 'top-right'")

            s_cols = {r["name"] for r in db.execute("PRAGMA table_info(autopilot_settings)").fetchall()}
            if "night_window_only" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN night_window_only INTEGER NOT NULL DEFAULT 1")
            if "shorts_per_day" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN shorts_per_day INTEGER NOT NULL DEFAULT 3")
            if "short_slots_ist" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN short_slots_ist TEXT NOT NULL DEFAULT '09:00,14:00,20:00'")
            if "clipping_youtube_id" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN clipping_youtube_id TEXT DEFAULT ''")
            if "clipping_instagram_id" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN clipping_instagram_id TEXT DEFAULT ''")
            if "clipping_template" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN clipping_template TEXT NOT NULL DEFAULT 'music_glow'")
            if "clipping_watermark" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN clipping_watermark TEXT NOT NULL DEFAULT '@CastVaultHQ · ClipRaag.AI'")
            if "auto_content_rewards" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN auto_content_rewards INTEGER NOT NULL DEFAULT 0")
            if "clipping_hourly_mode" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN clipping_hourly_mode INTEGER NOT NULL DEFAULT 0")
            if "clipping_shorts_per_day" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN clipping_shorts_per_day INTEGER NOT NULL DEFAULT 5")
            if "clipping_slots_ist" not in s_cols:
                db.execute(
                    "ALTER TABLE autopilot_settings ADD COLUMN clipping_slots_ist TEXT NOT NULL DEFAULT '20:00,20:00,20:00,20:00,20:00'"
                )
            if "last_cr_sync_at" not in s_cols:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN last_cr_sync_at TEXT DEFAULT ''")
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
            r_cols = {r["name"] for r in db.execute("PRAGMA table_info(autopilot_runs)").fetchall()}
            if "run_mode" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN run_mode TEXT NOT NULL DEFAULT 'clipping'")
            if "campaign_id" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN campaign_id TEXT DEFAULT ''")
            if "required_hashtags" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN required_hashtags TEXT DEFAULT ''")
            if "required_mention" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN required_mention TEXT DEFAULT ''")
            if "target_social_id" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN target_social_id TEXT DEFAULT ''")
            if "target_instagram_id" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN target_instagram_id TEXT DEFAULT ''")
            if "platforms_json" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN platforms_json TEXT DEFAULT ''")
            if "auto_publish" not in r_cols:
                db.execute("ALTER TABLE autopilot_runs ADD COLUMN auto_publish INTEGER NOT NULL DEFAULT 1")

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
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                parsed.append((hh, mm))
        cap = max(1, min(15, int(shorts_per_day or 3)))
        if not parsed:
            slots = list(default_slots)
        elif len(set(parsed)) == 1 and cap > 1:
            # Single explicit time (e.g. "20:00" with 5/day) batches all shorts at that slot
            slots = [parsed[0]] * cap
        else:
            slots = sorted(parsed)
        if len(slots) >= cap:
            return slots[:cap]
        hourly_fallbacks = [(h, 0) for h in range(8, 23)]
        for fallback in [(9, 0), (12, 30), (16, 0), (19, 30), (21, 30), *hourly_fallbacks]:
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
        clipping_default = "20:00,20:00,20:00,20:00,20:00"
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
                "clipping_youtube_id": "",
                "clipping_instagram_id": "",
                "clipping_template": "music_glow",
                "clipping_watermark": "@CastVaultHQ · ClipRaag.AI",
                "auto_content_rewards": False,
                "clipping_hourly_mode": False,
                "clipping_shorts_per_day": 5,
                "clipping_slots_ist": clipping_default,
                "last_cr_sync_at": "",
            }
        keys = set(row.keys())
        shorts_per_day = max(1, min(15, int(row["shorts_per_day"] or 3))) if "shorts_per_day" in keys else 3
        raw_slots = row["short_slots_ist"] if "short_slots_ist" in keys else "09:00,14:00,20:00"
        clip_spd = max(1, min(15, int(row["clipping_shorts_per_day"] or 5))) if "clipping_shorts_per_day" in keys else 5
        clip_raw_slots = (row["clipping_slots_ist"] or clipping_default) if "clipping_slots_ist" in keys else clipping_default
        return {
            "enabled": bool(row["enabled"]),
            "poll_interval_minutes": int(row["poll_interval_minutes"] or 60),
            "default_stagger_hours": int(row["default_stagger_hours"] or 4),
            "auto_traffic_cta": row["auto_traffic_cta"] or "",
            "last_tick_at": row["last_tick_at"] or "",
            "night_window_only": bool(row["night_window_only"]) if "night_window_only" in keys else True,
            "shorts_per_day": shorts_per_day,
            "short_slots_ist": self._normalize_slots_str(raw_slots, shorts_per_day),
            "clipping_youtube_id": (row["clipping_youtube_id"] or "") if "clipping_youtube_id" in keys else "",
            "clipping_instagram_id": (row["clipping_instagram_id"] or "") if "clipping_instagram_id" in keys else "",
            "clipping_template": (row["clipping_template"] or "music_glow") if "clipping_template" in keys else "music_glow",
            "clipping_watermark": (row["clipping_watermark"] or "@CastVaultHQ · ClipRaag.AI") if "clipping_watermark" in keys else "@CastVaultHQ · ClipRaag.AI",
            "auto_content_rewards": bool(row["auto_content_rewards"]) if "auto_content_rewards" in keys else False,
            "clipping_hourly_mode": bool(row["clipping_hourly_mode"]) if "clipping_hourly_mode" in keys else False,
            "clipping_shorts_per_day": clip_spd,
            "clipping_slots_ist": self._normalize_slots_str(clip_raw_slots, clip_spd),
            "last_cr_sync_at": (row["last_cr_sync_at"] or "") if "last_cr_sync_at" in keys else "",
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
        clipping_youtube_id: str | None = None,
        clipping_instagram_id: str | None = None,
        clipping_template: str | None = None,
        clipping_watermark: str | None = None,
        auto_content_rewards: bool | None = None,
        clipping_hourly_mode: bool | None = None,
        clipping_shorts_per_day: int | None = None,
        clipping_slots_ist: str | None = None,
    ) -> dict[str, Any]:
        cur = self.get_settings()
        new_enabled = cur["enabled"] if enabled is None else bool(enabled)
        new_interval = max(15, min(1440, int(poll_interval_minutes or cur["poll_interval_minutes"])))
        new_stagger = max(1, min(48, int(default_stagger_hours or cur["default_stagger_hours"])))
        new_cta = cur["auto_traffic_cta"] if auto_traffic_cta is None else str(auto_traffic_cta).strip()[:300]
        new_night = cur["night_window_only"] if night_window_only is None else bool(night_window_only)
        new_spd = max(1, min(15, int(shorts_per_day or cur["shorts_per_day"])))
        raw_slots = cur["short_slots_ist"] if short_slots_ist is None else short_slots_ist
        new_slots = self._normalize_slots_str(raw_slots, new_spd)
        new_clip_yt = cur["clipping_youtube_id"] if clipping_youtube_id is None else str(clipping_youtube_id).strip()[:64]
        new_clip_ig = cur["clipping_instagram_id"] if clipping_instagram_id is None else str(clipping_instagram_id).strip()[:64]
        valid_tpls = ("none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow")
        new_clip_tpl = (
            str(clipping_template).strip()
            if clipping_template in valid_tpls
            else cur["clipping_template"]
        )
        new_clip_wm = (
            cur["clipping_watermark"]
            if clipping_watermark is None
            else (str(clipping_watermark).strip()[:48] or "@CastVaultHQ · ClipRaag.AI")
        )
        new_auto_cr = cur["auto_content_rewards"] if auto_content_rewards is None else bool(auto_content_rewards)
        new_hourly = cur["clipping_hourly_mode"] if clipping_hourly_mode is None else bool(clipping_hourly_mode)
        new_clip_spd = max(1, min(15, int(clipping_shorts_per_day or cur["clipping_shorts_per_day"])))
        raw_clip_slots = cur["clipping_slots_ist"] if clipping_slots_ist is None else clipping_slots_ist
        new_clip_slots = self._normalize_slots_str(raw_clip_slots, new_clip_spd)
        with self._connect() as db:
            db.execute(
                """UPDATE autopilot_settings
                   SET enabled = ?, poll_interval_minutes = ?, default_stagger_hours = ?,
                       auto_traffic_cta = ?, night_window_only = ?, shorts_per_day = ?, short_slots_ist = ?,
                       clipping_youtube_id = ?, clipping_instagram_id = ?, clipping_template = ?, clipping_watermark = ?,
                       auto_content_rewards = ?, clipping_hourly_mode = ?, clipping_shorts_per_day = ?, clipping_slots_ist = ?
                   WHERE id = 1""",
                (
                    1 if new_enabled else 0,
                    new_interval,
                    new_stagger,
                    new_cta,
                    1 if new_night else 0,
                    new_spd,
                    new_slots,
                    new_clip_yt,
                    new_clip_ig,
                    new_clip_tpl,
                    new_clip_wm,
                    1 if new_auto_cr else 0,
                    1 if new_hourly else 0,
                    new_clip_spd,
                    new_clip_slots,
                ),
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
        if not d.get("channel_mode"):
            d["channel_mode"] = "music" if not d["auto_silence_cut"] else "clipping"
        try:
            d["platforms"] = json.loads(d.pop("platforms_json", '["youtube"]'))
        except Exception:
            d["platforms"] = ["youtube"]
        return d

    @staticmethod
    def _is_music_mode(item: dict[str, Any]) -> bool:
        mode = str(item.get("channel_mode") or item.get("run_mode") or "").strip().lower()
        if mode == "music":
            return True
        if mode == "clipping":
            return False
        if item.get("auto_silence_cut") is not None:
            return not bool(item.get("auto_silence_cut"))
        hint = f"{item.get('channel_name') or ''} {item.get('video_title') or ''}".lower()
        return any(k in hint for k in ("music", "atronix", "mashup", "lofi", "lo-fi", "remix"))

    @staticmethod
    def _resolve_dest_youtube_id(
        *,
        explicit_id: str,
        is_music: bool,
        yt_list: list[dict[str, Any]],
        settings: dict[str, Any],
    ) -> str:
        eid = (explicit_id or "").strip()
        if eid:
            return eid
        if not yt_list:
            return ""
        connected_yt = [c for c in yt_list if c.get("connected")] or yt_list
        if is_music:
            m_ch = next(
                (
                    c for c in connected_yt
                    if any(m in f"{c.get('account_name') or ''} {c.get('label') or ''}".lower() for m in ("music", "choursh", "atronix"))
                ),
                None,
            )
            if m_ch:
                return str(m_ch.get("id") or "").strip()
        else:
            pref_id = str(settings.get("clipping_youtube_id") or "").strip()
            if pref_id and any(c.get("id") == pref_id for c in connected_yt):
                return pref_id
            for kw_group in (("drop clipx", "drop clip", "clipx"), ("castvault", "cast vault", "clip", "podcast", "vault")):
                c_ch = next(
                    (
                        c for c in connected_yt
                        if any(k in f"{c.get('account_name') or ''} {c.get('label') or ''}".lower() for k in kw_group)
                    ),
                    None,
                )
                if c_ch:
                    return str(c_ch.get("id") or "").strip()
        def_ch = next((c for c in connected_yt if c.get("is_default")), None) or connected_yt[0]
        return str((def_ch or {}).get("id") or "").strip()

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

        auto_silence_cut = bool(payload.get("auto_silence_cut", True))
        req_mode = str(payload.get("channel_mode") or "").strip().lower()
        channel_mode = req_mode if req_mode in ("clipping", "music") else ("clipping" if auto_silence_cut else "music")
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
                       id, channel_input, channel_id, channel_name, enabled, channel_mode,
                       viral_template, ultra_quality, auto_silence_cut, voice_boost,
                       caption_size, max_clips, target_clip_seconds, min_clip_seconds, max_clip_seconds,
                       watermark_text, hook_title, required_hashtags, required_mention,
                       campaign_id, logo_data_url, logo_position,
                       platforms_json, auto_publish, target_social_id, target_instagram_id, created_at
                   ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row_id,
                    channel_input[:240],
                    channel_id,
                    channel_name[:80],
                    channel_mode,
                    payload.get("viral_template") if payload.get("viral_template") in ("none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow") else "music_glow",
                    1 if payload.get("ultra_quality", True) else 0,
                    1 if auto_silence_cut else 0,
                    1 if payload.get("voice_boost", True) else 0,
                    payload.get("caption_size") if payload.get("caption_size") in ("small", "medium", "large", "xlarge") else "large",
                    max(1, min(5, int(payload.get("max_clips", 2) or 2))),
                    max(15, min(60, int(payload.get("target_clip_seconds", 35) or 35))),
                    max(0, min(60, int(payload.get("min_clip_seconds", 0) or 0))),
                    max(0, min(90, int(payload.get("max_clip_seconds", 0) or 0))),
                    str(payload.get("watermark_text") if payload.get("watermark_text") is not None else "@clipraag_ai").strip()[:48],
                    str(payload.get("hook_title", "") or "").strip()[:90],
                    str(payload.get("required_hashtags", "") or "").strip()[:180],
                    str(payload.get("required_mention", "") or "").strip()[:80],
                    str(payload.get("campaign_id", "") or "").strip()[:64],
                    str(payload.get("logo_data_url", "") or "").strip()[:1_500_000],
                    str(payload.get("logo_position", "top-right") or "top-right").strip()[:24],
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
            out = [dict(r) for r in rows]
            job_ids = [r["job_id"] for r in out if r.get("job_id")]
            posts_by_job: dict[str, list[dict[str, str]]] = {}
            if job_ids:
                placeholders = ",".join("?" for _ in job_ids)
                try:
                    p_rows = db.execute(
                        f"""SELECT job_id, platform, status, published_url, title
                            FROM scheduled_posts
                            WHERE job_id IN ({placeholders})""",
                        job_ids,
                    ).fetchall()
                    for pr in p_rows:
                        posts_by_job.setdefault(pr["job_id"], []).append(dict(pr))
                except sqlite3.OperationalError:
                    pass
            camp_map: dict[str, dict[str, Any]] = {}
            camp_ids = list({str(r.get("campaign_id") or "").strip() for r in out if r.get("campaign_id")})
            if camp_ids:
                placeholders = ",".join("?" for _ in camp_ids)
                try:
                    c_rows = db.execute(
                        f"SELECT id, title, campaign_url, cpm_usd, region_eligible FROM cr_campaigns WHERE id IN ({placeholders})",
                        camp_ids,
                    ).fetchall()
                    for cr in c_rows:
                        camp_map[cr["id"]] = dict(cr)
                except sqlite3.OperationalError:
                    pass
            # Sync published campaign clip URLs into cr_submissions so earnings tracker stays up to date
            for r in out:
                posts = posts_by_job.get(r.get("job_id") or "", [])
                pub_links = [
                    {"platform": p["platform"], "url": p["published_url"], "title": p.get("title") or ""}
                    for p in posts
                    if p.get("published_url")
                ]
                r["published_links"] = pub_links
                cid = str(r.get("campaign_id") or "").strip()
                camp = camp_map.get(cid)
                r["campaign_url"] = (camp or {}).get("campaign_url") or ""
                if cid and pub_links:
                    try:
                        for pl in pub_links:
                            exists = db.execute(
                                "SELECT id FROM cr_submissions WHERE clip_url = ?",
                                (pl["url"],),
                            ).fetchone()
                            if not exists:
                                db.execute(
                                    """INSERT INTO cr_submissions (
                                           id, user_id, campaign_title, clip_url, platform,
                                           views, cpm_usd, indian_eligible, status, created_at
                                       ) VALUES (?, 'admin_key', ?, ?, ?, 0, ?, ?, 'submitted', ?)""",
                                    (
                                        uuid.uuid4().hex[:12],
                                        (camp or {}).get("title") or r.get("channel_name") or "Paid Clipping",
                                        pl["url"],
                                        "YouTube Shorts" if pl["platform"] == "youtube" else "Instagram Reels",
                                        float((camp or {}).get("cpm_usd") or 1.5),
                                        0 if (camp or {}).get("region_eligible") == "tier1_only" else 1,
                                        _now_iso(),
                                    ),
                                )
                    except sqlite3.OperationalError:
                        pass
        return out

    def _enqueue_video_for_channel(self, channel: dict[str, Any], entry: dict[str, str]) -> dict[str, Any]:
        run_id = uuid.uuid4().hex[:14]
        now_iso = _now_iso()
        is_music = self._is_music_mode(channel)
        run_mode = "music" if is_music else "clipping"
        job_id = self.enqueue_cb(
            {
                "url": entry["url"],
                "max_clips": int(channel.get("max_clips") or 2),
                "target_clip_seconds": int(channel.get("target_clip_seconds") or 35),
                "min_clip_seconds": int(channel.get("min_clip_seconds") or 0),
                "max_clip_seconds": int(channel.get("max_clip_seconds") or 0),
                "viral_template": channel.get("viral_template") or "rounded_cinema",
                "ultra_quality": bool(channel.get("ultra_quality", True)),
                "auto_silence_cut": bool(channel.get("auto_silence_cut", not is_music)),
                "voice_boost": bool(channel.get("voice_boost", not is_music)),
                "caption_size": channel.get("caption_size") or "large",
                "watermark_text": str(channel.get("watermark_text") if channel.get("watermark_text") is not None else "@clipraag_ai"),
                "hook_title": channel.get("hook_title") or "",
                "logo_data_url": channel.get("logo_data_url") or "",
                "logo_position": channel.get("logo_position") or "top-right",
            }
        )
        plats = channel.get("platforms") or ["youtube"]
        with self._connect() as db:
            db.execute(
                """INSERT INTO autopilot_runs (
                       id, channel_row_id, channel_name, video_id, video_title,
                       video_url, job_id, status, published_count, error_message,
                       run_mode, campaign_id, required_hashtags, required_mention,
                       target_social_id, target_instagram_id, platforms_json, auto_publish,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, 'rendering', 0, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    channel["id"],
                    channel.get("channel_name", ""),
                    entry["video_id"],
                    entry["title"],
                    entry["url"],
                    job_id,
                    run_mode,
                    str(channel.get("campaign_id") or "")[:64],
                    str(channel.get("required_hashtags") or "")[:180],
                    str(channel.get("required_mention") or "")[:80],
                    str(channel.get("target_social_id") or "")[:64],
                    str(channel.get("target_instagram_id") or "")[:64],
                    json.dumps(plats),
                    1 if channel.get("auto_publish", True) else 0,
                    now_iso,
                    now_iso,
                ),
            )
            if not str(channel.get("id") or "").startswith("direct_"):
                db.execute(
                    "UPDATE autopilot_channels SET last_video_id = ?, last_checked_at = ?, last_error = '' WHERE id = ?",
                    (entry["video_id"], now_iso, channel["id"]),
                )
            row = db.execute("SELECT * FROM autopilot_runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row)

    def queue_clipping_source(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Queue either a single video/live URL or a YouTube channel into Clipping Autopilot."""
        source_url = str(payload.get("source_url") or payload.get("url") or "").strip()
        if not source_url:
            raise ValueError("Enter a YouTube video, live stream, Twitch clip, or YouTube channel URL.")

        settings = self.get_settings()
        target_yt = str(payload.get("target_social_id") or settings.get("clipping_youtube_id") or "").strip()
        target_ig = str(payload.get("target_instagram_id") or settings.get("clipping_instagram_id") or "").strip()
        template = payload.get("viral_template") or settings.get("clipping_template") or "rounded_cinema"
        raw_wm = payload.get("watermark_text")
        watermark = str(settings.get("clipping_watermark") or "@CastVaultHQ · ClipRaag.AI").strip() if raw_wm is None else str(raw_wm).strip()
        platforms = [
            p for p in (payload.get("platforms") or ["youtube"])
            if str(p).lower() in ("youtube", "instagram")
        ] or ["youtube"]

        if _is_single_video_url(source_url):
            vid = _extract_video_id(source_url) or uuid.uuid4().hex[:11]
            campaign_id = str(payload.get("campaign_id") or "").strip()[:64]
            channel_row_id = f"direct_{campaign_id or 'clip'}"
            force_reclip = bool(payload.get("force_reclip", False))
            with self._connect() as db:
                existing = db.execute(
                    "SELECT * FROM autopilot_runs WHERE channel_row_id = ? AND video_id = ?",
                    (channel_row_id, vid),
                ).fetchone()
            if existing and not force_reclip:
                ex = dict(existing)
                return {
                    "status": "already_queued",
                    "message": f"Already in Autopilot ({ex.get('status')}): {ex.get('video_title') or vid}",
                    "run": ex,
                }
            if existing and force_reclip:
                vid = f"{vid}_{uuid.uuid4().hex[:4]}"

            title = _fetch_video_title_fast(source_url, fallback=str(payload.get("title") or "").strip())
            label = str(payload.get("channel_name") or payload.get("creator") or "CastVault Clipping").strip()[:80]
            pseudo_channel = {
                "id": channel_row_id,
                "channel_name": label,
                "channel_mode": "clipping",
                "viral_template": template,
                "ultra_quality": True,
                "auto_silence_cut": True,
                "voice_boost": True,
                "caption_size": payload.get("caption_size") or "large",
                "max_clips": max(1, min(5, int(payload.get("max_clips") or 2))),
                "target_clip_seconds": max(15, min(60, int(payload.get("target_clip_seconds") or 35))),
                "min_clip_seconds": max(0, min(60, int(payload.get("min_clip_seconds") or 0))),
                "max_clip_seconds": max(0, min(90, int(payload.get("max_clip_seconds") or 0))),
                "watermark_text": watermark,
                "hook_title": str(payload.get("hook_title") or "").strip()[:90],
                "required_hashtags": str(payload.get("required_hashtags") or "").strip()[:180],
                "required_mention": str(payload.get("required_mention") or "").strip()[:80],
                "campaign_id": campaign_id,
                "logo_data_url": str(payload.get("logo_data_url") or "")[:1_500_000],
                "logo_position": str(payload.get("logo_position") or "top-right")[:24],
                "platforms": platforms,
                "auto_publish": bool(payload.get("auto_publish", True)),
                "target_social_id": target_yt,
                "target_instagram_id": target_ig,
            }
            run = self._enqueue_video_for_channel(
                pseudo_channel,
                {"video_id": vid, "title": title, "url": source_url},
            )
            return {"status": "queued", "kind": "video", "run": run}

        # Otherwise treat as a YouTube Channel URL / @handle -> add to Watchlist & clip latest immediately
        channel_id, detected_name = resolve_youtube_channel(source_url)
        with self._connect() as db:
            existing_ch = db.execute(
                "SELECT * FROM autopilot_channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        if existing_ch:
            ch = self._serialize_channel(existing_ch)
            run_res = self.run_channel_now(ch["id"])
            return {"status": run_res.get("status", "ok"), "kind": "channel", "channel": ch, **run_res}

        ch = self.add_channel(
            {
                "channel_input": source_url,
                "channel_name": str(payload.get("channel_name") or payload.get("creator") or detected_name).strip(),
                "channel_mode": "clipping",
                "viral_template": template,
                "ultra_quality": True,
                "auto_silence_cut": True,
                "voice_boost": True,
                "caption_size": payload.get("caption_size") or "large",
                "max_clips": max(1, min(5, int(payload.get("max_clips") or 2))),
                "target_clip_seconds": max(15, min(60, int(payload.get("target_clip_seconds") or 35))),
                "min_clip_seconds": max(0, min(60, int(payload.get("min_clip_seconds") or 0))),
                "max_clip_seconds": max(0, min(90, int(payload.get("max_clip_seconds") or 0))),
                "watermark_text": watermark,
                "hook_title": str(payload.get("hook_title") or "").strip(),
                "required_hashtags": str(payload.get("required_hashtags") or "").strip(),
                "required_mention": str(payload.get("required_mention") or "").strip(),
                "campaign_id": str(payload.get("campaign_id") or "").strip(),
                "logo_data_url": str(payload.get("logo_data_url") or ""),
                "logo_position": str(payload.get("logo_position") or "top-right"),
                "platforms": platforms,
                "auto_publish": bool(payload.get("auto_publish", True)),
                "target_social_id": target_yt,
                "target_instagram_id": target_ig,
            }
        )
        run_res = self.run_channel_now(ch["id"])
        return {"status": run_res.get("status", "created"), "kind": "channel", "channel": ch, **run_res}

    def run_channel_now(self, row_id: str) -> dict[str, Any]:
        """Check a channel RSS feed immediately and enqueue its latest unclipped video."""
        with self._connect() as db:
            ch_row = db.execute("SELECT * FROM autopilot_channels WHERE id = ?", (row_id,)).fetchone()
        if not ch_row:
            raise LookupError("Autopilot channel not found.")
        channel = self._serialize_channel(ch_row)
        try:
            feed_name, entries = fetch_latest_rss_entries(channel["channel_id"], limit=15)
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

            # Fallback beyond the latest 15 RSS uploads so daily 3-Short channels keep pulling back-catalog songs
            try:
                import subprocess

                res = subprocess.run(
                    [
                        "yt-dlp",
                        "--flat-playlist",
                        "--dump-single-json",
                        "--no-warnings",
                        "--playlist-end",
                        "50",
                        f"https://www.youtube.com/channel/{channel['channel_id']}/videos",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if res.returncode == 0 and res.stdout.strip():
                    pl = json.loads(res.stdout)
                    for item in pl.get("entries") or []:
                        vid = str(item.get("id") or "").strip()
                        live_st = str(item.get("live_status") or "").lower()
                        if not vid or live_st in ("is_live", "is_upcoming") or (item.get("duration") or 180) < 90:
                            continue
                        with self._connect() as db:
                            seen = db.execute(
                                "SELECT id FROM autopilot_runs WHERE channel_row_id = ? AND video_id = ?",
                                (row_id, vid),
                            ).fetchone()
                        if not seen:
                            fallback_entry = {
                                "video_id": vid,
                                "title": str(item.get("title") or vid)[:140],
                                "url": f"https://www.youtube.com/watch?v={vid}",
                            }
                            run = self._enqueue_video_for_channel(channel, fallback_entry)
                            return {"status": "queued", "run": run}
            except Exception as pl_exc:
                log.warning("Autopilot playlist fallback failed for %s: %s", channel.get("channel_name"), pl_exc)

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
        slots_str: str | None = None,
        cap_per_day: int | None = None,
    ) -> datetime:
        """Find the next open IST daily Short upload slot per destination channel."""
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        shorts_per_day = max(1, min(15, int(cap_per_day or settings.get("shorts_per_day") or 3)))
        raw_slots = slots_str if slots_str is not None else settings.get("short_slots_ist")
        slots = self._parse_short_slots_ist(raw_slots, shorts_per_day)
        yt_daily_limit = max(15, shorts_per_day)

        slot_capacity: dict[tuple[int, int], int] = {}
        for s in slots:
            slot_capacity[s] = slot_capacity.get(s, 0) + 1
        has_dense_or_batch_slots = any(c > 1 for c in slot_capacity.values()) or any(
            abs((slots[i + 1][0] * 60 + slots[i + 1][1]) - (slots[i][0] * 60 + slots[i][1])) < 45
            for i in range(len(slots) - 1)
        )

        day_clips: dict[str, set[tuple[str, int]]] = {}
        day_slot_used: dict[tuple[str, int, int], set[tuple[str, int]]] = {}
        taken_utc: list[datetime] = []
        dest_id = (dest_account_id or "").strip()
        try:
            with self._connect() as db:
                rows = db.execute(
                    """SELECT job_id, clip_number, scheduled_at, publish_at, target_account_id, post_type
                       FROM scheduled_posts
                       WHERE status IN ('scheduled', 'publishing', 'published')
                         AND (post_type IS NULL OR post_type != 'long')"""
                ).fetchall()
            for r in rows:
                row_acc = str(r["target_account_id"] or "").strip()
                if dest_id and row_acc and row_acc != dest_id:
                    continue
                dt = _parse_iso(r["publish_at"]) or _parse_iso(r["scheduled_at"])
                if not dt:
                    continue
                taken_utc.append(dt)
                dt_ist = dt.astimezone(ist_tz)
                day_key = dt_ist.strftime("%Y-%m-%d")
                clip_key = (str(r["job_id"] or ""), int(r["clip_number"] or 1))
                day_clips.setdefault(day_key, set()).add(clip_key)
                bucket = (day_key, dt_ist.hour, dt_ist.minute)
                day_slot_used.setdefault(bucket, set()).add(clip_key)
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
                if has_dense_or_batch_slots:
                    if len(day_slot_used.get((day_key, hh, mm), set())) >= slot_capacity[(hh, mm)]:
                        continue
                elif any(abs((slot_utc - existing).total_seconds()) < 2700 for existing in taken_utc):
                    continue
                if reserve_youtube and self.social_publisher and hasattr(self.social_publisher, "count_youtube_uploads_for_date"):
                    if self.social_publisher.count_youtube_uploads_for_date(slot_utc.strftime("%Y-%m-%d"), target_account_id=dest_id) >= yt_daily_limit:
                        continue
                return slot_utc
        return self._safe_youtube_schedule_dt(min_dt, max_daily_uploads=yt_daily_limit) if reserve_youtube else min_dt

    def _finalize_rendering_runs(self, settings: dict[str, Any]) -> None:
        with self._connect() as db:
            pending = db.execute(
                """SELECT r.*,
                          c.channel_input,
                          c.channel_mode AS ch_mode,
                          c.platforms_json AS ch_platforms_json,
                          c.auto_publish AS ch_auto_publish,
                          c.auto_silence_cut,
                          c.target_social_id AS ch_target_social_id,
                          c.target_instagram_id AS ch_target_instagram_id,
                          c.required_hashtags AS ch_required_hashtags,
                          c.required_mention AS ch_required_mention,
                          c.campaign_id AS ch_campaign_id
                   FROM autopilot_runs r
                   LEFT JOIN autopilot_channels c ON c.id = r.channel_row_id
                   WHERE r.status IN ('queued', 'rendering')"""
            ).fetchall()

        if not pending:
            return

        accounts = self.social_publisher.get_accounts_summary() if self.social_publisher else {}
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

            rkeys = set(row.keys())
            raw_plats = (row["platforms_json"] if "platforms_json" in rkeys else "") or (row["ch_platforms_json"] if "ch_platforms_json" in rkeys else "") or '["youtube"]'
            try:
                desired = json.loads(raw_plats)
            except Exception:
                desired = ["youtube"]
            is_music_mode = self._is_music_mode(
                {
                    "channel_mode": (row["ch_mode"] if "ch_mode" in rkeys else "") or (row["run_mode"] if "run_mode" in rkeys else ""),
                    "auto_silence_cut": row["auto_silence_cut"] if "auto_silence_cut" in rkeys else None,
                    "channel_name": row["channel_name"],
                    "video_title": row["video_title"],
                }
            )
            explicit_yt_id = str((row["target_social_id"] if "target_social_id" in rkeys else "") or (row["ch_target_social_id"] if "ch_target_social_id" in rkeys else "") or "").strip()
            target_ig_id = str((row["target_instagram_id"] if "target_instagram_id" in rkeys else "") or (row["ch_target_instagram_id"] if "ch_target_instagram_id" in rkeys else "") or "").strip()
            if not is_music_mode and not target_ig_id:
                target_ig_id = str(settings.get("clipping_instagram_id") or "").strip()
            yt_list = accounts.get("youtube_channels") or []
            ig_list = accounts.get("instagram_channels") or []
            target_yt_id = self._resolve_dest_youtube_id(
                explicit_id=explicit_yt_id,
                is_music=is_music_mode,
                yt_list=yt_list,
                settings=settings,
            )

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
            auto_pub_val = row["ch_auto_publish"] if ("ch_auto_publish" in rkeys and row["ch_auto_publish"] is not None) else (row["auto_publish"] if "auto_publish" in rkeys else 1)
            auto_publish = bool(auto_pub_val) and bool(connected)

            if not auto_publish:
                with self._connect() as db:
                    db.execute(
                        "UPDATE autopilot_runs SET status = 'ready', updated_at = ? WHERE id = ?",
                        (_now_iso(), row["id"]),
                    )
                continue

            req_hashtags = str((row["required_hashtags"] if "required_hashtags" in rkeys else "") or (row["ch_required_hashtags"] if "ch_required_hashtags" in rkeys else "") or "").strip()
            req_mention = str((row["required_mention"] if "required_mention" in rkeys else "") or (row["ch_required_mention"] if "ch_required_mention" in rkeys else "") or "").strip()
            campaign_id = str((row["campaign_id"] if "campaign_id" in rkeys else "") or (row["ch_campaign_id"] if "ch_campaign_id" in rkeys else "") or "").strip()

            scheduled_cnt = 0
            last_err = ""
            next_min_dt = _now_utc() + timedelta(minutes=5)
            used_lyric_hooks: set[str] = set()
            for idx, clip in enumerate(clips):
                clip_no = int(clip.get("clip_number") or clip.get("number") or (idx + 1))
                seo = clip.get("seo") or {}
                yt_seo = seo.get("youtube") or {}
                ig_seo = seo.get("instagram") or {}
                raw_source_title = (row["video_title"] or ("Viral Mix" if is_music_mode else "Viral Clip")).strip()
                lyric_hook = str(clip.get("hook_title") or "").strip()
                if lyric_hook and lyric_hook.lower() in used_lyric_hooks:
                    cap_lines = [ln.strip() for ln in str(clip.get("caption") or "").splitlines() if len(ln.strip()) >= 8]
                    alt_line = next((ln[:44] for ln in cap_lines if ln.lower() not in used_lyric_hooks and ln.lower() not in raw_source_title.lower()), "")
                    lyric_hook = alt_line or f"{lyric_hook[:34].strip()} (Cut {clip_no})"
                if lyric_hook:
                    used_lyric_hooks.add(lyric_hook.lower())
                has_real_lyric_hook = bool(
                    lyric_hook
                    and len(lyric_hook) >= 6
                    and "part " not in lyric_hook.lower()
                    and "highlight" not in lyric_hook.lower()
                    and lyric_hook.lower() not in raw_source_title.lower()
                )
                mood_em = {"sad": "💔", "romantic": "🥀", "hype": "🔥", "devotional": "🙏", "lofi": "🌙"}.get(
                    str(clip.get("music_emotion") or "").lower(), "🎧"
                )
                short_song = (
                    re.sub(r"\s*[-|]\s*(?:Atronix|Choursh|Chillout|Non-Stop).*$", "", raw_source_title, flags=re.I).strip()[:34]
                    or raw_source_title[:34].strip()
                )
                clean_music_title = (
                    f"{mood_em} {lyric_hook[:44].strip()} — {short_song} #Shorts"
                    if has_real_lyric_hook
                    else f"{mood_em} {raw_source_title[:68].strip()} (Part {clip_no}) #Shorts"
                )
                raw_spoken_title = (
                    clip.get("title")
                    or yt_seo.get("title")
                    or clip.get("hook_title")
                    or raw_source_title
                    or f"Viral Clip #{clip_no}"
                ).strip()
                if not is_music_mode:
                    if not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", raw_spoken_title):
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
                            raw_spoken_title = f"{raw_spoken_title[:80].strip()} {em}"
                    if "#shorts" not in raw_spoken_title.lower():
                        raw_spoken_title = f"{raw_spoken_title[:84].strip()} #Shorts"
                clip_title = (clean_music_title if is_music_mode else raw_spoken_title).strip()
                if is_music_mode:
                    base_desc = (
                        yt_seo.get("description")
                        or f"{raw_source_title} — Studio Bass & Cinema Audio Cut."
                    ).strip()
                    src_name = (row["channel_name"] or "Atronix Music").strip()
                    ch_inp = str(row["channel_input"] or "") if "channel_input" in rkeys else ""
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
                    if req_mention or req_hashtags:
                        comp_line = " ".join(p for p in (req_mention, req_hashtags) if p).strip()
                        if comp_line:
                            desc_parts.append(comp_line)
                    if row["video_url"]:
                        src_label = (row["channel_name"] or "Original Creator").strip()
                        desc_parts.append(f"🎙️ Source ({src_label}): {row['video_url']}")
                    if cta_line:
                        desc_parts.append(cta_line)
                    desc_parts.append("Turn long podcasts into viral Shorts automatically: https://clipcraft-ai-studio.pages.dev")
                full_desc = "\n\n".join(desc_parts)
                sched_dt = self._next_short_slot_utc(
                    next_min_dt,
                    settings,
                    dest_account_id=target_yt_id or target_ig_id,
                    reserve_youtube=("youtube" in connected),
                    slots_str=(settings.get("clipping_slots_ist") if not is_music_mode else None),
                    cap_per_day=(settings.get("clipping_shorts_per_day") if not is_music_mode else None),
                )
                if sched_dt > next_min_dt:
                    next_min_dt = sched_dt
                default_tags = (
                    ["shorts", "atronix music", "chourshmusic", "hindi mashup", "bollywood lofi", "music", "acapella"]
                    if is_music_mode
                    else ["shorts", "podcastclips", "broadcast", "castvaulthq", "clipraag"]
                )
                extra_tags = [t.lstrip("#@").strip() for t in f"{req_hashtags} {req_mention}".split() if t.strip()]
                yt_tags = list(dict.fromkeys([*(yt_seo.get("tags") or default_tags), *extra_tags]))[:18]
                hashtag_str = (
                    "#Shorts #AtronixMusic #ChourshMusic #Mashup #Acapella"
                    if is_music_mode
                    else (" ".join(dict.fromkeys(["#Shorts", "#Podcast", "#Reels", "#CastVaultHQ", *req_hashtags.split()]))).strip()
                )
                ig_cap = (ig_seo.get("caption") or f"{clip_title}\n\n{hashtag_str}").strip()
                if req_mention and req_mention not in ig_cap:
                    ig_cap = f"{ig_cap}\n\n{req_mention}"
                if cta_line and cta_line not in ig_cap:
                    ig_cap = f"{ig_cap}\n\n{cta_line}"
                first_comment = (
                    "Which line hits the hardest? Drop your favorite lyric below 💔👇\n\n"
                    "🎧 Separate vocals & instrumental free: https://clipcraft-ai-studio.pages.dev/acapella"
                    if is_music_mode
                    else "Agree or disagree? Drop your take below 👇\n\n⚡ Auto-clip podcasts in 30s: https://clipcraft-ai-studio.pages.dev"
                )
                playlist_name = (
                    "Late Night Lofi & Heartbreak Mashups 2026"
                    if is_music_mode
                    else ("Paid Clipping & Brand Highlights" if campaign_id else "CastVault — Viral Podcast & Creator Clips")
                )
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
                        first_comment=first_comment,
                        playlist_name=playlist_name,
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

    def _auto_discover_and_queue_content_rewards(
        self,
        settings: dict[str, Any],
        accounts: dict[str, Any],
        *,
        force: bool = False,
    ) -> bool:
        """Sync live India-eligible campaigns from contentrewards.com and queue 1 unclipped campaign video."""
        now = _now_utc()
        last_sync = _parse_iso(settings.get("last_cr_sync_at"))
        if force or not last_sync or (now - last_sync) >= timedelta(hours=4):
            try:
                from app.content_rewards import sync_live_content_rewards_campaigns

                with self._connect() as db:
                    sync_live_content_rewards_campaigns(db, limit=15)
                    db.execute("UPDATE autopilot_settings SET last_cr_sync_at = ? WHERE id = 1", (_now_iso(),))
            except Exception as sync_exc:
                log.warning("Auto ContentRewards sync skipped: %s", sync_exc)

        yt_list = accounts.get("youtube_channels") or []
        dest_yt = self._resolve_dest_youtube_id(
            explicit_id=str(settings.get("clipping_youtube_id") or "").strip(),
            is_music=False,
            yt_list=yt_list,
            settings=settings,
        )
        if not force and dest_yt:
            cap = int(settings.get("clipping_shorts_per_day") or 5)
            with self._connect() as db:
                queued_cnt = db.execute(
                    """SELECT COUNT(*) FROM scheduled_posts
                       WHERE created_by = 'autopilot'
                         AND target_account_id = ?
                         AND status = 'scheduled'""",
                    (dest_yt,),
                ).fetchone()[0]
            if queued_cnt >= cap:
                return False

        with self._connect() as db:
            try:
                camps = db.execute(
                    """SELECT * FROM cr_campaigns
                       WHERE region_eligible = 'india_worldwide'
                         AND source_url IS NOT NULL
                         AND TRIM(source_url) != ''
                       ORDER BY
                         CASE
                           WHEN id NOT LIKE 'cr_live_%' AND id NOT IN ('cr_global_podcast_01','cr_gaming_global_02','cr_hindi_finance_03','cr_us_only_example_04') THEN 0
                           WHEN id LIKE 'cr_live_%' THEN 1
                           ELSE 2
                         END ASC,
                         cpm_usd DESC,
                         created_at DESC"""
                ).fetchall()
            except sqlite3.OperationalError:
                return False

        tpl = settings.get("clipping_template") or "music_glow"
        wm_default = settings.get("clipping_watermark") or "@CastVaultHQ · ClipRaag.AI"
        clips_per_vid = 5 if settings.get("clipping_hourly_mode") else 2
        for c in camps:
            camp = dict(c)
            src_url = str(camp.get("source_url") or "").strip()
            if not src_url:
                continue
            try:
                res = self.queue_clipping_source(
                    {
                        "source_url": src_url,
                        "title": camp.get("title") or "",
                        "creator": camp.get("creator") or camp.get("platform_name") or "ContentRewards",
                        "channel_name": camp.get("creator") or camp.get("title") or "ContentRewards",
                        "campaign_id": camp.get("id") or "",
                        "viral_template": tpl,
                        "max_clips": clips_per_vid if _is_single_video_url(src_url) else 2,
                        "target_clip_seconds": int(camp.get("target_clip_seconds") or 30),
                        "min_clip_seconds": int(camp.get("min_seconds") or 15),
                        "max_clip_seconds": int(camp.get("max_seconds") or 45),
                        "watermark_text": (str(camp.get("watermark_text") or "").strip() if camp.get("require_watermark") else ""),
                        "hook_title": str(camp.get("hook_title") or "").strip() if camp.get("require_hook_title") else "",
                        "required_hashtags": str(camp.get("required_hashtags") or "").strip(),
                        "required_mention": str(camp.get("required_mention") or "").strip(),
                        "logo_data_url": str(camp.get("logo_data_url") or ""),
                        "logo_position": str(camp.get("logo_position") or "top-right"),
                        "platforms": ["youtube"],
                        "target_social_id": dest_yt,
                        "target_instagram_id": str(settings.get("clipping_instagram_id") or "").strip(),
                    }
                )
                if res.get("status") == "queued":
                    return True
            except Exception as q_exc:
                log.warning("Auto ContentRewards campaign %s skipped: %s", camp.get("id"), q_exc)
                continue
        return False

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
            in_night_window = 2 <= ist_now.hour < 4
            in_clipping_day_window = (
                bool(settings.get("clipping_hourly_mode") or settings.get("auto_content_rewards"))
                and (8 <= ist_now.hour <= 22)
            )
            night_only = bool(settings.get("night_window_only", True))
            if not force and night_only and not in_night_window and not in_clipping_day_window:
                return {"status": "night_standby", "ist_hour": ist_now.hour, "window": "02:00-04:00 IST"}

            # Protect VPS CPU/RAM: wait until active Autopilot render completes before queuing another
            if not force:
                with self._connect() as db:
                    active_renders = db.execute(
                        "SELECT COUNT(*) FROM autopilot_runs WHERE status IN ('queued', 'rendering')"
                    ).fetchone()[0]
                if active_renders >= 1:
                    return {"status": "render_busy", "active_renders": int(active_renders)}

            interval = timedelta(minutes=settings["poll_interval_minutes"])
            enqueued = 0
            checked = 0

            accounts = self.social_publisher.get_accounts_summary() if self.social_publisher else {}
            yt_list = accounts.get("youtube_channels") or []
            music_cap = max(1, min(15, int(settings.get("shorts_per_day") or 3)))
            clip_cap = max(1, min(15, int(settings.get("clipping_shorts_per_day") or 5)))

            # Check least-recently-checked channels first so music and clipping channels rotate fairly
            ordered_channels = sorted(
                self.list_channels(),
                key=lambda c: str(c.get("last_checked_at") or ""),
            )
            for ch in ordered_channels:
                if not ch["enabled"]:
                    continue
                is_mus = self._is_music_mode(ch)
                if not force and night_only and is_mus and not in_night_window:
                    continue
                if not force and night_only and (not is_mus) and not (in_night_window or in_clipping_day_window):
                    continue
                last_dt = _parse_iso(ch.get("last_checked_at"))
                eff_interval = timedelta(minutes=20) if (not is_mus and settings.get("clipping_hourly_mode")) else interval
                if not force and last_dt and (now - last_dt) < eff_interval:
                    continue
                dest_yt = self._resolve_dest_youtube_id(
                    explicit_id=str(ch.get("target_social_id") or "").strip(),
                    is_music=is_mus,
                    yt_list=yt_list,
                    settings=settings,
                )
                ch_cap = music_cap if is_mus else clip_cap
                if not force and dest_yt:
                    with self._connect() as db:
                        queued_cnt = db.execute(
                            """SELECT COUNT(*) FROM scheduled_posts
                               WHERE created_by = 'autopilot'
                                 AND target_account_id = ?
                                 AND status = 'scheduled'""",
                            (dest_yt,),
                        ).fetchone()[0]
                    if queued_cnt >= ch_cap:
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

            if enqueued == 0 and settings.get("auto_content_rewards") and (force or in_night_window or in_clipping_day_window):
                if self._auto_discover_and_queue_content_rewards(settings, accounts, force=force):
                    enqueued += 1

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
        settings = self.get_settings()
        channels = self.list_channels()
        for ch in channels:
            is_mus = self._is_music_mode(ch)
            ch["channel_mode"] = "music" if is_mus else "clipping"
            tid = self._resolve_dest_youtube_id(
                explicit_id=ch.get("target_social_id") or "",
                is_music=is_mus,
                yt_list=yt_channels,
                settings=settings,
            )
            matched = yt_by_id.get(tid) if tid else next((c for c in yt_channels if c.get("is_default")), None)
            ch["target_social_name"] = (matched or {}).get("account_name") or accounts.get("youtube", {}).get("account_name") or "Default YouTube"
            ig_tid = ch.get("target_instagram_id") or ("" if is_mus else settings.get("clipping_instagram_id") or "")
            ig_matched = ig_by_id.get(ig_tid) if ig_tid else next((c for c in ig_channels if c.get("is_default")), None)
            ch["target_instagram_name"] = (ig_matched or {}).get("account_name") or accounts.get("instagram", {}).get("account_name") or "Default Instagram"

        clip_dest_id = self._resolve_dest_youtube_id(
            explicit_id=settings.get("clipping_youtube_id") or "",
            is_music=False,
            yt_list=yt_channels,
            settings=settings,
        )
        clip_dest_ch = yt_by_id.get(clip_dest_id) or {}
        clip_sched = 0
        clip_pub = 0
        if clip_dest_id:
            with self._connect() as db:
                try:
                    clip_sched = db.execute(
                        "SELECT COUNT(*) FROM scheduled_posts WHERE target_account_id = ? AND status = 'scheduled'",
                        (clip_dest_id,),
                    ).fetchone()[0]
                    clip_pub = db.execute(
                        "SELECT COUNT(*) FROM scheduled_posts WHERE target_account_id = ? AND status = 'published'",
                        (clip_dest_id,),
                    ).fetchone()[0]
                except sqlite3.OperationalError:
                    pass

        runs = self.list_runs(limit=25)

        return {
            "settings": settings,
            "clipping": {
                "dest_youtube_id": clip_dest_id,
                "dest_youtube_name": clip_dest_ch.get("account_name") or "Drop clipx",
                "dest_youtube_connected": bool(clip_dest_ch.get("connected")),
                "watchlist_count": sum(1 for c in channels if c.get("channel_mode") == "clipping" and c.get("enabled")),
                "scheduled_pending": int(clip_sched),
                "published_total": int(clip_pub),
            },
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
