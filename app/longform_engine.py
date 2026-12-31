"""BitLore — USA 100% Monetizable Long-Form Documentary Engine (16:9 + Auto Teaser Shorts Funnel)."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import html
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import threading
import textwrap
import time
from typing import Any, Callable
from urllib.parse import quote, quote_plus
import uuid
import wave
import xml.etree.ElementTree as ET

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat
from pydantic import BaseModel, Field
import requests

from app.suspense_story import (
    ANIMATE_3D_MODES,
    STORY_MODES,
    VIRAL_SCENARIO_PRESETS,
    build_cast_preview,
    build_suspense_storyboard,
    ensure_suspense_bgm,
    ensure_tension_hit,
    normalize_animate_3d_mode,
    normalize_story_mode,
    pick_caption_font_for_lang,
    render_scene_hud_png,
    synthesize_dialogue_beat,
)

log = logging.getLogger("creator_studio.longform")

SUPPORTED_LANGUAGES = [
    {"id": "en", "label": "English (US / Global)", "default_voice": "en-US-AndrewNeural"},
    {"id": "hi", "label": "Hindi / Hinglish (हिन्दी)", "default_voice": "hi-IN-MadhurNeural"},
    {"id": "gu", "label": "Gujarati (ગુજરાતી)", "default_voice": "gu-IN-NiranjanNeural"},
]
VALID_LANGUAGE_IDS = {item["id"] for item in SUPPORTED_LANGUAGES}
DEFAULT_VOICE_BY_LANG = {item["id"]: item["default_voice"] for item in SUPPORTED_LANGUAGES}

US_VOICES = [
    {"id": "en-US-AndrewNeural", "label": "Andrew US (Deep Documentary — Recommended)", "lang": "en"},
    {"id": "en-US-BrianNeural", "label": "Brian US (Clear Investigative)", "lang": "en"},
    {"id": "en-US-GuyNeural", "label": "Guy US (Crisp Explainer)", "lang": "en"},
    {"id": "en-US-AriaNeural", "label": "Aria US (Modern Studio)", "lang": "en"},
    {"id": "hi-IN-MadhurNeural", "label": "Madhur Hindi (Deep Storyteller — Recommended)", "lang": "hi"},
    {"id": "hi-IN-SwaraNeural", "label": "Swara Hindi (Expressive Narrator)", "lang": "hi"},
    {"id": "gu-IN-NiranjanNeural", "label": "Niranjan Gujarati (Clear Storyteller — Recommended)", "lang": "gu"},
    {"id": "gu-IN-DhwaniNeural", "label": "Dhwani Gujarati (Natural Expressive)", "lang": "gu"},
]

VOICE_FALLBACKS_BY_LANG = {
    "en": ["en-US-AndrewNeural", "en-US-BrianNeural", "en-US-GuyNeural", "en-US-AriaNeural"],
    "hi": ["hi-IN-MadhurNeural", "hi-IN-SwaraNeural"],
    "gu": ["gu-IN-NiranjanNeural", "gu-IN-DhwaniNeural"],
}


def _normalize_language(lang: str | None) -> str:
    code = str(lang or "en").strip().lower()
    if code in VALID_LANGUAGE_IDS:
        return code
    if code.startswith("hi"):
        return "hi"
    if code.startswith("gu"):
        return "gu"
    return "en"


def _voice_lang(voice_name: str | None) -> str:
    v = str(voice_name or "").strip().lower()
    if v.startswith("hi-"):
        return "hi"
    if v.startswith("gu-"):
        return "gu"
    return "en"

FALLBACK_MYSTERY_TOPICS = [
    "Why Every AI Lab Is Quietly Panicking Right Now",
    "The $40 Billion Nvidia Leak Nobody Was Supposed to See",
    "How One Hidden Software Update Broke Half the Internet",
    "Why Silicon Valley's Biggest CEOs Are Suddenly Walking Away",
    "The Secret AI Benchmark Scandal That Shocked Wall Street",
    "Inside the 48-Hour Cloud Outage That Cost Billions",
    "Why Big Tech Is Quietly Killing Its Most Hyped AI Product",
    "The Whistleblower Memo That Put Big Tech on Red Alert",
]

ACCENT_PALETTES = [
    ((10, 14, 24), (56, 189, 248), (14, 165, 233)),    # Cyan Tech
    ((15, 12, 24), (168, 85, 247), (139, 92, 246)),    # Indigo Deep
    ((18, 13, 14), (245, 158, 11), (217, 119, 6)),     # Amber Alert
    ((18, 11, 16), (244, 63, 94), (225, 29, 72)),      # Crimson Mystery
    ((10, 18, 18), (16, 185, 129), (5, 150, 105)),     # Emerald Data
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:80]


def _strip_html_text(raw: str) -> str:
    txt = html.unescape(str(raw or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _clean_narration_text(text: str) -> str:
    txt = str(text or "").strip()
    if not txt:
        return ""
    txt = txt.replace("“", '"').replace("”", '"').replace("’", "'")
    txt = re.sub(r"\*\*([^*]+)\*\*", r"\1", txt)
    # Remove single-quote wrappers around buzzwords like 'Offensive AI' or 'Post-Privacy'
    txt = re.sub(r"(?<!\w)'([A-Za-z0-9][A-Za-z0-9\s-]{1,32})'(?!\w)", r"\1", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    if txt and txt[-1] not in ".!?\"।॥":
        txt += "।" if any("\u0900" <= ch <= "\u097f" for ch in txt) else "."
    return txt or uuid.uuid4().hex[:12]


def _load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansGujarati-Bold.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\NirmalaB.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansGujarati-Regular.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\Nirmala.ttf",
            r"C:\Windows\Fonts\arial.ttf",
        ]
    )
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _load_display_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load heavy condensed display font for YouTube thumbnails and kinetic impact callouts."""
    candidates = [
        "/usr/share/fonts/truetype/liberation/LiberationSansNarrow-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        r"C:\Windows\Fonts\impact.ttf",
        r"C:\Windows\Fonts\ArialNovaCond-Bold.ttf",
        r"C:\Windows\Fonts\bahnschrift.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return _load_font(size, bold=True)


def _parse_json_safe(raw: str) -> dict[str, Any] | None:
    txt = (raw or "").strip()
    if not txt:
        return None
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            return parsed[0]
        return None
    except Exception:
        m = re.search(r"\{[\s\S]*\}", txt)
        if m:
            try:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict):
                    return parsed
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    return parsed[0]
                return None
            except Exception:
                return None
        return None


def _ffprobe_duration(path: Path) -> float:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return max(0.5, float((res.stdout or "0").strip() or 0))
    except Exception:
        return 0.0


def _mask_key(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}...{s[-4:]}"


class LongFormEngine:
    """Discovers trending tech/business mysteries, builds dynamic 16:9 docs + 2 teaser Shorts."""

    def __init__(self, db_path: Path, jobs_dir: Path, social_publisher: Any):
        self.db_path = db_path
        self.jobs_dir = jobs_dir
        self.long_dir = jobs_dir / "_longform"
        self.long_dir.mkdir(parents=True, exist_ok=True)
        self.social_publisher = social_publisher
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._render_sem = threading.Semaphore(1)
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
                CREATE TABLE IF NOT EXISTS longform_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    brand_name TEXT NOT NULL DEFAULT 'The BitLore',
                    niche TEXT NOT NULL DEFAULT 'tech_business_mysteries',
                    voice_name TEXT NOT NULL DEFAULT 'en-US-AndrewNeural',
                    target_minutes INTEGER NOT NULL DEFAULT 13,
                    review_before_publish INTEGER NOT NULL DEFAULT 1,
                    target_youtube_id TEXT DEFAULT '',
                    teaser_youtube_id TEXT DEFAULT '',
                    pexels_api_key TEXT DEFAULT '',
                    elevenlabs_api_key TEXT DEFAULT '',
                    elevenlabs_voice_id TEXT DEFAULT 'pNInz6obpgDQGcFmaJgB',
                    publish_hour_utc INTEGER NOT NULL DEFAULT 15,
                    promo_cta TEXT DEFAULT 'Create Shorts from long videos in 30s: https://clipcraft-ai-studio.pages.dev',
                    last_run_date TEXT DEFAULT ''
                )
            """)
            db.execute("INSERT OR IGNORE INTO longform_settings (id, enabled) VALUES (1, 0)")
            db.execute(
                "UPDATE longform_settings SET voice_name = 'en-US-AndrewNeural' WHERE voice_name = 'en-US-AndrewMultilingualNeural'"
            )
            db.execute(
                "UPDATE longform_settings SET brand_name = 'The BitLore' WHERE brand_name = 'BitLore'"
            )
            cols = {r["name"] for r in db.execute("PRAGMA table_info(longform_settings)").fetchall()}
            if "night_window_only" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN night_window_only INTEGER NOT NULL DEFAULT 1")
            if "publish_hour_ist" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN publish_hour_ist INTEGER NOT NULL DEFAULT 19")
            if "enhance_4k" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN enhance_4k INTEGER NOT NULL DEFAULT 1")
            if "output_resolution" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN output_resolution TEXT NOT NULL DEFAULT '1440p'")
            if "visual_style" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN visual_style TEXT NOT NULL DEFAULT '3d_cinema'")
            if "cf_account_id" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN cf_account_id TEXT DEFAULT ''")
            if "cf_api_token" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN cf_api_token TEXT DEFAULT ''")
            if "fal_api_key" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN fal_api_key TEXT DEFAULT ''")
            if "language" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN language TEXT NOT NULL DEFAULT 'en'")
            if "story_mode" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN story_mode TEXT NOT NULL DEFAULT 'documentary'")
            if "animate_3d_mode" not in cols:
                db.execute("ALTER TABLE longform_settings ADD COLUMN animate_3d_mode TEXT NOT NULL DEFAULT 'hook_only'")
            db.execute("""
                CREATE TABLE IF NOT EXISTS longform_runs (
                    id TEXT PRIMARY KEY,
                    topic_title TEXT NOT NULL,
                    topic_slug TEXT NOT NULL,
                    video_title TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    stage TEXT DEFAULT '',
                    progress INTEGER NOT NULL DEFAULT 0,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    video_path TEXT DEFAULT '',
                    thumbnail_path TEXT DEFAULT '',
                    teaser_job_id TEXT DEFAULT '',
                    youtube_url TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    chapters_json TEXT DEFAULT '[]',
                    metadata_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

    def get_settings(self, mask_secrets: bool = True) -> dict[str, Any]:
        with self._connect() as db:
            row = db.execute("SELECT * FROM longform_settings WHERE id = 1").fetchone()
        d = dict(row) if row else {}
        px = d.get("pexels_api_key") or os.environ.get("PEXELS_API_KEY", "")
        el = d.get("elevenlabs_api_key") or os.environ.get("ELEVENLABS_API_KEY", "")
        cf_acc = d.get("cf_account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        cf_tok = d.get("cf_api_token") or os.environ.get("CLOUDFLARE_API_TOKEN", "")
        fal_k = d.get("fal_api_key") or os.environ.get("FAL_API_KEY", "")
        raw_vstyle = str(d.get("visual_style") or "animoney_2d").strip().lower()
        vstyle = raw_vstyle if raw_vstyle in ("3d_cinema", "2d_graphic", "hybrid", "animoney_2d") else "animoney_2d"
        lang = _normalize_language(d.get("language"))
        story_mode = normalize_story_mode(d.get("story_mode"))
        animate_3d_mode = normalize_animate_3d_mode(d.get("animate_3d_mode"))
        raw_voice = (
            "en-US-AndrewNeural"
            if d.get("voice_name") == "en-US-AndrewMultilingualNeural"
            else (d.get("voice_name") or DEFAULT_VOICE_BY_LANG[lang])
        )
        out = {
            "enabled": bool(d.get("enabled")),
            "brand_name": d.get("brand_name") or "The BitLore",
            "niche": d.get("niche") or "tech_business_mysteries",
            "language": lang,
            "story_mode": story_mode,
            "animate_3d_mode": animate_3d_mode,
            "voice_name": raw_voice,
            "target_minutes": int(d.get("target_minutes") or 20),
            "review_before_publish": bool(d.get("review_before_publish", 1)),
            "target_youtube_id": d.get("target_youtube_id") or "",
            "teaser_youtube_id": d.get("teaser_youtube_id") or "",
            "pexels_set": bool(px.strip()),
            "pexels_masked": _mask_key(px) if mask_secrets else px,
            "elevenlabs_set": bool(el.strip()),
            "elevenlabs_masked": _mask_key(el) if mask_secrets else el,
            "elevenlabs_voice_id": d.get("elevenlabs_voice_id") or "pNInz6obpgDQGcFmaJgB",
            "visual_style": vstyle,
            "cf_account_id": cf_acc.strip() if not mask_secrets else (_mask_key(cf_acc) if cf_acc.strip() else ""),
            "cf_set": bool(cf_acc.strip() and cf_tok.strip()),
            "cf_token_masked": _mask_key(cf_tok) if mask_secrets else cf_tok,
            "fal_set": bool(fal_k.strip()),
            "fal_masked": _mask_key(fal_k) if mask_secrets else fal_k,
            "publish_hour_utc": int(d.get("publish_hour_utc") or 15),
            "night_window_only": bool(d.get("night_window_only", 1)),
            "publish_hour_ist": int(d.get("publish_hour_ist") if d.get("publish_hour_ist") is not None else 19),
            "enhance_4k": bool(d.get("enhance_4k", 1)),
            "output_resolution": str(d.get("output_resolution") or "1440p") if str(d.get("output_resolution") or "1440p") in ("1080p", "1440p", "4k") else "1440p",
            "promo_cta": d.get("promo_cta") or "Create Shorts from long videos in 30s: https://clipcraft-ai-studio.pages.dev",
            "last_run_date": d.get("last_run_date") or "",
        }
        return out

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_settings(mask_secrets=False)
        new_enabled = bool(patch["enabled"]) if "enabled" in patch and patch["enabled"] is not None else cur["enabled"]
        new_brand = str(patch.get("brand_name") or cur["brand_name"]).strip()[:40] or "BitLore"
        new_lang = _normalize_language(patch["language"]) if "language" in patch and patch["language"] is not None else cur["language"]
        new_story_mode = normalize_story_mode(patch["story_mode"]) if "story_mode" in patch and patch["story_mode"] is not None else cur["story_mode"]
        new_animate_3d_mode = normalize_animate_3d_mode(patch["animate_3d_mode"]) if "animate_3d_mode" in patch and patch["animate_3d_mode"] is not None else cur["animate_3d_mode"]
        explicit_voice = str(patch.get("voice_name") or "").strip()[:80]
        if explicit_voice:
            new_voice = explicit_voice
        elif _voice_lang(cur["voice_name"]) != new_lang:
            new_voice = DEFAULT_VOICE_BY_LANG[new_lang]
        else:
            new_voice = cur["voice_name"]
        new_mins = max(2, min(30, int(patch.get("target_minutes") or cur["target_minutes"])))
        new_review = bool(patch["review_before_publish"]) if "review_before_publish" in patch and patch["review_before_publish"] is not None else cur["review_before_publish"]
        new_yt = cur["target_youtube_id"] if patch.get("target_youtube_id") is None else str(patch["target_youtube_id"]).strip()[:64]
        new_teaser_yt = cur["teaser_youtube_id"] if patch.get("teaser_youtube_id") is None else str(patch["teaser_youtube_id"]).strip()[:64]
        new_px = str(patch["pexels_api_key"]).strip()[:120] if str(patch.get("pexels_api_key") or "").strip() else cur["pexels_masked"]
        new_el = str(patch["elevenlabs_api_key"]).strip()[:120] if str(patch.get("elevenlabs_api_key") or "").strip() else cur["elevenlabs_masked"]
        raw_vs = str(patch.get("visual_style") or cur["visual_style"]).strip().lower()
        new_vs = raw_vs if raw_vs in ("3d_cinema", "2d_graphic", "hybrid", "animoney_2d") else cur["visual_style"]
        new_cf_acc = str(patch["cf_account_id"]).strip()[:80] if str(patch.get("cf_account_id") or "").strip() else cur["cf_account_id"]
        new_cf_tok = str(patch["cf_api_token"]).strip()[:160] if str(patch.get("cf_api_token") or "").strip() else cur["cf_token_masked"]
        new_fal = str(patch["fal_api_key"]).strip()[:160] if str(patch.get("fal_api_key") or "").strip() else cur["fal_masked"]
        new_hour = max(0, min(23, int(patch["publish_hour_utc"] if patch.get("publish_hour_utc") is not None else cur["publish_hour_utc"])))
        new_night = bool(patch["night_window_only"]) if "night_window_only" in patch and patch["night_window_only"] is not None else cur["night_window_only"]
        new_pub_ist = max(0, min(23, int(patch["publish_hour_ist"] if patch.get("publish_hour_ist") is not None else cur["publish_hour_ist"])))
        new_enh4k = bool(patch["enhance_4k"]) if "enhance_4k" in patch and patch["enhance_4k"] is not None else cur["enhance_4k"]
        raw_res = str(patch.get("output_resolution") or cur["output_resolution"]).strip().lower()
        new_res = raw_res if raw_res in ("1080p", "1440p", "4k") else cur["output_resolution"]
        new_cta = str(patch["promo_cta"]).strip()[:300] if patch.get("promo_cta") is not None else cur["promo_cta"]

        with self._connect() as db:
            db.execute(
                """UPDATE longform_settings
                   SET enabled = ?, brand_name = ?, language = ?, story_mode = ?, animate_3d_mode = ?, voice_name = ?, target_minutes = ?,
                       review_before_publish = ?, target_youtube_id = ?, teaser_youtube_id = ?,
                       pexels_api_key = ?, elevenlabs_api_key = ?, visual_style = ?,
                       cf_account_id = ?, cf_api_token = ?, fal_api_key = ?,
                       publish_hour_utc = ?, night_window_only = ?, publish_hour_ist = ?,
                       enhance_4k = ?, output_resolution = ?, promo_cta = ?
                   WHERE id = 1""",
                (
                    1 if new_enabled else 0,
                    new_brand,
                    new_lang,
                    new_story_mode,
                    new_animate_3d_mode,
                    new_voice,
                    new_mins,
                    1 if new_review else 0,
                    new_yt,
                    new_teaser_yt,
                    new_px,
                    new_el,
                    new_vs,
                    new_cf_acc,
                    new_cf_tok,
                    new_fal,
                    new_hour,
                    1 if new_night else 0,
                    new_pub_ist,
                    1 if new_enh4k else 0,
                    new_res,
                    new_cta,
                ),
            )
        return self.get_settings()

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM longform_runs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(50, limit)),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for col in ("chapters_json", "metadata_json"):
                try:
                    d[col.replace("_json", "")] = json.loads(d.pop(col, "{}") or "{}")
                except Exception:
                    d[col.replace("_json", "")] = [] if "chapters" in col else {}
            out.append(d)
        return out

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM longform_runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["chapters"] = json.loads(d.pop("chapters_json", "[]") or "[]")
        d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
        return d

    def get_overview(self) -> dict[str, Any]:
        settings = self.get_settings()
        return {
            "settings": settings,
            "runs": self.list_runs(),
            "voices": US_VOICES,
            "languages": SUPPORTED_LANGUAGES,
            "story_modes": STORY_MODES,
            "animate_3d_modes": ANIMATE_3D_MODES,
            "scenario_presets": VIRAL_SCENARIO_PRESETS,
            "cast_preview": build_cast_preview(settings["language"]),
        }

    def start(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._daemon_loop, name="longform-daemon", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2)

    def _daemon_loop(self) -> None:
        while not self._stop_event.wait(90.0):
            try:
                cfg = self.get_settings(mask_secrets=False)
                if not cfg["enabled"]:
                    continue
                now_utc = datetime.now(timezone.utc)
                ist_now = now_utc + timedelta(hours=5, minutes=30)
                today_ist = ist_now.strftime("%Y-%m-%d")
                if cfg["last_run_date"] == today_ist:
                    continue
                # Heavy FFmpeg rendering runs in low-traffic 2:00 AM - 4:00 AM IST window when night mode is enabled
                if cfg.get("night_window_only", True) and not (2 <= ist_now.hour < 4):
                    continue
                with self._connect() as db:
                    active = db.execute(
                        "SELECT COUNT(*) FROM longform_runs WHERE status IN ('queued', 'generating')"
                    ).fetchone()[0]
                if active > 0:
                    continue
                self.enqueue_episode()
                with self._connect() as db:
                    db.execute("UPDATE longform_settings SET last_run_date = ? WHERE id = 1", (today_ist,))
            except Exception as exc:
                log.warning("LongForm daemon error: %s", exc)

    def _used_slugs(self) -> set[str]:
        with self._connect() as db:
            rows = db.execute("SELECT topic_slug FROM longform_runs").fetchall()
        return {r["topic_slug"] for r in rows}

    def _recent_titles(self, limit: int = 10) -> list[str]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT topic_title FROM longform_runs WHERE status != 'failed' ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [str(r["topic_title"] or "").strip() for r in rows if r["topic_title"]]

    def _fetch_live_tech_headlines(self) -> list[str]:
        headlines: list[str] = []
        seen: set[str] = set()

        def _add(label: str, raw_title: str) -> None:
            t = _strip_html_text(raw_title)
            key = re.sub(r"[^a-z0-9]+", "", t.lower())[:48]
            if t and len(t) >= 14 and key not in seen:
                seen.add(key)
                headlines.append(f"[{label}] {t[:155]}")

        # 1. Google Trends US (actual real-time US search spikes with news context)
        try:
            tr = requests.get(
                "https://trends.google.com/trending/rss?geo=US",
                timeout=8,
                headers={"User-Agent": "Mozilla/5.0 (compatible; BitLoreTrends/2.0)"},
            )
            if tr.ok:
                root = ET.fromstring(tr.text)
                for item in root.findall(".//item")[:12]:
                    q_txt = (item.findtext("title") or "").strip()
                    traf = ""
                    news_t = ""
                    for ch in item:
                        tag = ch.tag.split("}")[-1]
                        if tag == "approx_traffic" and ch.text:
                            traf = ch.text.strip()
                        elif tag == "news_item" and not news_t:
                            for sub in ch:
                                if sub.tag.split("}")[-1] == "news_item_title" and sub.text:
                                    news_t = _strip_html_text(sub.text)
                                    break
                    if q_txt and news_t:
                        _add(f"US TREND {traf}".strip(), f"{q_txt}: {news_t}")
        except Exception:
            pass

        # 2. Google News US Technology, Business Top Stories & 48h Viral Consumer Tech/Gaming/Creator feed
        feeds = [
            ("TECH TOP", "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en", 10),
            ("BIZ TOP", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-US&gl=US&ceid=US:en", 10),
            (
                "VIRAL 48H",
                "https://news.google.com/rss/search?q=(YouTube+OR+TikTok+OR+GTA+OR+Xbox+OR+OpenAI+OR+Nvidia+OR+Apple+OR+Tesla+OR+SpaceX+OR+Netflix+OR+Amazon+OR+Elon+OR+MrBeast)+AND+(leak+OR+ban+OR+scandal+OR+lawsuit+OR+billion+OR+exposed+OR+shut+OR+shock+OR+viral+OR+secret)+when:2d&hl=en-US&gl=US&ceid=US:en",
                10,
            ),
        ]
        for label, url, limit in feeds:
            try:
                r = requests.get(url, timeout=10, headers={"User-Agent": "BitLore-Engine/2.0"})
                if r.ok:
                    root = ET.fromstring(r.text)
                    for item in root.findall("./channel/item")[:limit]:
                        _add(label, item.findtext("title") or "")
            except Exception:
                pass

        # 3. High-engagement Hacker News stories (>= 100 pts)
        try:
            hn_res = requests.get("https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=15", timeout=8)
            if hn_res.ok:
                for hit in (hn_res.json().get("hits") or []):
                    t = str(hit.get("title") or "").strip()
                    score = int(hit.get("points") or 0)
                    if t and score >= 100:
                        _add(f"HN {score}pts", t)
        except Exception:
            pass
        return headlines

    def _gemini_json(
        self,
        prompt: str,
        *,
        image_bytes: bytes | None = None,
        image_mime: str = "image/jpeg",
        temperature: float = 0.75,
    ) -> dict[str, Any] | None:
        api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        if not api_key:
            return None
        import base64

        env_model = (os.environ.get("GEMINI_MODEL") or "").strip()
        models = tuple(
            dict.fromkeys(
                m
                for m in (
                    env_model,
                    "gemini-3.5-flash-lite",
                    "gemini-3.1-flash-lite",
                    "gemini-3-flash-preview",
                )
                if m
            )
        )
        parts_payload: list[dict[str, Any]] = [{"text": prompt}]
        if image_bytes:
            parts_payload.append(
                {
                    "inlineData": {
                        "mimeType": image_mime,
                        "data": base64.b64encode(image_bytes).decode("ascii"),
                    }
                }
            )

        for model_name in models:
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                    params={"key": api_key},
                    json={
                        "contents": [{"parts": parts_payload}],
                        "generationConfig": {"responseMimeType": "application/json", "temperature": temperature},
                    },
                    timeout=25,
                )
                if r.ok:
                    parts = (r.json().get("candidates") or [{}])[0].get("content", {}).get("parts") or []
                    raw = "".join(str(p.get("text") or "") for p in parts).strip()
                    parsed = _parse_json_safe(raw)
                    if parsed is not None:
                        return parsed
                    log.warning("Gemini REST %s unparseable JSON (%s), trying next model", model_name, raw[:100])
                else:
                    log.warning("Gemini REST %s status=%s, trying next model", model_name, r.status_code)
                    if r.status_code in (429, 503):
                        time.sleep(1.2)
            except Exception as exc:
                log.warning("Gemini longform REST %s fallback (%s)", model_name, exc)
        return None

    def pick_unique_topic(self, custom_topic: str = "") -> str:
        if custom_topic.strip():
            return custom_topic.strip()[:160]
        used = self._used_slugs()
        recent_titles = self._recent_titles(12)
        stop = {
            "the", "and", "for", "that", "this", "with", "from", "just", "why", "how",
            "what", "into", "over", "after", "inside", "about", "massive", "secret",
            "new", "tech", "big", "news", "report", "says",
        }

        def _sig_words(txt: str) -> set[str]:
            return {w for w in re.findall(r"[a-z0-9]{3,}", (txt or "").lower()) if w not in stop}

        recent_word_sets = [_sig_words(rt) for rt in recent_titles[:8]]

        def _overlaps_recent(cand_title: str) -> bool:
            cw = _sig_words(cand_title)
            if not cw:
                return False
            for rw in recent_word_sets:
                if rw and len(cw & rw) >= 3:
                    return True
            return False

        headlines = self._fetch_live_tech_headlines()
        if headlines:
            prompt = (
                "You are the viral YouTube executive producer for 'The BitLore' (think SunnyV2, Fern, MagnatesMedia, ColdFusion).\n"
                "Your goal is MAXIMUM YOUTUBE CTR & TRENDING POTENTIAL for a broad US audience (10M+ normal viewers, NOT niche IT admins).\n"
                "From the live US Trends, Top Tech/Business, and Viral 48h feed below:\n"
                "1) First shortlist the TOP 3 most clickable stories with mass consumer/cultural appeal (e.g. GTA VI / Xbox, Apple / iPhone, OpenAI / ChatGPT, Elon Musk / Tesla / SpaceX, Nvidia smuggling busts, YouTube / Netflix / TikTok drama, massive scams/collapses).\n"
                "2) HARD REJECT boring topics that never trend on YouTube: obscure government/military web portals, routine stock-price forecasts ('Why Stock Could Drop'), minor layoffs (<500 jobs), sports scores, weather, or phone-case accessory ads.\n"
                "3) Pick the SINGLE #1 winner with the biggest curiosity gap and write ONE irresistible YouTube title (<= 64 chars).\n"
                "TITLE RULES:\n"
                "- Sound like a real top-performing YouTube documentary title (e.g. 'Inside the Secret Nvidia Chip Smuggling Ring', 'Why Xbox Just Put GTA 6 on Smart TVs', 'Why Elon Musk Killed the SpaceX-Tesla Deal').\n"
                "- MUST be 100% grounded in one real headline from the list—NEVER invent fake events or contradict the headline.\n"
                "- BANNED cliché phrasing: 'The Untold Story', 'Shadow Network', 'Silent War', 'Invisible Empire', 'An Analysis of', 'How One Typo'.\n"
                f"- NEVER repeat any story already covered in recent episodes: {json.dumps(recent_titles[:8])}\n"
                "- Do NOT give financial/investing/medical advice.\n"
                f"Live Feed:\n{json.dumps(headlines[:32], indent=1)}\n"
                f"Avoid slugs: {json.dumps(list(used)[-20:])}\n"
                'Return strict JSON: {"shortlist":[{"headline":"...","why_viral":"..."}], "topic":"<=64 char winning YouTube title"}'
            )
            data = self._gemini_json(prompt, temperature=0.75)
            cand = str((data or {}).get("topic") or "").strip()
            if cand and _slugify(cand) not in used and not _overlaps_recent(cand):
                return cand[:140]
        for seed in FALLBACK_MYSTERY_TOPICS:
            if _slugify(seed) not in used and not _overlaps_recent(seed):
                return seed
        for seed in FALLBACK_MYSTERY_TOPICS:
            if _slugify(seed) not in used:
                return seed
        return f"Why Big Tech Is Suddenly Hiding This AI Failure ({datetime.now(timezone.utc).strftime('%b %Y')})"

    def _matching_news_context(self, topic: str) -> str:
        """Build a topic-specific factual research dossier from targeted Google News, HN, and Wikipedia."""
        stopwords = {
            "the", "and", "for", "are", "but", "not", "you", "all", "can", "had", "was", "one",
            "our", "out", "new", "big", "tech", "that", "just", "with", "from", "this", "what",
            "why", "how", "inside", "when", "about", "into", "over", "after", "before", "suddenly",
            "quietly", "really", "every", "nobody", "something", "triggered", "massive", "secret",
            "warning", "story", "scandal", "discovery", "panic", "happened", "broke", "right", "now",
        }
        raw_words = re.findall(r"[A-Za-z0-9]{3,}", topic or "")
        keywords: list[str] = []
        for w in raw_words:
            wl = w.lower()
            if wl not in stopwords and wl not in {k.lower() for k in keywords}:
                keywords.append(w)
        # Prefer proper nouns / capitalized terms for Wikipedia + strict filtering
        proper_entities = [w for w in raw_words if w[:1].isupper() and w.lower() not in stopwords]
        search_terms = (proper_entities[:3] + [k for k in keywords if k not in proper_entities])[:6]
        query_str = " ".join(search_terms) or topic

        facts: list[str] = []
        seen_titles: set[str] = set()
        match_terms = [w.lower() for w in (proper_entities or keywords)[:5]]

        # 1. Targeted Google News RSS for THIS specific topic (title + snippet description)
        for q in (f"{query_str} when:14d", query_str):
            if len(facts) >= 6:
                break
            try:
                r = requests.get(
                    f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-US&gl=US&ceid=US:en",
                    timeout=10,
                    headers={"User-Agent": "BitLore-Research/2.0"},
                )
                if not r.ok:
                    continue
                root = ET.fromstring(r.text)
                for item in root.findall("./channel/item")[:14]:
                    t = _strip_html_text(item.findtext("title") or "")
                    desc = _strip_html_text(item.findtext("description") or "")
                    pub = _strip_html_text(item.findtext("pubDate") or "")[:16]
                    src = _strip_html_text(item.findtext("source") or "")
                    combined_low = f"{t} {desc}".lower()
                    # Ensure article actually matches the story rather than mixing unrelated news
                    hits = sum(1 for m in match_terms if m in combined_low)
                    if match_terms and hits == 0:
                        continue
                    key = t.lower()[:60]
                    if not t or key in seen_titles:
                        continue
                    seen_titles.add(key)
                    # Google News descriptions often repeat title; keep unique detail if present
                    snippet = desc.replace(t, "").strip(" -·|:")[:220]
                    meta_tag = " · ".join(p for p in (src, pub) if p)
                    line = f"- [{meta_tag}] {t}" if meta_tag else f"- {t}"
                    if len(snippet) >= 24:
                        line += f" — {snippet}"
                    facts.append(line)
                    if len(facts) >= 6:
                        break
            except Exception:
                pass

        # 2. Hacker News Algolia targeted search for technical details
        try:
            hn_res = requests.get(
                "https://hn.algolia.com/api/v1/search",
                params={"query": " ".join(search_terms[:4]), "tags": "story", "hitsPerPage": 6},
                timeout=8,
            )
            if hn_res.ok:
                for hit in (hn_res.json().get("hits") or []):
                    t = str(hit.get("title") or "").strip()
                    pts = int(hit.get("points") or 0)
                    tl = t.lower()
                    if t and pts >= 20 and t.lower()[:60] not in seen_titles:
                        if not match_terms or any(m in tl for m in match_terms):
                            seen_titles.add(tl[:60])
                            facts.append(f"- [HN {pts} pts] {t}")
        except Exception:
            pass

        # 3. Wikipedia background summary for main company/person so facts aren't guessed
        wiki_lines: list[str] = []
        for ent in proper_entities[:2]:
            try:
                wr = requests.get(
                    f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote_plus(ent)}",
                    timeout=6,
                    headers={"User-Agent": "BitLore-Research/2.0"},
                )
                if wr.ok:
                    wdata = wr.json() or {}
                    extract = _strip_html_text(wdata.get("extract") or "")
                    if extract and wdata.get("type") != "disambiguation":
                        wiki_lines.append(f"- [Background: {wdata.get('title') or ent}] {extract[:280]}")
                        break
            except Exception:
                pass

        sections: list[str] = []
        if facts:
            sections.append("VERIFIED RECENT REPORTING ON THIS EXACT STORY:\n" + "\n".join(facts[:7]))
        if wiki_lines:
            sections.append("ENTITY BACKGROUND:\n" + "\n".join(wiki_lines))
        return "\n\n".join(sections)

    def _build_storyboard(
        self,
        topic: str,
        target_minutes: int,
        brand_name: str,
        promo_cta: str,
        *,
        visual_style: str = "3d_cinema",
        news_context: str = "",
        language: str = "en",
    ) -> dict[str, Any]:
        lang = _normalize_language(language)
        lang_rules = {
            "en": "- Write all narration, titles, chapter labels, headlines, evidence_quote, and description in crisp conversational American English.",
            "hi": (
                "- LANGUAGE (CRITICAL): Write \"narration\" in natural, gripping spoken HINDI (Devanagari script, conversational Hinglish-friendly tone — e.g. real everyday Hindi words, keep brand/tech names like AI, GPU, Apple, OpenAI clear and readable for TTS). "
                "Write \"video_title\", \"short_hooks\", \"description\", \"chapter\", \"headline\", and \"evidence_quote\" in natural Hindi/Hinglish. "
                "KEEP \"visual_query\", \"visual_query_b\", \"ai_image_prompt\", \"ai_image_prompt_b\", \"thumbnail_ai_prompt\", \"hero_entity\", and \"secondary_entity\" in ENGLISH so AI art & B-roll search stay accurate."
            ),
            "gu": (
                "- LANGUAGE (CRITICAL): Write \"narration\" in natural, gripping spoken GUJARATI (Gujarati script, conversational tone — keep brand/tech names like AI, GPU, Apple, OpenAI clear and readable for TTS). "
                "Write \"video_title\", \"short_hooks\", \"description\", \"chapter\", \"headline\", and \"evidence_quote\" in natural Gujarati (or crisp Gujarati-English mix). "
                "KEEP \"visual_query\", \"visual_query_b\", \"ai_image_prompt\", \"ai_image_prompt_b\", \"thumbnail_ai_prompt\", \"hero_entity\", and \"secondary_entity\" in ENGLISH so AI art & B-roll search stay accurate."
            ),
        }[lang]
        style_hint = {
            "animoney_2d": "vibrant 2D bold-ink cartoon editorial illustration (Paper Billions comic documentary style), expressive cartoon character or dramatic symbolic visual metaphor, thick black ink outlines, vivid cel-shaded colors, dramatic glowing sky or neon backdrop, space at top, NO text",
            "3d_cinema": "imaginative stylized 3D Blender/Unreal dark cinematic diorama scene (symbolic glowing tech, dramatic shadows, shallow depth of field, NO text)",
            "2d_graphic": "vibrant 2D bold-ink editorial comic illustration, thick black outlines, vivid cel-shaded colors, dramatic symbolic metaphor, NO text",
            "hybrid": "dramatic dark documentary editorial concept illustration (moody lighting, NO text)",
        }.get(visual_style, "vibrant 2D bold-ink cartoon editorial illustration, thick black ink outlines, vivid cel-shaded colors, NO text")
        fact_block = (
            f"\nRESEARCH DOSSIER (ONLY state facts, events, companies, dates, and numbers supported by this dossier or verified public history; "
            f"NEVER drag in unrelated companies/stories, and NEVER invent fake statistics, fake dollar losses, or sci-fi claims):\n{news_context}\n"
            if news_context.strip()
            else "\nSTRICT TRUTH RULE: Stick strictly to verified facts about this topic. Never invent fake quotes, fake dollar losses, fake resignations, or sci-fi exaggerations.\n"
        )
        beat_schema = (
            '{"chapter":"2-4 word act chapter","headline":"4-7 word sharp factual headline",'
            '"evidence_quote":"10-15 word verified factual highlight from the dossier (NEVER a fabricated quote)",'
            '"stat_badge":"short punchy metric e.g. 274M ACCOUNTS or JUNE 2026",'
            '"visual_type":"dossier|chart|kinetic|terminal",'
            '"chart_points":[{"label":"short 4-7 char label e.g. 2023 or LEAK","val":35},{"label":"...","val":60},{"label":"...","val":95},{"label":"...","val":20}],'
            '"visual_query":"2-4 concrete filmable words for real photo A (e.g. Jensen Huang keynote, server rack fire, stock exchange floor)",'
            '"visual_query_b":"2-4 different concrete words for real photo B (e.g. Nvidia silicon chip, courthouse exterior)",'
            f'"ai_image_prompt":"{style_hint} depicting this exact beat metaphorically/dramatically",'
            f'"ai_image_prompt_b":"{style_hint} showing a distinct second angle or consequence for this beat",'
            '"narration":"..."}'
        )
        writing_rules = (
            "SPOKEN DOCUMENTARY CRAFT (Fern / MagnatesMedia / Johnny Harris style):\n"
            f"{lang_rules}\n"
            "- Write for the EAR: varied sentence length (mix 5-word punchy lines with clear explanations).\n"
            "- CONTINUITY: Every beat is the next spoken paragraph of ONE cohesive investigation—NEVER restart the premise or re-introduce the topic at the start of each beat.\n"
            "- BANNED CLICHES: NEVER use 'It wasn't just', 'clock hit zero', 'digital fortress', 'arms race', 'tip of the iceberg', 'only time will tell', 'the only question left is', 'Welcome back', 'In this video', or 'In the world of'.\n"
            "- NO SCARE QUOTES: Do NOT wrap normal phrases or buzzwords in single quotes like 'Post-Privacy' or 'Offensive AI' inside narration.\n"
            "- NATURAL NAMES: Use everyday spoken company names (say 'OpenAI', NEVER legal boilerplate like 'OpenAI Group PBC').\n"
            "- NO FABRICATIONS: If the dossier doesn't give a dollar figure or specific quote, explain the real mechanism/timeline clearly instead of making up '$100 trillion' or fake quotes.\n"
            "- No financial, investing, or medical advice."
        )

        def _norm_meta(raw_meta: dict[str, Any], beats_list: list[dict[str, Any]]) -> dict[str, Any]:
            accent = str(raw_meta.get("thumbnail_accent") or "red").strip().lower()
            if accent not in ("red", "gold", "cyan", "emerald"):
                accent = "red"
            raw_sh = raw_meta.get("short_hooks") or []
            short_hooks = [str(s).strip()[:62] for s in raw_sh if str(s).strip()][:2]
            for b in beats_list:
                if isinstance(b, dict):
                    b["narration"] = _clean_narration_text(str(b.get("narration") or ""))
            return {
                "video_title": str(raw_meta.get("video_title") or topic)[:92],
                "short_hooks": short_hooks,
                "hero_entity": str(raw_meta.get("hero_entity") or topic.split(":")[0][:48]).strip(),
                "secondary_entity": str(raw_meta.get("secondary_entity") or "data center server rack").strip(),
                "thumbnail_headline": str(raw_meta.get("thumbnail_headline") or "IT JUST LEAKED")[:26],
                "thumbnail_sub": str(raw_meta.get("thumbnail_sub") or "BREAKING")[:22],
                "thumbnail_accent": accent,
                "thumbnail_ai_prompt": str(
                    raw_meta.get("thumbnail_ai_prompt")
                    or f"Dramatic high-contrast YouTube documentary thumbnail background about {topic}, dark moody rim lighting, ultra detailed, no text"
                ),
                "description": str(raw_meta.get("description") or f"Inside {topic} — an investigative breakdown by {brand_name}.").strip(),
                "tags": [str(t)[:35] for t in (raw_meta.get("tags") or ["tech news", "ai drama", "documentary", brand_name.lower()])][:15],
                "beats": beats_list,
                "promo_cta": promo_cta,
            }

        # Two-stage Act-by-Act Documentary Engine for >= 6 min videos (ensures real story arc + zero repetition)
        effective_wpm = 172
        min_total_words = max(1780, int(target_minutes * 165)) if target_minutes >= 10 else int(target_minutes * 145)
        max_total_words = 2800 if target_minutes <= 17 else int(target_minutes * 195)

        if target_minutes >= 6:
            num_acts = 4 if target_minutes < 10 else (5 if target_minutes < 14 else 6)
            beats_per_act = 3 if target_minutes < 10 else 4
            words_per_beat = max(105, min(145, int(round((target_minutes * effective_wpm) / (num_acts * beats_per_act)))))
            outline_prompt = (
                f"You are the showrunner for '{brand_name}' (Fern / MagnatesMedia / Johnny Harris investigative documentary style).\n"
                f"Design a {num_acts}-act narrative documentary outline ({target_minutes} min) for:\n"
                f"Topic: {topic}\n{fact_block}\n"
                "OUTLINE RULES:\n"
                "- Each Act must advance a DIFFERENT stage of the story (e.g. 1: The Trigger/Cold Open, 2: How It Works/Background, 3: The Turning Point/Hidden Detail, 4: Real Fallout & Response, 5+: Future Stakes).\n"
                "- Assign DISTINCT facts from the dossier to each act (`assigned_facts`) so later acts NEVER repeat earlier facts.\n"
                "- Do NOT pull in unrelated news stories.\n"
                f"Return strict JSON: {{\"video_title\":\"<=68 chars high-CTR curiosity title\",\"hero_entity\":\"exact main person or company Wikipedia name (e.g. Sam Altman, Jensen Huang, OpenAI, Apple)\","
                f"\"secondary_entity\":\"concrete physical object/place (e.g. Nvidia GPU chip, Silicon Valley campus)\","
                f"\"thumbnail_headline\":\"2-3 SHOCKING WORDS MAX (e.g. TOTAL PANIC, IT LEAKED, SYSTEM DOWN)\","
                f"\"thumbnail_sub\":\"1-2 word badge (e.g. LEAKED, JUST NOW)\",\"thumbnail_accent\":\"red|gold|cyan|emerald\","
                f"\"thumbnail_ai_prompt\":\"{style_hint} — dramatic high-contrast YouTube thumbnail centerpiece for {topic}, vibrant rim lighting, NO text\","
                f"\"short_hooks\":[\"<=52 char standalone viral Short hook title #1 (NO Part 1)\",\"<=52 char standalone viral Short hook title #2 (NO Part 2)\"],"
                f"\"description\":\"2-sentence factual curiosity summary\",\"tags\":[\"t1\",...10],"
                f"\"acts\":[{{\"act\":\"2-4 word chapter title\",\"purpose\":\"what this act uniquely reveals\",\"assigned_facts\":[\"specific fact 1\",\"specific fact 2\"],\"handoff_question\":\"sharp open question bridging to next act\"}}]}} (EXACTLY {num_acts} acts)."
            )
            outline = self._gemini_json(outline_prompt, temperature=0.65) or {}
            acts = (outline.get("acts") or [])[:num_acts]
            all_beats: list[dict[str, Any]] = []
            covered_topics: list[str] = []
            prev_last_sentence = ""
            if acts:
                beats_per_act = max(3, min(5, int(round((target_minutes * 1.65) / len(acts)))))
                words_per_beat = max(105, min(145, int(round((target_minutes * effective_wpm) / (len(acts) * beats_per_act)))))
                for a_idx, act in enumerate(acts):
                    act_title = str(act.get("act") or f"Part {a_idx + 1}").strip()[:42]
                    assigned = act.get("assigned_facts") or []
                    handoff = str(act.get("handoff_question") or "").strip()
                    continuity_block = ""
                    if covered_topics or prev_last_sentence:
                        continuity_block = (
                            f"ALREADY COVERED IN PREVIOUS ACTS (DO NOT REPEAT OR RE-EXPLAIN): {json.dumps(covered_topics[-8:])}\n"
                            f"EXACT LAST SENTENCE SPOKEN BEFORE THIS ACT: \"{prev_last_sentence}\"\n"
                            "Beat 1 of THIS act MUST pick up seamlessly from that sentence—NEVER echo or repeat the question/sentence word-for-word; answer it directly and move the story forward.\n"
                        )
                    open_rule = (
                        "COLD OPEN (Beat 1): Sentence 1 MUST drop straight into a concrete real incident, date, or verified stake with ZERO greeting or 'Have you ever'. End Beat 1 with an urgent unanswered question.\n"
                        if a_idx == 0
                        else "TRANSITION: Open naturally without re-introducing the company or repeating the title premise.\n"
                    )
                    end_rule = (
                        f"ACT ENDING: End the final beat of this act with a crisp pivot toward: '{handoff or 'the next reveal'}'.\n"
                        if a_idx < len(acts) - 1
                        else f"FINALE: End the final beat with one grounded takeaway and a brief 1-sentence sign-off to subscribe to {brand_name}.\n"
                    )
                    act_prompt = (
                        f"Write Act {a_idx + 1} of {len(acts)} ('{act_title}') for '{brand_name}': {act.get('purpose', '')}.\n"
                        f"Topic: {topic}\n{fact_block}\n"
                        f"FACTS ASSIGNED TO THIS ACT ONLY: {json.dumps(assigned)}\n"
                        f"{continuity_block}{open_rule}{end_rule}{writing_rules}\n"
                        f"Write EXACTLY {beats_per_act} sequential beats. Each beat's narration MUST be {words_per_beat - 5} to {words_per_beat + 20} spoken words (rich narrative detail, not brief summaries). "
                        f"Set \"chapter\" on every beat in this act to \"{act_title}\". "
                        f"Vary visual_type across dossier, chart, kinetic, terminal and use real story-specific labels in chart_points.\n"
                        f"Return strict JSON: {{\"beats\":[{beat_schema}]}}"
                    )
                    part = self._gemini_json(act_prompt, temperature=0.68) or {}
                    act_beats = (part.get("beats") or [])[:beats_per_act]
                    for b in act_beats:
                        if not isinstance(b, dict):
                            continue
                        b["chapter"] = act_title
                        nar_clean = _clean_narration_text(str(b.get("narration") or ""))
                        b["narration"] = nar_clean
                        all_beats.append(b)
                        hl = str(b.get("headline") or "").strip()
                        if hl:
                            covered_topics.append(hl)
                        sents = [s.strip() for s in re.split(r"(?<=[.!?।॥])\s+", nar_clean) if s.strip()]
                        if sents:
                            prev_last_sentence = sents[-1][:220]
            if len(all_beats) >= max(4, num_acts * 2):
                all_beats = self._enforce_beat_word_budget(
                    all_beats,
                    topic=topic,
                    brand_name=brand_name,
                    style_hint=style_hint,
                    fact_block=fact_block,
                    beat_schema=beat_schema,
                    writing_rules=writing_rules,
                    min_words=min_total_words,
                    max_words=max_total_words,
                )
                return _norm_meta(outline, all_beats)

        beat_count = max(4, min(22, int(round(target_minutes * 1.6))))
        words_per_beat = 125 if target_minutes >= 10 else (95 if target_minutes >= 5 else 65)
        prompt = (
            f"Write a gripping, factually grounded {target_minutes}-minute YouTube documentary script for '{brand_name}' on:\n"
            f"Topic: {topic}\n{fact_block}\n"
            f"EXACTLY {beat_count} sequential beats (~{words_per_beat} spoken words each).\n"
            "- Beat 1 sentence 1 MUST drop straight into concrete tension or a verified event (ZERO greeting or intro).\n"
            f"{writing_rules}\n"
            "- Thumbnail headline MUST be 2-3 punchy words MAX.\n"
            "- hero_entity MUST be the exact Wikipedia-searchable name of the main CEO, company, or product.\n"
            "- Every beat's chart_points MUST contain 4 real story-specific milestones/numbers (NEVER 'STAGE 1/STAGE 2').\n"
            f"Return strict JSON: {{\"video_title\":\"<=68 chars high-CTR curiosity title\",\"short_hooks\":[\"<=52 char standalone viral Short title #1\",\"<=52 char standalone viral Short title #2\"],\"hero_entity\":\"exact person/company name\",\"secondary_entity\":\"concrete physical visual\",\"thumbnail_headline\":\"2-3 WORDS MAX\",\"thumbnail_sub\":\"1-2 word badge\",\"thumbnail_accent\":\"red|gold|cyan|emerald\",\"thumbnail_ai_prompt\":\"{style_hint} — dramatic YouTube thumbnail centerpiece for {topic}, zero text\",\"description\":\"2-sentence curiosity summary\",\"tags\":[\"tag1\",...10],\"beats\":[{beat_schema}]}}"
        )
        data = self._gemini_json(prompt, temperature=0.68)
        if data and isinstance(data.get("beats"), list) and len(data["beats"]) >= 3:
            beats = data["beats"][:24]
            beats = self._enforce_beat_word_budget(
                beats,
                topic=topic,
                brand_name=brand_name,
                style_hint=style_hint,
                fact_block=fact_block,
                beat_schema=beat_schema,
                writing_rules=writing_rules,
                min_words=min_total_words,
                max_words=max_total_words,
            )
        else:
            beats = [
                {
                    "chapter": "The Trigger",
                    "headline": topic[:52],
                    "evidence_quote": "Internal logs revealed an unprecedented collapse unfolding in real time across core systems.",
                    "stat_badge": "BREAKING CASE",
                    "visual_type": "dossier",
                    "chart_points": [{"label": "DAY 1", "val": 28}, {"label": "LEAK", "val": 64}, {"label": "PEAK", "val": 95}, {"label": "FALLOUT", "val": 42}],
                    "visual_query": "Silicon Valley headquarters night",
                    "visual_query_b": "server room data center",
                    "narration": (
                        f"At first glance, {topic} sounded like routine tech noise. "
                        "Then the internal numbers leaked—and suddenly billions of dollars were on the line. "
                        "Nobody inside the building realized the chain reaction had already started."
                    ),
                },
                {
                    "chapter": "Behind Closed Doors",
                    "headline": "The Decision Nobody Questioned",
                    "evidence_quote": "Engineers flagged the bottleneck weeks earlier, yet leadership pushed the launch forward.",
                    "stat_badge": "99% BLIND SPOT",
                    "visual_type": "chart",
                    "chart_points": [{"label": "Q1", "val": 22}, {"label": "Q2", "val": 48}, {"label": "WARN", "val": 88}, {"label": "CRASH", "val": 16}],
                    "visual_query": "modern glass office boardroom",
                    "visual_query_b": "microchip silicon wafer",
                    "narration": (
                        "Wait—it gets worse. Behind clean press releases, warnings were piling up for months. "
                        "Every shortcut bought them another week of hype, right up until one fatal edge case hit production."
                    ),
                },
                {
                    "chapter": "The Fallout",
                    "headline": "48 Hours That Shook the Industry",
                    "evidence_quote": "Automated alerts flooded every dashboard simultaneously as emergency rollbacks failed.",
                    "stat_badge": "SYSTEM ALERT",
                    "visual_type": "terminal",
                    "chart_points": [{"label": "00:00", "val": 15}, {"label": "06:00", "val": 54}, {"label": "12:00", "val": 96}, {"label": "48:00", "val": 35}],
                    "visual_query": "network operations center screens",
                    "visual_query_b": "stock market trading screen",
                    "narration": (
                        "Within hours, panic spread from engineering Slack channels straight to executive war rooms. "
                        "Every attempted patch triggered another cascade nobody had tested. "
                        "And that single mistake exposed a truth the entire industry tried to bury."
                    ),
                },
                {
                    "chapter": "What Happens Next",
                    "headline": "The New Reality After the Shock",
                    "evidence_quote": "Regulators and rivals are now racing to exploit the gap left behind.",
                    "stat_badge": "THE AFTERMATH",
                    "visual_type": "kinetic",
                    "chart_points": [{"label": "BEFORE", "val": 82}, {"label": "SHOCK", "val": 24}, {"label": "PIVOT", "val": 58}, {"label": "NOW", "val": 90}],
                    "visual_query": "San Francisco skyline sunset",
                    "visual_query_b": "ai processor hardware closeup",
                    "narration": (
                        "Here is why this changes everything going forward. "
                        "Once trust breaks at that scale, no PR campaign puts the genie back in the bottle. "
                        f"Subscribe to {brand_name} for tomorrow's deep dive."
                    ),
                },
            ]
        return _norm_meta(data or {}, beats)

    def _expand_storyboard_beats(
        self,
        existing_beats: list[dict[str, Any]],
        *,
        topic: str,
        brand_name: str,
        style_hint: str,
        fact_block: str,
        beat_schema: str,
        writing_rules: str,
        needed_words: int,
        round_idx: int = 0,
    ) -> list[dict[str, Any]]:
        """Generate additional deep-dive beats to reach target documentary duration without repetition."""
        need_count = max(3, min(6, math.ceil(max(120, needed_words) / 120)))
        covered = [str(b.get("headline") or "").strip() for b in existing_beats if str(b.get("headline") or "").strip()]
        angles = [
            "Deep Technical & System Architecture Breakdown",
            "Historical Precedent & Hidden Industry Parallels",
            "Regulatory, Legal & Market Fallout Analysis",
        ]
        chapter_angle = angles[round_idx % len(angles)]
        prev_nar = str((existing_beats[-2] if len(existing_beats) >= 2 else existing_beats[-1]).get("narration") or "")[-220:]
        prompt = (
            f"Write an additional deep-dive documentary chapter ('{chapter_angle}') for '{brand_name}' on:\n"
            f"Topic: {topic}\n{fact_block}\n"
            f"ALREADY COVERED HEADLINES (DO NOT REPEAT): {json.dumps(covered[-16:])}\n"
            f"CONTEXT BEFORE THIS INSERTED CHAPTER: \"{prev_nar}\"\n"
            f"{writing_rules}\n"
            f"Write EXACTLY {need_count} sequential beats with 120 to 145 spoken words EACH (~{need_count * 130} words total) exploring concrete technical mechanics, timeline details, or wider industry consequences not yet covered. "
            f"Set \"chapter\" on every beat to a crisp 2-4 word chapter title.\n"
            f"Return strict JSON: {{\"beats\":[{beat_schema}]}}"
        )
        part = self._gemini_json(prompt, temperature=0.68) or {}
        extra: list[dict[str, Any]] = []
        for b in (part.get("beats") or [])[:need_count]:
            if not isinstance(b, dict):
                continue
            nar = _clean_narration_text(str(b.get("narration") or ""))
            if len(nar.split()) < 25:
                continue
            b["narration"] = nar
            extra.append(b)
        return extra

    def _enforce_beat_word_budget(
        self,
        beats: list[dict[str, Any]],
        *,
        topic: str,
        brand_name: str,
        style_hint: str,
        fact_block: str,
        beat_schema: str,
        writing_rules: str,
        min_words: int,
        max_words: int,
    ) -> list[dict[str, Any]]:
        """Ensure storyboard narration lands inside the target word budget (10-17 min at ~172 WPM)."""
        work = [b for b in beats if isinstance(b, dict)]
        for b in work:
            b["narration"] = _clean_narration_text(str(b.get("narration") or ""))

        def _count_words(items: list[dict[str, Any]]) -> int:
            return sum(len(str(b.get("narration") or "").split()) for b in items)

        for r_idx in range(3):
            total_w = _count_words(work)
            if total_w >= min_words:
                break
            extra = self._expand_storyboard_beats(
                work,
                topic=topic,
                brand_name=brand_name,
                style_hint=style_hint,
                fact_block=fact_block,
                beat_schema=beat_schema,
                writing_rules=writing_rules,
                needed_words=(min_words - total_w),
                round_idx=r_idx,
            )
            if not extra:
                break
            insert_at = max(1, len(work) - 1) if len(work) >= 2 else len(work)
            work = work[:insert_at] + extra + work[insert_at:]

        while _count_words(work) > max_words and len(work) > 8:
            # Trim surplus second-to-last beat while preserving opening and finale
            work.pop(len(work) - 2)
        return work

    def _synthesize_beat_audio(
        self,
        text: str,
        out_mp3: Path,
        voice_name: str,
        elevenlabs_key: str = "",
        elevenlabs_voice: str = "pNInz6obpgDQGcFmaJgB",
    ) -> list[dict[str, Any]]:
        """Synthesize natural narration using ElevenLabs (if key set) or Microsoft Edge Neural TTS."""
        if elevenlabs_key.strip():
            try:
                r = requests.post(
                    f"https://api.elevenlabs.io/v1/text-to-speech/{elevenlabs_voice}",
                    headers={"xi-api-key": elevenlabs_key.strip(), "Content-Type": "application/json"},
                    json={"text": text, "model_id": "eleven_multilingual_v2"},
                    timeout=45,
                )
                if r.ok and len(r.content) > 1000:
                    out_mp3.write_bytes(r.content)
                    return []
            except Exception as exc:
                log.warning("ElevenLabs fallback to edge-tts: %s", exc)

        import edge_tts

        async def _run_tts(chosen_voice: str) -> list[dict[str, Any]]:
            try:
                comm = edge_tts.Communicate(text, voice=chosen_voice, rate="+3%", boundary="WordBoundary")
            except TypeError:
                comm = edge_tts.Communicate(text, voice=chosen_voice, rate="+3%")
            subs: list[dict[str, Any]] = []
            with out_mp3.open("wb") as f:
                async for chunk in comm.stream():
                    ctype = chunk.get("type")
                    if ctype == "audio":
                        f.write(chunk["data"])
                    elif ctype in ("WordBoundary", "SentenceBoundary"):
                        offset_s = float(chunk.get("offset", 0)) / 10_000_000.0
                        dur_s = float(chunk.get("duration", 0)) / 10_000_000.0
                        txt = str(chunk.get("text") or "").strip()
                        if txt:
                            subs.append({
                                "start": offset_s,
                                "end": offset_s + max(0.14 if ctype == "WordBoundary" else 0.25, dur_s),
                                "text": txt,
                                "kind": "word" if ctype == "WordBoundary" else "sentence",
                            })
            return subs

        normalized_voice = "en-US-AndrewNeural" if voice_name == "en-US-AndrewMultilingualNeural" else (voice_name or "en-US-AndrewNeural")
        vlang = _voice_lang(normalized_voice)
        candidates = list(dict.fromkeys([normalized_voice] + VOICE_FALLBACKS_BY_LANG.get(vlang, VOICE_FALLBACKS_BY_LANG["en"])))
        last_exc: Exception | None = None
        for attempt in range(3):
            for cand_voice in candidates:
                try:
                    subs = asyncio.run(_run_tts(cand_voice))
                    if out_mp3.is_file() and out_mp3.stat().st_size > 500:
                        return subs
                except Exception as exc:
                    last_exc = exc
                    log.warning("Edge TTS voice %s failed (try %s: %s), trying fallback...", cand_voice, attempt + 1, exc)
            if attempt < 2:
                time.sleep(2.5 * (attempt + 1))

        openai_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
        if openai_key:
            try:
                r = requests.post(
                    "https://api.openai.com/v1/audio/speech",
                    headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                    json={"model": "tts-1", "voice": "onyx", "input": text},
                    timeout=45,
                )
                if r.ok and len(r.content) > 1000:
                    out_mp3.write_bytes(r.content)
                    return []
            except Exception as exc:
                log.warning("OpenAI TTS fallback failed: %s", exc)
        raise RuntimeError(f"All TTS engines failed: {last_exc}")

    def _fetch_pexels_clip(
        self,
        query: str,
        out_mp4: Path,
        api_key: str,
        seen_urls: set[str] | None = None,
    ) -> bool:
        """Fetch an HD landscape B-roll MP4 from Pixabay (key with '-') or Pexels."""
        key = (api_key or "").strip() or (os.environ.get("PIXABAY_API_KEY") or "").strip()
        if not key:
            return False
        seen = seen_urls if seen_urls is not None else set()
        queries = list(dict.fromkeys(x for x in (query.strip(), " ".join(query.strip().split()[:2]), "dark technology data center", "city night timelapse") if x))

        # Auto-detect Pixabay API keys (contain '-') vs Pexels keys
        if "-" in key:
            for q in queries:
                try:
                    r = requests.get(
                        "https://pixabay.com/api/videos/",
                        params={"key": key, "q": q, "video_type": "film", "per_page": 6, "safesearch": "true"},
                        timeout=12,
                    )
                    if not r.ok:
                        continue
                    for hit in r.json().get("hits") or []:
                        vids = hit.get("videos") or {}
                        stream = vids.get("medium") or vids.get("large") or vids.get("small") or {}
                        vid_url = str(stream.get("url") or "").strip()
                        if not vid_url or vid_url in seen:
                            continue
                        vid_res = requests.get(vid_url, timeout=35)
                        if vid_res.ok and len(vid_res.content) > 50_000:
                            seen.add(vid_url)
                            out_mp4.write_bytes(vid_res.content)
                            return True
                except Exception:
                    continue
            return False

        for q in queries:
            try:
                r = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers={"Authorization": key},
                    params={"query": q, "orientation": "landscape", "per_page": 5, "size": "medium"},
                    timeout=12,
                )
                if not r.ok:
                    continue
                videos = r.json().get("videos") or []
                for v in videos:
                    files = [f for f in (v.get("video_files") or []) if int(f.get("width") or 0) >= 960]
                    files.sort(key=lambda f: int(f.get("width") or 0))
                    if not files:
                        files = v.get("video_files") or []
                    vid_url = str(files[0].get("link") or "").strip() if files else ""
                    if vid_url and vid_url not in seen:
                        vid_res = requests.get(vid_url, timeout=35)
                        if vid_res.ok and len(vid_res.content) > 50_000:
                            seen.add(vid_url)
                            out_mp4.write_bytes(vid_res.content)
                            return True
            except Exception:
                continue
        return False

    def _fetch_public_domain_video(
        self,
        query: str,
        out_mp4: Path,
        *,
        seen_urls: set[str],
        prefer_archive: bool = False,
    ) -> bool:
        """Fetch a 10s HD moving B-roll clip from zero-key Public Domain APIs (NASA + Archive.org Prelinger)."""
        hdr = {"User-Agent": "BitLore-DocEngine/1.0 (https://clipcraft-ai-studio.pages.dev)"}
        words = [w for w in re.findall(r"[a-zA-Z]{3,}", query) if w.lower() not in ("the", "and", "with", "dark", "night")]
        q_short = " ".join(words[:2]) if words else "technology computer"

        def _extract_stream_clip(vid_url: str, seek_s: int) -> bool:
            if not vid_url or vid_url in seen_urls:
                return False
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-ss", str(seek_s), "-t", "10", "-i", vid_url, "-an",
                        "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,fps=24",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", str(out_mp4),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=28,
                )
                if out_mp4.is_file() and out_mp4.stat().st_size > 80_000 and _ffprobe_duration(out_mp4) >= 4.0:
                    seen_urls.add(vid_url)
                    return True
            except Exception:
                out_mp4.unlink(missing_ok=True)
            return False

        def _try_archive() -> bool:
            for aq in (words[0] if words else "computer", "computer OR telephone OR factory OR radar"):
                try:
                    r = requests.get(
                        "https://archive.org/advancedsearch.php",
                        params={"q": f"collection:prelinger AND ({aq})", "fl[]": "identifier", "rows": 6, "output": "json"},
                        headers=hdr,
                        timeout=10,
                    )
                    if not r.ok:
                        continue
                    for doc in (r.json().get("response") or {}).get("docs") or []:
                        ident = str(doc.get("identifier") or "").strip()
                        if not ident:
                            continue
                        meta = requests.get(f"https://archive.org/metadata/{ident}/files", headers=hdr, timeout=8).json()
                        mp4s = [
                            f for f in (meta.get("result") or [])
                            if str(f.get("name", "")).lower().endswith(".mp4")
                            and 500_000 < int(f.get("size") or 0) < 180_000_000
                        ]
                        mp4s.sort(key=lambda f: int(f.get("size") or 0))
                        for mf in mp4s[:2]:
                            u = f"https://archive.org/download/{ident}/{mf['name']}"
                            if _extract_stream_clip(u, 28):
                                return True
                except Exception:
                    continue
            return False

        def _try_nasa() -> bool:
            nasa_ok = any(k in query.lower() for k in ("nasa", "space", "rocket", "orbit", "satellite", "apollo", "mars", "moon"))
            if not nasa_ok:
                return False
            for nq in (q_short,):
                try:
                    r = requests.get(
                        "https://images-api.nasa.gov/search",
                        params={"q": nq, "media_type": "video"},
                        headers=hdr,
                        timeout=10,
                    )
                    if not r.ok:
                        continue
                    for item in ((r.json().get("collection") or {}).get("items") or [])[:5]:
                        href = item.get("href")
                        if not href:
                            continue
                        c_list = requests.get(href, headers=hdr, timeout=8).json()
                        mp4s = [u for u in c_list if str(u).lower().endswith(".mp4")]
                        pick = next((u for u in mp4s if "~medium.mp4" in u or "~large.mp4" in u), mp4s[0] if mp4s else "")
                        if pick and _extract_stream_clip(pick, 10):
                            return True
                except Exception:
                    continue
            return False

        def _try_wikimedia_video() -> bool:
            for vq in (q_short, f"{q_short} timelapse", "city traffic night timelapse", "data center server"):
                try:
                    r = requests.get(
                        "https://commons.wikimedia.org/w/api.php",
                        headers=hdr,
                        params={
                            "action": "query",
                            "generator": "search",
                            "gsrsearch": f"{vq} filetype:video",
                            "gsrnamespace": 6,
                            "gsrlimit": 6,
                            "prop": "imageinfo",
                            "iiprop": "url|mime|size",
                            "format": "json",
                        },
                        timeout=10,
                    )
                    if not r.ok:
                        continue
                    pages = (r.json().get("query") or {}).get("pages") or {}
                    for page in pages.values():
                        info = (page.get("imageinfo") or [{}])[0]
                        u = str(info.get("url") or "")
                        if u and _extract_stream_clip(u, 4):
                            return True
                except Exception:
                    continue
            return False

        if prefer_archive:
            return _try_wikimedia_video() or _try_archive() or _try_nasa()
        return _try_wikimedia_video() or _try_nasa() or _try_archive()

    def _ensure_ambient_bed(self, mood_idx: int = 0) -> Path:
        """Return a rich, cinematic documentary BGM track (sub pulse, dark pad, rhythmic tick) across 3 moods."""
        mood = mood_idx % 3
        mood_mp3 = self.long_dir / f"custom_bgm_m{mood}.mp3"
        if mood_mp3.is_file() and mood_mp3.stat().st_size > 10_000:
            return mood_mp3
        custom = self.long_dir / "custom_bgm.mp3"
        if custom.is_file() and custom.stat().st_size > 10_000:
            return custom
        bed_path = self.long_dir / f"_ambient_bed_m{mood}_v3.wav"
        if bed_path.is_file() and bed_path.stat().st_size > 100_000:
            return bed_path
        sr = 44100
        dur_s = 16.0
        n_samples = int(sr * dur_s)
        buf = bytearray()
        two_pi = 2.0 * math.pi
        # Minor documentary progressions per mood (change chord every 4s)
        progs = (
            ((55.0, 82.4, 110.0, 130.8), (49.0, 73.5, 98.0, 116.5), (43.65, 65.4, 87.3, 103.8), (49.0, 73.5, 98.0, 123.5)),
            ((65.4, 98.0, 130.8, 155.6), (58.3, 87.3, 116.5, 138.6), (51.9, 77.8, 103.8, 123.5), (58.3, 87.3, 116.5, 146.8)),
            ((49.0, 73.5, 98.0, 116.5), (43.65, 65.4, 87.3, 103.8), (41.2, 61.7, 82.4, 98.0), (46.25, 69.3, 92.5, 110.0)),
        )[mood]
        noise_state = 13579
        for n in range(n_samples):
            t = n / sr
            chord = progs[int(t // 4.0) % 4]
            # Warm analog-style sub-bass pulse (eighth-note documentary drive)
            beat_pos = t % 0.5
            sub_env = 0.55 + 0.45 * math.exp(-beat_pos * 7.5)
            sub_bass = math.sin(two_pi * chord[0] * t) * sub_env * 0.48
            # Rich detuned minor pad
            shimmer = 0.72 + 0.28 * math.sin(two_pi * 0.25 * t)
            pad = (
                0.28 * math.sin(two_pi * chord[1] * t)
                + 0.20 * math.sin(two_pi * chord[2] * t)
                + 0.14 * math.sin(two_pi * chord[3] * t) * shimmer
                + 0.07 * math.sin(two_pi * (chord[2] * 1.004) * t)
            )
            # Subtle investigative clock tick every 0.5s (soft high-mid transient)
            noise_state = (1103515245 * noise_state + 12345) & 0x7FFFFFFF
            wn = (noise_state / 1073741824.0) - 1.0
            tick_env = math.exp(-beat_pos * 55.0) * (1.0 if int(t * 2) % 2 == 0 else 0.55)
            tick = (0.14 * math.sin(two_pi * 1150.0 * t) + 0.08 * wn) * tick_env
            sample = max(-1.0, min(1.0, (sub_bass + pad + tick) * 0.78))
            pcm = int(sample * 32767)
            buf.extend(struct.pack("<hh", pcm, pcm))
        with wave.open(str(bed_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(bytes(buf))
        return bed_path

    def _ensure_whoosh_sfx(self) -> Path:
        """Synthesize a crisp cinematic low-end boom + airy whoosh transition SFX."""
        sfx_path = self.long_dir / "_whoosh_hit_v2.wav"
        if sfx_path.is_file() and sfx_path.stat().st_size > 20_000:
            return sfx_path
        sr = 44100
        dur_s = 0.85
        n_samples = int(sr * dur_s)
        buf = bytearray()
        two_pi = 2.0 * math.pi
        noise_state = 98765
        lp = 0.0
        for n in range(n_samples):
            t = n / sr
            # Pre-whoosh swell into punchy impact at t=0.14s, then sub tail
            if t < 0.14:
                swell = (t / 0.14) ** 2
                hit_env = swell * 0.65
            else:
                hit_env = math.exp(-(t - 0.14) * 5.0)
            freq = 120.0 - 78.0 * min(1.0, max(0.0, t - 0.10) / 0.55)
            sub = math.sin(two_pi * freq * t) * hit_env
            # Filtered airy sweep
            noise_state = (1103515245 * noise_state + 12345) & 0x7FFFFFFF
            wn = (noise_state / 1073741824.0) - 1.0
            lp = 0.86 * lp + 0.14 * wn
            air_env = math.sin(math.pi * min(1.0, t / 0.35)) if t < 0.35 else math.exp(-(t - 0.35) * 6.5)
            air = (lp * 0.65 + math.sin(two_pi * 240.0 * t) * 0.25) * air_env * 0.45
            pcm = int(max(-1.0, min(1.0, (sub * 0.78 + air) * 0.92)) * 32767)
            buf.extend(struct.pack("<hh", pcm, pcm))
        with wave.open(str(sfx_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(bytes(buf))
        return sfx_path

    def _detect_face_box(self, im: Image.Image) -> tuple[int, int, int, int] | None:
        """Return largest (x, y, w, h) face bounding box using OpenCV Haar cascade, or None."""
        try:
            import cv2
            import numpy as np

            gray = cv2.cvtColor(np.array(im.convert("RGB")), cv2.COLOR_RGB2GRAY)
            cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
            if not os.path.isfile(cascade_path):
                return None
            clf = cv2.CascadeClassifier(cascade_path)
            min_sz = max(32, min(im.width, im.height) // 12)
            faces = clf.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=5, minSize=(min_sz, min_sz))
            if len(faces) == 0:
                return None
            fx, fy, fw, fh = max(faces, key=lambda f: int(f[2]) * int(f[3]))
            return (int(fx), int(fy), int(fw), int(fh))
        except Exception:
            return None

    @staticmethod
    def _style_prompt_suffix(visual_style: str) -> str:
        if visual_style in ("animoney_2d", "2d_graphic"):
            return (
                "vibrant 2D bold-ink editorial comic cartoon illustration (Paper Billions style), "
                "thick black ink outlines, vivid cel-shaded colors, expressive dramatic composition, zero text, no watermarks"
            )
        if visual_style == "hybrid":
            return "cinematic dark documentary concept art, dramatic volumetric lighting, high contrast, zero text, no watermarks"
        return (
            "stylized 3D Blender Unreal Engine 5 dark cinema diorama, imaginative conceptual storytelling art, "
            "dramatic volumetric rim lighting, shallow depth of field, rich color contrast, zero text, no watermarks"
        )

    @staticmethod
    def _stylize_to_2d_comic(img_path: Path) -> None:
        """Apply smooth vibrant 2D bold-ink cel-shading to photos for 2D comic documentary & thumbnail style."""
        try:
            import cv2
            import numpy as np

            img = cv2.imread(str(img_path))
            if img is None or img.size == 0:
                return
            color = img.copy()
            for _ in range(4):
                color = cv2.bilateralFilter(color, d=9, sigmaColor=42, sigmaSpace=42)
            gray = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
            blur = cv2.medianBlur(gray, 7)
            edges = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, blockSize=11, C=11)
            edges_f = cv2.GaussianBlur(edges.astype(np.float32) / 255.0, (3, 3), 0)
            ink = (0.25 + 0.75 * edges_f)[..., None]
            comic = (color.astype(np.float32) * ink).clip(0, 255).astype(np.uint8)
            pil_out = Image.fromarray(cv2.cvtColor(comic, cv2.COLOR_BGR2RGB))
            pil_out = ImageEnhance.Color(ImageEnhance.Contrast(pil_out).enhance(1.22)).enhance(1.30)
            pil_out.save(str(img_path), "JPEG" if img_path.suffix.lower() in (".jpg", ".jpeg") else "PNG", quality=94)
        except Exception:
            pass

    @staticmethod
    def _save_16x9_ai_image(raw_bytes: bytes, out_path: Path, crop_margin: float = 0.0) -> bool:
        try:
            im = Image.open(BytesIO(raw_bytes)).convert("RGB")
            if im.width < 512 or im.height < 288:
                return False
            if crop_margin > 0.0:
                cm = min(0.15, max(0.0, crop_margin))
                cx0 = int(im.width * cm * 0.75)
                cy0 = int(im.height * cm * 0.65)
                cx1 = int(im.width * (1.0 - cm))
                cy1 = int(im.height * (1.0 - cm))
                if cx1 - cx0 >= 480 and cy1 - cy0 >= 270:
                    im = im.crop((cx0, cy0, cx1, cy1))
            if ImageStat.Stat(im.resize((160, 90)).convert("L")).stddev[0] < 18.0:
                return False
            W, H = 1280, 720
            scale = max(W / max(1, im.width), H / max(1, im.height))
            nw, nh = int(im.width * scale), int(im.height * scale)
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
            left = max(0, (nw - W) // 2)
            top = max(0, (nh - H) // 2)
            im = im.crop((left, top, left + W, top + H))
            im.save(out_path, "JPEG" if out_path.suffix.lower() in (".jpg", ".jpeg") else "PNG", quality=94)
            return True
        except Exception:
            return False

    def _generate_ai_image(
        self,
        prompt: str,
        out_path: Path,
        aspect_ratio: str = "16:9",
        *,
        visual_style: str = "3d_cinema",
        cf_account_id: str = "",
        cf_api_token: str = "",
        fal_api_key: str = "",
    ) -> bool:
        """Generate bespoke 16:9 3D/2D art via Cloudflare Workers AI (free) -> Fal.ai Flux -> Gemini Image."""
        import base64

        full_prompt = f"{(prompt or '').strip().rstrip('.')}, {self._style_prompt_suffix(visual_style)}"

        # 1. Cloudflare Workers AI (@cf/black-forest-labs/flux-1-schnell — 10,000 Neurons/day FREE)
        cf_acc = (cf_account_id or os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
        cf_tok = (cf_api_token or os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
        if cf_acc and cf_tok and not getattr(self, "_cf_quota_exhausted", False):
            try:
                r = requests.post(
                    f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/black-forest-labs/flux-1-schnell",
                    headers={"Authorization": f"Bearer {cf_tok}", "Content-Type": "application/json"},
                    json={"prompt": full_prompt[:1800], "steps": 6},
                    timeout=45,
                )
                if r.status_code in (402, 429):
                    log.info("Cloudflare AI quota hit (%s); falling back", r.status_code)
                    self._cf_quota_exhausted = True
                elif r.ok:
                    ctype = (r.headers.get("content-type") or "").lower()
                    if "image/" in ctype and len(r.content) > 5000:
                        if self._save_16x9_ai_image(r.content, out_path):
                            return True
                    else:
                        data = r.json()
                        b64 = ((data.get("result") or {}).get("image") or "") if isinstance(data, dict) else ""
                        if b64 and self._save_16x9_ai_image(base64.b64decode(b64), out_path):
                            return True
            except Exception as exc:
                log.warning("Cloudflare Workers AI image error: %s", exc)

        # 2. Fal.ai Flux Schnell (~$0.003/MP pay-per-use)
        fal_k = (fal_api_key or os.environ.get("FAL_API_KEY") or "").strip()
        if fal_k and not getattr(self, "_fal_quota_exhausted", False):
            try:
                r = requests.post(
                    "https://fal.run/fal-ai/flux/schnell",
                    headers={"Authorization": f"Key {fal_k}", "Content-Type": "application/json"},
                    json={"prompt": full_prompt[:1800], "image_size": "landscape_16_9", "num_inference_steps": 4},
                    timeout=45,
                )
                if r.status_code in (402, 429):
                    log.info("Fal.ai quota hit (%s); falling back", r.status_code)
                    self._fal_quota_exhausted = True
                elif r.ok:
                    imgs = r.json().get("images") or []
                    img_u = str(imgs[0].get("url") or "").strip() if imgs else ""
                    if img_u:
                        ir = requests.get(img_u, timeout=25)
                        if ir.ok and len(ir.content) > 5000 and self._save_16x9_ai_image(ir.content, out_path):
                            return True
            except Exception as exc:
                log.warning("Fal.ai image error: %s", exc)

        # 3. Gemini Image API (if billing/quota is active)
        if not getattr(self, "_image_gen_quota_exhausted", False):
            api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
            if api_key:
                for model_name in ("gemini-3.1-flash-image-preview", "gemini-2.5-flash-image", "gemini-3.1-flash-lite-image"):
                    try:
                        r = requests.post(
                            f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                            params={"key": api_key},
                            json={
                                "contents": [{"parts": [{"text": full_prompt}]}],
                                "generationConfig": {
                                    "responseModalities": ["IMAGE"],
                                    "imageConfig": {"aspectRatio": aspect_ratio},
                                },
                            },
                            timeout=45,
                        )
                        if r.status_code == 429:
                            log.info("Gemini Image API quota exhausted (429 on %s); switching to free AI / Vision media", model_name)
                            self._image_gen_quota_exhausted = True
                            break
                        if not r.ok:
                            continue
                        parts = ((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                        for p in parts:
                            idata = p.get("inlineData") or {}
                            b64 = idata.get("data")
                            if b64:
                                raw = base64.b64decode(b64)
                                if self._save_16x9_ai_image(raw, out_path):
                                    return True
                    except Exception as exc:
                        log.warning("Gemini image gen %s error: %s", model_name, exc)

        # 4. Zero-key Pollinations 16:9 3D/2D AI Cinema Art fallback (crops 7% bottom-right margin cleanly)
        if not getattr(self, "_pollinations_quota_exhausted", False):
            try:
                pr = requests.get(
                    f"https://image.pollinations.ai/prompt/{quote(full_prompt[:280])}?width=1280&height=720&nologo=true",
                    headers={"User-Agent": "BitLore-DocEngine/2.0"},
                    timeout=24,
                )
                if pr.status_code in (402, 429):
                    self._pollinations_quota_exhausted = True
                elif pr.ok and len(pr.content) > 8000 and self._save_16x9_ai_image(pr.content, out_path, crop_margin=0.07):
                    return True
            except Exception as exc:
                log.warning("Pollinations AI image fallback skipped: %s", exc)
        return False

    def _generate_fal_video_hook(self, image_path: Path, prompt: str, out_mp4: Path, fal_api_key: str) -> bool:
        """Animate the opening 5s hook 3D/2D frame via Fal.ai image-to-video when FAL_API_KEY is configured."""
        fal_k = (fal_api_key or os.environ.get("FAL_API_KEY") or "").strip()
        if not fal_k or not image_path.is_file() or getattr(self, "_fal_quota_exhausted", False):
            return False
        import base64

        try:
            b64_uri = "data:image/jpeg;base64," + base64.b64encode(image_path.read_bytes()).decode("ascii")
            for endpoint in ("https://fal.run/fal-ai/wan-i2v", "https://fal.run/fal-ai/kling-video/v1.6/standard/image-to-video"):
                try:
                    r = requests.post(
                        endpoint,
                        headers={"Authorization": f"Key {fal_k}", "Content-Type": "application/json"},
                        json={
                            "prompt": f"Smooth dramatic cinema camera push-in, subtle atmospheric light motion, {prompt[:240]}",
                            "image_url": b64_uri,
                        },
                        timeout=120,
                    )
                    if r.status_code in (402, 429):
                        self._fal_quota_exhausted = True
                        return False
                    if not r.ok:
                        continue
                    vurl = str(((r.json().get("video") or {}).get("url") or "")).strip()
                    if vurl:
                        vr = requests.get(vurl, timeout=60)
                        if vr.ok and len(vr.content) > 50_000:
                            out_mp4.write_bytes(vr.content)
                            return True
                except Exception:
                    continue
        except Exception as exc:
            log.warning("Fal hook video error: %s", exc)
        return False

    def _vision_verify_image(self, img_bytes: bytes, context: str, *, allow_portraits: bool = False) -> bool:
        """Use Gemini Vision to reject off-topic storefronts, blurry graphics, or awkward crops."""
        try:
            im = Image.open(BytesIO(img_bytes)).convert("RGB")
            im.thumbnail((512, 512), Image.Resampling.LANCZOS)
            buf = BytesIO()
            im.save(buf, "JPEG", quality=78)
            prompt = (
                f"You are a strict YouTube documentary picture editor.\n"
                f"Target scene/subject: {context}\n"
                f"Portraits allowed: {allow_portraits}\n"
                "Reject (ok=false) if the photo:\n"
                "- Shows an UNRELATED company/brand/product/storefront (e.g. random scooter shop for Apple, wrong country street sign)\n"
                "- Is a flat corporate logo, text slide, chart screenshot, watermark spam, or low-res blur\n"
                "- Shows a random unrelated person or awkward extreme forehead/chin crop"
                + ("" if allow_portraits else " OR is primarily a talking-head conference portrait")
                + '\nReturn strict JSON: {"ok": true/false, "score": 1-10, "reason": "short"}'
            )
            res = self._gemini_json(prompt, image_bytes=buf.getvalue(), image_mime="image/jpeg", temperature=0.1)
            if not res:
                return True
            ok = bool(res.get("ok", True))
            score = int(res.get("score") or 7)
            if not ok or score < 5:
                log.info("Vision rejected image for '%s': %s (score=%s)", context[:45], res.get("reason"), score)
                return False
            return True
        except Exception:
            return True

    def _fetch_wikimedia_photo(
        self,
        query: str,
        out_jpg: Path,
        *,
        brand_name: str,
        chapter: str,
        stat_badge: str,
        seen_urls: set[str],
        allow_portraits: bool = False,
        exact_entity: str = "",
        vision_context: str = "",
        ai_prompt: str = "",
        visual_style: str = "3d_cinema",
        cf_account_id: str = "",
        cf_api_token: str = "",
        fal_api_key: str = "",
    ) -> bool:
        """Fetch AI 3D/2D art (Cloudflare Free / Fal / Gemini) or Vision-verified, face-aware HD photo graded to 1280x720."""
        if ai_prompt and self._generate_ai_image(
            ai_prompt,
            out_jpg,
            aspect_ratio="16:9",
            visual_style=visual_style,
            cf_account_id=cf_account_id,
            cf_api_token=cf_api_token,
            fal_api_key=fal_api_key,
        ):
            return True

        headers = {"User-Agent": "BitLore-DocEngine/2.0 (https://clipcraft-ai-studio.pages.dev)"}
        W, H = 1280, 720
        space_ok = any(k in query.lower() for k in ("nasa", "space", "rocket", "satellite", "apollo", "mars"))
        v_ctx = (vision_context or query).strip()[:140]
        vision_checks = [0]

        def _save_graded(img_bytes: bytes, url_key: str, *, skip_vision: bool = False) -> bool:
            try:
                im = Image.open(BytesIO(img_bytes)).convert("RGB")
                if im.width < 600 or im.height < 340:
                    return False
                # Reject flat graphics / text-on-gray logos (e.g. corporate PNG marks) by luminance variance
                l_std = ImageStat.Stat(im.resize((160, 90)).convert("L")).stddev[0]
                if l_std < 38.0:
                    return False
                face_box = self._detect_face_box(im)
                if not allow_portraits and face_box is not None:
                    # Reject huge close-up portraits on non-portrait B-roll beats
                    if (face_box[2] * face_box[3]) > (im.width * im.height * 0.12):
                        return False
                if not skip_vision and vision_checks[0] < 4:
                    vision_checks[0] += 1
                    if not self._vision_verify_image(img_bytes, v_ctx, allow_portraits=allow_portraits):
                        seen_urls.add(url_key)
                        return False

                is_tall_or_closeup = bool(
                    allow_portraits and (im.height >= im.width * 0.92 or (face_box is not None and (face_box[3] / max(1, im.height)) > 0.34))
                )
                if is_tall_or_closeup:
                    # Fit full head + shoulders cleanly inside 720p over dark studio backdrop (no extreme forehead/nose zoom!)
                    bg_blur = im.resize((W, H), Image.Resampling.LANCZOS)
                    bg_blur = ImageEnhance.Brightness(ImageEnhance.Color(bg_blur).enhance(0.45)).enhance(0.28).filter(ImageFilter.GaussianBlur(radius=18))
                    bg_rgba = bg_blur.convert("RGBA")
                    p_scale = H / max(1, im.height)
                    pw = min(W, max(320, int(im.width * p_scale)))
                    ph = int(im.height * p_scale)
                    fg = im.resize((pw, ph), Image.Resampling.LANCZOS).convert("RGBA")
                    edge = min(110, pw // 5)
                    mask = Image.new("L", (pw, ph), 255)
                    md = ImageDraw.Draw(mask)
                    for mx in range(edge):
                        a = int(255 * ((mx / max(1, edge)) ** 1.3))
                        md.line([(mx, 0), (mx, ph)], fill=a)
                        md.line([(pw - 1 - mx, 0), (pw - 1 - mx, ph)], fill=a)
                    fg.putalpha(mask)
                    paste_x = (W - pw) if "thumb" in out_jpg.name.lower() else (W - pw) // 2
                    bg_rgba.paste(fg, (paste_x, 0), fg)
                    im = bg_rgba.convert("RGB")
                else:
                    scale = max(W / im.width, H / im.height)
                    nw, nh = int(im.width * scale), int(im.height * scale)
                    im = im.resize((nw, nh), Image.Resampling.LANCZOS)
                    if face_box is not None:
                        fx, fy, fw, fh = face_box
                        face_cx = int((fx + fw * 0.5) * scale)
                        face_cy = int((fy + fh * 0.45) * scale)
                        left = max(0, min(nw - W, face_cx - W // 2))
                        top = max(0, min(nh - H, face_cy - int(H * 0.36)))
                    else:
                        left = max(0, (nw - W) // 2)
                        top = max(0, (nh - H) // (4 if allow_portraits else 2))
                    im = im.crop((left, top, left + W, top + H))
                dark_wash = Image.new("RGBA", (W, H), (5, 9, 16, 42))
                base_rgba = Image.alpha_composite(im.convert("RGBA"), dark_wash)
                base_rgba.convert("RGB").save(out_jpg, "JPEG", quality=92)
                if visual_style == "animoney_2d":
                    self._stylize_to_2d_comic(out_jpg)
                seen_urls.add(url_key)
                return True
            except Exception:
                return False

        # 0. Exact Wikipedia article title match first (e.g. "Sam Altman", "Nvidia", "OpenAI")
        if exact_entity.strip():
            try:
                er = requests.get(
                    "https://en.wikipedia.org/w/api.php",
                    headers=headers,
                    params={
                        "action": "query",
                        "titles": exact_entity.strip(),
                        "redirects": 1,
                        "prop": "pageimages",
                        "piprop": "original|thumbnail",
                        "pithumbsize": 1280,
                        "format": "json",
                    },
                    timeout=8,
                )
                if er.ok:
                    for pg in ((er.json().get("query") or {}).get("pages") or {}).values():
                        u = str(((pg.get("original") or {}).get("source") or (pg.get("thumbnail") or {}).get("source") or "")).strip()
                        ul = u.lower()
                        if not u or u in seen_urls or ul.endswith(".svg"):
                            continue
                        img_res = requests.get(u, headers=headers, timeout=12)
                        if img_res.ok and len(img_res.content) >= 20_000 and _save_graded(img_res.content, u):
                            return True
            except Exception:
                pass

        # 1. Try Wikipedia PageImages search for named companies, CEOs, landmarks, and technologies
        wiki_terms = [x for x in [query.strip(), " ".join(query.strip().split()[:3]), " ".join(query.strip().split()[:2])] if x]
        for wt in dict.fromkeys(wiki_terms):
            try:
                wr = requests.get(
                    "https://en.wikipedia.org/w/api.php",
                    headers=headers,
                    params={
                        "action": "query",
                        "generator": "search",
                        "gsrsearch": wt,
                        "gsrlimit": 4,
                        "prop": "pageimages",
                        "piprop": "original|thumbnail",
                        "pithumbsize": 1280,
                        "format": "json",
                    },
                    timeout=8,
                )
                if not wr.ok:
                    continue
                for pg in ((wr.json().get("query") or {}).get("pages") or {}).values():
                    u = str(((pg.get("original") or {}).get("source") or (pg.get("thumbnail") or {}).get("source") or "")).strip()
                    ul = u.lower()
                    if not u or u in seen_urls or ul.endswith(".svg") or (not space_ok and any(s in ul for s in ("nasa", "apollo", "spacecraft"))):
                        continue
                    img_res = requests.get(u, headers=headers, timeout=12)
                    if img_res.ok and len(img_res.content) >= 20_000 and _save_graded(img_res.content, u):
                        return True
            except Exception:
                continue

        # 2. Try Openverse Creative-Commons HD photography ONLY (strictly exclude .png logos & graphic vectors!)
        logo_bad = ("logo", "icon", "group", "emblem", "brand", "vector", "illustration", "diagram", "sign", "badge", "wordmark", "typography", ".svg", ".png")
        for oq in dict.fromkeys(x for x in (query.strip(), " ".join(query.strip().split()[:2])) if x):
            try:
                ores = requests.get(
                    "https://api.openverse.org/v1/images/",
                    params={"q": oq, "page_size": 12, "category": "photograph"},
                    headers=headers,
                    timeout=8,
                )
                if not ores.ok:
                    continue
                for item in (ores.json().get("results") or []):
                    u = str(item.get("url") or "").strip()
                    title_o = str(item.get("title") or "").lower()
                    ul = u.lower()
                    w_o = int(item.get("width") or 0)
                    h_o = int(item.get("height") or 0)
                    if not u or u in seen_urls or any(b in ul or b in title_o for b in logo_bad):
                        continue
                    if w_o and h_o and not allow_portraits and h_o > w_o:
                        continue
                    img_res = requests.get(u, headers=headers, timeout=10)
                    if img_res.ok and len(img_res.content) >= 25_000 and _save_graded(img_res.content, u):
                        return True
            except Exception:
                continue

        # 3. Fallback to Wikimedia Commons clean photography
        queries = [query.strip(), " ".join(query.strip().split()[:2]), "server room data center", "silicon microchip wafer", "wall street trading floor"]
        bad_tokens = ["wiki", "logo", "icon", "diagram", "banner", "poster", "flag", ".svg"]
        if not allow_portraits:
            bad_tokens.extend(["portrait", "headshot", "conference", "speaker"])
        if not space_ok:
            bad_tokens.extend(["nasa", "apollo", "spaceship", "spacecraft", "shuttle"])
        for q_idx, q in enumerate(dict.fromkeys(x for x in queries if x)):
            try:
                r = requests.get(
                    "https://commons.wikimedia.org/w/api.php",
                    headers=headers,
                    params={
                        "action": "query",
                        "generator": "search",
                        "gsrsearch": q,
                        "gsrnamespace": 6,
                        "gsrlimit": 10,
                        "prop": "imageinfo",
                        "iiprop": "url|mime|size",
                        "iiurlwidth": 1280,
                        "format": "json",
                    },
                    timeout=10,
                )
                if not r.ok:
                    continue
                pages = (r.json().get("query") or {}).get("pages") or {}
                candidates: list[tuple[int, str]] = []
                for page in pages.values():
                    title_l = str(page.get("title") or "").lower()
                    if any(bad in title_l for bad in bad_tokens):
                        continue
                    info = (page.get("imageinfo") or [{}])[0]
                    mime = str(info.get("mime") or "")
                    w = int(info.get("width") or 0)
                    h = int(info.get("height") or 0)
                    url = str(info.get("thumburl") or info.get("url") or "")
                    if not url or url in seen_urls:
                        continue
                    if mime not in ("image/jpeg", "image/png", "image/tiff"):
                        continue
                    if w >= 700 and (w > h or allow_portraits):
                        candidates.append((w, url))
                candidates.sort(reverse=True)
                is_generic_fallback = q_idx >= 2
                for _, img_url in candidates[:3]:
                    img_res = requests.get(img_url, headers=headers, timeout=15)
                    if img_res.ok and len(img_res.content) >= 20_000 and _save_graded(img_res.content, img_url, skip_vision=is_generic_fallback):
                        return True
            except Exception:
                continue
        return False

    def _render_fern_document_pair(
        self,
        base_png: Path,
        overlay_png: Path,
        *,
        brand_name: str,
        chapter: str,
        stat_badge: str,
        headline: str,
        quote: str,
        portrait: bool = False,
    ) -> None:
        """Build a Fern-style paper article dossier + animated yellow highlighter sweep overlay."""
        W, H = (994, 1344) if portrait else (1280, 720)
        desk = Image.new("RGB", (W, H), (8, 10, 16))
        ddraw = ImageDraw.Draw(desk, "RGBA")
        for gx in range(0, W, 64):
            ddraw.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 10), width=1)
        for gy in range(0, H, 64):
            ddraw.line([(0, gy), (W, gy)], fill=(255, 255, 255, 10), width=1)

        # Realistic floating paper dossier card with soft drop shadow
        px0, py0, px1, py1 = (54, 180, W - 54, H - 410) if portrait else (150, 56, W - 150, H - 156)
        shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle([px0 + 14, py0 + 18, px1 + 14, py1 + 18], radius=12, fill=(0, 0, 0, 180))
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=22))
        comp = Image.alpha_composite(desk.convert("RGBA"), shadow)

        pdraw = ImageDraw.Draw(comp, "RGBA")
        pdraw.rounded_rectangle([px0, py0, px1, py1], radius=12, fill=(242, 239, 231, 255), outline=(210, 204, 192, 255), width=2)
        pdraw.rectangle([px0, py0, px1, py0 + 56], fill=(22, 26, 36, 255))

        f_hdr = _load_font(19 if portrait else 18, bold=True)
        f_title = _load_font(38 if portrait else 34, bold=True)
        f_body = _load_font(28 if portrait else 25, bold=False)
        f_stamp = _load_font(20, bold=True)

        pdraw.text((px0 + 28, py0 + 18), f"INTERNAL ARCHIVE  //  {chapter.upper()[:24 if portrait else 30]}", font=f_hdr, fill=(248, 250, 252))
        if stat_badge:
            st = stat_badge.upper()[:20 if portrait else 22]
            stb = pdraw.textbbox((0, 0), st, font=f_stamp)
            sw = (stb[2] - stb[0]) + 28
            pdraw.rounded_rectangle([px1 - sw - 24, py0 + 12, px1 - 24, py0 + 44], radius=6, fill=(225, 29, 72, 255))
            pdraw.text((px1 - sw - 10, py0 + 16), st, font=f_stamp, fill=(255, 255, 255))

        y_cur = py0 + 82
        for tline in textwrap.wrap(headline, width=32 if portrait else 42)[:(3 if portrait else 2)]:
            pdraw.text((px0 + 36, y_cur), tline, font=f_title, fill=(17, 24, 39, 255))
            y_cur += 48 if portrait else 44
        pdraw.line([(px0 + 36, y_cur + 8), (px1 - 36, y_cur + 8)], fill=(180, 174, 162, 255), width=2)

        y_body = y_cur + 28
        body_lines = textwrap.wrap(quote, width=40 if portrait else 54)[:(5 if portrait else 4)]
        hl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        hdraw = ImageDraw.Draw(hl, "RGBA")
        for b_idx, bline in enumerate(body_lines):
            if b_idx in (1, 2):
                bb = pdraw.textbbox((px0 + 36, y_body), bline, font=f_body)
                hdraw.rectangle([bb[0] - 6, bb[1] - 3, bb[2] + 8, bb[3] + 5], fill=(250, 204, 21, 145))
            pdraw.text((px0 + 36, y_body), bline, font=f_body, fill=(31, 41, 55, 255))
            y_body += 46 if portrait else 40

        comp.convert("RGB").save(base_png)
        hl_comp = Image.alpha_composite(comp, hl)
        h2 = ImageDraw.Draw(hl_comp, "RGBA")
        yb2 = y_cur + 28
        for b_idx, bline in enumerate(body_lines):
            if b_idx in (1, 2):
                h2.text((px0 + 36, yb2), bline, font=f_body, fill=(15, 23, 42, 255))
            yb2 += 46 if portrait else 40
        hl_comp.convert("RGB").save(overlay_png)

    def _render_fern_chart_pair(
        self,
        base_png: Path,
        bars_png: Path,
        *,
        brand_name: str,
        chapter: str,
        stat_badge: str,
        headline: str,
        palette_idx: int,
        portrait: bool = False,
        chart_points: list[dict[str, Any]] | None = None,
    ) -> None:
        """Build an obsidian telemetry grid + story-specific rising/falling bar chart overlay."""
        bg, acc1, acc2 = ACCENT_PALETTES[palette_idx % len(ACCENT_PALETTES)]
        W, H = (994, 1344) if portrait else (1280, 720)
        base = Image.new("RGB", (W, H), (7, 10, 18))
        draw = ImageDraw.Draw(base, "RGBA")
        for gx in range(0, W, 64):
            draw.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 14), width=1)
        for gy in range(0, H, 64):
            draw.line([(0, gy), (W, gy)], fill=(255, 255, 255, 14), width=1)

        f_sm = _load_font(21 if portrait else 20, bold=True)
        f_head = _load_font(40 if portrait else 38, bold=True)
        f_kpi = _load_font(26, bold=True)
        pad_x = 64 if portrait else 84
        top_h = 110 if portrait else 52
        draw.text((pad_x, top_h), f"{brand_name.upper()}  //  TIMELINE & DATA  ·  {chapter.upper()[:20 if portrait else 24]}", font=f_sm, fill=acc1)
        hy = top_h + 38
        for hline in textwrap.wrap(" ".join(headline.split()[:8]), width=30 if portrait else 54)[:(2 if portrait else 1)]:
            draw.text((pad_x, hy), hline, font=f_head, fill=(248, 250, 252))
            hy += 48
        if stat_badge:
            st = stat_badge.upper()[:26]
            tb = draw.textbbox((0, 0), st, font=f_kpi)
            draw.rounded_rectangle([pad_x, hy + 14, pad_x + (tb[2] - tb[0]) + 36, hy + 60], radius=10, fill=(244, 63, 94, 235))
            draw.text((pad_x + 18, hy + 24), st, font=f_kpi, fill=(255, 255, 255))

        axis_y = 920 if portrait else 530
        draw.line([(pad_x, axis_y), (W - pad_x, axis_y)], fill=(148, 163, 184, 180), width=3)
        tick_ys = (520, 650, 780) if portrait else (260, 350, 440)
        for tick_y in tick_ys:
            draw.line([(pad_x, tick_y), (W - pad_x, tick_y)], fill=(148, 163, 184, 45), width=1)

        pts_clean = []
        for cp in (chart_points or [])[:5]:
            if isinstance(cp, dict) and cp.get("label"):
                try:
                    pts_clean.append((str(cp["label"]).upper()[:10], max(5.0, min(100.0, float(cp.get("val") or 50)))))
                except Exception:
                    pass
        if len(pts_clean) < 4:
            pts_clean = [("INITIAL", 28.0), ("BUILDUP", 52.0), ("TURNING PT", 88.0), ("FALLOUT", 44.0)]

        max_h = 440 if portrait else 310
        heights = [max(55, int((v / 100.0) * max_h)) for _, v in pts_clean]
        labels = [lbl for lbl, _ in pts_clean]
        n_bars = len(heights)
        bar_w = 135 if portrait else (160 if n_bars == 4 else 132)
        gap = 46 if portrait else (72 if n_bars == 4 else 56)
        total_w = n_bars * bar_w + (n_bars - 1) * gap
        start_x = (W - total_w) // 2
        peak_idx = max(range(n_bars), key=lambda k: heights[k])

        bars = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        bdraw = ImageDraw.Draw(bars, "RGBA")
        f_lbl = _load_font(18, bold=True)
        pts = []
        for idx_b, h_val in enumerate(heights):
            bx0 = start_x + idx_b * (bar_w + gap)
            bx1 = bx0 + bar_w
            by0 = axis_y - h_val
            col = (244, 63, 94, 235) if idx_b == peak_idx or idx_b == n_bars - 1 else (acc1[0], acc1[1], acc1[2], 215)
            bdraw.rounded_rectangle([bx0, by0, bx1, axis_y], radius=10, fill=col)
            lb = bdraw.textbbox((0, 0), labels[idx_b], font=f_lbl)
            lx = bx0 + max(4, (bar_w - (lb[2] - lb[0])) // 2)
            bdraw.text((lx, axis_y + 12), labels[idx_b], font=f_lbl, fill=(226, 232, 240, 235))
            pts.append((bx0 + bar_w // 2, by0 - 14))
        for p_idx in range(len(pts) - 1):
            bdraw.line([pts[p_idx], pts[p_idx + 1]], fill=(250, 204, 21, 240), width=5)

        base.save(base_png)
        Image.alpha_composite(base.convert("RGBA"), bars).convert("RGB").save(bars_png)

    def _render_kinetic_stat_pair(
        self,
        base_png: Path,
        overlay_png: Path,
        *,
        chapter: str,
        stat_badge: str,
        headline: str,
        palette_idx: int,
        bg_photo_jpg: Path | None = None,
    ) -> None:
        """Build a dramatic dark-glass documentary kinetic number/metric card for visual variety."""
        _, acc1, acc2 = ACCENT_PALETTES[palette_idx % len(ACCENT_PALETTES)]
        W, H = 1280, 720
        base = Image.new("RGB", (W, H), (6, 9, 16))
        if bg_photo_jpg and bg_photo_jpg.is_file():
            try:
                src = Image.open(bg_photo_jpg).convert("RGB").resize((W, H), Image.Resampling.LANCZOS)
                src = ImageEnhance.Brightness(ImageEnhance.Color(src).enhance(0.55)).enhance(0.62)
                base = src.filter(ImageFilter.GaussianBlur(radius=4))
            except Exception:
                pass
        comp = Image.alpha_composite(base.convert("RGBA"), Image.new("RGBA", (W, H), (6, 9, 16, 115)))
        f_sm = _load_font(22, bold=True)
        f_hero = _load_display_font(132)
        f_head = _load_font(44, bold=True)

        d1 = ImageDraw.Draw(comp, "RGBA")
        d1.text((100, 120), chapter.upper()[:34], font=f_sm, fill=(*acc1, 235))
        d1.line([(100, 158), (420, 158)], fill=(*acc1, 200), width=4)
        hy = 185
        for ln in textwrap.wrap(headline.upper(), width=34)[:2]:
            d1.text((100, hy), ln, font=f_head, fill=(248, 250, 252, 245))
            hy += 56
        comp.convert("RGB").save(base_png)

        ov = comp.copy()
        d2 = ImageDraw.Draw(ov, "RGBA")
        hero_num = (stat_badge or "CRITICAL EVENT").upper()[:18]
        d2.text((104, 348), hero_num, font=f_hero, fill=(0, 0, 0, 210))
        d2.text((98, 342), hero_num, font=f_hero, fill=(*acc2, 255))
        d2.rounded_rectangle([98, 504, 540, 514], radius=5, fill=(*acc1, 240))
        ov.convert("RGB").save(overlay_png)

    def _render_motion_graphic_mp4(
        self,
        out_mp4: Path,
        *,
        mode_idx: int,
        duration: float,
        brand_name: str,
        chapter: str,
        stat_badge: str,
        headline: str,
        quote: str,
        palette_idx: int,
        bg_photo_jpg: Path | None = None,
        chart_points: list[dict[str, Any]] | None = None,
    ) -> Path:
        """Render a crisp 24fps animated 1280x720 motion graphic (dossier / story chart / kinetic stat / incident terminal)."""
        W, H, fps = 1280, 720, 24
        dur = max(2.2, float(duration))
        total_frames = max(24, int(round(dur * fps)))
        _, acc1, acc2 = ACCENT_PALETTES[palette_idx % len(ACCENT_PALETTES)]

        backdrop = Image.new("RGB", (W, H), (7, 10, 18))
        if bg_photo_jpg and bg_photo_jpg.is_file():
            try:
                src = Image.open(bg_photo_jpg).convert("RGB").resize((W, H), Image.Resampling.LANCZOS)
                src = ImageEnhance.Brightness(ImageEnhance.Color(src).enhance(0.55)).enhance(0.42)
                backdrop = src.filter(ImageFilter.GaussianBlur(radius=8))
            except Exception:
                pass
        bdraw = ImageDraw.Draw(backdrop, "RGBA")
        for gx in range(0, W, 64):
            bdraw.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 10), width=1)
        for gy in range(0, H, 64):
            bdraw.line([(0, gy), (W, gy)], fill=(255, 255, 255, 10), width=1)
        # Cinematic radial spotlight glow behind focal region
        glow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow_layer, "RGBA")
        gdraw.ellipse([W // 2 - 420, H // 2 - 260, W // 2 + 420, H // 2 + 260], fill=(*acc1, 46))
        gdraw.ellipse([W - 440, -100, W + 100, 380], fill=(*acc2, 34))
        glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=95))
        backdrop = Image.alpha_composite(backdrop.convert("RGBA"), glow_layer).convert("RGB")

        import numpy as np
        rng = np.random.default_rng(100 + palette_idx)
        dust_x = rng.uniform(0, W, 28)
        dust_y = rng.uniform(0, H, 28)
        dust_r = rng.integers(2, 5, 28)
        dust_vy = rng.uniform(0.6, 1.8, 28)

        mode = mode_idx % 4
        f_sm = _load_font(20, bold=True)
        f_head = _load_font(38, bold=True)
        f_body = _load_font(26, bold=False)
        f_kpi = _load_font(24, bold=True)
        f_hero = _load_display_font(132)
        f_lbl = _load_font(18, bold=True)

        pts_clean: list[tuple[str, float]] = []
        for cp in (chart_points or [])[:5]:
            if isinstance(cp, dict) and cp.get("label"):
                try:
                    pts_clean.append((str(cp["label"]).upper()[:10], max(5.0, min(100.0, float(cp.get("val") or 50)))))
                except Exception:
                    pass
        if len(pts_clean) < 4:
            pts_clean = [("START", 25.0), ("SIGNAL", 55.0), ("CLIMAX", 92.0), ("IMPACT", 38.0)]

        hl_boxes: list[tuple[int, int, int, int, str, int]] = []
        m_num = None
        term_lines: list[tuple[str, str, tuple[int, int, int]]] = []

        if mode == 0:
            px0, py0, px1, py1 = 150, 95, W - 150, H - 185
            card = backdrop.convert("RGBA")
            cdraw = ImageDraw.Draw(card, "RGBA")
            cdraw.rounded_rectangle([px0, py0, px1, py1], radius=16, fill=(14, 20, 34, 240), outline=(*acc1, 220), width=3)
            cdraw.rectangle([px0, py0, px1, py0 + 54], fill=(8, 12, 22, 255))
            cdraw.text((px0 + 28, py0 + 16), f"INVESTIGATION FILE  //  {chapter.upper()[:28]}", font=f_sm, fill=(*acc1, 245))
            if stat_badge:
                st = stat_badge.upper()[:20]
                stb = cdraw.textbbox((0, 0), st, font=f_lbl)
                sw = (stb[2] - stb[0]) + 28
                cdraw.rounded_rectangle([px1 - sw - 24, py0 + 11, px1 - 24, py0 + 43], radius=6, fill=(225, 29, 72, 255))
                cdraw.text((px1 - sw - 10, py0 + 16), st, font=f_lbl, fill=(255, 255, 255))
            y_cur = py0 + 78
            for tline in textwrap.wrap(headline, width=42)[:2]:
                cdraw.text((px0 + 36, y_cur), tline, font=f_head, fill=(248, 250, 252, 255))
                y_cur += 46
            cdraw.line([(px0 + 36, y_cur + 8), (px1 - 36, y_cur + 8)], fill=(*acc1, 90), width=2)
            body_lines = textwrap.wrap(quote or headline, width=52)[:4]
            yb = y_cur + 28
            for b_idx, bline in enumerate(body_lines):
                bb = cdraw.textbbox((px0 + 36, yb), bline, font=f_body)
                if b_idx in (1, 2) or len(body_lines) <= 2:
                    hl_boxes.append((bb[0] - 6, bb[1] - 4, bb[2] + 8, bb[3] + 6, bline, yb))
                yb += 44
            base_static = card.convert("RGB")
        elif mode == 1:
            bg_st = backdrop.convert("RGBA")
            sdraw = ImageDraw.Draw(bg_st, "RGBA")
            sdraw.text((100, 62), f"{brand_name.upper()}  //  TIMELINE TRAJECTORY  ·  {chapter.upper()[:24]}", font=f_sm, fill=(*acc1, 240))
            sdraw.text((100, 96), " ".join(headline.split()[:8])[:52], font=f_head, fill=(248, 250, 252, 250))
            if stat_badge:
                st = stat_badge.upper()[:24]
                tb = sdraw.textbbox((0, 0), st, font=f_kpi)
                sdraw.rounded_rectangle([100, 152, 100 + (tb[2] - tb[0]) + 34, 196], radius=10, fill=(244, 63, 94, 238))
                sdraw.text((117, 162), st, font=f_kpi, fill=(255, 255, 255, 255))
            axis_y = 535
            sdraw.line([(120, axis_y), (W - 120, axis_y)], fill=(148, 163, 184, 190), width=3)
            for ty in (265, 355, 445):
                sdraw.line([(120, ty), (W - 120, ty)], fill=(148, 163, 184, 48), width=1)
            base_static = bg_st.convert("RGB")
        elif mode == 2:
            bg_st = backdrop.convert("RGBA")
            sdraw = ImageDraw.Draw(bg_st, "RGBA")
            sdraw.text((100, 118), chapter.upper()[:34], font=f_sm, fill=(*acc1, 240))
            sdraw.line([(100, 156), (440, 156)], fill=(*acc1, 220), width=4)
            hy = 184
            for ln in textwrap.wrap(headline.upper(), width=34)[:2]:
                sdraw.text((100, hy), ln, font=f_head, fill=(248, 250, 252, 250))
                hy += 52
            base_static = bg_st.convert("RGB")
            m_num = re.search(r"([^0-9]*)(\d+(?:\.\d+)?)(.*)", (stat_badge or "100%").upper()[:18])
        else:
            # Mode 3: Sleek Incident Terminal / Live Dispatch Feed
            px0, py0, px1, py1 = 130, 82, W - 130, H - 175
            term = backdrop.convert("RGBA")
            tdraw = ImageDraw.Draw(term, "RGBA")
            tdraw.rounded_rectangle([px0, py0, px1, py1], radius=14, fill=(9, 13, 24, 244), outline=(*acc1, 190), width=2)
            tdraw.rectangle([px0, py0, px1, py0 + 44], fill=(16, 22, 38, 255))
            for di_c, dc in enumerate(((239, 68, 68), (250, 204, 21), (34, 197, 94))):
                tdraw.ellipse([px0 + 22 + di_c * 24, py0 + 15, px0 + 36 + di_c * 24, py0 + 29], fill=(*dc, 240))
            tdraw.text((px0 + 105, py0 + 12), f"DISPATCH LOG  //  {chapter.upper()[:30]}", font=f_lbl, fill=(148, 163, 184, 235))
            base_static = term.convert("RGB")
            q_parts = textwrap.wrap(quote or headline, width=48)[:2]
            term_lines = [
                ("[TRACE]", f"SUBJECT: {headline[:52]}", acc1),
                ("[ALERT]", q_parts[0] if q_parts else headline[:52], (250, 204, 21)),
                ("[IMPACT]", q_parts[1] if len(q_parts) > 1 else f"STATUS: {(stat_badge or 'CRITICAL').upper()}", (248, 250, 252)),
                ("[FLAG]", f"VERIFIED // {(stat_badge or 'CONFIRMED').upper()}", (244, 63, 94)),
            ]

        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{W}x{H}", "-r", str(fps), "-i", "-",
            "-vf", "format=yuv420p",
            "-c:v", "libx264", "-preset", "superfast", "-crf", "20",
            str(out_mp4),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            for fi in range(total_frames):
                t = fi / fps
                frame = base_static.copy()
                draw = ImageDraw.Draw(frame, "RGBA")

                dust_y = (dust_y - dust_vy) % H
                for di in range(len(dust_x)):
                    dx = int(dust_x[di] + 6 * math.sin(t * 1.3 + di))
                    dy = int(dust_y[di])
                    dr = int(dust_r[di])
                    draw.ellipse([dx - dr, dy - dr, dx + dr, dy + dr], fill=(255, 255, 255, 32))
                # Subtle animated telemetry scan bar at top edge
                scan_x = int(((t * 0.45) % 1.0) * W)
                draw.rectangle([max(0, scan_x - 160), 0, min(W, scan_x + 160), 4], fill=(*acc1, 175))

                if mode == 0:
                    yb_base = 95 + 78 + 46 * min(2, len(textwrap.wrap(headline, width=42))) + 28
                    yb = yb_base
                    for bline in textwrap.wrap(quote or headline, width=52)[:4]:
                        draw.text((150 + 36, yb), bline, font=f_body, fill=(226, 232, 240, 235))
                        yb += 44
                    sweep_prog = min(1.0, max(0.0, (t - 0.35) / max(1.2, min(2.4, dur * 0.55))))
                    n_hl = max(1, len(hl_boxes))
                    for idx_h, (hx0, hy0, hx1, hy1, bline, y_line) in enumerate(hl_boxes):
                        local_p = min(1.0, max(0.0, sweep_prog * n_hl - idx_h))
                        if local_p > 0.01:
                            cur_x = int(hx0 + (hx1 - hx0) * (1.0 - (1.0 - local_p) ** 2))
                            draw.rectangle([hx0, hy0, cur_x, hy1], fill=(250, 204, 21, 225))
                            if local_p > 0.35:
                                draw.text((150 + 36, y_line), bline, font=f_body, fill=(15, 23, 42, 255))
                elif mode == 1:
                    n_bars = len(pts_clean)
                    heights = [max(55, int((v / 100.0) * 315)) for _, v in pts_clean]
                    labels = [lbl for lbl, _ in pts_clean]
                    bar_w = 160 if n_bars == 4 else 132
                    gap = 72 if n_bars == 4 else 56
                    start_x = (W - (n_bars * bar_w + (n_bars - 1) * gap)) // 2
                    axis_y = 535
                    peak_idx = max(range(n_bars), key=lambda k: heights[k])
                    pts = []
                    for idx_b, h_val in enumerate(heights):
                        bp = min(1.0, max(0.0, (t - idx_b * 0.20) / 0.58))
                        ease = 1.0 - (1.0 - bp) ** 3
                        cur_h = max(4, int(h_val * ease))
                        bx0, bx1 = start_x + idx_b * (bar_w + gap), start_x + idx_b * (bar_w + gap) + bar_w
                        by0 = axis_y - cur_h
                        col = (244, 63, 94, 240) if idx_b == peak_idx or idx_b == n_bars - 1 else (*acc1, 225)
                        draw.rounded_rectangle([bx0, by0, bx1, axis_y], radius=10, fill=col)
                        if ease > 0.35:
                            lb = draw.textbbox((0, 0), labels[idx_b], font=f_lbl)
                            lx = bx0 + max(4, (bar_w - (lb[2] - lb[0])) // 2)
                            draw.text((lx, axis_y + 12), labels[idx_b], font=f_lbl, fill=(226, 232, 240, 230))
                        pts.append((bx0 + bar_w // 2, axis_y - int(h_val * ease) - 14))
                    line_p = min(1.0, max(0.0, (t - 0.75) / 0.95))
                    if line_p > 0:
                        max_seg = line_p * (len(pts) - 1)
                        for si in range(len(pts) - 1):
                            sp = min(1.0, max(0.0, max_seg - si))
                            if sp > 0:
                                x2 = pts[si][0] + (pts[si + 1][0] - pts[si][0]) * sp
                                y2 = pts[si][1] + (pts[si + 1][1] - pts[si][1]) * sp
                                draw.line([pts[si], (x2, y2)], fill=(250, 204, 21, 245), width=6)
                        if line_p > 0.92:
                            pulse_r = 16 + int(6 * math.sin(t * 7.0))
                            px_end, py_end = pts[-1]
                            draw.ellipse([px_end - pulse_r, py_end - pulse_r, px_end + pulse_r, py_end + pulse_r], outline=(244, 63, 94, 240), width=4)
                elif mode == 2:
                    kp = min(1.0, t / max(0.85, min(1.4, dur * 0.45)))
                    ease = 1.0 - (1.0 - kp) ** 3
                    if m_num:
                        pre, num_s, suf = m_num.group(1), m_num.group(2), m_num.group(3)
                        val = float(num_s) * ease
                        disp_num = f"{pre}{int(round(val))}{suf}" if "." not in num_s else f"{pre}{val:.1f}{suf}"
                    else:
                        disp_num = (stat_badge or "EXPOSED").upper()[:18]
                    draw.text((104, 344), disp_num, font=f_hero, fill=(0, 0, 0, 220))
                    draw.text((98, 338), disp_num, font=f_hero, fill=(*acc2, 255))
                    bar_len = int(460 * ease)
                    if bar_len > 8:
                        draw.rounded_rectangle([98, 496, 98 + bar_len, 508], radius=6, fill=(*acc1, 245))
                else:
                    # Animated terminal lines with typing reveal
                    ty = 168
                    for li, (tag, msg, col) in enumerate(term_lines):
                        lp = min(1.0, max(0.0, (t - li * 0.35) / 0.55))
                        if lp <= 0:
                            continue
                        vis_n = max(1, int(len(msg) * lp))
                        draw.rounded_rectangle([168, ty - 4, 286, ty + 30], radius=6, fill=(*col, 42), outline=(*col, 200), width=1)
                        draw.text((180, ty + 3), tag, font=f_lbl, fill=(*col, 255))
                        draw.text((304, ty), msg[:vis_n], font=f_body, fill=(241, 245, 249, 245))
                        if 0.05 < lp < 0.98 and (fi // 6) % 2 == 0:
                            tw = draw.textbbox((304, ty), msg[:vis_n], font=f_body)[2]
                            draw.rectangle([tw + 6, ty + 4, tw + 18, ty + 28], fill=(*acc1, 240))
                        ty += 82

                assert proc.stdin is not None
                proc.stdin.write(frame.tobytes())
            if proc.stdin:
                proc.stdin.close()
            rc = proc.wait(timeout=60)
            if rc != 0:
                err = (proc.stderr.read().decode("utf-8", errors="ignore") if proc.stderr else "")[-300:]
                raise RuntimeError(f"Motion graphic render failed: {err}")
        except Exception:
            proc.kill()
            raise
        return out_mp4

    def _render_thumbnail(
        self,
        out_png: Path,
        brand_name: str,
        headline: str,
        sub: str,
        *,
        bg_photo_jpg: Path | None = None,
        extra_photo_jpg: Path | None = None,
        stat_badge: str = "",
        quote: str = "",
        accent_name: str = "red",
        ai_prompt: str = "",
        visual_style: str = "3d_cinema",
        cf_account_id: str = "",
        cf_api_token: str = "",
        fal_api_key: str = "",
        variant: int = 1,
        pre_ai_bg: Path | None = None,
    ) -> None:
        """Render clean, high-CTR YouTube documentary thumbnail across 3 proven A/B/C viral archetypes."""
        W, H = 1280, 720
        palette_map = {
            "red": ((250, 204, 21), (239, 68, 68)),
            "gold": ((250, 204, 21), (249, 115, 22)),
            "cyan": ((56, 189, 248), (244, 63, 94)),
            "emerald": ((74, 222, 128), (250, 204, 21)),
        }
        if variant == 2:
            acc_main, acc_alt = (56, 189, 248), (239, 68, 68)
        elif variant == 3:
            acc_main, acc_alt = (250, 204, 21), (225, 29, 72)
        else:
            acc_main, acc_alt = palette_map.get(accent_name, palette_map["red"])

        # Reuse pre-generated AI 3D scene if passed, otherwise generate when needed
        ai_bg_path = out_png.with_name(f"_ai_thumb_{out_png.stem}.jpg")
        has_ai_bg = False
        if pre_ai_bg and pre_ai_bg.is_file() and (variant in (2, 3) or not (bg_photo_jpg and bg_photo_jpg.is_file())):
            ai_bg_path = pre_ai_bg
            has_ai_bg = True
        elif variant in (2, 3) or not (bg_photo_jpg and bg_photo_jpg.is_file()):
            has_ai_bg = bool(
                ai_prompt
                and self._generate_ai_image(
                    ai_prompt,
                    ai_bg_path,
                    aspect_ratio="16:9",
                    visual_style=visual_style,
                    cf_account_id=cf_account_id,
                    cf_api_token=cf_api_token,
                    fal_api_key=fal_api_key,
                )
            )

        if visual_style in ("animoney_2d", "2d_graphic"):
            def _load_comic_frame(src_p: Path | None, tw: int, th: int, *, focus_face: bool = True) -> Image.Image:
                out_im = Image.new("RGB", (tw, th), (14, 18, 30))
                if not src_p or not src_p.is_file():
                    return out_im
                tmp_h = out_png.with_name(f"_tmp_{out_png.stem}_{tw}_{th}.jpg")
                try:
                    im = Image.open(src_p).convert("RGB")
                    face_box = self._detect_face_box(im) if focus_face else None
                    sc = max(tw / max(1, im.width), th / max(1, im.height))
                    nw, nh = int(im.width * sc), int(im.height * sc)
                    im = im.resize((nw, nh), Image.Resampling.LANCZOS)
                    if face_box is not None:
                        fx, fy, fw, fh = face_box
                        cx0 = max(0, min(nw - tw, int((fx + fw * 0.5) * sc) - tw // 2))
                        cy0 = max(0, min(nh - th, int((fy + fh * 0.45) * sc) - int(th * 0.38)))
                    else:
                        cx0 = max(0, (nw - tw) // 2)
                        cy0 = max(0, (nh - th) // 3)
                    im = im.crop((cx0, cy0, cx0 + tw, cy0 + th))
                    im.save(tmp_h, "JPEG", quality=92)
                    self._stylize_to_2d_comic(tmp_h)
                    out_im = Image.open(tmp_h).convert("RGB")
                except Exception:
                    pass
                finally:
                    tmp_h.unlink(missing_ok=True)
                return out_im

            main_src = ai_bg_path if has_ai_bg else (bg_photo_jpg if (bg_photo_jpg and bg_photo_jpg.is_file()) else extra_photo_jpg)
            hl_words = " ".join((headline or "7 YEARS LATE").upper().split()[:4]).split()

            if variant == 1:
                # Paper Billions Signature: Crisp White Top Banner (Black + Red Highlight Box) + Full 2D Comic Scene Below
                banner_h = 136
                scene_im = _load_comic_frame(main_src, W, H - banner_h + 12)
                canvas = Image.new("RGBA", (W, H), (10, 14, 24, 255))
                canvas.paste(scene_im, (0, banner_h - 6))
                rim = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                rd = ImageDraw.Draw(rim)
                rd.ellipse([-120, 150, 420, 760], fill=(14, 165, 233, 85))
                rd.ellipse([860, 140, 1400, 760], fill=(239, 68, 68, 105))
                comp = Image.alpha_composite(canvas, rim.filter(ImageFilter.GaussianBlur(radius=85)))
                draw = ImageDraw.Draw(comp, "RGBA")
                draw.rectangle([0, 0, W, banner_h], fill=(248, 250, 252, 255))
                draw.rectangle([0, banner_h - 6, W, banner_h + 2], fill=(15, 23, 42, 255))

                split_idx = max(1, len(hl_words) - (2 if len(hl_words) >= 4 and hl_words[-2].isdigit() else 1))
                part1 = " ".join(hl_words[:split_idx])
                part2 = " ".join(hl_words[split_idx:])
                f_sz = 94
                font_b = _load_display_font(f_sz)
                pad_x, gap = 24, 20
                while f_sz > 48:
                    font_b = _load_display_font(f_sz)
                    w1 = draw.textbbox((0, 0), part1, font=font_b)[2]
                    w2 = draw.textbbox((0, 0), part2, font=font_b)[2] if part2 else 0
                    need_w = w1 + (gap + w2 + pad_x * 2 if part2 else 0)
                    if need_w <= W - 64:
                        break
                    f_sz -= 4
                b1 = draw.textbbox((0, 0), part1, font=font_b)
                w1, h1 = b1[2] - b1[0], b1[3] - b1[1]
                w2 = (draw.textbbox((0, 0), part2, font=font_b)[2] - draw.textbbox((0, 0), part2, font=font_b)[0]) if part2 else 0
                total_w = w1 + (gap + w2 + pad_x * 2 if part2 else 0)
                x0 = (W - total_w) // 2
                y_txt = max(10, (banner_h - 6 - h1) // 2 - b1[1])
                draw.text((x0, y_txt), part1, font=font_b, fill=(15, 23, 42, 255))
                if part2:
                    bx = x0 + w1 + gap
                    draw.rounded_rectangle([bx, 12, bx + w2 + pad_x * 2, banner_h - 16], radius=12, fill=(225, 29, 48, 255))
                    draw.text((bx + pad_x, y_txt), part2, font=font_b, fill=(255, 255, 255, 255))
                if ai_bg_path.is_file() and ai_bg_path != pre_ai_bg:
                    ai_bg_path.unlink(missing_ok=True)
                comp.convert("RGB").save(out_png)
                return

            if variant == 2:
                # Paper Billions Dark-Top Full-Bleed 2D Comic (White + Yellow Giant Header)
                scene_im = _load_comic_frame(main_src, W, H)
                canvas = scene_im.convert("RGBA")
                vig = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                vd = ImageDraw.Draw(vig)
                for y in range(0, 235):
                    vd.line([(0, y), (W, y)], fill=(5, 8, 16, int(218 * (1.0 - y / 235.0))))
                comp = Image.alpha_composite(canvas, vig)
                draw = ImageDraw.Draw(comp, "RGBA")
                split_idx = max(1, len(hl_words) - (2 if len(hl_words) >= 4 else 1))
                part1 = " ".join(hl_words[:split_idx])
                part2 = " ".join(hl_words[split_idx:])
                f_sz = 104
                font_t = _load_display_font(f_sz)
                while f_sz > 52:
                    font_t = _load_display_font(f_sz)
                    tw_all = draw.textbbox((0, 0), f"{part1} {part2}".strip(), font=font_t)[2]
                    if tw_all <= W - 76:
                        break
                    f_sz -= 4
                w1 = draw.textbbox((0, 0), part1, font=font_t)[2]
                gap = 22 if part2 else 0
                w2 = draw.textbbox((0, 0), part2, font=font_t)[2] if part2 else 0
                x0 = (W - (w1 + gap + w2)) // 2
                draw.text((x0, 24), part1, font=font_t, fill=(255, 255, 255, 255), stroke_width=8, stroke_fill=(6, 8, 14, 255))
                if part2:
                    draw.text((x0 + w1 + gap, 24), part2, font=font_t, fill=(250, 204, 21, 255), stroke_width=8, stroke_fill=(6, 8, 14, 255))
                if ai_bg_path.is_file() and ai_bg_path != pre_ai_bg:
                    ai_bg_path.unlink(missing_ok=True)
                comp.convert("RGB").save(out_png)
                return

            # Variant 3: Split Warm-Orange vs Cool-Blue Lightning 2D Comic
            left_src = bg_photo_jpg if (bg_photo_jpg and bg_photo_jpg.is_file()) else ai_bg_path
            right_src = extra_photo_jpg if (extra_photo_jpg and extra_photo_jpg.is_file()) else left_src
            canvas = Image.new("RGBA", (W, H), (10, 12, 20, 255))

            def _prep_comic_half(src_p: Path | None, tint_rgb: tuple[int, int, int]) -> Image.Image:
                half = _load_comic_frame(src_p, W // 2 + 60, H)
                tint_layer = Image.new("RGBA", half.size, (*tint_rgb, 68))
                return Image.alpha_composite(half.convert("RGBA"), tint_layer)

            left_half = _prep_comic_half(left_src if (left_src and left_src.is_file()) else None, (235, 115, 22))
            right_half = _prep_comic_half(right_src if (right_src and right_src.is_file()) else None, (14, 155, 225))
            canvas.paste(left_half, (0, 0))
            rmask = Image.new("L", right_half.size, 255)
            rmd = ImageDraw.Draw(rmask)
            for mx in range(0, 120):
                rmd.line([(mx, 0), (mx, H)], fill=int(255 * (mx / 120.0)))
            right_half.putalpha(rmask)
            canvas.paste(right_half, (W // 2 - 60, 0), right_half)

            vig = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            vd = ImageDraw.Draw(vig)
            for y in range(0, 210):
                vd.line([(0, y), (W, y)], fill=(4, 6, 12, int(195 * (1.0 - y / 210.0))))
            for y in range(H - 250, H):
                vd.line([(0, y), (W, y)], fill=(4, 6, 12, int(215 * ((y - (H - 250)) / 250.0))))
            comp = Image.alpha_composite(canvas, vig)

            bolt_glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            bgd = ImageDraw.Draw(bolt_glow)
            bolt_pts = [(660, 0), (620, 180), (675, 275), (605, 460), (660, 560), (615, H)]
            bgd.line(bolt_pts, fill=(255, 190, 50, 200), width=18)
            comp = Image.alpha_composite(comp, bolt_glow.filter(ImageFilter.GaussianBlur(radius=14)))
            draw = ImageDraw.Draw(comp, "RGBA")
            draw.line(bolt_pts, fill=(255, 250, 220, 245), width=5)

            top_txt = (sub or stat_badge or "ONE FLAW...").strip()[:22]
            if top_txt:
                f_top = _load_display_font(86)
                while f_top.size > 46 and draw.textbbox((0, 0), top_txt, font=f_top)[2] > 640:
                    f_top = _load_display_font(f_top.size - 4)
                draw.text((48, 38), top_txt, font=f_top, fill=(255, 255, 255, 255), stroke_width=8, stroke_fill=(6, 8, 14, 255))

            bot_txt = " ".join((headline or "SYSTEM BREACHED!").upper().split()[:4])
            bot_lines = textwrap.wrap(bot_txt, width=12)[:2]
            b_sz = 104 if len(bot_lines) == 2 else 118
            f_bot = _load_display_font(b_sz)
            while b_sz > 58 and any(draw.textbbox((0, 0), ln, font=f_bot)[2] > 620 for ln in bot_lines):
                b_sz -= 4
                f_bot = _load_display_font(b_sz)

            y_b = H - 36 - len(bot_lines) * int(b_sz * 1.05)
            for li, ln in enumerate(bot_lines):
                tw = draw.textbbox((0, 0), ln, font=f_bot)[2]
                tx = W - 46 - tw
                col = (255, 215, 0, 255) if li == 0 else (255, 255, 255, 255)
                draw.text((tx, y_b), ln, font=f_bot, fill=col, stroke_width=9, stroke_fill=(6, 8, 14, 255))
                y_b += int(b_sz * 1.05)

            if ai_bg_path.is_file() and ai_bg_path != pre_ai_bg:
                ai_bg_path.unlink(missing_ok=True)
            comp.convert("RGB").save(out_png)
            return

        canvas = Image.new("RGBA", (W, H), (8, 11, 20, 255))
        bg_src = ai_bg_path if has_ai_bg else (extra_photo_jpg if (extra_photo_jpg and extra_photo_jpg.is_file()) else bg_photo_jpg)
        if bg_src and bg_src.is_file():
            try:
                abg = Image.open(bg_src).convert("RGB").resize((W, H), Image.Resampling.LANCZOS)
                if has_ai_bg:
                    abg = ImageEnhance.Sharpness(ImageEnhance.Color(ImageEnhance.Contrast(abg).enhance(1.22)).enhance(1.20)).enhance(1.30)
                    canvas.paste(abg, (0, 0))
                else:
                    abg = ImageEnhance.Brightness(ImageEnhance.Color(abg).enhance(0.50)).enhance(0.32).filter(ImageFilter.GaussianBlur(radius=7))
                    canvas.paste(abg, (0, 0))
                    canvas = Image.alpha_composite(canvas, Image.new("RGBA", (W, H), (6, 9, 18, 140)))
            except Exception:
                pass
        if ai_bg_path.is_file() and ai_bg_path != pre_ai_bg:
            ai_bg_path.unlink(missing_ok=True)

        # Moody directional rim-light behind hero zone
        rim = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(rim).ellipse([520, -50, 1340, 770], fill=(*acc_alt, 145))
        ImageDraw.Draw(rim).ellipse([-80, 250, 560, 780], fill=(*acc_main, 65))
        canvas = Image.alpha_composite(canvas, rim.filter(ImageFilter.GaussianBlur(radius=110)))

        # Face-aware Hero Subject anchored cleanly on RIGHT 58% (variant 1 & fallback when no AI bg)
        if not has_ai_bg and bg_photo_jpg and bg_photo_jpg.is_file():
            try:
                src = Image.open(bg_photo_jpg).convert("RGB")
                target_w, target_h = 740, H
                face_box = self._detect_face_box(src)
                scale = max(target_w / max(1, src.width), target_h / max(1, src.height))
                if face_box and (face_box[2] / max(1, src.width)) > 0.42 and src.width >= target_w:
                    scale = max(scale * 0.92, target_h / max(1, src.height))
                nw, nh = int(src.width * scale), int(src.height * scale)
                src = src.resize((nw, nh), Image.Resampling.LANCZOS)
                if face_box is not None:
                    fx, fy, fw, fh = face_box
                    fcx = int((fx + fw * 0.5) * scale)
                    fcy = int((fy + fh * 0.45) * scale)
                    cx0 = max(0, min(nw - target_w, fcx - int(target_w * 0.56)))
                    cy0 = max(0, min(nh - target_h, fcy - int(target_h * 0.36)))
                else:
                    cx0 = max(0, (nw - target_w) // 2)
                    cy0 = max(0, (nh - target_h) // 4)
                src = src.crop((cx0, cy0, cx0 + target_w, cy0 + target_h))
                src = ImageEnhance.Sharpness(ImageEnhance.Color(ImageEnhance.Contrast(src).enhance(1.26)).enhance(1.20)).enhance(1.45)
                src_rgba = src.convert("RGBA")
                mask = Image.new("L", (target_w, target_h), 255)
                md = ImageDraw.Draw(mask)
                for mx in range(0, 260):
                    md.line([(mx, 0), (mx, target_h)], fill=int(255 * ((mx / 260.0) ** 1.5)))
                src_rgba.putalpha(mask)
                canvas.paste(src_rgba, (W - target_w, 0), src_rgba)
            except Exception:
                pass

        # Clean left contrast gradient so typography pops on mobile screens without hiding hero visual
        vign = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        vd = ImageDraw.Draw(vign)
        grad_w = 680 if variant == 3 else 640
        for x in range(0, grad_w):
            vd.line([(x, 0), (x, H)], fill=(5, 8, 16, int(242 * (1.0 - (x / grad_w) ** 1.5))))
        if variant == 3:
            for y in range(H - 260, H):
                vd.line([(0, y), (W, y)], fill=(5, 8, 16, int(190 * ((y - (H - 260)) / 260.0))))
        comp = Image.alpha_composite(canvas, vign)

        # Variant 2 diagonal energy slash separator
        draw = ImageDraw.Draw(comp, "RGBA")
        if variant == 2:
            draw.polygon([(590, 0), (618, 0), (508, H), (480, H)], fill=(*acc_main, 220))
            draw.polygon([(616, 0), (624, 0), (514, H), (506, H)], fill=(255, 255, 255, 190))

        # Left-Zone High-CTR Typography (Clean 2 elements max; Variant 3 has ZERO badge)
        pill_txt = "" if variant == 3 else (sub or "").upper().strip()[:16]
        if pill_txt:
            f_pill = _load_font(26, bold=True)
            pb = draw.textbbox((0, 0), pill_txt, font=f_pill)
            pw = (pb[2] - pb[0]) + 40
            draw.rounded_rectangle([60, 76, 60 + pw, 124], radius=10, fill=(*acc_alt, 250))
            draw.text((80, 86), pill_txt, font=f_pill, fill=(255, 255, 255, 255))

        clean_hl = " ".join((headline or "IT LEAKED").upper().split()[:3])
        lines = textwrap.wrap(clean_hl, width=8)[:2]
        f_sz = 172 if len(lines) == 1 else 150
        f_big = _load_display_font(f_sz)
        while f_sz > 84 and any(draw.textbbox((0, 0), ln, font=f_big)[2] > 600 for ln in lines):
            f_sz -= 6
            f_big = _load_display_font(f_sz)

        txt_shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        tsd = ImageDraw.Draw(txt_shadow, "RGBA")
        y_start = 176 if pill_txt else 160
        y_t = y_start
        for ln in lines:
            tsd.text((64, y_t + 10), ln, font=f_big, fill=(0, 0, 0, 245))
            y_t += int(f_sz * 1.06)
        txt_shadow = txt_shadow.filter(ImageFilter.GaussianBlur(radius=14))
        comp = Image.alpha_composite(comp, txt_shadow)
        draw = ImageDraw.Draw(comp, "RGBA")

        y_t = y_start
        for li, ln in enumerate(lines):
            col = (*acc_main, 255) if li == len(lines) - 1 else (255, 255, 255, 255)
            draw.text((60, y_t), ln, font=f_big, fill=col, stroke_width=6, stroke_fill=(8, 10, 18, 255))
            y_t += int(f_sz * 1.06)

        # Subtle focus ring on hero zone in Variant 1 to draw mobile eye immediately
        if variant == 1:
            draw.ellipse([900, 160, 1070, 330], outline=(*acc_alt, 195), width=5)

        comp.convert("RGB").save(out_png)

    def _write_srt(self, subs: list[dict[str, Any]], out_srt: Path, fallback_text: str, total_dur: float) -> None:
        def fmt_ts(sec: float) -> str:
            ms = int(round(max(0.0, sec) * 1000))
            h, ms = divmod(ms, 3600_000)
            m, ms = divmod(ms, 60_000)
            s, ms = divmod(ms, 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

        chunks: list[tuple[float, float, str]] = []
        word_items = [
            {"start": round(float(it["start"]), 3), "end": round(float(it["end"]), 3), "word": str(it["text"]).strip()}
            for it in (subs or [])
            if it.get("kind") == "word" and str(it.get("text") or "").strip()
        ]
        words_json = out_srt.with_suffix(".words.json")
        if word_items:
            words_json.write_text(json.dumps(word_items), encoding="utf-8")
            for wi in range(0, len(word_items), 6):
                grp = word_items[wi : wi + 6]
                chunks.append((grp[0]["start"], max(grp[0]["start"] + 0.65, grp[-1]["end"]), " ".join(w["word"] for w in grp)))
        elif subs:
            words_json.unlink(missing_ok=True)
            for item in subs:
                txt = str(item.get("text") or "").strip()
                if not txt:
                    continue
                words = txt.split()
                st = float(item.get("start") or 0.0)
                en = max(st + 0.5, float(item.get("end") or (st + 1.0)))
                groups = [" ".join(words[i : i + 5]) for i in range(0, len(words), 5)] or [txt]
                total_chars = max(1, sum(len(g) for g in groups))
                cur = st
                for g in groups:
                    share = (en - st) * (len(g) / total_chars)
                    nxt = min(en, cur + max(0.42, share))
                    chunks.append((cur, max(cur + 0.42, nxt), g))
                    cur = nxt
        else:
            words_json.unlink(missing_ok=True)
            words = fallback_text.split()
            groups = [" ".join(words[i : i + 5]) for i in range(0, len(words), 5)] or [fallback_text]
            step = total_dur / max(1, len(groups))
            for idx, g in enumerate(groups):
                chunks.append((idx * step, (idx + 1) * step, g))

        lines = []
        for idx, (st, en, txt) in enumerate(chunks, 1):
            clean = txt.replace("\n", " ").strip().upper()
            wrapped_lines = textwrap.wrap(clean, width=38)[:2]
            # Balance lines so a single orphan word doesn't sit alone on line 2
            if len(wrapped_lines) == 2 and len(wrapped_lines[1].split()) == 1 and len(wrapped_lines[0].split()) >= 4:
                w0 = wrapped_lines[0].split()
                wrapped_lines = [" ".join(w0[:-1]), f"{w0[-1]} {wrapped_lines[1]}"]
            lines.append(f"{idx}\n{fmt_ts(st)} --> {fmt_ts(en)}\n" + "\n".join(wrapped_lines) + "\n")
        out_srt.write_text("\n".join(lines), encoding="utf-8")

    def _render_scene_mp4(
        self,
        *,
        idx: int,
        audio_mp3: Path,
        ambient_bed: Path,
        whoosh_sfx: Path,
        duration: float,
        pexels_mp4: Path | None,
        photo_jpg: Path | None,
        visual_base_png: Path,
        visual_anim_png: Path,
        srt_path: Path,
        out_mp4: Path,
        enhance_4k: bool = True,
        output_resolution: str = "1440p",
        burn_subtitles: bool = True,
        base_size: tuple[int, int] = (1280, 720),
        photo_b_jpg: Path | None = None,
        motion_mp4: Path | None = None,
        is_chapter_start: bool = True,
        pure_story_visuals: bool = False,
        caption_lang: str = "en",
        suspense_style: bool = False,
        camera_motion: str = "slow_push_in",
        hud_png: Path | None = None,
    ) -> None:
        dur = max(2.0, duration)
        bw, bh = int(base_size[0]) & ~1, int(base_size[1]) & ~1
        srt_esc = str(srt_path).replace("\\", "/").replace(":", "\\:")
        res_map = {"1080p": (1920, 1080), "1440p": (2560, 1440), "4k": (3840, 2160)}
        out_w, out_h = res_map.get((output_resolution or "1440p").lower(), (2560, 1440)) if enhance_4k else (bw, bh)
        bar_top = 40
        bar_bot = 58
        scrim_h = 104
        cap_font_name = pick_caption_font_for_lang(caption_lang)
        sub_color = "&H0000D7FF" if suspense_style else "&H00F8FAFC"
        sub_style = (
            f"FontName={cap_font_name},FontSize={20 if suspense_style else 18},Bold=1,"
            f"PrimaryColour={sub_color},OutlineColour=&H00050810,BackColour=&H96000000,"
            "BorderStyle=1,Outline=2.8,Shadow=1.6,MarginV=30"
        )

        def _zoom_filter(frames: int, zoom_in: bool) -> str:
            if suspense_style:
                cm = (camera_motion or "slow_push_in").strip().lower()
                total_f = max(24, frames)
                if cm == "tension_shake":
                    z_expr = "min(1.06+0.0020*on,1.24)"
                    x_expr = "iw/2-(iw/zoom/2)+8*sin(on*1.7)"
                    y_expr = "ih/2-(ih/zoom/2)+5*cos(on*2.1)"
                elif cm == "wide_pan":
                    z_expr = "1.14"
                    x_expr = f"(iw-iw/zoom)*min(1,on/{total_f})"
                    y_expr = "ih/2-(ih/zoom/2)+3*sin(on*0.25)"
                elif cm == "dramatic_pull_out":
                    z_expr = "if(eq(on,1),1.24,max(1.02,zoom-0.0022))"
                    x_expr = "iw/2-(iw/zoom/2)"
                    y_expr = "ih/2-(ih/zoom/2)"
                else:
                    z_expr = "min(zoom+0.0026,1.26)" if zoom_in else "if(eq(on,1),1.24,max(1.01,zoom-0.0020))"
                    x_expr = "iw/2-(iw/zoom/2)+2*sin(on*0.18)"
                    y_expr = "ih/2-(ih/zoom/2)"
                return (
                    f"scale={bw + 220}:{bh + 180}:force_original_aspect_ratio=increase,crop={bw + 220}:{bh + 180},"
                    f"zoompan=z='{z_expr}':d={total_f}:x='{x_expr}':y='{y_expr}':s={bw}x{bh}:fps=24"
                )
            z = "min(zoom+0.0022,1.22)" if zoom_in else "if(eq(on,1),1.20,max(1.001,zoom-0.0018))"
            return (
                f"scale={bw + 160}:{bh + 160}:force_original_aspect_ratio=increase,crop={bw + 160}:{bh + 160},"
                f"zoompan=z='{z}':d={max(24, frames)}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={bw}x{bh}:fps=24"
            )

        has_broll = bool((pexels_mp4 and pexels_mp4.is_file()) or (photo_jpg and photo_jpg.is_file()))
        trans = ("wiperight", "wipeup", "slideright", "fadeblack")[idx % 4]
        cut_trans = ("fadeblack", "slideright", "wipeleft", "zoomin")[idx % 4]

        # Audio mix: broadcast vocal warmth EQ + chapter-aware SFX impact + smooth sidechain ducking
        sfx_vol = "0.56" if is_chapter_start else "0.26"
        if has_broll and dur >= 8.5:
            cut1_ms = max(120, int((dur * (0.24 if idx == 0 else 0.34) - 0.16) * 1000))
            cut2_ms = max(240, int((dur * 0.68 - 0.16) * 1000))
            sfx_chain = (
                f"[3:a]volume={sfx_vol},asplit=3[s1][s2][s3];"
                f"[s2]adelay={cut1_ms}|{cut1_ms}[s2d];"
                f"[s3]adelay={cut2_ms}|{cut2_ms}[s3d];"
                "[s1][s2d][s3d]amix=inputs=3:normalize=0[sfx];"
            )
        else:
            sfx_chain = f"[3:a]volume={sfx_vol}[sfx];"

        audio_filter = (
            "[1:a]highpass=f=85,equalizer=f=180:t=q:w=1.2:g=2.5,equalizer=f=3200:t=q:w=1.5:g=1.8,volume=1.05,asplit=2[vo_sc][vo_mix];"
            "[2:a]volume=0.26[bgm_raw];"
            "[bgm_raw][vo_sc]sidechaincompress=threshold=0.04:ratio=3.0:attack=30:release=280[bgm];"
            f"{sfx_chain}"
            "[vo_mix][bgm][sfx]amix=inputs=3:duration=first:dropout_transition=2:normalize=0,"
            "acompressor=threshold=0.125:ratio=2.2:makeup=1.25,alimiter=limit=0.95:level=0[aout]"
        )

        # Auto 4K/1440p Polish Filter: run per-pixel color/sharpness/vignette/subtitles at 720p first (~5x faster on CPU), then Lanczos upscale at the end
        scale_out = f"scale={out_w}:{out_h}:flags=lanczos," if (out_w != bw or out_h != bh) else ""
        polish_720 = (
            "unsharp=3:3:0.55:3:3:0.0,"
            "eq=contrast=1.10:saturation=0.94:brightness=-0.02,"
            if enhance_4k
            else "eq=contrast=1.10:saturation=0.84:brightness=-0.03,"
        )
        ass_sub_filter = f"subtitles='{srt_esc}':force_style='{sub_style}',"
        temp_ass: Path | None = None
        if burn_subtitles:
            try:
                from app.main import make_karaoke_ass

                words_json = srt_path.with_suffix(".words.json")
                word_list = json.loads(words_json.read_text(encoding="utf-8")) if words_json.is_file() else []
                ass_segs = self._parse_srt_segments(srt_path)
                if ass_segs or word_list:
                    temp_ass = out_mp4.with_suffix(".doc.ass")
                    ok_ass = make_karaoke_ass(
                        {"language": caption_lang or "en", "segments": ass_segs, "words": []},
                        0.0,
                        dur + 0.5,
                        temp_ass,
                        caption_font=cap_font_name,
                        caption_style="Viral Shorts" if suspense_style else "Minimal Style",
                        caption_color="#FACC15" if suspense_style else "#F8FAFC",
                        caption_animation="pop" if suspense_style else "none",
                        hook_title=None,
                        caption_position="bottom",
                        watermark_text="",
                        caption_size="medium" if suspense_style else "small",
                        caption_uppercase=False,
                        play_res=(bw, bh),
                        caption_italic=False,
                        caption_y_pct=88.5 if suspense_style else 89.5,
                        caption_scale=0.70 if suspense_style else 0.56,
                        caption_pill=True,
                        max_words_per_group=5 if suspense_style else 6,
                        colorful_music=False,
                    )
                    if ok_ass and temp_ass.is_file():
                        ass_esc = str(temp_ass.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
                        ass_sub_filter = f"ass=filename='{ass_esc}',"
            except Exception:
                temp_ass = None

        sub_layer = (
            f"{ass_sub_filter}"
            if burn_subtitles
            else ""
        )
        grain_fx = "noise=alls=4:allf=t," if suspense_style else ""
        grade_fx = (
            "colorbalance=rs=-0.06:gs=-0.01:bs=0.09:rm=0.03:gm=-0.01:bm=-0.04:rh=0.08:gh=0.02:bh=-0.06,"
            if suspense_style
            else "colorbalance=rs=-0.04:gs=-0.01:bs=0.06:rm=0.02:gm=-0.01:bm=-0.03:rh=0.05:gh=0.01:bh=-0.04,"
        )
        fx_base_grade = (
            f"{polish_720}"
            f"{grain_fx}"
            f"{grade_fx}"
            "vignette=PI/4"
        )
        hud_ass_filter = ""
        if hud_png and hud_png.is_file():
            hud_ass_file = hud_png.with_suffix(".hud.ass")
            if hud_ass_file.is_file():
                hass_esc = str(hud_ass_file.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
                hud_ass_filter = f"ass=filename='{hass_esc}',"
        fx_finish = (
            f"{fx_base_grade},"
            f"{sub_layer}"
            f"{scale_out}"
            "setsar=1,format=yuv420p"
        )
        fx_post_hud = (
            f"{hud_ass_filter}"
            f"{sub_layer}"
            f"{scale_out}"
            "setsar=1,format=yuv420p"
        )
        v_crf = "20" if enhance_4k else "22"
        v_preset = "superfast" if out_w >= 2560 else "veryfast"
        a_br = "224k" if enhance_4k else "192k"

        has_motion = (not pure_story_visuals) and bool(motion_mp4 and motion_mp4.is_file())
        has_second_photo = bool(photo_b_jpg and photo_b_jpg.is_file())

        if has_broll and pure_story_visuals and dur >= 2.0:
            # Pure AniMoney / Kaagaz+ Story mode: smooth full-screen cuts between Illustration A & B with HUD & captions
            cut_xf = 0.35
            if has_second_photo and dur >= 10.0:
                dur_a = round(dur * 0.50 + cut_xf, 2)
                dur_b = round(max(2.5, dur - (dur * 0.50) + cut_xf), 2)
                frames_a = int(dur_a * 24) + 6
                off1 = round(dur_a - cut_xf, 2)
                if pexels_mp4 and pexels_mp4.is_file():
                    broll_in = ["-stream_loop", "-1", "-t", f"{dur_a + 1.0:.2f}", "-i", str(pexels_mp4)]
                    src_a = f"[0:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                else:
                    broll_in = ["-loop", "1", "-framerate", "24", "-t", f"{dur_a + 1.0:.2f}", "-i", str(photo_jpg)]
                    src_a = f"[0:v]{_zoom_filter(frames_a, zoom_in=(idx % 2 == 0))},format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                extra_in = ["-loop", "1", "-framerate", "24", "-t", f"{dur_b + 0.5:.2f}", "-i", str(photo_b_jpg)]
                src_b = f"[4:v]scale={bw + 180}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh}:x='min(160,t*14)':y='(ih-{bh})/2',fps=24,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_b:.2f},setpts=PTS-STARTPTS[vb];"
                if hud_png and hud_png.is_file():
                    extra_in += ["-i", str(hud_png)]
                    fc = (
                        f"{src_a}{src_b}"
                        f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f},{fx_base_grade}[vbase];"
                        f"[vbase][5:v]overlay=0:0,{fx_post_hud}[v];"
                        f"{audio_filter}"
                    )
                else:
                    fc = (
                        f"{src_a}{src_b}"
                        f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f},{fx_finish}[v];"
                        f"{audio_filter}"
                    )
            else:
                frames_a = int(dur * 24) + 6
                if pexels_mp4 and pexels_mp4.is_file():
                    broll_in = ["-stream_loop", "-1", "-t", f"{dur + 1.0:.2f}", "-i", str(pexels_mp4)]
                    src_a = f"[0:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur:.2f},setpts=PTS-STARTPTS"
                else:
                    broll_in = ["-loop", "1", "-framerate", "24", "-t", f"{dur + 1.0:.2f}", "-i", str(photo_jpg)]
                    src_a = f"[0:v]{_zoom_filter(frames_a, zoom_in=(idx % 2 == 0))},format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur:.2f},setpts=PTS-STARTPTS"
                if hud_png and hud_png.is_file():
                    extra_in = ["-i", str(hud_png)]
                    fc = f"{src_a},{fx_base_grade}[vbase];[vbase][4:v]overlay=0:0,{fx_post_hud}[v];{audio_filter}"
                else:
                    extra_in = []
                    fc = f"{src_a},{fx_finish}[v];{audio_filter}"
            cmd = (
                ["ffmpeg", "-y"]
                + broll_in
                + ["-i", str(audio_mp3), "-stream_loop", "-1", "-i", str(ambient_bed), "-i", str(whoosh_sfx)]
                + extra_in
                + [
                    "-filter_complex", fc, "-map", "[v]", "-map", "[aout]", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", v_preset, "-crf", v_crf, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", a_br, "-ar", "48000", "-ac", "2", "-movflags", "+faststart", "-shortest",
                    str(out_mp4),
                ]
            )
        elif has_broll and dur >= 8.5:
            # Fast 3-to-4-shot Fern/MagnatesMedia pacing (~3-4.5s per cut!)
            cut_xf = 0.26
            use_4_cuts = bool(has_motion and has_second_photo and dur >= 11.5)
            if use_4_cuts:
                dur_a = round(dur * 0.27 + cut_xf, 2)
                dur_b = round(dur * 0.30 + cut_xf, 2)
                dur_c = round(dur * 0.23 + cut_xf, 2)
                dur_d = round(max(2.0, dur - (dur * 0.80) + cut_xf), 2)
            else:
                dur_a = round(dur * 0.36 + cut_xf, 2)
                dur_b = round(dur * 0.34 + cut_xf, 2)
                dur_c = round(max(2.2, dur - (dur * 0.70) + cut_xf), 2)
                dur_d = 0.0
            frames_a = int(dur_a * 24) + 6
            xf_dur = round(min(1.2, max(0.45, dur_b * 0.30)), 2)

            if pexels_mp4 and pexels_mp4.is_file():
                broll_in = ["-stream_loop", "-1", "-t", f"{max(dur_a, dur_c) + 1.2:.2f}", "-i", str(pexels_mp4)]
                broll_a = f"scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,eq=contrast=1.10:saturation=0.88:brightness=-0.03,unsharp=5:5:0.45:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"
                broll_c_self = f"scale={bw + 200}:{bh + 140}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,eq=contrast=1.16:saturation=0.80:brightness=-0.05,unsharp=5:5:0.55:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"
            else:
                broll_in = ["-loop", "1", "-framerate", "24", "-t", f"{max(dur_a, dur_c) + 1.2:.2f}", "-i", str(photo_jpg)]
                broll_a = f"{_zoom_filter(frames_a, zoom_in=(idx % 4 < 2))},eq=contrast=1.10:saturation=0.92:brightness=-0.03,unsharp=5:5:0.45:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"
                broll_c_self = f"scale={bw + 180}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh}:x='min(160,t*14)':y='(ih-{bh})/2',fps=24,eq=contrast=1.14:saturation=0.84:brightness=-0.05,unsharp=5:5:0.55:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"

            off1 = round(dur_a - cut_xf, 2)
            off2 = round(off1 + dur_b - cut_xf, 2)
            if use_4_cuts:
                off3 = round(off2 + dur_c - cut_xf, 2)
                extra_in = [
                    "-stream_loop", "-1", "-t", f"{dur_b:.2f}", "-i", str(motion_mp4),
                    "-loop", "1", "-framerate", "24", "-t", f"{dur_c + 0.5:.2f}", "-i", str(photo_b_jpg),
                    "-loop", "1", "-framerate", "24", "-t", f"{dur_d + 0.5:.2f}", "-i", str(visual_anim_png),
                ]
                frames_d = int(dur_d * 24) + 6
                fc = (
                    f"[0:v]{broll_a},trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                    f"[4:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_b:.2f},setpts=PTS-STARTPTS[vb];"
                    f"[5:v]scale={bw + 180}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh}:x='min(160,t*16)':y='(ih-{bh})/2',fps=24,eq=contrast=1.12:saturation=0.90:brightness=-0.04,unsharp=5:5:0.50:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_c:.2f},setpts=PTS-STARTPTS[vc];"
                    f"[6:v]{_zoom_filter(frames_d, zoom_in=True)},format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_d:.2f},setpts=PTS-STARTPTS[vd];"
                    f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f}[vab];"
                    f"[vab][vc]xfade=transition=fadeblack:duration={cut_xf:.2f}:offset={off2:.2f}[vabc];"
                    f"[vabc][vd]xfade=transition=slideright:duration={cut_xf:.2f}:offset={off3:.2f},{fx_finish}[v];"
                    f"{audio_filter}"
                )
            elif has_motion:
                extra_in = ["-stream_loop", "-1", "-t", f"{dur_b:.2f}", "-i", str(motion_mp4)]
                if has_second_photo:
                    extra_in += ["-loop", "1", "-framerate", "24", "-t", f"{dur_c + 0.5:.2f}", "-i", str(photo_b_jpg)]
                    c_src = f"[5:v]scale={bw + 180}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh}:x='min(160,t*14)':y='(ih-{bh})/2',fps=24,eq=contrast=1.12:saturation=0.88:brightness=-0.04,unsharp=5:5:0.50:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_c:.2f},setpts=PTS-STARTPTS[vc];"
                    a_src = f"[0:v]{broll_a},trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                else:
                    a_src = f"[0:v]split=2[b0][b1];[b0]{broll_a},trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                    c_src = f"[b1]{broll_c_self},trim=duration={dur_c:.2f},setpts=PTS-STARTPTS[vc];"
                fc = (
                    f"{a_src}"
                    f"[4:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_b:.2f},setpts=PTS-STARTPTS[vb];"
                    f"{c_src}"
                    f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f}[vab];"
                    f"[vab][vc]xfade=transition=fadeblack:duration={cut_xf:.2f}:offset={off2:.2f},{fx_finish}[v];"
                    f"{audio_filter}"
                )
            else:
                extra_in = [
                    "-loop", "1", "-framerate", "24", "-t", f"{dur_b:.2f}", "-i", str(visual_base_png),
                    "-loop", "1", "-framerate", "24", "-t", f"{dur_b:.2f}", "-i", str(visual_anim_png),
                ]
                if has_second_photo:
                    extra_in += ["-loop", "1", "-framerate", "24", "-t", f"{dur_c + 0.5:.2f}", "-i", str(photo_b_jpg)]
                    a_src = f"[0:v]{broll_a},trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                    c_src = f"[6:v]scale={bw + 180}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh}:x='min(160,t*14)':y='(ih-{bh})/2',fps=24,eq=contrast=1.12:saturation=0.88:brightness=-0.04,unsharp=5:5:0.50:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB,trim=duration={dur_c:.2f},setpts=PTS-STARTPTS[vc];"
                else:
                    a_src = f"[0:v]split=2[b0][b1];[b0]{broll_a},trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                    c_src = f"[b1]{broll_c_self},trim=duration={dur_c:.2f},setpts=PTS-STARTPTS[vc];"
                fc = (
                    f"{a_src}"
                    f"[4:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB[v_b];"
                    f"[5:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB[v_f];"
                    f"[v_b][v_f]xfade=transition={trans}:duration={xf_dur:.2f}:offset=0.25,trim=duration={dur_b:.2f},setpts=PTS-STARTPTS,settb=AVTB[vb];"
                    f"{c_src}"
                    f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f}[vab];"
                    f"[vab][vc]xfade=transition=fadeblack:duration={cut_xf:.2f}:offset={off2:.2f},{fx_finish}[v];"
                    f"{audio_filter}"
                )
            cmd = (
                ["ffmpeg", "-y"]
                + broll_in
                + ["-i", str(audio_mp3), "-stream_loop", "-1", "-i", str(ambient_bed), "-i", str(whoosh_sfx)]
                + extra_in
                + [
                    "-filter_complex", fc, "-map", "[v]", "-map", "[aout]", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", v_preset, "-crf", v_crf, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", a_br, "-ar", "48000", "-ac", "2", "-movflags", "+faststart", "-shortest",
                    str(out_mp4),
                ]
            )
        else:
            xf_dur = round(min(1.4, max(0.5, dur * 0.35)), 2)
            fc = (
                f"[0:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB[v_b];"
                f"[4:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps=24,format=yuv420p,setsar=1,settb=AVTB[v_f];"
                f"[v_b][v_f]xfade=transition={trans}:duration={xf_dur:.2f}:offset=0.25,trim=duration={dur:.2f},setpts=PTS-STARTPTS,{fx_finish}[v];"
                f"{audio_filter}"
            )
            cmd = [
                "ffmpeg", "-y", "-loop", "1", "-framerate", "24", "-t", f"{dur:.2f}", "-i", str(visual_base_png),
                "-i", str(audio_mp3), "-stream_loop", "-1", "-i", str(ambient_bed), "-i", str(whoosh_sfx),
                "-loop", "1", "-framerate", "24", "-t", f"{dur:.2f}", "-i", str(visual_anim_png),
                "-filter_complex", fc, "-map", "[v]", "-map", "[aout]", "-t", f"{dur:.2f}",
                "-c:v", "libx264", "-preset", v_preset, "-crf", v_crf, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", a_br, "-ar", "48000", "-ac", "2", "-movflags", "+faststart", "-shortest",
                str(out_mp4),
            ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=480)
        finally:
            if temp_ass is not None:
                temp_ass.unlink(missing_ok=True)

    @staticmethod
    def _parse_srt_segments(srt_path: Path, offset_sec: float = 0.0) -> list[dict[str, Any]]:
        """Parse an SRT subtitle file into time-shifted segment dicts."""
        if not srt_path.is_file():
            return []
        raw = srt_path.read_text(encoding="utf-8", errors="ignore")

        def _ts(val: str) -> float:
            hh, mm, rest = val.strip().split(":")
            ss, ms = rest.replace(".", ",").split(",")
            return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000.0

        segs: list[dict[str, Any]] = []
        for blk in re.split(r"\r?\n\r?\n+", raw.strip()):
            lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
            if len(lines) < 3 or "-->" not in lines[1]:
                continue
            try:
                s0, s1 = lines[1].split("-->", 1)
                st = round(_ts(s0) + offset_sec, 3)
                en = round(_ts(s1) + offset_sec, 3)
            except Exception:
                continue
            txt = re.sub(r"\s+", " ", " ".join(lines[2:])).strip()
            if txt and en > st:
                segs.append({"start": st, "end": en, "text": txt})
        return segs

    @staticmethod
    def _build_teaser_overlay_png(
        out_png: Path,
        width: int,
        height: int,
        title: str,
        badge_label: str,
        handle_slug: str,
        accent: tuple[int, int, int] = (56, 189, 248),
    ) -> tuple[Path, tuple[int, int, int, int]]:
        """Build 92%x70% pure-black rounded-cinema mask + top badge/title + bottom credit overlay."""
        badge_txt = re.sub(r"[^\x20-\x7e]+", "", (badge_label or "TECH INVESTIGATION")).strip().upper()[:26] or "INVESTIGATION"
        clean_title = re.sub(r"\s+", " ", (title or "TECH MYSTERY").strip())
        clean_title = re.sub(r"[^\x20-\x7e]+", "", clean_title).strip() or "TECH MYSTERY"

        card_w = round(width * 0.92 / 2) * 2
        card_h = round(height * 0.70 / 2) * 2
        x0 = (width - card_w) // 2
        y0 = round(height * 0.145) & ~1
        rad = round(38 * (width / 720.0))

        # Pure pitch-black outer matte with rounded transparent portrait window
        ov = Image.new("RGBA", (width, height), (0, 0, 0, 255))
        hole = Image.new("L", (width, height), 255)
        ImageDraw.Draw(hole).rounded_rectangle([x0, y0, x0 + card_w, y0 + card_h], radius=rad, fill=0)
        ov.putalpha(hole)

        # Subtle bottom readability gradient strictly inside the lower 26% of the rounded window
        grad = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(grad, "RGBA")
        g_start = y0 + round(card_h * 0.72)
        g_end = y0 + card_h
        for gy in range(g_start, g_end):
            alpha = int(155 * ((gy - g_start) / max(1, g_end - g_start)) ** 1.3)
            gdraw.line([(x0, gy), (x0 + card_w, gy)], fill=(0, 0, 0, alpha))
        card_mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(card_mask).rounded_rectangle([x0, y0, x0 + card_w, y0 + card_h], radius=rad, fill=255)
        grad.putalpha(Image.composite(grad.split()[3], Image.new("L", (width, height), 0), card_mask))
        ov = Image.alpha_composite(grad, ov)

        draw = ImageDraw.Draw(ov, "RGBA")
        draw.rounded_rectangle(
            [x0, y0, x0 + card_w, y0 + card_h],
            radius=rad,
            outline=(255, 255, 255, 32),
            width=max(2, round(2 * (width / 720.0))),
        )

        f_badge = _load_font(max(22, round(width * 0.023)), bold=True)
        f_title = _load_font(max(28, round(width * 0.032)), bold=True)
        f_cred = _load_font(max(22, round(width * 0.023)), bold=True)

        # Top badge + crisp title strictly inside top black band (0 .. y0)
        top_y = round(height * 0.026)
        tb = draw.textbbox((0, 0), badge_txt, font=f_badge)
        pw = (tb[2] - tb[0]) + 46
        px0 = (width - pw) // 2
        draw.rounded_rectangle([px0, top_y, px0 + pw, top_y + 44], radius=22, fill=(10, 14, 26, 235), outline=(*accent, 220), width=2)
        draw.text((px0 + 23, top_y + 9), badge_txt, font=f_badge, fill=(*accent, 255))

        ty = top_y + 56
        for line in textwrap.wrap(clean_title.upper(), width=34)[:2]:
            lb = draw.textbbox((0, 0), line, font=f_title)
            lx = (width - (lb[2] - lb[0])) // 2
            draw.text((lx, ty), line, font=f_title, fill=(248, 250, 252, 250))
            ty += 42
        bar_w = round(width * 0.20)
        draw.rounded_rectangle([(width - bar_w) // 2, ty + 6, (width + bar_w) // 2, ty + 11], radius=3, fill=(*accent, 235))

        # Bottom credit pill cleanly centered inside bottom black band (y0+card_h .. height)
        cred = f"@{handle_slug}  |  Full Episode"
        cb = draw.textbbox((0, 0), cred, font=f_cred)
        cw = (cb[2] - cb[0]) + 56
        cx0 = (width - cw) // 2
        cy = y0 + card_h + round((height - (y0 + card_h)) * 0.16)
        draw.rounded_rectangle([cx0, cy, cx0 + cw, cy + 48], radius=24, fill=(10, 14, 26, 235), outline=(*accent, 150), width=2)
        draw.text((cx0 + 28, cy + 11), cred, font=f_cred, fill=(241, 245, 249, 245))

        ov.save(out_png)
        return out_png, (x0, y0, card_w, card_h)

    @staticmethod
    def _build_teaser_outro_cta_png(
        out_png: Path,
        width: int,
        height: int,
        handle_slug: str,
        accent: tuple[int, int, int] = (56, 189, 248),
    ) -> Path:
        """Build final-2s cliffhanger CTA banner pointing viewers to the full episode in comments/channel."""
        ov = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(ov, "RGBA")
        f_cta = _load_font(max(24, round(width * 0.025)), bold=True)
        txt = f"FULL STORY IN COMMENTS  |  @{handle_slug}"
        tb = draw.textbbox((0, 0), txt, font=f_cta)
        bw = (tb[2] - tb[0]) + 64
        bh = 56
        bx0 = (width - bw) // 2
        by0 = round(height * 0.785)
        draw.rounded_rectangle([bx0, by0, bx0 + bw, by0 + bh], radius=28, fill=(10, 14, 26, 245), outline=(*accent, 245), width=3)
        draw.text((bx0 + 32, by0 + 13), txt, font=f_cta, fill=(255, 255, 255, 255))
        ov.save(out_png)
        return out_png

    def _create_teaser_shorts(
        self,
        run_dir: Path,
        long_mp4: Path,
        duration: float,
        brand_name: str,
        video_title: str,
        chapters: list[dict[str, Any]] | None = None,
    ) -> str:
        """Cut 2 Music-Short-style 9:16 teaser Shorts aligned to beat boundaries with colorful captions below."""
        teaser_job_id = f"lf{uuid.uuid4().hex[:30]}"
        clips_dir = self.jobs_dir / teaser_job_id / "clips_with_captions"
        clips_dir.mkdir(parents=True, exist_ok=True)
        work_dir = run_dir / f"_teaser_tmp_{teaser_job_id[-8:]}"
        work_dir.mkdir(parents=True, exist_ok=True)

        # Map exact per-beat asset spans when beat files exist so teasers have ZERO baked-in center subtitles
        beat_spans: list[dict[str, Any]] = []
        cur_t = 0.0
        bi = 0
        while (run_dir / f"beat_{bi:02d}.mp3").is_file():
            aud_p = run_dir / f"beat_{bi:02d}.mp3"
            bdur = _ffprobe_duration(aud_p)
            ch_lbl = (chapters[bi].get("label") if chapters and bi < len(chapters) and isinstance(chapters[bi], dict) else "") or f"Chapter {bi + 1}"
            beat_spans.append({
                "idx": bi,
                "start": cur_t,
                "end": cur_t + bdur,
                "dur": bdur,
                "label": str(ch_lbl),
                "aud": aud_p,
                "srt": run_dir / f"beat_{bi:02d}.srt",
                "vbase": run_dir / f"vbase_{bi:02d}.png",
                "vanim": run_dir / f"vanim_{bi:02d}.png",
                "px": run_dir / f"px_{bi:02d}.mp4",
                "photo": run_dir / f"photo_{bi:02d}.jpg",
            })
            cur_t += bdur
            bi += 1

        # Helper: snap end cleanly to a completed spoken sentence inside [min_d, max_d] (never chop mid-word!)
        def _snap_teaser_end(start_t: float, raw_end: float, min_d: float = 24.0, max_d: float = 55.5) -> float:
            if not beat_spans:
                return round(min(start_t + max_d, max(start_t + min_d, raw_end)), 2)
            sent_ends: list[tuple[float, bool]] = []
            for b in beat_spans:
                if b["end"] <= start_t + min_d * 0.8 or b["start"] >= start_t + max_d:
                    continue
                for seg in self._parse_srt_segments(b["srt"], offset_sec=b["start"]):
                    d_from_s = seg["end"] - start_t
                    if min_d <= d_from_s <= max_d:
                        is_full = bool(re.search(r"[.?!…\"']\s*$", seg["text"].strip()))
                        sent_ends.append((seg["end"], is_full))
                d_beat = b["end"] - start_t
                if min_d <= d_beat <= max_d:
                    sent_ends.append((b["end"], True))
            full_cands = [t for t, is_full in sent_ends if is_full]
            pool = full_cands or [t for t, _ in sent_ends]
            if pool:
                target_e = min(start_t + 46.0, raw_end)
                return round(min(pool, key=lambda t: abs(t - target_e)), 2)
            return round(min(start_t + max_d, max(start_t + 12.0, raw_end)), 2)

        def _beat_hook_score(b: dict[str, Any]) -> float:
            txt = " ".join(s["text"] for s in self._parse_srt_segments(b["srt"])).lower()
            if not txt:
                return 0.0
            sc = 0.0
            sc += (txt.count("?") + txt.count("!")) * 2.5
            sc += len(re.findall(r"(?:\$\d+|\b\d+(?:\.\d+)?(?:m|b|k|%| million| billion))", txt)) * 2.0
            for kw in ("secret", "hidden", "nobody", "suddenly", "until", "scandal", "raid", "billion", "million", "mistake", "broken", "exposed", "never"):
                if kw in txt:
                    sc += 1.5
            return sc

        # Build exact (start_s, clip_len, badge_label) windows starting on strong hook beats and ending cleanly on full sentences
        windows: list[tuple[float, float, str]] = []
        if beat_spans:
            ch_times = [b["start"] for b in beat_spans] + [beat_spans[-1]["end"]]
        else:
            ch_times = sorted(
                {max(0.0, float(c.get("time") or 0.0)) for c in (chapters or []) if isinstance(c, dict)}
                | {round(duration, 2)}
            )
        if len(ch_times) >= 2:
            raw_e1 = ch_times[1]
            if raw_e1 < 22.0 and len(ch_times) >= 3 and ch_times[2] <= 55.5:
                raw_e1 = ch_times[2]
            end1 = _snap_teaser_end(0.0, raw_e1, min_d=20.0, max_d=55.5)
            lbl1 = (beat_spans[0]["label"] if beat_spans else (chapters[0].get("label") if chapters else "")) or "INVESTIGATION"
            windows.append((0.0, round(max(12.0, end1), 2), str(lbl1)))
            if duration >= 60.0 and len(ch_times) >= 4:
                mid_target = duration * 0.45
                cand_idxs = [i for i in range(1, len(ch_times) - 1) if (ch_times[i + 1] - ch_times[i]) >= 14.0]
                if cand_idxs:
                    best_i = max(
                        cand_idxs,
                        key=lambda i: (
                            (_beat_hook_score(beat_spans[i]) if beat_spans and i < len(beat_spans) else 0.0)
                            - abs(ch_times[i] - mid_target) / max(60.0, duration * 0.35)
                        ),
                    )
                    s2 = ch_times[best_i]
                    raw_e2 = ch_times[best_i + 1]
                    if (raw_e2 - s2) < 22.0 and (best_i + 2) < len(ch_times) and (ch_times[best_i + 2] - s2) <= 55.5:
                        raw_e2 = ch_times[best_i + 2]
                    end2 = _snap_teaser_end(s2, raw_e2, min_d=20.0, max_d=55.5)
                    lbl2 = (
                        beat_spans[best_i]["label"]
                        if beat_spans and best_i < len(beat_spans)
                        else (chapters[best_i].get("label") if chapters and best_i < len(chapters) else "")
                    ) or "DEEP DIVE"
                    windows.append((round(s2, 2), round(max(14.0, end2 - s2), 2), str(lbl2)))
        if not windows:
            windows = [(0.0, min(36.0, duration), "INVESTIGATION")]
            if duration >= 60.0:
                windows.append((round(duration * 0.45, 2), min(36.0, round(duration * 0.55, 2)), "CASE FILE"))

        try:
            from app.main import make_karaoke_ass
        except Exception:
            make_karaoke_ass = None

        handle_slug = re.sub(r"\s+", "_", brand_name.strip()) or "The_BitLore"
        whoosh_sfx = self._ensure_whoosh_sfx()
        accents = [(56, 189, 248), (250, 204, 21)]
        beats_meta: list[dict[str, Any]] = []
        try:
            with self._connect() as db:
                row = db.execute("SELECT metadata_json FROM longform_runs WHERE id = ?", (run_dir.name,)).fetchone()
                if row and row["metadata_json"]:
                    beats_meta = (json.loads(row["metadata_json"]) or {}).get("beats") or []
        except Exception:
            beats_meta = []
        card_w, card_h = 994, 1344
        created_clips = []

        try:
            for idx, (start_s, clip_len, badge_lbl) in enumerate(windows, 1):
                clip_len = min(clip_len, max(4.0, duration - start_s))
                if clip_len < 4.0:
                    continue
                end_s = start_s + clip_len
                active_beats = [b for b in beat_spans if b["end"] > (start_s + 0.05) and b["start"] < (end_s - 0.05)]

                # Collect SRT captions from matching beats relative to teaser clip start
                segs: list[dict[str, Any]] = []
                for b in active_beats:
                    for seg in self._parse_srt_segments(b["srt"], offset_sec=b["start"] - start_s):
                        st = max(0.0, seg["start"])
                        en = min(clip_len - 0.15, seg["end"])
                        if st < (clip_len - 0.25) and (en - st) >= 0.12:
                            segs.append({"start": round(st, 2), "end": round(max(st + 0.15, en), 2), "text": seg["text"]})

                # Render subtitle-free portrait 994x1344 clean scenes so rounded window fills 92%x70% with zero clipped cards
                src_vid = long_mp4
                seek_in_src = start_s
                if active_beats and all(b["vbase"].is_file() and b["vanim"].is_file() and b["aud"].is_file() for b in active_beats):
                    clean_parts: list[Path] = []
                    n_total = max(1, len(beat_spans))
                    for b in active_beats:
                        b_i = int(b["idx"])
                        clean_mp4 = work_dir / f"clean_beat_{b_i:02d}.mp4"
                        if not clean_mp4.is_file():
                            vb_use, va_use = b["vbase"], b["vanim"]
                            if b_i < len(beats_meta) and isinstance(beats_meta[b_i], dict):
                                bm = beats_meta[b_i]
                                vb_port = work_dir / f"pbase_{b_i:02d}.png"
                                va_port = work_dir / f"panim_{b_i:02d}.png"
                                if b_i % 2 == 0:
                                    self._render_fern_document_pair(
                                        vb_port,
                                        va_port,
                                        brand_name=brand_name,
                                        chapter=str(bm.get("chapter") or f"ACT {b_i + 1}"),
                                        stat_badge=str(bm.get("stat_badge") or ""),
                                        headline=str(bm.get("headline") or video_title),
                                        quote=str(bm.get("evidence_quote") or bm.get("narration") or "")[:155].strip(),
                                        portrait=True,
                                    )
                                else:
                                    self._render_fern_chart_pair(
                                        vb_port,
                                        va_port,
                                        brand_name=brand_name,
                                        chapter=str(bm.get("chapter") or f"ACT {b_i + 1}"),
                                        stat_badge=str(bm.get("stat_badge") or ""),
                                        headline=str(bm.get("headline") or video_title),
                                        palette_idx=b_i,
                                        portrait=True,
                                        chart_points=bm.get("chart_points") if isinstance(bm.get("chart_points"), list) else None,
                                    )
                                vb_use, va_use = vb_port, va_port
                            mood_idx = 0 if b_i < max(1, n_total // 3) else (1 if b_i < max(2, (2 * n_total) // 3) else 2)
                            self._render_scene_mp4(
                                idx=b_i,
                                audio_mp3=b["aud"],
                                ambient_bed=self._ensure_ambient_bed(mood_idx),
                                whoosh_sfx=whoosh_sfx,
                                duration=b["dur"],
                                pexels_mp4=b["px"] if b["px"].is_file() else None,
                                photo_jpg=b["photo"] if b["photo"].is_file() else None,
                                visual_base_png=vb_use,
                                visual_anim_png=va_use,
                                srt_path=b["srt"],
                                out_mp4=clean_mp4,
                                enhance_4k=False,
                                output_resolution="1080p",
                                burn_subtitles=False,
                                base_size=(card_w, card_h),
                            )
                        clean_parts.append(clean_mp4)
                    if len(clean_parts) == 1:
                        src_vid = clean_parts[0]
                    else:
                        c_txt = work_dir / f"clean_concat_{idx}.txt"
                        c_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in clean_parts), encoding="utf-8")
                        merged = work_dir / f"clean_merged_{idx}.mp4"
                        subprocess.run(
                            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(c_txt), "-c", "copy", str(merged)],
                            check=True, capture_output=True, text=True, timeout=120,
                        )
                        src_vid = merged
                    seek_in_src = max(0.0, start_s - active_beats[0]["start"])

                ass_part = ""
                ass_p = work_dir / f"teaser_{idx}.ass"
                if segs and make_karaoke_ass is not None:
                    ok_ass = make_karaoke_ass(
                        {"language": "en", "segments": segs, "words": []},
                        0.0,
                        clip_len,
                        ass_p,
                        caption_font="DejaVu Sans",
                        caption_style="Minimal Style",
                        caption_color="#38BDF8",
                        caption_animation="fade_in",
                        hook_title=None,
                        caption_position="middle",
                        watermark_text="",
                        caption_size="small",
                        caption_uppercase=True,
                        play_res=(1080, 1920),
                        caption_italic=False,
                        caption_y_pct=75.5,
                        caption_scale=0.68,
                        caption_pill=False,
                        max_words_per_group=5,
                        colorful_music=True,
                    )
                    if ok_ass and ass_p.is_file():
                        ass_esc = str(ass_p.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
                        ass_part = f",ass=filename='{ass_esc}'"

                overlay_png = work_dir / f"teaser_overlay_{idx}.png"
                _, (rx0, ry0, rw, rh) = self._build_teaser_overlay_png(
                    overlay_png, 1080, 1920, video_title, badge_lbl, handle_slug, accent=accents[(idx - 1) % len(accents)]
                )
                cta_png = self._build_teaser_outro_cta_png(
                    work_dir / f"teaser_cta_{idx}.png",
                    1080,
                    1920,
                    handle_slug,
                    accent=accents[(idx - 1) % len(accents)],
                )

                out_clip = clips_dir / f"clip_{idx}_captioned.mp4"
                src_avail = max(4.0, _ffprobe_duration(src_vid) - seek_in_src)
                eff_len = round(min(clip_len, src_avail), 2)
                v_fade_out = max(0.5, eff_len - 0.65)
                a_fade_out = max(0.5, eff_len - 0.65)
                cta_st = round(max(1.2, eff_len - 2.3), 2)
                fc = (
                    f"color=c=black:s=1080x1920:r=30:d={eff_len:.2f}[bg];"
                    f"[0:v]scale={rw}:{rh}:force_original_aspect_ratio=increase:flags=lanczos,crop={rw}:{rh},fps=30,"
                    f"unsharp=3:3:0.55:3:3:0.0,fade=t=in:st=0:d=0.40,fade=t=out:st={v_fade_out:.2f}:d=0.65[fg];"
                    f"[bg][fg]overlay={rx0}:{ry0}:shortest=1[mid];"
                    f"[mid][1:v]overlay=0:0[ov1];"
                    f"[ov1][2:v]overlay=0:0:enable='gte(t,{cta_st:.2f})'{ass_part},setsar=1,format=yuv420p[v];"
                    f"[0:a]afade=t=in:st=0:d=0.25,afade=t=out:st={a_fade_out:.2f}:d=0.65[a]"
                )
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-ss", f"{seek_in_src:.2f}", "-t", f"{eff_len:.2f}",
                        "-i", str(src_vid), "-i", str(overlay_png), "-i", str(cta_png),
                        "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
                        "-c:v", "libx264", "-preset", "superfast", "-crf", "19", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out_clip),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                created_clips.append({"number": idx, "title": f"{video_title[:70]} (Part {idx}) #Shorts"})
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

        (self.jobs_dir / teaser_job_id / "result.json").write_text(
            json.dumps({"status": "success", "clips": created_clips}),
            encoding="utf-8",
        )
        return teaser_job_id

    def _set_run_state(self, run_id: str, **fields: Any) -> None:
        fields["updated_at"] = _now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [run_id]
        with self._connect() as db:
            db.execute(f"UPDATE longform_runs SET {cols} WHERE id = ?", vals)

    def enqueue_episode(
        self,
        custom_topic: str = "",
        target_minutes: int | None = None,
        language: str | None = None,
        story_mode: str | None = None,
    ) -> dict[str, Any]:
        req_story_mode = normalize_story_mode(story_mode) if story_mode else normalize_story_mode(self.get_settings().get("story_mode"))
        if req_story_mode == "suspense_story" and custom_topic.strip():
            topic = custom_topic.strip()[:160]
        elif req_story_mode == "suspense_story":
            topic = custom_topic.strip()[:160] or "2 AM Highway Breakdown: Step Out or Stay Locked Inside?"
        else:
            topic = self.pick_unique_topic(custom_topic=custom_topic)
        run_id = uuid.uuid4().hex[:16]
        now_iso = _now_iso()
        lang_override = _normalize_language(language) if language else None
        mode_override = normalize_story_mode(story_mode) if story_mode else None
        with self._connect() as db:
            db.execute(
                """INSERT INTO longform_runs (
                       id, topic_title, topic_slug, video_title, status, stage, progress, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, 'queued', ?, 5, ?, ?)""",
                (
                    run_id,
                    topic,
                    _slugify(topic),
                    topic,
                    "Queued for Kaagaz+ multi-voice suspense story..." if req_story_mode == "suspense_story" else "Queued for BitLore documentary build...",
                    now_iso,
                    now_iso,
                ),
            )
        threading.Thread(
            target=self._run_episode,
            args=(run_id, topic, target_minutes, lang_override, mode_override),
            name=f"longform-{run_id[:8]}",
            daemon=True,
        ).start()
        return self.get_run(run_id) or {"id": run_id, "topic_title": topic}

    def _run_episode(
        self,
        run_id: str,
        topic: str,
        target_minutes_override: int | None = None,
        language_override: str | None = None,
        story_mode_override: str | None = None,
    ) -> None:
        with self._render_sem:
            cfg = self.get_settings(mask_secrets=False)
            eff_target_mins = max(2, min(30, int(target_minutes_override or cfg["target_minutes"] or 13)))
            eff_lang = _normalize_language(language_override or cfg.get("language"))
            eff_story_mode = normalize_story_mode(story_mode_override or cfg.get("story_mode"))
            eff_anim_3d = normalize_animate_3d_mode(cfg.get("animate_3d_mode"))
            is_suspense = eff_story_mode == "suspense_story"
            eff_voice = (
                cfg["voice_name"]
                if _voice_lang(cfg.get("voice_name")) == eff_lang
                else DEFAULT_VOICE_BY_LANG[eff_lang]
            )
            run_dir = self.long_dir / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            try:
                self._image_gen_quota_exhausted = False
                self._cf_quota_exhausted = False
                self._fal_quota_exhausted = False
                self._pollinations_quota_exhausted = False
                vstyle = str(cfg.get("visual_style") or "3d_cinema")
                cf_acc = str(cfg.get("cf_account_id") or "")
                cf_tok = str(cfg.get("cf_token_masked") or "")
                fal_k = str(cfg.get("fal_masked") or "")
                has_ai_art = bool((cf_acc and cf_tok) or fal_k)

                if is_suspense:
                    self._set_run_state(
                        run_id,
                        status="generating",
                        stage=f"Writing Kaagaz+ multi-voice suspense story ({eff_lang.upper()})...",
                        progress=15,
                    )
                    news_ctx = ""
                    sb = build_suspense_storyboard(
                        self._gemini_json,
                        topic=topic,
                        target_minutes=eff_target_mins,
                        brand_name=cfg["brand_name"],
                        promo_cta=cfg["promo_cta"],
                        visual_style=vstyle,
                        language=eff_lang,
                    )
                else:
                    self._set_run_state(run_id, status="generating", stage="Fact-checking news & writing storyboard...", progress=15)
                    news_ctx = self._matching_news_context(topic)
                    sb = self._build_storyboard(
                        topic,
                        eff_target_mins,
                        cfg["brand_name"],
                        cfg["promo_cta"],
                        visual_style=vstyle,
                        news_context=news_ctx,
                        language=eff_lang,
                    )
                sb["language"] = eff_lang
                sb["voice_name"] = eff_voice
                sb["story_mode"] = eff_story_mode
                beats = sb["beats"]
                hero_entity = str(sb.get("hero_entity") or topic.split(":")[0][:48]).strip()
                secondary_entity = str(sb.get("secondary_entity") or "data center server rack").strip()
                self._set_run_state(
                    run_id,
                    video_title=sb["video_title"],
                    stage=f"Generating {len(beats)} narrated 3D/2D documentary scenes...",
                    progress=30,
                    metadata_json=json.dumps(sb),
                )

                # Phase 1: Synthesize all beat narrations & verify total audio duration BEFORE video rendering
                beat_audio_data: list[tuple[Path, list[dict[str, Any]], float]] = []
                for i, beat in enumerate(beats):
                    aud_path = run_dir / f"beat_{i:02d}.mp3"
                    narration = str(beat.get("narration") or topic).strip()
                    if is_suspense and isinstance(beat.get("dialogue"), list) and beat["dialogue"]:
                        subs = synthesize_dialogue_beat(
                            beat["dialogue"],
                            aud_path,
                            language=eff_lang,
                            elevenlabs_key=cfg["elevenlabs_masked"],
                            elevenlabs_voice=cfg["elevenlabs_voice_id"],
                            fallback_tts_fn=self._synthesize_beat_audio,
                        )
                    else:
                        subs = self._synthesize_beat_audio(
                            narration,
                            aud_path,
                            voice_name=eff_voice,
                            elevenlabs_key=cfg["elevenlabs_masked"],
                            elevenlabs_voice=cfg["elevenlabs_voice_id"],
                        )
                    dur = _ffprobe_duration(aud_path)
                    beat_audio_data.append((aud_path, subs, dur))

                total_audio_sec = sum(d for _, _, d in beat_audio_data)
                if not is_suspense and eff_target_mins >= 10:
                    min_audio_sec = max(1080.0, (eff_target_mins - 1.5) * 60.0) if eff_target_mins >= 18 else 610.0
                    target_fill_sec = min_audio_sec + 45.0
                    max_audio_sec = min(1500.0, (eff_target_mins + 2.5) * 60.0) if eff_target_mins >= 18 else 1010.0
                    max_exp_rounds = 5 if eff_target_mins >= 18 else 3
                    style_hint_rt = "dramatic dark documentary editorial scene, NO text"
                    fact_rt = f"\nRESEARCH DOSSIER:\n{news_ctx}\n" if news_ctx.strip() else ""
                    beat_schema_rt = (
                        '{"chapter":"2-4 word act chapter","headline":"4-7 word sharp factual headline",'
                        '"evidence_quote":"10-15 word verified factual highlight","stat_badge":"short punchy metric",'
                        '"visual_type":"dossier|chart|kinetic|terminal",'
                        '"chart_points":[{"label":"2023","val":35},{"label":"2024","val":60},{"label":"2025","val":95},{"label":"NOW","val":40}],'
                        '"visual_query":"2-4 concrete filmable words","visual_query_b":"2-4 different concrete words",'
                        '"ai_image_prompt":"dramatic dark cinematic scene, NO text",'
                        '"ai_image_prompt_b":"second dramatic angle, NO text","narration":"..."}'
                    )
                    rules_rt = {
                        "en": "Write crisp conversational American English documentary narration with concrete facts and zero clichés.",
                        "hi": "Write crisp conversational Hindi (Devanagari script, Hinglish-friendly tone) documentary narration with concrete facts and zero clichés. Keep visual_query and ai_image_prompt in English.",
                        "gu": "Write crisp conversational Gujarati (Gujarati script) documentary narration with concrete facts and zero clichés. Keep visual_query and ai_image_prompt in English.",
                    }[eff_lang]
                    exp_round = 0
                    while total_audio_sec < min_audio_sec and exp_round < max_exp_rounds:
                        needed_sec = target_fill_sec - total_audio_sec
                        extra_beats = self._expand_storyboard_beats(
                            beats,
                            topic=topic,
                            brand_name=cfg["brand_name"],
                            style_hint=style_hint_rt,
                            fact_block=fact_rt,
                            beat_schema=beat_schema_rt,
                            writing_rules=rules_rt,
                            needed_words=max(240, int(needed_sec * 3.0)),
                            round_idx=exp_round,
                        )
                        exp_round += 1
                        if not extra_beats:
                            break
                        insert_at = max(1, len(beats) - 1) if len(beats) >= 2 else len(beats)
                        new_audio_items: list[tuple[Path, list[dict[str, Any]], float]] = []
                        for j, eb in enumerate(extra_beats):
                            tag = f"exp_{exp_round}_{j:02d}"
                            aud_path = run_dir / f"beat_{tag}.mp3"
                            nar_txt = str(eb.get("narration") or topic).strip()
                            subs = self._synthesize_beat_audio(
                                nar_txt,
                                aud_path,
                                voice_name=eff_voice,
                                elevenlabs_key=cfg["elevenlabs_masked"],
                                elevenlabs_voice=cfg["elevenlabs_voice_id"],
                            )
                            dur = _ffprobe_duration(aud_path)
                            new_audio_items.append((aud_path, subs, dur))
                        beats = beats[:insert_at] + extra_beats + beats[insert_at:]
                        beat_audio_data = beat_audio_data[:insert_at] + new_audio_items + beat_audio_data[insert_at:]
                        total_audio_sec = sum(d for _, _, d in beat_audio_data)

                    while total_audio_sec > max_audio_sec and len(beats) > 8:
                        drop_idx = len(beats) - 2
                        beats.pop(drop_idx)
                        _, _, removed_dur = beat_audio_data.pop(drop_idx)
                        total_audio_sec -= removed_dur

                scene_files: list[Path] = []
                chapters: list[dict[str, Any]] = []
                seen_photo_urls: set[str] = set()
                whoosh_sfx = self._ensure_whoosh_sfx()
                cursor_sec = 0.0
                vtype_map = {"dossier": 0, "chart": 1, "kinetic": 2, "terminal": 3}

                is_animoney = vstyle == "animoney_2d"
                for i, beat in enumerate(beats):
                    aud_path, subs, dur = beat_audio_data[i]
                    srt_path = run_dir / f"beat_{i:02d}.srt"
                    v_base_png = run_dir / f"vbase_{i:02d}.png"
                    v_anim_png = run_dir / f"vanim_{i:02d}.png"
                    px_mp4 = run_dir / f"px_{i:02d}.mp4"
                    photo_jpg = run_dir / f"photo_{i:02d}.jpg"
                    scene_mp4 = run_dir / f"scene_{i:02d}.mp4"

                    narration = str(beat.get("narration") or topic).strip()
                    chapters.append({"time": int(cursor_sec), "label": str(beat.get("chapter") or f"Part {i+1}")[:50]})
                    cursor_sec += dur

                    self._write_srt(subs, srt_path, narration, dur)
                    vquery = str(beat.get("visual_query") or "technology dark")
                    vquery_b = str(beat.get("visual_query_b") or f"{secondary_entity} {vquery}").strip()
                    b_headline = str(beat.get("headline") or sb["video_title"])
                    b_ai_prompt = str(beat.get("ai_image_prompt") or f"Dramatic scene illustrating {b_headline} about {topic}")
                    b_ai_prompt_b = str(beat.get("ai_image_prompt_b") or f"Wide angle dramatic aftermath scene for {b_headline}")
                    v_ctx = f"{topic} — {b_headline} ({vquery})"

                    got_px = False
                    if not (has_ai_art and vstyle in ("3d_cinema", "2d_graphic", "animoney_2d")):
                        got_px = (
                            self._fetch_pexels_clip(vquery, px_mp4, cfg["pexels_masked"], seen_urls=seen_photo_urls)
                            if (cfg["pexels_masked"] or os.environ.get("PIXABAY_API_KEY"))
                            else False
                        )
                        if not got_px and not is_animoney and (i % 3 == 1):
                            got_px = self._fetch_public_domain_video(vquery, px_mp4, seen_urls=seen_photo_urls, prefer_archive=True)

                    got_photo = False
                    if not got_px or (i % 3 == 2) or i == 0 or has_ai_art or is_animoney:
                        use_ai_on_beat = bool(has_ai_art or is_animoney or (i % 2 == 0))
                        got_photo = self._fetch_wikimedia_photo(
                            vquery if i > 0 else f"{hero_entity} {vquery}",
                            photo_jpg,
                            brand_name=cfg["brand_name"],
                            chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                            stat_badge=str(beat.get("stat_badge") or ""),
                            seen_urls=seen_photo_urls,
                            allow_portraits=(i == 0),
                            exact_entity=hero_entity if (i == 0 and not has_ai_art and not is_animoney) else "",
                            vision_context=v_ctx,
                            ai_prompt=b_ai_prompt if use_ai_on_beat else "",
                            visual_style=vstyle,
                            cf_account_id=cf_acc,
                            cf_api_token=cf_tok,
                            fal_api_key=fal_k,
                        )
                    should_ai_video = (
                        got_photo
                        and not got_px
                        and bool(fal_k)
                        and eff_anim_3d != "camera_3d_free"
                        and (i == 0 or (eff_anim_3d == "all_scenes" and i < 6))
                    )
                    if should_ai_video:
                        got_px = self._generate_fal_video_hook(photo_jpg, b_ai_prompt, px_mp4, fal_k)

                    vtype_raw = str(beat.get("visual_type") or "").strip().lower()
                    mode_idx = vtype_map.get(vtype_raw, i % 4)
                    chart_pts = beat.get("chart_points") if isinstance(beat.get("chart_points"), list) else None

                    photo_b_jpg = run_dir / f"photo_b_{i:02d}.jpg"
                    motion_mp4 = run_dir / f"motion_{i:02d}.mp4"
                    got_photo_b = self._fetch_wikimedia_photo(
                        vquery_b,
                        photo_b_jpg,
                        brand_name=cfg["brand_name"],
                        chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                        stat_badge=str(beat.get("stat_badge") or ""),
                        seen_urls=seen_photo_urls,
                        allow_portraits=False,
                        vision_context=f"{topic} — {beat.get('chapter') or ''} ({vquery_b})",
                        ai_prompt=b_ai_prompt_b if ((has_ai_art or is_animoney) and vstyle in ("3d_cinema", "2d_graphic", "animoney_2d")) else "",
                        visual_style=vstyle,
                        cf_account_id=cf_acc,
                        cf_api_token=cf_tok,
                        fal_api_key=fal_k,
                    )

                    if not is_animoney or not (got_px or got_photo):
                        if mode_idx == 0:
                            quote_txt = str(beat.get("evidence_quote") or narration[:155]).strip()
                            self._render_fern_document_pair(
                                v_base_png,
                                v_anim_png,
                                brand_name=cfg["brand_name"],
                                chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                                stat_badge=str(beat.get("stat_badge") or ""),
                                headline=b_headline,
                                quote=quote_txt,
                            )
                        elif mode_idx == 1:
                            self._render_fern_chart_pair(
                                v_base_png,
                                v_anim_png,
                                brand_name=cfg["brand_name"],
                                chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                                stat_badge=str(beat.get("stat_badge") or ""),
                                headline=b_headline,
                                palette_idx=i,
                                chart_points=chart_pts,
                            )
                        else:
                            self._render_kinetic_stat_pair(
                                v_base_png,
                                v_anim_png,
                                chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                                stat_badge=str(beat.get("stat_badge") or ""),
                                headline=b_headline,
                                palette_idx=i,
                                bg_photo_jpg=photo_jpg if got_photo else None,
                            )
                        self._render_motion_graphic_mp4(
                            motion_mp4,
                            mode_idx=mode_idx,
                            duration=max(3.2, dur * 0.36 + 0.5),
                            brand_name=cfg["brand_name"],
                            chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                            stat_badge=str(beat.get("stat_badge") or ""),
                            headline=b_headline,
                            quote=str(beat.get("evidence_quote") or narration[:155]).strip(),
                            palette_idx=i,
                            bg_photo_jpg=photo_jpg if got_photo else (photo_b_jpg if got_photo_b else None),
                            chart_points=chart_pts,
                        )

                    mood_idx = 0 if i < max(1, len(beats) // 3) else (1 if i < max(2, (2 * len(beats)) // 3) else 2)
                    if is_suspense:
                        ambient_bed = ensure_suspense_bgm(self.long_dir / "_sfx")
                        is_dilemma_beat = ("vs" in str(beat.get("stat_badge") or "").lower()) or ("choice" in str(beat.get("chapter") or "").lower()) or ("option" in narration.lower() and i in (2, 3))
                        scene_sfx = ensure_tension_hit(self.long_dir / "_sfx") if (i in (0, 2, 3) or is_dilemma_beat) else whoosh_sfx
                        hud_png_path = run_dir / f"hud_{i:02d}.png"
                        render_scene_hud_png(
                            hud_png_path,
                            stat_badge=str(beat.get("stat_badge") or ""),
                            chapter=str(beat.get("chapter") or ""),
                            is_dilemma=is_dilemma_beat,
                            language=eff_lang,
                            option_a=str(beat.get("option_a") or ""),
                            option_b=str(beat.get("option_b") or ""),
                            law_rule=str(beat.get("law_rule") or ""),
                            duration=dur + 0.5,
                        )
                    else:
                        ambient_bed = self._ensure_ambient_bed(mood_idx)
                        scene_sfx = whoosh_sfx
                        hud_png_path = None
                    prev_ch = str(beats[i - 1].get("chapter") or "") if i > 0 else ""
                    cur_ch = str(beat.get("chapter") or f"ACT {i+1}")
                    self._render_scene_mp4(
                        idx=i,
                        audio_mp3=aud_path,
                        ambient_bed=ambient_bed,
                        whoosh_sfx=scene_sfx,
                        duration=dur,
                        pexels_mp4=px_mp4 if got_px else None,
                        photo_jpg=photo_jpg if got_photo else None,
                        visual_base_png=v_base_png,
                        visual_anim_png=v_anim_png,
                        srt_path=srt_path,
                        out_mp4=scene_mp4,
                        enhance_4k=bool(cfg.get("enhance_4k", True)),
                        output_resolution=str(cfg.get("output_resolution") or "1440p"),
                        burn_subtitles=(True if is_suspense else (not is_animoney)),
                        photo_b_jpg=photo_b_jpg if got_photo_b else None,
                        motion_mp4=(None if (is_animoney or is_suspense) else (motion_mp4 if motion_mp4.is_file() else None)),
                        is_chapter_start=(i == 0 or cur_ch.lower() != prev_ch.lower()),
                        pure_story_visuals=(is_animoney or is_suspense),
                        caption_lang=eff_lang,
                        suspense_style=is_suspense,
                        camera_motion=str(beat.get("camera_motion") or ("tension_shake" if i in (2, 3) else "slow_push_in")),
                        hud_png=hud_png_path,
                    )
                    scene_files.append(scene_mp4)
                    pct = 35 + int(((i + 1) / max(1, len(beats))) * 45)
                    self._set_run_state(run_id, stage=f"Rendered scene {i+1}/{len(beats)}...", progress=pct)

                self._set_run_state(run_id, stage="Assembling 16:9 documentary & thumbnail...", progress=85)
                concat_txt = run_dir / "concat.txt"
                concat_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in scene_files), encoding="utf-8")
                final_mp4 = run_dir / "final_long.mp4"
                subprocess.run(
                    ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(final_mp4)],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                total_dur = _ffprobe_duration(final_mp4)
                thumb_png = run_dir / "thumbnail.png"
                thumb_v2_png = run_dir / "thumbnail_v2.png"
                thumb_v3_png = run_dir / "thumbnail_v3.png"
                hero_photo = run_dir / "thumb_hero.jpg"
                self._fetch_wikimedia_photo(
                    f"{hero_entity} {topic[:50]}",
                    hero_photo,
                    brand_name=cfg["brand_name"],
                    chapter="HERO",
                    stat_badge="",
                    seen_urls=set(),
                    allow_portraits=True,
                    exact_entity=hero_entity,
                    vision_context=f"Clean iconic portrait or subject photo of {hero_entity} for YouTube thumbnail about {topic}",
                )
                if not hero_photo.is_file():
                    hero_photo = next((p for p in sorted(run_dir.glob("photo_*.jpg")) if p.is_file()), run_dir / "photo_00.jpg")
                b0 = beats[0] if beats else {}
                extra_thumb_photo = next(
                    (p for p in sorted(run_dir.glob("photo_b_*.jpg")) if p.is_file() and p != hero_photo),
                    next((p for p in sorted(run_dir.glob("photo_*.jpg")) if p.is_file() and p != hero_photo), None),
                )
                ai_thumb_bg = run_dir / "_ai_thumb_shared.jpg"
                if sb.get("thumbnail_ai_prompt"):
                    self._generate_ai_image(
                        str(sb["thumbnail_ai_prompt"]),
                        ai_thumb_bg,
                        aspect_ratio="16:9",
                        visual_style=vstyle,
                        cf_account_id=cf_acc,
                        cf_api_token=cf_tok,
                        fal_api_key=fal_k,
                    )
                for var_no, out_t in ((1, thumb_png), (2, thumb_v2_png), (3, thumb_v3_png)):
                    self._render_thumbnail(
                        out_t,
                        cfg["brand_name"],
                        sb["thumbnail_headline"],
                        sb["thumbnail_sub"],
                        bg_photo_jpg=hero_photo if hero_photo.is_file() else None,
                        extra_photo_jpg=extra_thumb_photo,
                        stat_badge=str(b0.get("stat_badge") or ""),
                        quote=str(b0.get("evidence_quote") or ""),
                        accent_name=str(sb.get("thumbnail_accent") or "red"),
                        ai_prompt=str(sb.get("thumbnail_ai_prompt") or ""),
                        visual_style=vstyle,
                        cf_account_id=cf_acc,
                        cf_api_token=cf_tok,
                        fal_api_key=fal_k,
                        variant=var_no,
                        pre_ai_bg=ai_thumb_bg if ai_thumb_bg.is_file() else None,
                    )
                if ai_thumb_bg.is_file():
                    ai_thumb_bg.unlink(missing_ok=True)

                self._set_run_state(run_id, stage="Slicing 2 vertical Teaser Shorts...", progress=92)
                teaser_job_id = self._create_teaser_shorts(
                    run_dir, final_mp4, total_dur, cfg["brand_name"], sb["video_title"], chapters=chapters
                )

                self._set_run_state(
                    run_id,
                    status="ready",
                    stage="Ready for preview or 1-click YouTube publish",
                    progress=100,
                    duration_sec=round(total_dur, 1),
                    video_path=str(final_mp4),
                    thumbnail_path=str(thumb_png),
                    teaser_job_id=teaser_job_id,
                    chapters_json=json.dumps(chapters),
                )

                if not cfg["review_before_publish"]:
                    self.publish_run(run_id, immediate=False)
            except Exception as exc:
                log.exception("LongForm episode %s failed", run_id)
                self._set_run_state(run_id, status="failed", stage="Generation failed", error_message=str(exc)[:300])

    def publish_run(self, run_id: str, immediate: bool = False) -> dict[str, Any]:
        run = self.get_run(run_id)
        if not run:
            raise LookupError("Long-form run not found")
        if not run.get("video_path") or not Path(run["video_path"]).is_file():
            raise ValueError("Rendered video file is missing")

        cfg = self.get_settings(mask_secrets=False)
        sb = run.get("metadata") or {}
        is_suspense = str(sb.get("story_mode") or cfg.get("story_mode") or "").lower() == "suspense_story"
        ep_lang = _normalize_language(sb.get("language") or cfg.get("language"))
        chapters = run.get("chapters") or []
        dedup_chapters: list[dict[str, Any]] = []
        last_lbl = ""
        for c in chapters:
            lbl = str((c or {}).get("label") or "").strip()
            if not lbl or lbl.lower() == last_lbl.lower():
                continue
            dedup_chapters.append(c)
            last_lbl = lbl
        chap_lines = "\n".join(
            f"{c['time'] // 60:02d}:{c['time'] % 60:02d} {c['label']}" for c in dedup_chapters
        )
        desc_parts = [sb.get("description") or run["video_title"]]
        if chap_lines:
            desc_parts.append("Chapters:\n" + chap_lines)
        if cfg["promo_cta"]:
            desc_parts.append(cfg["promo_cta"])
        if is_suspense:
            desc_parts.append("Audio: Original synthesized suspense ambience & tension SFX (copyright-free).")
        else:
            desc_parts.append("Music: 'Lights' by Rafael Krux (CC BY 4.0) · 'SCP-x7x' & 'Comfortable Mystery 2' by Kevin MacLeod (incompetech.com, CC BY 4.0)")
        desc_parts.append("Production disclosure: Research, visual graphics, and voice narration assisted by digital AI production tools.")
        full_desc = "\n\n".join(desc_parts)

        long_pub_at = ""
        teaser_pub_at = ["", ""]
        if not immediate:
            now_utc = datetime.now(timezone.utc)
            ist_offset = timedelta(hours=5, minutes=30)
            ist_now = now_utc + ist_offset
            pub_h_ist = int(cfg.get("publish_hour_ist") if cfg.get("publish_hour_ist") is not None else 19)
            target_ist = ist_now.replace(hour=pub_h_ist, minute=0, second=0, microsecond=0)
            target_utc = target_ist - ist_offset
            # If rendered at 2-4 AM IST (or >10m before 7:00 PM IST), upload now as private & set YouTube publishAt = 7:00 PM IST
            if target_utc > now_utc + timedelta(minutes=10):
                long_pub_at = target_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                teaser_pub_at = [
                    (target_utc + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    (target_utc + timedelta(hours=2, minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                ]

        target_yt = cfg["target_youtube_id"] or ""
        brand_tag = re.sub(r"[^A-Za-z0-9_]", "", cfg["brand_name"]) or "TheBitLore"
        if is_suspense:
            long_comment_cta = {
                "hi": "आप क्या करोगे — Option A या Option B? कमेंट में बताओ 👇",
                "gu": "તમે શું કરશો — Option A કે Option B? કોમેન્ટમાં જણાવો 👇",
            }.get(ep_lang, "What would you do — Option A or Option B? Comment below 👇")
            long_tags = sb.get("tags") or ["suspense story", "what would you do", "thriller", "safety story", cfg["brand_name"].lower()]
            long_hashtags = f"#{brand_tag} #SuspenseStory #WhatWouldYouDo #Thriller"
            long_category = "24"
            long_playlist = f"{cfg['brand_name']} — 3D Suspense Stories"
        else:
            long_comment_cta = "Which moment shocked you the most? Comment your take below 👇"
            long_tags = sb.get("tags") or ["tech", "business", "documentary", cfg["brand_name"].lower()]
            long_hashtags = f"#{brand_tag} #TechMystery #Documentary"
            long_category = "28"
            long_playlist = f"{cfg['brand_name']} — Full Tech Mysteries"
        long_comment = f"{long_comment_cta}\n\n⚡ {cfg['promo_cta']}".strip()
        created_long = self.social_publisher.create_or_publish(
            job_id=run_id,
            clip_number=1,
            platforms=["youtube"],
            title=run["video_title"][:98],
            description=full_desc,
            tags=long_tags,
            hashtags=long_hashtags,
            privacy_status="public",
            category_id=long_category,
            created_by="longform",
            target_accounts={"youtube": target_yt} if target_yt else None,
            post_type="long",
            media_path=run["video_path"],
            thumbnail_path=run.get("thumbnail_path") or "",
            publish_at=long_pub_at,
            first_comment=long_comment,
            playlist_name=long_playlist,
            default_language=ep_lang,
        )
        long_post = created_long[0] if created_long else {}
        yt_url = long_post.get("published_url") or ""

        # Auto-schedule BOTH Teaser Shorts onto @The_BitLore (fast 1,000 subs + on-channel watch funnel),
        # plus cross-post Teaser #1 onto @CastVaultHQ when configured.
        teaser_job = run.get("teaser_job_id") or ""
        teaser_target = cfg["teaser_youtube_id"] or target_yt
        handle_slug = re.sub(r"\s+", "_", cfg["brand_name"].strip()) or "The_BitLore"
        watch_link = yt_url or f"https://www.youtube.com/@{handle_slug}"
        short_desc = (
            f"🎬 Watch the Full Investigation: {watch_link}\n\n"
            f"🔍 {sb.get('description') or run['video_title']}\n\n"
            f"🔔 Subscribe to @{handle_slug} for daily tech & business mysteries.\n"
            f"⚡ {cfg['promo_cta']}"
        ).strip()
        short_comment = (
            f"🎬 Watch the FULL investigation here 👉 {watch_link}\n\n"
            "Who do you think is really at fault? Drop your opinion below 👇"
        )
        sb_hooks = [str(s).strip() for s in (sb.get("short_hooks") or []) if str(s).strip()]
        sb_beats = sb.get("beats") or []
        if teaser_job:
            targets_to_schedule: list[tuple[int, str, str]] = [
                (1, target_yt, teaser_pub_at[0]),
                (2, target_yt, teaser_pub_at[1]),
            ]
            if teaser_target and teaser_target != target_yt:
                cross_pub = (
                    (datetime.fromisoformat(long_pub_at.replace("Z", "+00:00")) + timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if long_pub_at
                    else ""
                )
                targets_to_schedule.append((1, teaser_target, cross_pub))

            for c_no, dest_id, pub_ts in targets_to_schedule:
                clip_f = self.jobs_dir / teaser_job / "clips_with_captions" / f"clip_{c_no}_captioned.mp4"
                if clip_f.is_file():
                    if c_no - 1 < len(sb_hooks) and sb_hooks[c_no - 1]:
                        raw_sh_title = sb_hooks[c_no - 1]
                    elif c_no == 1 and sb_beats and isinstance(sb_beats[0], dict) and sb_beats[0].get("headline"):
                        raw_sh_title = str(sb_beats[0]["headline"]).strip()
                    elif c_no == 2 and len(sb_beats) >= 3 and isinstance(sb_beats[len(sb_beats) // 2], dict) and sb_beats[len(sb_beats) // 2].get("headline"):
                        raw_sh_title = str(sb_beats[len(sb_beats) // 2]["headline"]).strip()
                    else:
                        raw_sh_title = run["video_title"][:72]
                    if dest_id == teaser_target and teaser_target != target_yt and c_no == 1:
                        raw_sh_title = f"{raw_sh_title[:68]} 🔍"
                    elif not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", raw_sh_title):
                        raw_sh_title = f"{raw_sh_title[:72]} 🤯"
                    short_title = raw_sh_title if "#shorts" in raw_sh_title.lower() else f"{raw_sh_title[:84].strip()} #Shorts"
                    self.social_publisher.create_or_publish(
                        job_id=teaser_job,
                        clip_number=c_no,
                        platforms=["youtube"],
                        title=short_title[:100],
                        description=short_desc,
                        tags=(["shorts", cfg["brand_name"].lower(), "suspensestory", "thriller", "whatwouldyoudo"] if is_suspense else ["shorts", cfg["brand_name"].lower(), "techmystery", "documentary", "business"]),
                        hashtags=("#Shorts #SuspenseStory #Thriller" if is_suspense else "#Shorts #Tech #Documentary"),
                        privacy_status="public",
                        category_id=("24" if is_suspense else "28"),
                        created_by="longform_teaser",
                        target_accounts={"youtube": dest_id} if dest_id else None,
                        publish_at=pub_ts,
                        first_comment=short_comment,
                        playlist_name=("Suspense Stories — Viral Shorts" if is_suspense else ("Tech Mysteries — Viral Shorts" if dest_id == target_yt else "CastVault — Viral Tech Clips")),
                        default_language=ep_lang,
                    )

        new_status = "published" if long_post.get("status") == "published" else (
            "failed" if long_post.get("status") == "failed" else "scheduled"
        )
        self._set_run_state(
            run_id,
            status=new_status,
            youtube_url=yt_url,
            error_message=long_post.get("error_message") or "",
        )
        return self.get_run(run_id) or run

    def delete_run(self, run_id: str) -> bool:
        with self._connect() as db:
            cnt = db.execute("DELETE FROM longform_runs WHERE id = ?", (run_id,)).rowcount
        return cnt > 0


class LongFormSettingsPatch(BaseModel):
    enabled: bool | None = None
    brand_name: str | None = Field(default=None, max_length=40)
    language: str | None = Field(default=None, max_length=12)
    story_mode: str | None = Field(default=None, max_length=24)
    animate_3d_mode: str | None = Field(default=None, max_length=24)
    voice_name: str | None = Field(default=None, max_length=80)
    target_minutes: int | None = Field(default=None, ge=2, le=30)
    review_before_publish: bool | None = None
    target_youtube_id: str | None = Field(default=None, max_length=64)
    teaser_youtube_id: str | None = Field(default=None, max_length=64)
    pexels_api_key: str | None = Field(default=None, max_length=120)
    elevenlabs_api_key: str | None = Field(default=None, max_length=120)
    visual_style: str | None = Field(default=None, max_length=24)
    cf_account_id: str | None = Field(default=None, max_length=80)
    cf_api_token: str | None = Field(default=None, max_length=160)
    fal_api_key: str | None = Field(default=None, max_length=160)
    publish_hour_utc: int | None = Field(default=None, ge=0, le=23)
    night_window_only: bool | None = None
    publish_hour_ist: int | None = Field(default=None, ge=0, le=23)
    enhance_4k: bool | None = None
    output_resolution: str | None = Field(default=None, max_length=12)
    promo_cta: str | None = Field(default=None, max_length=300)


class LongFormGenerateRequest(BaseModel):
    topic: str = Field(default="", max_length=160)
    target_minutes: int | None = Field(default=None, ge=2, le=30)
    language: str | None = Field(default=None, max_length=12)
    story_mode: str | None = Field(default=None, max_length=24)


def create_longform_router(engine: LongFormEngine, admin_user_dep: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/admin/longform", tags=["longform"])

    @router.get("/overview")
    def longform_overview(_: dict = Depends(admin_user_dep)):
        return engine.get_overview()

    @router.post("/settings")
    def longform_update_settings(body: LongFormSettingsPatch, _: dict = Depends(admin_user_dep)):
        return {"status": "saved", "settings": engine.update_settings(body.model_dump(exclude_none=True))}

    @router.post("/generate")
    def longform_generate(body: LongFormGenerateRequest, _: dict = Depends(admin_user_dep)):
        run = engine.enqueue_episode(
            custom_topic=body.topic,
            target_minutes=body.target_minutes,
            language=body.language,
            story_mode=body.story_mode,
        )
        return {"status": "queued", "run": run}

    @router.post("/runs/{run_id}/publish")
    def longform_publish(run_id: str, _: dict = Depends(admin_user_dep)):
        try:
            return {"status": "ok", "run": engine.publish_run(run_id, immediate=True)}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.delete("/runs/{run_id}")
    def longform_delete(run_id: str, _: dict = Depends(admin_user_dep)):
        if not engine.delete_run(run_id):
            raise HTTPException(404, "Long-form run not found")
        return {"status": "deleted", "id": run_id}

    @router.get("/runs/{run_id}/video")
    def longform_video(run_id: str):
        run = engine.get_run(run_id)
        if not run or not run.get("video_path") or not Path(run["video_path"]).is_file():
            raise HTTPException(404, "Video not found")
        return FileResponse(run["video_path"], media_type="video/mp4", filename=f"bitlore_{run_id}.mp4", content_disposition_type="inline")

    @router.get("/runs/{run_id}/thumbnail")
    def longform_thumbnail(run_id: str, variant: int = 1):
        run = engine.get_run(run_id)
        if not run or not run.get("thumbnail_path"):
            raise HTTPException(404, "Thumbnail not found")
        base_p = Path(run["thumbnail_path"])
        target_p = base_p
        if variant in (2, 3):
            alt_p = base_p.with_name(f"thumbnail_v{variant}.png")
            if alt_p.is_file():
                target_p = alt_p
        if not target_p.is_file():
            raise HTTPException(404, "Thumbnail not found")
        return FileResponse(str(target_p), media_type="image/png", filename=f"bitlore_{run_id}_thumb_v{variant}.png", content_disposition_type="inline")

    return router
