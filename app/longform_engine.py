"""BitLore — USA 100% Monetizable Long-Form Documentary Engine (16:9 + Auto Teaser Shorts Funnel)."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import threading
import textwrap
from typing import Any, Callable
import uuid
import wave
import xml.etree.ElementTree as ET

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont
from pydantic import BaseModel, Field
import requests

log = logging.getLogger("creator_studio.longform")

US_VOICES = [
    {"id": "en-US-AndrewNeural", "label": "Andrew US (Deep Documentary — Recommended)"},
    {"id": "en-US-BrianNeural", "label": "Brian US (Clear Investigative)"},
    {"id": "en-US-GuyNeural", "label": "Guy US (Crisp Explainer)"},
    {"id": "en-US-AriaNeural", "label": "Aria US (Modern Studio)"},
]

FALLBACK_MYSTERY_TOPICS = [
    "How a $12 Software Typo Cost Wall Street $440 Million in 45 Minutes",
    "Why Apple Quietly Spent $10 Billion on a Car It Never Sold",
    "The 19-Year-Old Bug That Nearly Broke Every Boeing Engine Mid-Flight",
    "How Nvidia Accidentally Turned Gaming Chips Into a $3 Trillion Empire",
    "The $1.2 Billion AI Startup That Was Actually 700 Humans Typing",
    "Why Nobody Can Manufacture Sony's Famous 2004 Camera Sensor Anymore",
    "How One Dorm-Room Compression Trick Changed Netflix Streaming Forever",
    "The Hidden CrowdStrike Update Flaw That Grounded 5,000 Flights Worldwide",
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
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:80] or uuid.uuid4().hex[:12]


def _load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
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
                    target_minutes INTEGER NOT NULL DEFAULT 8,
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
        out = {
            "enabled": bool(d.get("enabled")),
            "brand_name": d.get("brand_name") or "The BitLore",
            "niche": d.get("niche") or "tech_business_mysteries",
            "voice_name": (
                "en-US-AndrewNeural"
                if d.get("voice_name") == "en-US-AndrewMultilingualNeural"
                else (d.get("voice_name") or "en-US-AndrewNeural")
            ),
            "target_minutes": int(d.get("target_minutes") or 8),
            "review_before_publish": bool(d.get("review_before_publish", 1)),
            "target_youtube_id": d.get("target_youtube_id") or "",
            "teaser_youtube_id": d.get("teaser_youtube_id") or "",
            "pexels_set": bool(px.strip()),
            "pexels_masked": _mask_key(px) if mask_secrets else px,
            "elevenlabs_set": bool(el.strip()),
            "elevenlabs_masked": _mask_key(el) if mask_secrets else el,
            "elevenlabs_voice_id": d.get("elevenlabs_voice_id") or "pNInz6obpgDQGcFmaJgB",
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
        new_voice = str(patch.get("voice_name") or cur["voice_name"]).strip()[:80]
        new_mins = max(2, min(30, int(patch.get("target_minutes") or cur["target_minutes"])))
        new_review = bool(patch["review_before_publish"]) if "review_before_publish" in patch and patch["review_before_publish"] is not None else cur["review_before_publish"]
        new_yt = cur["target_youtube_id"] if patch.get("target_youtube_id") is None else str(patch["target_youtube_id"]).strip()[:64]
        new_teaser_yt = cur["teaser_youtube_id"] if patch.get("teaser_youtube_id") is None else str(patch["teaser_youtube_id"]).strip()[:64]
        new_px = str(patch["pexels_api_key"]).strip()[:120] if str(patch.get("pexels_api_key") or "").strip() else cur["pexels_masked"]
        new_el = str(patch["elevenlabs_api_key"]).strip()[:120] if str(patch.get("elevenlabs_api_key") or "").strip() else cur["elevenlabs_masked"]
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
                   SET enabled = ?, brand_name = ?, voice_name = ?, target_minutes = ?,
                       review_before_publish = ?, target_youtube_id = ?, teaser_youtube_id = ?,
                       pexels_api_key = ?, elevenlabs_api_key = ?, publish_hour_utc = ?,
                       night_window_only = ?, publish_hour_ist = ?, enhance_4k = ?, output_resolution = ?, promo_cta = ?
                   WHERE id = 1""",
                (
                    1 if new_enabled else 0,
                    new_brand,
                    new_voice,
                    new_mins,
                    1 if new_review else 0,
                    new_yt,
                    new_teaser_yt,
                    new_px,
                    new_el,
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
        return {
            "settings": self.get_settings(),
            "runs": self.list_runs(),
            "voices": US_VOICES,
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

    def _fetch_live_tech_headlines(self) -> list[str]:
        headlines: list[str] = []
        try:
            r = requests.get(
                "https://news.google.com/rss/search?q=(Apple+OR+Nvidia+OR+OpenAI+OR+Google+OR+Microsoft+OR+Amazon+OR+Tesla+OR+Boeing)+AND+(billion+OR+outage+OR+lawsuit+OR+bug+OR+secret+OR+scandal)+when:14d&hl=en-US&gl=US&ceid=US:en",
                timeout=10,
                headers={"User-Agent": "BitLore-Engine/1.0"},
            )
            if r.ok:
                root = ET.fromstring(r.text)
                for item in root.findall("./channel/item")[:14]:
                    t = (item.findtext("title") or "").strip()
                    if t:
                        headlines.append(t[:140])
        except Exception:
            pass
        try:
            ids = requests.get("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=8).json()[:15]
            for sid in ids[:8]:
                item = requests.get(f"https://hacker-news.firebaseio.com/v0/item/{sid}.json", timeout=5).json()
                t = (item or {}).get("title") or ""
                if t:
                    headlines.append(t[:140])
        except Exception:
            pass
        return headlines

    def _gemini_json(self, prompt: str) -> dict[str, Any] | None:
        api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        if not api_key:
            return None
        for model_name in ("gemini-3.5-flash", "gemini-3.5-flash-lite"):
            try:
                import google.generativeai as genai

                genai.configure(api_key=api_key)
                model = genai.GenerativeModel(
                    model_name,
                    generation_config={"response_mime_type": "application/json", "temperature": 0.7},
                )
                resp = model.generate_content(prompt)
                return json.loads((resp.text or "").strip())
            except ImportError:
                break
            except Exception as exc:
                log.warning("Gemini SDK %s fallback (%s)", model_name, exc)

        for model_name in ("gemini-3.5-flash", "gemini-3.5-flash-lite"):
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                    params={"key": api_key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7},
                    },
                    timeout=60,
                )
                if r.ok:
                    parts = (r.json().get("candidates") or [{}])[0].get("content", {}).get("parts") or []
                    raw = "".join(str(p.get("text") or "") for p in parts).strip()
                    if raw:
                        return json.loads(raw)
            except Exception as exc:
                log.warning("Gemini longform REST %s fallback (%s)", model_name, exc)
        return None

    def pick_unique_topic(self, custom_topic: str = "") -> str:
        if custom_topic.strip():
            return custom_topic.strip()[:160]
        used = self._used_slugs()
        headlines = self._fetch_live_tech_headlines()
        if headlines:
            prompt = (
                "You are the growth producer for 'The BitLore', a viral USA YouTube documentary channel "
                "like Fern, MagnatesMedia, and Johnny Harris.\n"
                "Turn ONE of these fresh tech/business headlines into a HIGH-CTR, searchable YouTube title (<= 78 chars).\n"
                "CRITICAL CTR RULES:\n"
                "- MUST name a REAL famous company, person, or specific event (e.g. Apple, Nvidia, OpenAI, Google, Boeing, CrowdStrike, Amazon, Tesla, Sony, Knight Capital).\n"
                "- MUST include a concrete high-stakes number or contrast (e.g. $10B, 1 Line of Code, 45 Minutes, 700 Humans).\n"
                "- BANNED generic words: NEVER write 'Shadow Network', 'Silent War', 'Invisible Empire', 'Untold Dark Secret', or vague sci-fi clickbait without naming WHO.\n"
                "- Do NOT give stock/investing/medical advice.\n"
                f"Headlines: {json.dumps(headlines[:12])}\n"
                f"Avoid slugs: {json.dumps(list(used)[-20:])}\n"
                'Return JSON: {"topic": "..."}'
            )
            data = self._gemini_json(prompt)
            cand = str((data or {}).get("topic") or "").strip()
            if cand and _slugify(cand) not in used:
                return cand[:140]
        for seed in FALLBACK_MYSTERY_TOPICS:
            if _slugify(seed) not in used:
                return seed
        return f"Why Nvidia Gambled Everything on One Tiny Chip Architecture ({datetime.now(timezone.utc).strftime('%b %Y')})"

    def _build_storyboard(self, topic: str, target_minutes: int, brand_name: str, promo_cta: str) -> dict[str, Any]:
        # Chunked generation for 12-30 min videos keeps each Gemini prompt small and avoids truncation
        if target_minutes >= 12:
            num_acts = min(6, max(4, target_minutes // 4))
            outline_prompt = (
                f"Create a high-retention documentary outline for '{brand_name}' ({target_minutes} min YouTube video).\n"
                f"Topic: {topic}\n"
                f"Return strict JSON: {{\"video_title\":\"<=78 chars naming the real company/number\",\"thumbnail_headline\":\"2-4 PUNCHY WORDS\","
                f"\"thumbnail_sub\":\"3 word hook\",\"description\":\"2-sentence curiosity summary\","
                f"\"tags\":[\"t1\",...10],\"acts\":[{{\"act\":\"Name\",\"focus\":\"1-sentence mystery escalation\",\"query\":\"2-3 concrete filmable words like server room, stock floor, factory robot\"}}]}} ({num_acts} acts, no investing/medical advice)."
            )
            outline = self._gemini_json(outline_prompt) or {}
            acts = (outline.get("acts") or [])[:num_acts]
            all_beats: list[dict[str, Any]] = []
            if acts:
                for a_idx, act in enumerate(acts):
                    act_prompt = (
                        f"Write 4 consecutive 45-second documentary beats for Act {a_idx+1}: '{act.get('act','')}' ({act.get('focus','')}).\n"
                        f"Topic: {topic}. {'FIRST 15 SECONDS HOOK: Start straight inside a dramatic moment or dollar figure in sentence 1 with ZERO welcome intro, and ask an irresistible mystery question by sentence 3.' if a_idx == 0 else 'Maintain tension with concrete timestamps, facts, and open loops.'}\n"
                        "Return strict JSON: {\"beats\":[{\"chapter\":\"...\",\"headline\":\"4-6 word evidence headline\","
                        "\"evidence_quote\":\"1 crisp 14-word archival quote for yellow highlighter\",\"stat_badge\":\"e.g. $440M LOST\","
                        "\"visual_query\":\"2-4 concrete filmable words (e.g. stock trading floor, microchip wafer, jet engine factory)\",\"narration\":\"~95 spoken words\"}]}"
                    )
                    part = self._gemini_json(act_prompt) or {}
                    for b in (part.get("beats") or [])[:5]:
                        all_beats.append(b)
            if len(all_beats) >= 6:
                return {
                    "video_title": str(outline.get("video_title") or topic)[:92],
                    "thumbnail_headline": str(outline.get("thumbnail_headline") or "THE HIDDEN GLITCH")[:34],
                    "thumbnail_sub": str(outline.get("thumbnail_sub") or "SILENT TECH CASE")[:28],
                    "description": str(outline.get("description") or f"Inside {topic} by {brand_name}.").strip(),
                    "tags": [str(t)[:35] for t in (outline.get("tags") or ["tech mystery", "documentary", brand_name.lower()])][:15],
                    "beats": all_beats,
                    "promo_cta": promo_cta,
                }

        beat_count = max(4, min(20, int(round(target_minutes * 2))))
        words_per_beat = 105 if target_minutes >= 8 else 60
        prompt = (
            f"Write a gripping {target_minutes}-minute high-retention documentary script for '{brand_name}' (Topic: {topic}).\n"
            f"EXACTLY {beat_count} beats (~{words_per_beat} spoken words each). "
            "Beat 1 MUST open in sentence 1 inside a dramatic incident, specific date, or exact dollar number with ZERO welcome intro, and pose a sharp mystery question inside the first 15 seconds. No investing/medical advice.\n"
            "Return strict JSON: {\"video_title\":\"<=78 chars naming the real company/number\",\"thumbnail_headline\":\"2-4 PUNCHY WORDS\",\"thumbnail_sub\":\"3 word hook\","
            "\"description\":\"high-curiosity 2-sentence summary\",\"tags\":[\"tag1\",...10],\"beats\":[{\"chapter\":\"...\",\"headline\":\"4-6 words\","
            "\"evidence_quote\":\"12-word quote for yellow highlighter\",\"stat_badge\":\"e.g. $440M LOST\",\"visual_query\":\"2-4 concrete filmable words (e.g. trading floor, semiconductor cleanroom, city traffic)\",\"narration\":\"...\"}]}"
        )
        data = self._gemini_json(prompt)
        if data and isinstance(data.get("beats"), list) and len(data["beats"]) >= 3:
            beats = data["beats"][:20]
        else:
            beats = [
                {
                    "chapter": "The Trigger",
                    "headline": topic[:52],
                    "stat_badge": "CASE FILE #01",
                    "visual_query": "dark server room technology",
                    "narration": (
                        f"At first glance, {topic} looks like an impossible accident. "
                        "Yet hidden beneath millions of lines of everyday code and corporate incentives, a tiny overlooked detail was quietly ticking like a time bomb. "
                        "And within minutes, nobody inside the building could stop what happened next."
                    ),
                },
                {
                    "chapter": "The Hidden Architecture",
                    "headline": "Why Legacy Systems Break Silently",
                    "stat_badge": "99.9% BLIND SPOT",
                    "visual_query": "fiber optic data cables",
                    "narration": (
                        "Modern infrastructure relies on layers of legacy assumptions written decades ago. "
                        "Every time companies optimize for speed instead of resilience, silent single points of failure pile up behind clean user interfaces. "
                        "To outsiders everything looks seamless, until one edge case exposes the entire foundation."
                    ),
                },
                {
                    "chapter": "The Turning Point",
                    "headline": "45 Minutes That Changed The Rules",
                    "stat_badge": "CRITICAL FAILURE",
                    "visual_query": "software developer code screen",
                    "narration": (
                        "Engineers scrambled through logs as automated alerts flooded every dashboard simultaneously. "
                        "Each attempted hotfix triggered downstream cascades nobody had simulated in staging. "
                        "That single chain reaction forced an entire industry to rewrite how systems fail safely."
                    ),
                },
                {
                    "chapter": "What Comes Next",
                    "headline": "The Silent Lesson Inside Every App",
                    "stat_badge": "THE TAKEAWAY",
                    "visual_query": "futuristic city skyline night",
                    "narration": (
                        "Next time a major platform stumbles for a few minutes, remember this case file. "
                        "Nothing in software fails at random — it simply reveals the exact tradeoffs engineers made years before anyone noticed. "
                        f"Subscribe to {brand_name} for tomorrow's deep dive."
                    ),
                },
            ]
        return {
            "video_title": str((data or {}).get("video_title") or topic)[:92],
            "thumbnail_headline": str((data or {}).get("thumbnail_headline") or "THE HIDDEN GLITCH")[:34],
            "thumbnail_sub": str((data or {}).get("thumbnail_sub") or "SILENT TECH CASE")[:28],
            "description": str((data or {}).get("description") or f"Inside {topic} — an investigative case study by {brand_name}.").strip(),
            "tags": [str(t)[:35] for t in ((data or {}).get("tags") or ["tech mystery", "business documentary", "silicon valley", brand_name.lower()])][:15],
            "beats": beats,
            "promo_cta": promo_cta,
        }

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
            comm = edge_tts.Communicate(text, voice=chosen_voice, rate="+2%")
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
                            subs.append({"start": offset_s, "end": offset_s + max(0.25, dur_s), "text": txt})
            return subs

        normalized_voice = "en-US-AndrewNeural" if voice_name == "en-US-AndrewMultilingualNeural" else voice_name
        candidates = list(dict.fromkeys([normalized_voice, "en-US-AndrewNeural", "en-US-BrianNeural", "en-US-GuyNeural"]))
        last_exc: Exception | None = None
        for cand_voice in candidates:
            try:
                subs = asyncio.run(_run_tts(cand_voice))
                if out_mp3.is_file() and out_mp3.stat().st_size > 500:
                    return subs
            except Exception as exc:
                last_exc = exc
                log.warning("Edge TTS voice %s failed (%s), trying fallback...", cand_voice, exc)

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
            for nq in (q_short, "control room cleanroom", "satellite earth night", "supercomputer server engineering"):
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

        if prefer_archive:
            return _try_archive() or _try_nasa()
        return _try_nasa() or _try_archive()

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

    def _fetch_wikimedia_photo(
        self,
        query: str,
        out_jpg: Path,
        *,
        brand_name: str,
        chapter: str,
        stat_badge: str,
        seen_urls: set[str],
    ) -> bool:
        """Fetch a free landscape documentary photo from Wikimedia Commons and grade it cleanly to 1280x720."""
        headers = {"User-Agent": "BitLore-DocEngine/1.0 (https://clipcraft-ai-studio.pages.dev)"}
        queries = [query.strip(), " ".join(query.strip().split()[:2]), "server room data center", "circuit board macro", "new york stock exchange"]
        for q in dict.fromkeys(x for x in queries if x):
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
                    if any(bad in title_l for bad in ("wiki", "summit", "logo", "icon", "diagram", "banner", "poster", "flag", ".svg")):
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
                    if w >= 800 and w > h:
                        candidates.append((w, url))
                candidates.sort(reverse=True)
                for _, img_url in candidates[:3]:
                    img_res = requests.get(img_url, headers=headers, timeout=15)
                    if not img_res.ok or len(img_res.content) < 20_000:
                        continue
                    im = Image.open(BytesIO(img_res.content)).convert("RGB")
                    W, H = 1280, 720
                    scale = max(W / im.width, H / im.height)
                    nw, nh = int(im.width * scale), int(im.height * scale)
                    im = im.resize((nw, nh), Image.Resampling.LANCZOS)
                    left = max(0, (nw - W) // 2)
                    top = max(0, (nh - H) // 2)
                    im = im.crop((left, top, left + W, top + H))

                    # Subtle dark documentary film wash (keep clean theatrical frame without edge-clipped pills)
                    dark_wash = Image.new("RGBA", (W, H), (5, 9, 16, 86))
                    base_rgba = Image.alpha_composite(im.convert("RGBA"), dark_wash)
                    base_rgba.convert("RGB").save(out_jpg, "JPEG", quality=92)
                    seen_urls.add(img_url)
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
    ) -> None:
        """Build a Fern-style paper article dossier + animated yellow highlighter sweep overlay."""
        W, H = 1280, 720
        desk = Image.new("RGB", (W, H), (8, 10, 16))
        ddraw = ImageDraw.Draw(desk, "RGBA")
        for gx in range(0, W, 64):
            ddraw.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 10), width=1)
        for gy in range(0, H, 64):
            ddraw.line([(0, gy), (W, gy)], fill=(255, 255, 255, 10), width=1)

        # Realistic floating paper dossier card with soft drop shadow
        px0, py0, px1, py1 = 150, 56, W - 150, H - 156
        shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle([px0 + 14, py0 + 18, px1 + 14, py1 + 18], radius=10, fill=(0, 0, 0, 180))
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=22))
        comp = Image.alpha_composite(desk.convert("RGBA"), shadow)

        pdraw = ImageDraw.Draw(comp, "RGBA")
        pdraw.rounded_rectangle([px0, py0, px1, py1], radius=8, fill=(242, 239, 231, 255), outline=(210, 204, 192, 255), width=2)
        pdraw.rectangle([px0, py0, px1, py0 + 52], fill=(22, 26, 36, 255))

        f_hdr = _load_font(18, bold=True)
        f_title = _load_font(34, bold=True)
        f_body = _load_font(25, bold=False)
        f_stamp = _load_font(20, bold=True)

        pdraw.text((px0 + 28, py0 + 16), f"INTERNAL ARCHIVE  //  {chapter.upper()[:30]}", font=f_hdr, fill=(248, 250, 252))
        if stat_badge:
            st = stat_badge.upper()[:22]
            stb = pdraw.textbbox((0, 0), st, font=f_stamp)
            sw = (stb[2] - stb[0]) + 28
            pdraw.rounded_rectangle([px1 - sw - 24, py0 + 10, px1 - 24, py0 + 42], radius=6, fill=(225, 29, 72, 255))
            pdraw.text((px1 - sw - 10, py0 + 14), st, font=f_stamp, fill=(255, 255, 255))

        y_cur = py0 + 76
        for tline in textwrap.wrap(headline, width=42)[:2]:
            pdraw.text((px0 + 36, y_cur), tline, font=f_title, fill=(17, 24, 39, 255))
            y_cur += 44
        pdraw.line([(px0 + 36, y_cur + 6), (px1 - 36, y_cur + 6)], fill=(180, 174, 162, 255), width=2)

        y_body = y_cur + 24
        body_lines = textwrap.wrap(quote, width=54)[:4]
        hl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        hdraw = ImageDraw.Draw(hl, "RGBA")
        for b_idx, bline in enumerate(body_lines):
            if b_idx in (1, 2):
                bb = pdraw.textbbox((px0 + 36, y_body), bline, font=f_body)
                hdraw.rectangle([bb[0] - 6, bb[1] - 3, bb[2] + 8, bb[3] + 5], fill=(250, 204, 21, 145))
            pdraw.text((px0 + 36, y_body), bline, font=f_body, fill=(31, 41, 55, 255))
            y_body += 40

        comp.convert("RGB").save(base_png)
        hl_comp = Image.alpha_composite(comp, hl)
        h2 = ImageDraw.Draw(hl_comp, "RGBA")
        yb2 = y_cur + 24
        for b_idx, bline in enumerate(body_lines):
            if b_idx in (1, 2):
                h2.text((px0 + 36, yb2), bline, font=f_body, fill=(15, 23, 42, 255))
            yb2 += 40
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
    ) -> None:
        """Build an obsidian telemetry grid + animated rising bar chart overlay."""
        bg, acc1, acc2 = ACCENT_PALETTES[palette_idx % len(ACCENT_PALETTES)]
        W, H = 1280, 720
        base = Image.new("RGB", (W, H), (7, 10, 18))
        draw = ImageDraw.Draw(base, "RGBA")
        for gx in range(0, W, 64):
            draw.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 14), width=1)
        for gy in range(0, H, 64):
            draw.line([(0, gy), (W, gy)], fill=(255, 255, 255, 14), width=1)

        f_sm = _load_font(20, bold=True)
        f_head = _load_font(38, bold=True)
        f_kpi = _load_font(26, bold=True)
        draw.text((84, 52), f"{brand_name.upper()}  //  SYSTEM TELEMETRY  ·  {chapter.upper()[:24]}", font=f_sm, fill=acc1)
        draw.text((84, 88), " ".join(headline.split()[:8])[:54], font=f_head, fill=(248, 250, 252))
        if stat_badge:
            st = stat_badge.upper()[:26]
            tb = draw.textbbox((0, 0), st, font=f_kpi)
            draw.rounded_rectangle([84, 148, 84 + (tb[2] - tb[0]) + 36, 194], radius=10, fill=(244, 63, 94, 235))
            draw.text((102, 158), st, font=f_kpi, fill=(255, 255, 255))

        # Chart floor & Y-axis reference lines (sitting well above y=560 subtitle area)
        axis_y = 530
        draw.line([(120, axis_y), (W - 120, axis_y)], fill=(148, 163, 184, 180), width=3)
        for tick_y in (260, 350, 440):
            draw.line([(120, tick_y), (W - 120, tick_y)], fill=(148, 163, 184, 45), width=1)

        bars = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        bdraw = ImageDraw.Draw(bars, "RGBA")
        heights = [95, 145, 205, 265, 315]
        bar_w = 132
        gap = 56
        start_x = 180
        labels = ["T-30m", "T-15m", "TRIGGER", "CASCADE", "PEAK"]
        f_lbl = _load_font(18, bold=True)
        pts = []
        for idx_b, h_val in enumerate(heights):
            bx0 = start_x + idx_b * (bar_w + gap)
            bx1 = bx0 + bar_w
            by0 = axis_y - h_val
            col = (244, 63, 94, 235) if idx_b >= 3 else (acc1[0], acc1[1], acc1[2], 215)
            bdraw.rounded_rectangle([bx0, by0, bx1, axis_y], radius=10, fill=col)
            bdraw.text((bx0 + 24, axis_y - 32), labels[idx_b], font=f_lbl, fill=(255, 255, 255, 230))
            pts.append((bx0 + bar_w // 2, by0 - 14))
        for p_idx in range(len(pts) - 1):
            bdraw.line([pts[p_idx], pts[p_idx + 1]], fill=(250, 204, 21, 240), width=5)

        base.save(base_png)
        Image.alpha_composite(base.convert("RGBA"), bars).convert("RGB").save(bars_png)

    def _render_thumbnail(
        self,
        out_png: Path,
        brand_name: str,
        headline: str,
        sub: str,
        *,
        bg_photo_jpg: Path | None = None,
        stat_badge: str = "",
        quote: str = "",
    ) -> None:
        """Render a high-CTR fern/LEMMiNO documentary thumbnail with photo backdrop, tilted evidence dossier, and two-tone hook typography."""
        W, H = 1280, 720
        base = Image.new("RGB", (W, H), (6, 9, 16))
        if bg_photo_jpg and bg_photo_jpg.is_file():
            try:
                src = Image.open(bg_photo_jpg).convert("RGB")
                sw, sh = src.size
                scale = max(W / max(1, sw), H / max(1, sh))
                nw, nh = int(sw * scale), int(sh * scale)
                src = src.resize((nw, nh), Image.Resampling.LANCZOS)
                cx0 = max(0, (nw - W) // 2)
                cy0 = max(0, (nh - H) // 2)
                src = src.crop((cx0, cy0, cx0 + W, cy0 + H))
                src = ImageEnhance.Contrast(src).enhance(1.32)
                src = ImageEnhance.Color(src).enhance(0.52)
                base = ImageEnhance.Brightness(src).enhance(0.72)
            except Exception:
                pass
        else:
            gdraw = ImageDraw.Draw(base)
            gdraw.ellipse([-140, -120, 640, 620], fill=(120, 18, 38))
            gdraw.ellipse([700, 100, W + 240, H + 160], fill=(14, 72, 118))
            base = base.filter(ImageFilter.GaussianBlur(radius=110))

        # Left-to-right cinema readability gradient + subtle 4% telemetry grid
        grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        g_px = ImageDraw.Draw(grad)
        for x in range(W):
            t = x / float(W)
            a = int(248 if t < 0.38 else max(95, 248 - ((t - 0.38) / 0.62) * 153))
            g_px.line([(x, 0), (x, H)], fill=(7, 10, 18, a))
        for gx in range(0, W, 96):
            g_px.line([(gx, 0), (gx, H)], fill=(255, 255, 255, 14), width=1)
        for gy in range(0, H, 96):
            g_px.line([(0, gy), (W, gy)], fill=(255, 255, 255, 10), width=1)

        # Subtle red rim light top-left & cyan bottom-right
        rim = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        rdraw = ImageDraw.Draw(rim)
        rdraw.ellipse([-180, -160, 440, 420], fill=(225, 29, 72, 78))
        rdraw.ellipse([860, 380, W + 220, H + 200], fill=(14, 165, 233, 66))
        rim = rim.filter(ImageFilter.GaussianBlur(radius=95))

        comp = Image.alpha_composite(base.convert("RGBA"), grad)
        comp = Image.alpha_composite(comp, rim)

        # Tilted translucent evidence dossier card on the right half (x >= 775, clean margin from headline)
        card_w, card_h = 430, 480
        card = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
        cdraw = ImageDraw.Draw(card, "RGBA")
        cdraw.rounded_rectangle([0, 0, card_w - 1, card_h - 1], radius=16, fill=(246, 241, 229, 246), outline=(250, 204, 21, 225), width=3)
        cdraw.rectangle([0, 0, card_w, 54], fill=(17, 24, 39, 255))
        f_chdr = _load_font(18, bold=True)
        f_ctitle = _load_font(24, bold=True)
        f_cbody = _load_font(19, bold=False)
        cdraw.text((22, 16), "CONFIDENTIAL  //  EVIDENCE", font=f_chdr, fill=(250, 204, 21, 255))
        cdraw.text((22, 74), "DECLASSIFIED FILE #01", font=f_ctitle, fill=(15, 23, 42, 255))
        cdraw.line([(22, 114), (card_w - 22, 114)], fill=(180, 174, 160, 200), width=2)

        q_txt = (quote or "Internal records show the breach remained undetected for months across core infrastructure.").strip()
        qlines = textwrap.wrap(q_txt, width=31)[:5]
        qy = 134
        for qi, qline in enumerate(qlines):
            if qi in (1, 2):
                qb = cdraw.textbbox((22, qy), qline, font=f_cbody)
                cdraw.rectangle([qb[0] - 4, qb[1] - 2, qb[2] + 6, qb[3] + 4], fill=(250, 204, 21, 195))
            cdraw.text((22, qy), qline, font=f_cbody, fill=(20, 24, 35, 255))
            qy += 32

        # Redacted black censor bars + rising red trend graph inside dossier bottom
        cdraw.rectangle([22, 318, 225, 340], fill=(15, 23, 42, 235))
        cdraw.rectangle([240, 318, 392, 340], fill=(15, 23, 42, 235))
        cdraw.rectangle([22, 352, 310, 374], fill=(15, 23, 42, 235))
        g_pts = [(36, 446), (115, 434), (195, 418), (280, 396), (365, 352), (400, 316)]
        for gi in range(len(g_pts) - 1):
            cdraw.line([g_pts[gi], g_pts[gi + 1]], fill=(225, 29, 72, 245), width=6)
        if stat_badge:
            st_lbl = stat_badge.upper()[:20]
            sb_box = cdraw.textbbox((0, 0), st_lbl, font=f_chdr)
            cdraw.rounded_rectangle([card_w - (sb_box[2] - sb_box[0]) - 46, 408, card_w - 20, 448], radius=8, fill=(225, 29, 72, 240))
            cdraw.text((card_w - (sb_box[2] - sb_box[0]) - 33, 418), st_lbl, font=f_chdr, fill=(255, 255, 255, 255))

        rot_card = card.rotate(-3.8, expand=True, resample=Image.Resampling.BICUBIC)
        sh_card = Image.new("RGBA", rot_card.size, (0, 0, 0, 0))
        sh_alpha = rot_card.split()[3].point(lambda p: int(p * 0.55))
        sh_card.paste((0, 0, 0, 255), (0, 0), sh_alpha)
        sh_card = sh_card.filter(ImageFilter.GaussianBlur(radius=16))
        comp.paste(sh_card, (790, 122), sh_card)
        comp.paste(rot_card, (778, 110), rot_card)

        # Draw crisp HUD brackets, badge, headline (strictly <= 670px wide), and brand seal via RGB-safe overlay
        hud = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        draw = ImageDraw.Draw(hud, "RGBA")
        b_col = (250, 204, 21, 215)
        for x0, y0, dx, dy in ((28, 28, 36, 36), (W - 28, 28, -36, 36), (28, H - 28, 36, -36), (W - 28, H - 28, -36, -36)):
            draw.line([(x0, y0), (x0 + dx, y0)], fill=b_col, width=4)
            draw.line([(x0, y0), (x0, y0 + dy)], fill=b_col, width=4)

        f_sub = _load_font(28, bold=True)
        f_brand = _load_font(22, bold=True)

        sub_txt = (sub or stat_badge or "CLASSIFIED FILE").upper()[:24]
        stb = draw.textbbox((0, 0), sub_txt, font=f_sub)
        draw.rounded_rectangle([64, 78, 64 + (stb[2] - stb[0]) + 48, 132], radius=12, fill=(225, 29, 72, 248), outline=(255, 255, 255, 110), width=2)
        draw.text((88, 90), sub_txt, font=f_sub, fill=(255, 255, 255, 255))

        lines = textwrap.wrap((headline or "THE HIDDEN GLITCH").upper(), width=16)[:3]
        font_sz = 78
        f_main = _load_font(font_sz, bold=True)
        while font_sz > 48 and any((draw.textbbox((0, 0), ln, font=f_main)[2]) > 670 for ln in lines):
            font_sz -= 4
            f_main = _load_font(font_sz, bold=True)
        y = 178
        for li, line in enumerate(lines):
            txt_col = (250, 204, 21, 255) if li == len(lines) - 1 else (255, 255, 255, 255)
            draw.text((68, y + 6), line, font=f_main, fill=(0, 0, 0, 225))
            draw.text((64, y), line, font=f_main, fill=txt_col)
            y += int(font_sz * 1.24)

        seal_txt = f"{brand_name.upper()}  ·  DOCUMENTARIES"
        btb = draw.textbbox((0, 0), seal_txt, font=f_brand)
        seal_w = (btb[2] - btb[0]) + 42
        draw.rounded_rectangle([64, H - 90, 64 + seal_w, H - 46], radius=10, fill=(15, 23, 42, 220), outline=(250, 204, 21, 180), width=2)
        draw.text((85, H - 79), seal_txt, font=f_brand, fill=(250, 204, 21, 255))

        comp = Image.alpha_composite(comp, hud)
        comp.convert("RGB").save(out_png)

    def _write_srt(self, subs: list[dict[str, Any]], out_srt: Path, fallback_text: str, total_dur: float) -> None:
        def fmt_ts(sec: float) -> str:
            ms = int(round(max(0.0, sec) * 1000))
            h, ms = divmod(ms, 3600_000)
            m, ms = divmod(ms, 60_000)
            s, ms = divmod(ms, 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

        chunks: list[tuple[float, float, str]] = []
        if subs:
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
    ) -> None:
        dur = max(2.0, duration)
        srt_esc = str(srt_path).replace("\\", "/").replace(":", "\\:")
        res_map = {"1080p": (1920, 1080), "1440p": (2560, 1440), "4k": (3840, 2160)}
        out_w, out_h = res_map.get((output_resolution or "1440p").lower(), (2560, 1440)) if enhance_4k else (1280, 720)
        bar_top = max(36, round(out_h * 0.055))
        bar_bot = max(52, round(out_h * 0.080))
        scrim_h = max(88, round(out_h * 0.145))
        sub_style = (
            "FontName=DejaVu Sans,FontSize=18,Bold=1,"
            "PrimaryColour=&H00F8FAFC,OutlineColour=&H00050810,BackColour=&H96000000,"
            "BorderStyle=1,Outline=2.4,Shadow=1.4,MarginV=30"
        )

        def _zoom_filter(frames: int, zoom_in: bool) -> str:
            z = "min(zoom+0.0022,1.22)" if zoom_in else "if(eq(on,1),1.20,max(1.001,zoom-0.0018))"
            return f"zoompan=z='{z}':d={max(24, frames)}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1280x720:fps=24"

        has_broll = bool((pexels_mp4 and pexels_mp4.is_file()) or (photo_jpg and photo_jpg.is_file()))
        trans = ("wiperight", "wipeup", "slideright", "fadeblack")[idx % 4]
        cut_trans = ("fadeblack", "slideright", "wipeleft", "zoomin")[idx % 4]

        # Audio mix (normalize=0 so BGM & SFX stay clearly audible + sidechain ducking + 4K compressor/limiter!)
        if has_broll and dur >= 14.0:
            mid1_ms = max(100, int((dur * 0.42 - 0.20) * 1000))
            mid2_ms = max(200, int((dur * 0.76 - 0.20) * 1000))
            sfx_chain = (
                f"[3:a]volume=0.58,asplit=3[s1][s2][s3];"
                f"[s2]adelay={mid1_ms}|{mid1_ms}[s2d];"
                f"[s3]adelay={mid2_ms}|{mid2_ms}[s3d];"
                "[s1][s2d][s3d]amix=inputs=3:normalize=0[sfx];"
            )
        elif has_broll and dur >= 8.5:
            mid_ms = max(100, int((dur * 0.52 - 0.20) * 1000))
            sfx_chain = (
                f"[3:a]volume=0.58,asplit=2[s1][s2];"
                f"[s2]adelay={mid_ms}|{mid_ms}[s2d];"
                "[s1][s2d]amix=inputs=2:normalize=0[sfx];"
            )
        else:
            sfx_chain = "[3:a]volume=0.58[sfx];"

        audio_filter = (
            "[1:a]volume=1.0,asplit=2[vo_sc][vo_mix];"
            "[2:a]volume=0.28[bgm_raw];"
            "[bgm_raw][vo_sc]sidechaincompress=threshold=0.04:ratio=2.8:attack=35:release=320[bgm];"
            f"{sfx_chain}"
            "[vo_mix][bgm][sfx]amix=inputs=3:duration=first:dropout_transition=2:normalize=0,"
            "acompressor=threshold=0.125:ratio=2:makeup=1.25,alimiter=limit=0.95:level=0[aout]"
        )

        # Auto 4K Polish Filter + Movie-grade finishing (Lanczos upscale + unsharp + film LUT + grain + cinema bars + CAPITAL subtitles)
        scale_4k = f"scale={out_w}:{out_h}:flags=lanczos+accurate_rnd+full_chroma_int," if (out_w != 1280 or out_h != 720) else ""
        polish_4k = (
            f"{scale_4k}"
            "hqdn3d=0.9:0.7:1.5:1.2,"
            "unsharp=5:5:0.85:3:3:0.40,"
            "eq=contrast=1.10:saturation=0.94:brightness=-0.02,"
            if enhance_4k
            else "eq=contrast=1.10:saturation=0.84:brightness=-0.03,"
        )
        fx_finish = (
            f"{polish_4k}"
            "colorbalance=rs=-0.04:gs=-0.01:bs=0.06:rm=0.02:gm=-0.01:bm=-0.03:rh=0.05:gh=0.01:bh=-0.04,"
            "vignette=PI/4,"
            "noise=alls=3:allf=t,"
            f"drawbox=x=0:y=ih-{bar_bot + scrim_h}:w=iw:h={scrim_h}:color=black@0.44:t=fill,"
            f"drawbox=x=0:y=0:w=iw:h={bar_top}:color=black:t=fill,"
            f"drawbox=x=0:y=ih-{bar_bot}:w=iw:h={bar_bot}:color=black:t=fill,"
            f"subtitles='{srt_esc}':force_style='{sub_style}',"
            "setsar=1,format=yuv420p"
        )
        v_crf = "17" if enhance_4k else "22"
        a_br = "256k" if enhance_4k else "192k"

        if has_broll and dur >= 14.0:
            # 3-shot high-retention pacing (~5-12s per shot) with smooth xfade transitions + SFX hits
            cut_xf = 0.35
            dur_a = round(dur * 0.42 + cut_xf, 2)
            dur_b = round(dur * 0.34 + cut_xf, 2)
            dur_c = round(max(2.5, dur - (dur * 0.76) + cut_xf), 2)
            frames_a = int(dur_a * 24) + 6
            xf_dur = round(min(1.3, max(0.55, dur_b * 0.32)), 2)

            if pexels_mp4 and pexels_mp4.is_file():
                broll_in = ["-stream_loop", "-1", "-t", f"{max(dur_a, dur_c) + 1.2:.2f}", "-i", str(pexels_mp4)]
                broll_a = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,fps=24,eq=contrast=1.10:saturation=0.84:brightness=-0.04,unsharp=5:5:0.45:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"
                broll_c = "scale=1536:864:force_original_aspect_ratio=increase,crop=1280:720,fps=24,eq=contrast=1.16:saturation=0.76:brightness=-0.06,unsharp=5:5:0.55:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"
            else:
                broll_in = ["-loop", "1", "-framerate", "24", "-t", f"{max(dur_a, dur_c) + 1.2:.2f}", "-i", str(photo_jpg)]
                broll_a = f"{_zoom_filter(frames_a, zoom_in=(idx % 4 < 2))},eq=contrast=1.10:saturation=0.82:brightness=-0.05,unsharp=5:5:0.45:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"
                broll_c = "scale=1480:-1,crop=1280:720:x='min(200,t*16)':y='ih/2-360',fps=24,eq=contrast=1.16:saturation=0.74:brightness=-0.07,unsharp=5:5:0.55:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"

            anim_in = [
                "-loop", "1", "-framerate", "24", "-t", f"{dur_b:.2f}", "-i", str(visual_base_png),
                "-loop", "1", "-framerate", "24", "-t", f"{dur_b:.2f}", "-i", str(visual_anim_png),
            ]
            off1 = round(dur_a - cut_xf, 2)
            off2 = round(off1 + dur_b - cut_xf, 2)
            fc = (
                "[0:v]split=2[b0][b1];"
                f"[b0]{broll_a},trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                "[4:v]scale=1280:720,fps=24,format=yuv420p,setsar=1,settb=AVTB[v_b];"
                "[5:v]scale=1280:720,fps=24,format=yuv420p,setsar=1,settb=AVTB[v_f];"
                f"[v_b][v_f]xfade=transition={trans}:duration={xf_dur:.2f}:offset=0.25,trim=duration={dur_b:.2f},setpts=PTS-STARTPTS,settb=AVTB[vb];"
                f"[b1]{broll_c},trim=duration={dur_c:.2f},setpts=PTS-STARTPTS[vc];"
                f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f}[vab];"
                f"[vab][vc]xfade=transition=fadeblack:duration={cut_xf:.2f}:offset={off2:.2f},{fx_finish}[v];"
                f"{audio_filter}"
            )
            cmd = (
                ["ffmpeg", "-y"]
                + broll_in
                + ["-i", str(audio_mp3), "-stream_loop", "-1", "-i", str(ambient_bed), "-i", str(whoosh_sfx)]
                + anim_in
                + [
                    "-filter_complex", fc, "-map", "[v]", "-map", "[aout]", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", v_crf, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", a_br, "-ar", "48000", "-ac", "2", "-movflags", "+faststart", "-shortest",
                    str(out_mp4),
                ]
            )
        elif has_broll and dur >= 8.5:
            # Fast 2-shot visual cut (~4-7s each) with xfade transition + SFX
            cut_xf = 0.35
            dur_a = round(dur * 0.52 + cut_xf, 2)
            dur_b = round(max(2.5, dur - (dur * 0.52)), 2)
            frames_a = int(dur_a * 24) + 6
            frames_b = int(dur_b * 24) + 6
            broll_first = (idx % 2 == 0)
            b_dur = dur_a if broll_first else dur_b
            anim_dur = dur_b if broll_first else dur_a
            xf_dur = round(min(1.3, max(0.55, anim_dur * 0.32)), 2)

            if pexels_mp4 and pexels_mp4.is_file():
                broll_in = ["-stream_loop", "-1", "-t", f"{b_dur:.2f}", "-i", str(pexels_mp4)]
                broll_vf = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,fps=24,eq=contrast=1.10:saturation=0.84:brightness=-0.04,unsharp=5:5:0.45:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"
            else:
                broll_in = ["-loop", "1", "-framerate", "24", "-t", f"{b_dur:.2f}", "-i", str(photo_jpg)]
                broll_vf = f"{_zoom_filter(frames_a if broll_first else frames_b, zoom_in=(idx % 4 < 2))},eq=contrast=1.10:saturation=0.82:brightness=-0.05,unsharp=5:5:0.45:5:5:0.0,format=yuv420p,setsar=1,settb=AVTB"

            anim_in = [
                "-loop", "1", "-framerate", "24", "-t", f"{anim_dur:.2f}", "-i", str(visual_base_png),
                "-loop", "1", "-framerate", "24", "-t", f"{anim_dur:.2f}", "-i", str(visual_anim_png),
            ]
            anim_fc = (
                "[4:v]scale=1280:720,fps=24,format=yuv420p,setsar=1,settb=AVTB[v_b];"
                "[5:v]scale=1280:720,fps=24,format=yuv420p,setsar=1,settb=AVTB[v_f];"
            )
            off1 = round(dur_a - cut_xf, 2)
            if broll_first:
                fc = (
                    f"[0:v]{broll_vf},trim=duration={dur_a:.2f},setpts=PTS-STARTPTS[va];"
                    f"{anim_fc}"
                    f"[v_b][v_f]xfade=transition={trans}:duration={xf_dur:.2f}:offset=0.25,trim=duration={dur_b:.2f},setpts=PTS-STARTPTS,settb=AVTB[vb];"
                    f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f},{fx_finish}[v];"
                    f"{audio_filter}"
                )
            else:
                fc = (
                    f"{anim_fc}"
                    f"[v_b][v_f]xfade=transition={trans}:duration={xf_dur:.2f}:offset=0.25,trim=duration={dur_a:.2f},setpts=PTS-STARTPTS,settb=AVTB[va];"
                    f"[0:v]{broll_vf},trim=duration={dur_b:.2f},setpts=PTS-STARTPTS[vb];"
                    f"[va][vb]xfade=transition={cut_trans}:duration={cut_xf:.2f}:offset={off1:.2f},{fx_finish}[v];"
                    f"{audio_filter}"
                )
            cmd = (
                ["ffmpeg", "-y"]
                + broll_in
                + ["-i", str(audio_mp3), "-stream_loop", "-1", "-i", str(ambient_bed), "-i", str(whoosh_sfx)]
                + anim_in
                + [
                    "-filter_complex", fc, "-map", "[v]", "-map", "[aout]", "-t", f"{dur:.2f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", v_crf, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", a_br, "-ar", "48000", "-ac", "2", "-movflags", "+faststart", "-shortest",
                    str(out_mp4),
                ]
            )
        else:
            xf_dur = round(min(1.4, max(0.5, dur * 0.35)), 2)
            fc = (
                "[0:v]scale=1280:720,fps=24,format=yuv420p,setsar=1,settb=AVTB[v_b];"
                "[4:v]scale=1280:720,fps=24,format=yuv420p,setsar=1,settb=AVTB[v_f];"
                f"[v_b][v_f]xfade=transition={trans}:duration={xf_dur:.2f}:offset=0.25,trim=duration={dur:.2f},setpts=PTS-STARTPTS,{fx_finish}[v];"
                f"{audio_filter}"
            )
            cmd = [
                "ffmpeg", "-y", "-loop", "1", "-framerate", "24", "-t", f"{dur:.2f}", "-i", str(visual_base_png),
                "-i", str(audio_mp3), "-stream_loop", "-1", "-i", str(ambient_bed), "-i", str(whoosh_sfx),
                "-loop", "1", "-framerate", "24", "-t", f"{dur:.2f}", "-i", str(visual_anim_png),
                "-filter_complex", fc, "-map", "[v]", "-map", "[aout]", "-t", f"{dur:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", v_crf, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", a_br, "-ar", "48000", "-ac", "2", "-movflags", "+faststart", "-shortest",
                str(out_mp4),
            ]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=240)

    def _create_teaser_shorts(self, run_dir: Path, long_mp4: Path, duration: float, brand_name: str, video_title: str) -> str:
        """Cut 2 vertical 9:16 teaser Shorts from Hook + Climax beats for @The_BitLore & @CastVaultHQ funnel."""
        teaser_job_id = f"lf{uuid.uuid4().hex[:30]}"
        clips_dir = self.jobs_dir / teaser_job_id / "clips_with_captions"
        clips_dir.mkdir(parents=True, exist_ok=True)
        offsets = [0.0, max(0.0, duration * 0.45)] if duration >= 45 else [0.0]

        overlay_png = run_dir / "teaser_overlay.png"
        ov = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(ov)
        badge_font = _load_font(34, bold=True)
        sub_font = _load_font(28, bold=True)
        handle_slug = re.sub(r"\s+", "_", brand_name.strip()) or "The_BitLore"
        pill_text = f"FULL EPISODE ON @{handle_slug}"
        pb = odraw.textbbox((0, 0), pill_text, font=badge_font)
        tw = (pb[2] - pb[0]) + 72
        px0 = (1080 - tw) // 2
        odraw.rounded_rectangle([px0, 210, px0 + tw, 286], radius=24, fill=(14, 165, 233, 230))
        odraw.text((px0 + 36, 228), pill_text, font=badge_font, fill=(255, 255, 255, 255))
        cta_txt = "Tap Channel -> Full 11-Min Investigation"
        cb = odraw.textbbox((0, 0), cta_txt, font=sub_font)
        cw = (cb[2] - cb[0]) + 64
        cx0 = (1080 - cw) // 2
        odraw.rounded_rectangle([cx0, 1620, cx0 + cw, 1684], radius=20, fill=(10, 14, 24, 215), outline=(250, 204, 21, 200), width=2)
        odraw.text((cx0 + 32, 1636), cta_txt, font=sub_font, fill=(254, 240, 138, 255))
        ov.save(overlay_png)

        created_clips = []
        for idx, start_s in enumerate(offsets, 1):
            clip_len = min(32.0, max(4.0, duration - start_s))
            if clip_len < 4.0:
                continue
            out_clip = clips_dir / f"clip_{idx}_captioned.mp4"
            fc = (
                "[0:v]split=2[bg][fg];"
                "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=24:4,eq=brightness=-0.12[blurred];"
                "[fg]scale=1080:-2[sharp];"
                "[blurred][sharp]overlay=(W-w)/2:(H-h)/2[mid];"
                "[mid][1:v]overlay=0:0[v]"
            )
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", f"{start_s:.2f}", "-t", f"{clip_len:.2f}",
                    "-i", str(long_mp4), "-i", str(overlay_png),
                    "-filter_complex", fc, "-map", "[v]", "-map", "0:a",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "160k", str(out_clip),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
            created_clips.append({"number": idx, "title": f"{video_title[:70]} (Part {idx}) #Shorts"})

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

    def enqueue_episode(self, custom_topic: str = "") -> dict[str, Any]:
        topic = self.pick_unique_topic(custom_topic=custom_topic)
        run_id = uuid.uuid4().hex[:16]
        now_iso = _now_iso()
        with self._connect() as db:
            db.execute(
                """INSERT INTO longform_runs (
                       id, topic_title, topic_slug, video_title, status, stage, progress, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, 'queued', 'Queued for BitLore documentary build...', 5, ?, ?)""",
                (run_id, topic, _slugify(topic), topic, now_iso, now_iso),
            )
        threading.Thread(
            target=self._run_episode,
            args=(run_id, topic),
            name=f"longform-{run_id[:8]}",
            daemon=True,
        ).start()
        return self.get_run(run_id) or {"id": run_id, "topic_title": topic}

    def _run_episode(self, run_id: str, topic: str) -> None:
        with self._render_sem:
            cfg = self.get_settings(mask_secrets=False)
            run_dir = self.long_dir / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            try:
                self._set_run_state(run_id, status="generating", stage="Writing investigative storyboard...", progress=15)
                sb = self._build_storyboard(topic, cfg["target_minutes"], cfg["brand_name"], cfg["promo_cta"])
                beats = sb["beats"]
                self._set_run_state(
                    run_id,
                    video_title=sb["video_title"],
                    stage=f"Generating {len(beats)} narrated documentary scenes...",
                    progress=30,
                    metadata_json=json.dumps(sb),
                )

                scene_files: list[Path] = []
                chapters: list[dict[str, Any]] = []
                seen_photo_urls: set[str] = set()
                whoosh_sfx = self._ensure_whoosh_sfx()
                cursor_sec = 0.0

                for i, beat in enumerate(beats):
                    aud_path = run_dir / f"beat_{i:02d}.mp3"
                    srt_path = run_dir / f"beat_{i:02d}.srt"
                    v_base_png = run_dir / f"vbase_{i:02d}.png"
                    v_anim_png = run_dir / f"vanim_{i:02d}.png"
                    px_mp4 = run_dir / f"px_{i:02d}.mp4"
                    photo_jpg = run_dir / f"photo_{i:02d}.jpg"
                    scene_mp4 = run_dir / f"scene_{i:02d}.mp4"

                    narration = str(beat.get("narration") or topic).strip()
                    subs = self._synthesize_beat_audio(
                        narration,
                        aud_path,
                        voice_name=cfg["voice_name"],
                        elevenlabs_key=cfg["elevenlabs_masked"],
                        elevenlabs_voice=cfg["elevenlabs_voice_id"],
                    )
                    dur = _ffprobe_duration(aud_path)
                    chapters.append({"time": int(cursor_sec), "label": str(beat.get("chapter") or f"Part {i+1}")[:50]})
                    cursor_sec += dur

                    self._write_srt(subs, srt_path, narration, dur)
                    vquery = str(beat.get("visual_query") or "technology dark")
                    got_px = (
                        self._fetch_pexels_clip(vquery, px_mp4, cfg["pexels_masked"], seen_urls=seen_photo_urls)
                        if (cfg["pexels_masked"] or os.environ.get("PIXABAY_API_KEY"))
                        else False
                    )
                    if not got_px and (i % 3 != 2):
                        # Free zero-key HD moving B-Roll (NASA & Archive.org Prelinger) on 2 out of 3 beats
                        got_px = self._fetch_public_domain_video(vquery, px_mp4, seen_urls=seen_photo_urls, prefer_archive=(i % 3 == 1))
                    got_photo = False
                    if not got_px:
                        got_photo = self._fetch_wikimedia_photo(
                            vquery,
                            photo_jpg,
                            brand_name=cfg["brand_name"],
                            chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                            stat_badge=str(beat.get("stat_badge") or ""),
                            seen_urls=seen_photo_urls,
                        )

                    # Alternate Fern-style Yellow Highlighter Document Scan and Animated Growing Bar Chart
                    if i % 2 == 0:
                        quote_txt = str(beat.get("evidence_quote") or narration[:155]).strip()
                        self._render_fern_document_pair(
                            v_base_png,
                            v_anim_png,
                            brand_name=cfg["brand_name"],
                            chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                            stat_badge=str(beat.get("stat_badge") or ""),
                            headline=str(beat.get("headline") or sb["video_title"]),
                            quote=quote_txt,
                        )
                    else:
                        self._render_fern_chart_pair(
                            v_base_png,
                            v_anim_png,
                            brand_name=cfg["brand_name"],
                            chapter=str(beat.get("chapter") or f"ACT {i+1}"),
                            stat_badge=str(beat.get("stat_badge") or ""),
                            headline=str(beat.get("headline") or sb["video_title"]),
                            palette_idx=i,
                        )

                    mood_idx = 0 if i < max(1, len(beats) // 3) else (1 if i < max(2, (2 * len(beats)) // 3) else 2)
                    ambient_bed = self._ensure_ambient_bed(mood_idx)
                    self._render_scene_mp4(
                        idx=i,
                        audio_mp3=aud_path,
                        ambient_bed=ambient_bed,
                        whoosh_sfx=whoosh_sfx,
                        duration=dur,
                        pexels_mp4=px_mp4 if got_px else None,
                        photo_jpg=photo_jpg if got_photo else None,
                        visual_base_png=v_base_png,
                        visual_anim_png=v_anim_png,
                        srt_path=srt_path,
                        out_mp4=scene_mp4,
                        enhance_4k=bool(cfg.get("enhance_4k", True)),
                        output_resolution=str(cfg.get("output_resolution") or "1440p"),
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
                hero_photo = run_dir / "photo_00.jpg"
                b0 = beats[0] if beats else {}
                self._render_thumbnail(
                    thumb_png,
                    cfg["brand_name"],
                    sb["thumbnail_headline"],
                    sb["thumbnail_sub"],
                    bg_photo_jpg=hero_photo if hero_photo.is_file() else None,
                    stat_badge=str(b0.get("stat_badge") or ""),
                    quote=str(b0.get("evidence_quote") or ""),
                )

                self._set_run_state(run_id, stage="Slicing 2 vertical Teaser Shorts...", progress=92)
                teaser_job_id = self._create_teaser_shorts(run_dir, final_mp4, total_dur, cfg["brand_name"], sb["video_title"])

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
        chapters = run.get("chapters") or []
        chap_lines = "\n".join(
            f"{c['time'] // 60:02d}:{c['time'] % 60:02d} {c['label']}" for c in chapters
        )
        desc_parts = [sb.get("description") or run["video_title"]]
        if chap_lines:
            desc_parts.append("Chapters:\n" + chap_lines)
        if cfg["promo_cta"]:
            desc_parts.append(cfg["promo_cta"])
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
        created_long = self.social_publisher.create_or_publish(
            job_id=run_id,
            clip_number=1,
            platforms=["youtube"],
            title=run["video_title"][:98],
            description=full_desc,
            tags=sb.get("tags") or ["tech", "business", "documentary", cfg["brand_name"].lower()],
            hashtags=f"#{cfg['brand_name']} #TechMystery #Documentary",
            privacy_status="public",
            category_id="28",
            created_by="longform",
            target_accounts={"youtube": target_yt} if target_yt else None,
            post_type="long",
            media_path=run["video_path"],
            thumbnail_path=run.get("thumbnail_path") or "",
            publish_at=long_pub_at,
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
                    self.social_publisher.create_or_publish(
                        job_id=teaser_job,
                        clip_number=c_no,
                        platforms=["youtube"],
                        title=f"{run['video_title'][:65]} (Part {c_no}) 🤯 #Shorts",
                        description=short_desc,
                        tags=["shorts", cfg["brand_name"].lower(), "techmystery", "documentary", "business"],
                        hashtags="#Shorts #Tech #Documentary",
                        privacy_status="public",
                        created_by="longform_teaser",
                        target_accounts={"youtube": dest_id} if dest_id else None,
                        publish_at=pub_ts,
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
    voice_name: str | None = Field(default=None, max_length=80)
    target_minutes: int | None = Field(default=None, ge=2, le=30)
    review_before_publish: bool | None = None
    target_youtube_id: str | None = Field(default=None, max_length=64)
    teaser_youtube_id: str | None = Field(default=None, max_length=64)
    pexels_api_key: str | None = Field(default=None, max_length=120)
    elevenlabs_api_key: str | None = Field(default=None, max_length=120)
    publish_hour_utc: int | None = Field(default=None, ge=0, le=23)
    night_window_only: bool | None = None
    publish_hour_ist: int | None = Field(default=None, ge=0, le=23)
    enhance_4k: bool | None = None
    output_resolution: str | None = Field(default=None, max_length=12)
    promo_cta: str | None = Field(default=None, max_length=300)


class LongFormGenerateRequest(BaseModel):
    topic: str = Field(default="", max_length=160)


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
        run = engine.enqueue_episode(custom_topic=body.topic)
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
    def longform_thumbnail(run_id: str):
        run = engine.get_run(run_id)
        if not run or not run.get("thumbnail_path") or not Path(run["thumbnail_path"]).is_file():
            raise HTTPException(404, "Thumbnail not found")
        return FileResponse(run["thumbnail_path"], media_type="image/png", filename=f"bitlore_{run_id}_thumb.png", content_disposition_type="inline")

    return router
