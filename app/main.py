"""AI Creator Studio backend. Run: python -m uvicorn app.main:app --host 127.0.0.1 --port 8001"""

from __future__ import annotations


import json
import math
import os
import hmac
import hashlib
import base64

import logging

import re
import html
import textwrap

import signal
import subprocess
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal, Optional
from zipfile import ZipFile

import sys
import collections
import traceback
from app.queue_manager import job_queue, get_system_metrics, log_system_error, get_db

import uuid
import time
from threading import BoundedSemaphore, Lock, Timer
from concurrent.futures import ThreadPoolExecutor, as_completed
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from urllib.parse import urljoin, urlparse
from urllib.request import Request as UrlRequest, urlopen
from urllib.error import URLError


from fastapi import FastAPI, HTTPException, Request, Response, Depends, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware

from fastapi.responses import FileResponse, RedirectResponse
from starlette.background import BackgroundTask

from pydantic import BaseModel, Field
from app.services.transcription import TranscriptionService
from app.workers.highlight_detector import (
    _build_dialogue_units,
    _snap_to_segment_bounds,
    detect_highlights,
)
from app.auto_edit import (
    auto_frame,
    build_smart_face_crop_expr,
    detect_clip_face_center,
    detect_face_timeline,
    detect_webcam_box,
)
from app.social_publisher import SocialPublisher
from app.autopilot import AutopilotEngine
from app.music_visuals import (
    build_music_glow_clipping_overlay_png,
    detect_music_emotion,
    devanagari_to_roman,
    render_music_visual_short,
    transcribe_roman_hindi_lyrics,
)


BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env_file(env_path: Path) -> None:
    """Load key=value pairs from .env without overriding existing environment variables."""
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=False)
        return
    except Exception:
        pass
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, val)
    except OSError:
        pass


_load_env_file(BASE_DIR / ".env")

DOWNLOADS = BASE_DIR / "downloads"

DOWNLOADS.mkdir(parents=True, exist_ok=True)

JOBS = DOWNLOADS / "jobs"

JOBS.mkdir(parents=True, exist_ok=True)

YT_CACHE = DOWNLOADS / "yt_cache"
YT_CACHE.mkdir(parents=True, exist_ok=True)

log = logging.getLogger("creator_studio")

app = FastAPI(title="Atronix Clipping API", version="2.1")

# Configure CORS origins
cors_origins_raw = os.environ.get("CORS_ORIGINS") or os.environ.get("FRONTEND_URL") or ""
custom_origins = [o.strip() for o in cors_origins_raw.split(",") if o.strip()]

default_origins = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:5175",
    "http://localhost:5175",
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://203.174.18.94",
    "http://203.174.18.94:80",
    "http://203.174.18.94:8001",
    "http://203.174.18.94:5173",
    "https://clipcraft-ai-studio.pages.dev",
]

allowed_origins = list(default_origins)
for origin in custom_origins:
    if origin not in allowed_origins:
        allowed_origins.append(origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins if "*" not in custom_origins else ["*"],
    allow_origin_regex=os.environ.get("CORS_ORIGIN_REGEX", r"^https://.*\.pages\.dev$|^https://.*\.onrender\.com$") if "*" not in custom_origins else None,
    allow_credentials=False if "*" in custom_origins else True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# In-memory sliding window rate limiter
_rate_limits = collections.defaultdict(list)
_rate_lock = Lock()

@app.middleware("http")
async def rate_limit_and_metrics_middleware(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api/"):
        return await call_next(request)

    # Record traffic visit for live analytics (exclude admin polling & analytics beacon)
    if not path.startswith("/api/admin/") and path != "/api/analytics/visit":
        job_queue.record_visit()

    # Rate limiting for API protection
    client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "127.0.0.1")
    now = time.time()
    
    is_submission = path in ["/api/process-video", "/api/process-upload"]
    window = 300 if is_submission else 60
    max_requests = 12 if is_submission else 240

    with _rate_lock:
        key = f"{client_ip}:{path if is_submission else 'api'}"
        timestamps = [t for t in _rate_limits[key] if now - t < window]
        if len(timestamps) >= max_requests:
            return Response(
                content=json.dumps({"detail": "Rate limit exceeded. Please wait a moment before trying again."}),
                status_code=429,
                media_type="application/json",
                headers={"Retry-After": "30"}
            )
        timestamps.append(now)
        _rate_limits[key] = timestamps

    return await call_next(request)

_transcriber = None


ExportQuality = Literal["compact", "standard", "high", "sprint"]
EXPORT_CRF = {"compact": 24, "standard": 19, "high": 16, "sprint": 22}


ClipTemplate = Literal["classic", "clean", "viral", "creator", "studio"]
CLIP_TEMPLATES = {
    "classic": ("free", "Karaoke", "Arial Black", "#FACC15", "none", "crop"),
    "clean": ("free", "Minimal Style", "Inter", "#FFFFFF", "fade_in", "fit"),
    "viral": ("mini", "Viral Shorts", "Arial Black", "#22C55E", "pop", "crop"),
    "creator": ("mini", "Creator Style", "Poppins", "#A855F7", "bounce", "fit"),
    "studio": ("pro", "Minimal Style", "Montserrat", "#FFFFFF", "fade_in", "crop"),
}


class YoutubeSource(BaseModel):
    url: str = Field(min_length=8, max_length=2048)


class ManualClipRange(BaseModel):
    start: str | float | int
    end: str | float | int
    hook_title: str | None = Field(default=None, max_length=65)


def parse_timestamp_seconds(val: str | float | int) -> float:
    """Parse 'HH:MM:SS', 'MM:SS', or seconds into float seconds >= 0."""
    if isinstance(val, (int, float)):
        sec = float(val)
        if sec < 0 or not math.isfinite(sec):
            raise ValueError("Invalid timestamp")
        return sec
    raw = str(val or "").strip()
    if not raw:
        raise ValueError("Empty timestamp")
    if ":" not in raw:
        sec = float(raw)
        if sec < 0 or not math.isfinite(sec):
            raise ValueError("Invalid timestamp")
        return sec
    parts = raw.split(":")
    if len(parts) > 3:
        raise ValueError("Too many colons in timestamp")
    nums = [float(p.strip()) for p in parts]
    if any(n < 0 or not math.isfinite(n) for n in nums):
        raise ValueError("Negative timestamp")
    if len(nums) == 2:
        return nums[0] * 60.0 + nums[1]
    return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]


ReactionPosition = Literal["auto", "custom", "top-left", "mid-left", "top-right", "mid-right", "bottom-left", "bottom-right", "top-half"]
LogoPosition = Literal["top-right", "top-left", "top-center", "bottom-right", "bottom-left", "bottom-center", "custom"]
LogoBlendMode = Literal["normal", "overlay", "softlight", "screen", "lighten", "hardlight", "multiply"]


class VideoRequest(BaseModel):
    template: ClipTemplate | None = None
    framing: Literal["fit", "crop", "smart", "split"] | None = None
    reaction_position: ReactionPosition = "auto"
    reaction_box: list[float] | None = Field(default=None, min_length=4, max_length=4)
    game_box: list[float] | None = Field(default=None, min_length=4, max_length=4)
    split_ratio: float = Field(default=0.50, ge=0.25, le=0.70)
    caption_y_pct: float | None = Field(default=None, ge=8.0, le=92.0)
    caption_scale: float | None = Field(default=None, ge=0.6, le=1.8)
    cinematic: bool = False
    quality: ExportQuality = "standard"

    url: str = Field(min_length=8, max_length=2048)

    max_clips: int = Field(default=3, ge=1, le=15)
    target_clip_seconds: int = Field(default=0, ge=0, le=180)
    min_clip_seconds: int = Field(default=0, ge=0, le=180)
    max_clip_seconds: int = Field(default=0, ge=0, le=180)
    processing_mode: str = "auto"
    hook_start: float | None = None
    manual_ranges: list[ManualClipRange] = Field(default_factory=list, max_length=15)
    show_hook_title: bool = False
    hook_title: str | None = None
    watermark_text: str | None = Field(default=None, max_length=48)
    logo_data_url: str | None = Field(default=None, max_length=1_500_000)
    logo_position: LogoPosition = "top-right"
    logo_x_pct: float | None = Field(default=None, ge=3.0, le=97.0)
    logo_y_pct: float | None = Field(default=None, ge=3.0, le=95.0)
    logo_scale: float = Field(default=1.0, ge=0.4, le=2.2)
    logo_opacity: float = Field(default=1.0, ge=0.1, le=1.0)
    logo_blend: LogoBlendMode = "normal"

    caption_font: str = "Arial Black"
    caption_style: str = "Karaoke"
    caption_color: str = "#FACC15"
    caption_language: str = "auto"
    caption_animation: str = "pop"
    caption_position: Literal["bottom", "top", "middle"] = "bottom"
    caption_size: Literal["small", "medium", "large", "xlarge"] = "medium"
    caption_uppercase: bool = True
    caption_offset_sec: float = Field(default=0.0, ge=-1.5, le=1.5)
    viral_template: Literal["none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow"] = "none"
    ultra_quality: bool = False
    auto_silence_cut: bool = False
    voice_boost: bool = False
    progress_bar: bool = False
    caption_pill: bool = False
    rhythm_zoom: bool = False
    floating_callout: bool = False
    mood_auto: bool = False


_HAS_NVENC: bool | None = None
_ENCODER_LOCK = Lock()


def _nvenc_available() -> bool:
    """Probe NVIDIA NVENC hardware encoder availability once and cache result."""
    global _HAS_NVENC
    with _ENCODER_LOCK:
        if _HAS_NVENC is None:
            _HAS_NVENC = False
            try:
                res = subprocess.run(
                    ["ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
                     "-c:v", "h264_nvenc", "-f", "null", "-"],
                    capture_output=True, timeout=5
                )
                if res.returncode == 0:
                    log.info("NVIDIA NVENC GPU acceleration detected and enabled for video rendering!")
                    _HAS_NVENC = True
            except Exception:
                pass
        return _HAS_NVENC


def get_fast_video_encoder(threads: int | None = None, quality: str = "standard") -> list[str]:
    """Return high-quality fast video encoder flags (NVENC or multi-threaded libx264)."""
    q = (quality or "standard").strip().lower()
    if _nvenc_available():
        if q == "4k":
            return ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "16", "-maxrate", "40000k", "-bufsize", "80000k"]
        if q == "high":
            return ["-c:v", "h264_nvenc", "-preset", "p2", "-rc", "vbr", "-cq", "17", "-maxrate", "16000k", "-bufsize", "32000k"]
        if q in ("compact", "sprint"):
            return ["-c:v", "h264_nvenc", "-preset", "p1", "-rc", "vbr", "-cq", "22", "-maxrate", "5000k", "-bufsize", "10000k"]
        return ["-c:v", "h264_nvenc", "-preset", "p1", "-rc", "vbr", "-cq", "18", "-maxrate", "14000k", "-bufsize", "28000k"]

    t_val = str(threads) if (threads and threads > 0) else "0"
    if q == "4k":
        return ["-c:v", "libx264", "-threads", t_val, "-preset", "superfast", "-crf", "16", "-maxrate", "35000k", "-bufsize", "70000k"]
    if q == "high":
        return ["-c:v", "libx264", "-threads", t_val, "-preset", "superfast", "-crf", "16", "-maxrate", "16000k", "-bufsize", "32000k"]
    if q in ("compact", "sprint"):
        return ["-c:v", "libx264", "-threads", t_val, "-preset", "ultrafast", "-tune", "fastdecode", "-crf", "21", "-maxrate", "5000k", "-bufsize", "10000k"]
    return ["-c:v", "libx264", "-threads", t_val, "-preset", "ultrafast", "-crf", "18", "-maxrate", "12000k", "-bufsize", "24000k"]


# Allow up to 8 parallel encode slots for maximum throughput
_video_encode_slots = BoundedSemaphore(8)


def command(args: list, step: str, timeout: int = 600) -> str:
    executable = Path(str(args[0])).stem.lower()
    if executable == "ffmpeg" and ("libx264" in args or "h264_nvenc" in args):
        with _video_encode_slots:
            return _run_command(args, step, timeout)
    return _run_command(args, step, timeout)


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a timed-out process along with any child processes (e.g. yt-dlp -> ffmpeg)."""
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
            )
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_command(args: list, step: str, timeout: int) -> str:

    cmd_args = [str(a) for a in args]
    try:
        proc = subprocess.Popen(
            cmd_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=(os.name != "nt"),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"{step}: missing executable: {args[0]}") from exc

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        raise RuntimeError(f"{step}: timed out after {timeout} seconds") from exc

    if proc.returncode:
        raise RuntimeError(f"{step} failed: {(stderr or stdout)[-2500:]}")

    return stdout


def probe(path: Path) -> dict:

    if not path.is_file() or path.stat().st_size < 1024:

        raise RuntimeError(f"Missing or empty media file: {path.name}")

    entries = ["-show_entries", "format=duration:stream=codec_type", "-of", "json", path]

    for limits, timeout in (
        (["-probesize", "262144", "-analyzeduration", "250000"], 8),
        ([], 30),
    ):
        try:
            output = command(["ffprobe", "-v", "error", *limits, *entries],
                             f"Inspect {path.name}", timeout)
            data = json.loads(output)
            streams = {stream.get("codec_type") for stream in data.get("streams", [])}
            duration = float(data.get("format", {}).get("duration") or 0)
        except (RuntimeError, ValueError, TypeError):
            if not limits:
                raise
            continue

        if duration > 0 and "video" in streams and ("audio" in streams or not limits):
            return {"duration": duration, "streams": streams}

    raise RuntimeError(f"Invalid video (duration/stream): {path.name}")


def probe_dimensions(path: Path) -> tuple[int, int]:
    """Return (width, height) of the primary video stream, defaulting to (1080, 1920)."""
    try:
        output = command(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "json", path],
            f"Inspect dimensions {path.name}", 10,
        )
        data = json.loads(output)
        stream = (data.get("streams") or [{}])[0]
        w = int(stream.get("width") or 0)
        h = int(stream.get("height") or 0)
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return 1080, 1920



_transcription_lock = BoundedSemaphore(2)
_transcriber_init_lock = Lock()


def transcriber() -> TranscriptionService:
    global _transcriber

    with _transcriber_init_lock:
        if _transcriber is None:
            model_size = (
                os.environ.get("ATRONIX_WHISPER_MODEL")
                or os.environ.get("WHISPER_MODEL_SIZE")
                or "base"
            ).strip() or "base"
            log.info("Initializing Whisper model %s", model_size)
            _transcriber = TranscriptionService(model_size=model_size, language=None)

    return _transcriber


@app.on_event("startup")
def _warmup_models() -> None:
    """Pre-load Whisper & encoder probe in background so the first job starts immediately."""
    def _warm():
        try:
            get_fast_video_encoder()
        except Exception:
            pass
        try:
            transcriber()
        except Exception as exc:
            log.warning("Background Whisper pre-warm skipped: %s", exc)
    Timer(0.2, _warm).start()


def metadata(text: str, index: int) -> dict:

    cleaned = " ".join(text.split()).strip() or "Interesting video highlight"

    words = re.sub(r"[^\w\s\u0900-\u0d7f-]", " ", cleaned, flags=re.UNICODE).split()

    title = " ".join(words[:11]).strip() or f"Video Highlight {index}"

    title = title[:75].strip()

    return {

        "youtube": {

            "title": f"{title} #Shorts"[:100],

            "description": f"{cleaned[:350]}\n\n#Shorts #YouTubeShorts #Creator",

            "tags": ["shorts", "youtube shorts", "video clips", "creator"],

        },

        "instagram": {

            "caption": f"{cleaned[:350]}\n\n#Reels #InstagramReels #Creator",

            "hashtags": ["#Reels", "#InstagramReels", "#Creator"],

        },

    }


def valid_youtube_url(value: str) -> bool:

    parsed = urlparse(value.strip())

    host = (parsed.hostname or "").lower()

    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False

    if host not in {
        "youtube.com", "www.youtube.com", "m.youtube.com",
        "youtu.be", "www.youtu.be", "music.youtube.com",
    }:
        return False

    if "youtu.be" in host:
        return len(parsed.path.strip("/")) > 0

    return bool(re.search(r"(?:^|[?&])v=[^&]+", parsed.query)) or bool(
        re.match(r"^/(?:shorts|live)/[^/]+", parsed.path)
    )


def valid_twitch_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    path = parsed.path or "/"
    if host == "clips.twitch.tv":
        if path.startswith("/embed"):
            return bool(re.search(r"(?:^|[?&])clip=[^&]+", parsed.query))
        return len(path.strip("/")) > 0
    if host == "player.twitch.tv":
        return bool(re.search(r"(?:^|[?&])video=v?\d+", parsed.query))
    if host in {"twitch.tv", "www.twitch.tv", "m.twitch.tv", "go.twitch.tv"}:
        return bool(
            re.match(r"^/videos/\d+/?$", path)
            or re.match(r"^/[^/]+/v(?:ideo)?/\d+/?$", path)
            or re.match(r"^/(?:[^/]+/)?clip/[^/?#&]+/?$", path)
        )
    return False


def valid_video_url(value: str) -> bool:
    return valid_youtube_url(value) or valid_twitch_url(value)


def ass_time(seconds: float) -> str:

    centiseconds = max(0, round(seconds * 100))

    hours, rem = divmod(centiseconds, 360000)

    minutes, rem = divmod(rem, 6000)

    secs, cs = divmod(rem, 100)

    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def ass_escape(value: str) -> str:

    return (value.replace("\\", "\\\\")

                 .replace("{", "\\{").replace("}", "\\}")

                 .replace("\r", " ").replace("\n", " "))


def make_karaoke_ass(
    transcript: dict,
    clip_start: float,
    clip_end: float,
    path: Path,
    caption_font: str = "Arial Black",
    caption_style: str = "Karaoke",
    caption_color: str = "#FACC15",
    caption_animation: str = "pop",
    hook_title: str | None = None,
    caption_position: str = "bottom",
    watermark_text: str | None = None,
    caption_size: str = "medium",
    caption_uppercase: bool = True,
    play_res: tuple[int, int] = (720, 1280),
    split_layout: bool = False,
    caption_italic: bool | None = None,
    split_ratio: float = 0.50,
    caption_y_pct: float | None = None,
    caption_scale: float | None = None,
    caption_offset_sec: float = 0.0,
    caption_pill: bool = False,
    watermark_top_center: bool = False,
    max_words_per_group: int = 3,
    custom_margin_v: int | None = None,
    editorial_duo: bool = False,
    colorful_music: bool = False,
) -> bool:
    """Build timed ASS captions with enlarged fonts, solid drop shadows, and progressive word-synced typing."""
    shift = max(-1.5, min(1.5, float(caption_offset_sec or 0.0)))
    words = []
    for item in transcript.get("words", []):
        try:
            a, b = float(item["start"]), float(item["end"])
            word = str(item["word"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if not word or b <= clip_start or a >= clip_end or b <= a:
            continue
        a = max(0.0, max(a, clip_start) - clip_start + shift)
        b = max(a + 0.01, min(b, clip_end) - clip_start + shift)

        if b - a >= 0.01 and a < (clip_end - clip_start):
            words.append((a, b, word))

    words.sort(key=lambda w: w[0])
    segments = []
    if not words:
        for segment in transcript.get("segments", []):
            try:
                start = max(0.0, max(float(segment["start"]), clip_start) - clip_start + shift)
                end = max(start + 0.01, min(float(segment["end"]), clip_end) - clip_start + shift)
                text = " ".join(segment["text"].split())
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if text and end - start >= 0.01 and start < (clip_end - clip_start):
                segments.append((start, end, text))
        segments.sort()
    if not words and not segments and not (hook_title or "").strip() and not (watermark_text or "").strip():
        return False

    allowed_styles = {
        "Karaoke",
        "Viral Shorts",
        "Creator Style",
        "Minimal Style",
    }
    caption_style = (
        caption_style if caption_style in allowed_styles else "Karaoke"
    )

    allowed_fonts = {
        "Arial Black", "Impact", "Montserrat", "Poppins", "Anton",
        "Inter", "Syne", "Fraunces", "Georgia", "DejaVu Sans",
        "Noto Sans Devanagari", "FreeSans",
    }
    has_indic = any(
        "\u0900" <= ch <= "\u0d7f"
        for src_text in [*(w[2] for w in words), *(s[2] for s in segments)]
        for ch in src_text
    )
    font = "Noto Sans Devanagari" if has_indic else (caption_font if caption_font in allowed_fonts else "Arial Black")
    use_italic_slant = (
        False
        if has_indic
        else (
            caption_italic
            if caption_italic is not None
            else (caption_style in ("Viral Shorts", "Karaoke") or font in ("Arial Black", "Impact", "Anton"))
        )
    )
    slant_tag = r"\fax-0.16" if use_italic_slant else ""
    # Enlarged high-impact bold font sizes for mobile Shorts/Reels readability
    style_sizes = {
        "Karaoke": 82,
        "Viral Shorts": 90,
        "Creator Style": 88,
        "Minimal Style": 66,
    }
    font_size = style_sizes.get(caption_style, 78)
    # Long Indic-script words need additional width; keep subtitles inside safe margins.
    if any("\u0900" <= ch <= "\u0d7f" for w in words for ch in w[2]):
        font_size = min(font_size, 68)
    size_multipliers = {
        "small": 0.78,
        "medium": 1.0,
        "large": 1.24,
        "xlarge": 1.48,
    }
    scale_mult = max(0.6, min(1.8, float(caption_scale))) if caption_scale is not None else 1.0
    font_size = max(
        32,
        min(170, round(font_size * size_multipliers.get(str(caption_size or "medium").lower(), 1.0) * scale_mult)),
    )
    style_colors = {
        "Viral Shorts": "#FACC15",
        "Creator Style": "#A855F7",
        "Minimal Style": "#FFFFFF",
    }

    chosen_color = str(caption_color or "").strip()
    if not chosen_color and caption_style in style_colors:
        chosen_color = style_colors[caption_style]
    color = (chosen_color or style_colors.get(caption_style, "#FACC15")).lstrip("#")
    if len(color) != 6 or any(c not in "0123456789abcdefABCDEF" for c in color):
        color = "FACC15"
    ass_color = f"&H00{color[4:6]}{color[2:4]}{color[0:2]}".upper()
    if caption_style == "Minimal Style" and not chosen_color:
        ass_color = "&H00FFFFFF"

    play_w, play_h = play_res
    sr = max(0.25, min(0.70, float(split_ratio or 0.50)))
    pos = str(caption_position or "bottom").strip().lower()
    pos_override_tag = ""
    if caption_y_pct is not None:
        safe_y = max(8.0, min(92.0, float(caption_y_pct)))
        alignment = 5
        margin_v = 0
        pos_override_tag = f"\\pos({play_w // 2},{round(play_h * safe_y / 100.0)})"
    elif pos in ("top", "upper"):
        alignment = 8
        margin_v = 110
    elif pos in ("middle", "center"):
        if split_layout:
            alignment = 8
            margin_v = round(play_h * (sr + 0.025))
        else:
            alignment = 5
            margin_v = 0
    else:  # default bottom
        alignment = 2
        margin_v = int(custom_margin_v) if custom_margin_v is not None else 230

    if split_layout:
        hook_margin_v = max(24, round(play_h * (1.0 - sr + 0.014)))
        hook_style_line = (
            f"Style: HookTitle,{font},38,&H00FFFFFF,&H00FFFFFF,&HFF000000,&HFF000000,"
            f"1,0,0,0,100,100,0,0,3,10,0,2,30,30,{hook_margin_v},1"
        )
    else:
        hook_style_line = (
            f"Style: HookTitle,{font},44,&H00FFFFFF,&H00FFFFFF,&HE0000000,&HE0000000,"
            "1,0,0,0,100,100,0,0,3,10,0,8,35,35,55,1"
        )

    wm_style = (
        f"Style: Watermark,{font},32,&H00FFFFFF,&H00FFFFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,1.2,0,1,4.5,2,8,24,24,42,1"
        if watermark_top_center
        else f"Style: Watermark,{font},26,&H40FFFFFF,&H00FFFFFF,&H00000000,&H85000000,-1,0,0,0,100,100,0,0,1,2.5,1,9,24,24,28,1"
    )
    k_bold = -1 if colorful_music else (0 if caption_style == "Minimal Style" else -1)
    k_outline = 2.6 if colorful_music else (1.6 if caption_style == "Minimal Style" else (2.5 if editorial_duo else (3.6 if play_w >= 1000 else 9.0)))
    k_shadow = 2.4 if colorful_music else (3.2 if caption_style == "Minimal Style" else (4.5 if editorial_duo else (2.6 if play_w >= 1000 else 4.0)))
    k_spacing = 0 if has_indic else 1.5
    ed_spacing = 0 if has_indic else 1.0
    serif_font = "DejaVu Serif" if has_indic is False else font
    ed_size = max(40, round(font_size * 0.72))
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_w}
PlayResY: {play_h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Karaoke,{font},{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&HB0000000,{k_bold},0,0,0,100,100,{k_spacing},0,1,{k_outline},{k_shadow},{alignment},36,36,{margin_v},1
Style: EditorialSerif,{serif_font},{ed_size},&H0015CCFA,&H00FFFFFF,&H00000000,&HB0000000,0,-1,0,0,100,100,{ed_spacing},0,1,2.2,4.0,{alignment},36,36,{margin_v},1
{hook_style_line}
{wm_style}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    animation_tags = {
        "none": "",
        "pop": r"{\fscx70\fscy70\t(0,180,\fscx110\fscy110)\t(180,280,\fscx100\fscy100)}",
        "zoom_in": r"{\fscx60\fscy60\t(0,300,\fscx100\fscy100)}",
        "zoom_out": r"{\fscx140\fscy140\t(0,300,\fscx100\fscy100)}",
        "bounce": r"{\fscy60\t(0,150,\fscy120)\t(150,300,\fscy100)}",
        "fade_in": r"{\fad(250,0)}",
    }
    animation = animation_tags.get(caption_animation, "")
    if caption_style == "Karaoke":
        animation = ""
    if caption_style == "Minimal Style":
        animation = animation_tags["fade_in"]
    elif caption_style == "Viral Shorts":
        animation = animation_tags["pop"]
    elif caption_style == "Creator Style":
        animation = animation_tags["bounce"]
    groups = []
    current = []
    word_cap = max(1, min(5, int(max_words_per_group or 3)))
    char_cap = 14 if word_cap <= 2 else 19
    for word in words:
        if current and (
            len(current) >= word_cap
            or word[0] - current[-1][1] > 0.38
            or sum(len(x[2]) for x in current) + len(word[2]) > char_cap
        ):
            groups.append(current)
            current = []
        current.append(word)
    if current:
        groups.append(current)
    highlight_colors = {
        "Viral Shorts": ass_color,
        "Creator Style": ass_color,
    }
    highlight_color = highlight_colors.get(caption_style)

    base_tag = f"{{{pos_override_tag}{slant_tag}}}" if (pos_override_tag or slant_tag) else ""
    wrap_w = (30 if play_w >= 1000 else 24) if colorful_music else ((42 if play_w > play_h else 18) if caption_uppercase else (48 if play_w > play_h else 22))
    music_palette = ("&H0015CCFA&", "&H00F8BD38&", "&H008571FB&", "&H0099D334&")
    events = []
    for si, (start, end, text) in enumerate(segments):
        disp_txt = text.upper() if caption_uppercase else text
        lines = textwrap.wrap(disp_txt, width=wrap_w)[:3] or [disp_txt]
        if colorful_music:
            acc_clr = music_palette[si % len(music_palette)]
            colored_lines = []
            for li, ln in enumerate(lines):
                w_list = ln.split()
                if len(w_list) >= 2:
                    # Highlight focal word(s) in vibrant gold/cyan/pink/mint alongside crisp white
                    hl_idx = len(w_list) - 1 if li % 2 == 0 else 0
                    styled = [
                        (f"{{\\1c{acc_clr}}}{ass_escape(w)}{{\\1c&H00FFFFFF&}}" if wi == hl_idx else ass_escape(w))
                        for wi, w in enumerate(w_list)
                    ]
                    colored_lines.append(" ".join(styled))
                else:
                    c_line = acc_clr if li % 2 == 1 else "&H00FFFFFF&"
                    colored_lines.append(f"{{\\1c{c_line}}}{ass_escape(ln)}")
            body = r"\N".join(colored_lines)
        else:
            body = r"\N".join(ass_escape(ln) for ln in lines)
        events.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Karaoke,,0,0,0,,{base_tag}{animation}{body}")
    for gi, group in enumerate(groups):
        group_start = group[0][0]
        group_end = max(w[1] for w in group)
        if editorial_duo:
            # Stacked multi-font editorial captions: Bold Condensed ALL-CAPS Sans + Italic Serif Yellow/Red accents (7OFk-OdkAWo)
            top_txt = ass_escape(group[0][2].upper())
            rest_words = [ass_escape(w[2]) for w in group[1:]]
            accent_c = "&H0015CCFA&" if (gi % 3 != 2) else "&H004444EF&"
            top_c = "&H00FFFFFF&" if (gi % 4 != 3) else "&H008CE6F0&"
            if rest_words:
                bot_txt = " ".join(rest_words)
                stacked = (
                    f"{{\\fad(90,60)\\1c{top_c}}}{top_txt}\\N"
                    f"{{\\fn{serif_font}\\fs{ed_size}\\b0\\i1\\1c{accent_c}}}{bot_txt}"
                )
            else:
                stacked = f"{{\\fad(90,60)\\1c{accent_c}}}{top_txt}"
            events.append(f"Dialogue: 0,{ass_time(group_start)},{ass_time(group_end)},Karaoke,,0,0,0,,{stacked}")
            continue
        if caption_style == "Minimal Style":
            phrase = " ".join(ass_escape(w[2].upper() if caption_uppercase else w[2]) for w in group)
            pos_only = f"{{{pos_override_tag}}}" if pos_override_tag else ""
            events.append(
                f"Dialogue: 0,{ass_time(group_start)},{ass_time(group_end)},Karaoke,,0,0,0,,{pos_only}{animation}{phrase}"
            )
            continue

        # Progressive type-on reveal: show words only as they are spoken (never appear before audio)
        active_clr = highlight_color or ass_color
        for wi, (wa, wb, _) in enumerate(group):
            seg_start = wa
            seg_end = group_end if wi == len(group) - 1 else max(wb, group[wi + 1][0])
            if seg_end <= seg_start:
                continue
            rendered_words = []
            for wj, (_, _, wtxt) in enumerate(group[: wi + 1]):
                disp = ass_escape(wtxt.upper() if caption_uppercase else wtxt)
                if wj == wi:
                    if caption_pill:
                        rendered_words.append(f"{{\\1c&H00120A05&\\3c{active_clr}\\bord12\\shad0}}{disp}")
                    else:
                        rendered_words.append(f"{{\\1c{active_clr}}}{disp}")
                else:
                    if caption_pill:
                        rendered_words.append(f"{{\\1c&H00FFFFFF&\\3c&H00000000&\\bord8\\shad4}}{disp}")
                    else:
                        rendered_words.append(f"{{\\1c&H00FFFFFF&}}{disp}")
            anim_tag = animation if wi == 0 else ""
            slant_prefix = base_tag
            events.append(
                f"Dialogue: 0,{ass_time(seg_start)},{ass_time(seg_end)},Karaoke,,0,0,0,,{slant_prefix}{anim_tag}{' '.join(rendered_words)}"
            )
    if hook_title and hook_title.strip():
        clean_title = ass_escape((hook_title.strip().upper() if (split_layout or caption_uppercase) else hook_title.strip())[:65])
        events.insert(0, f"Dialogue: 1,0:00:00.00,{ass_time(clip_end - clip_start)},HookTitle,,0,0,0,,{clean_title}")
    if watermark_text and watermark_text.strip():
        raw_wm = watermark_text.strip()[:42]
        clean_wm = ass_escape(raw_wm.upper() if watermark_top_center else raw_wm)
        events.insert(0, f"Dialogue: 2,0:00:00.00,{ass_time(clip_end - clip_start)},Watermark,,0,0,0,,{clean_wm}")
    path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return True


def ffmpeg_filter_path(path: Path) -> str:

    # FFmpeg filtergraph path escaping on Windows: forward slashes, escaped drive colon.

    return str(path.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


import secrets
# Google ID tokens are verified server-side; no OAuth client secret is required.
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "87578461913-lp2mfk7l09robvhh1m8isdssat7af06t.apps.googleusercontent.com").strip()
SESSION_SECRET = os.environ.get("CLIPCRAFT_SESSION_SECRET", "").strip()
if len(SESSION_SECRET) < 32:
    SESSION_SECRET = secrets.token_hex(32)
    log.warning("CLIPCRAFT_SESSION_SECRET missing or <32 chars; using ephemeral random secret for this process.")
SESSION_COOKIE = "clipcraft_session"


def _sign(payload: str) -> str:
    signature = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(signature).decode().rstrip("=")


def _encode_session(user: dict) -> str:
    data = {"sub": user["sub"], "email": user.get("email", ""),
            "name": user.get("name", ""), "picture": user.get("picture", ""),
            "exp": int(time.time()) + 24 * 3600}
    payload = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    return f"{payload}.{_sign(payload)}"


def current_user(request: Request) -> dict:
    token = request.cookies.get(SESSION_COOKIE, "")
    if token and SESSION_SECRET:
        try:
            payload, signature = token.split(".", 1)
            if hmac.compare_digest(_sign(payload), signature):
                user = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                if isinstance(user, dict) and user.get("sub") and int(user.get("exp", 0)) > time.time():
                    _check_account_access(user)
                    user_email = str(user.get("email", "")).strip().lower()
                    if user_email in ("sickgenixmusic@gmail.com", _owner_email()):
                        user["role"] = "owner"
                        user["plan"] = "scale"
                    return user
        except Exception:
            pass

    admin_key = request.headers.get("x-admin-key", "").strip()
    if admin_key and ADMIN_SECRET_KEY and hmac.compare_digest(admin_key, ADMIN_SECRET_KEY):
        return {"sub": "admin_key", "email": _owner_email() or "admin@local", "name": "System Admin", "role": "owner"}

    # Seamless Guest fallback for local testing & instant creation (uses forwarded client IP behind proxy)
    forwarded_ip = (
        request.headers.get("cf-connecting-ip", "").strip()
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    )
    client_ip = forwarded_ip or getattr(getattr(request, "client", None), "host", "127.0.0.1")
    if client_ip in ("127.0.0.1", "localhost", "::1", "testclient") or os.environ.get("ALLOW_GUEST_CLIPPING", "0") == "1":
        guest_hash = hashlib.md5((client_ip or "local").encode()).hexdigest()[:12]
        return {
            "sub": f"guest_{guest_hash}",
            "email": "guest@clipcraft.local",
            "name": "Guest Creator",
            "picture": "",
            "role": "guest"
        }

    raise HTTPException(401, "Sign in with Google to continue")


# Local MVP subscription ledger. Pro status must be granted only after verified payment.
PLAN_DB = BASE_DIR / "clipcraft_plans.sqlite3"
PLAN_LIMITS = {"free": 5, "mini": 20, "music_pro": 30, "starter": 50, "pro": 150, "scale": 300}
PLAN_ORDER = {"free": 0, "mini": 1, "music_pro": 2, "starter": 2, "pro": 3, "scale": 4}
PLAN_NAMES = {"free": "Launch", "mini": "Mini", "music_pro": "Acapella Music Pro", "starter": "Starter", "pro": "Pro", "scale": "Agency"}

social_publisher = SocialPublisher(PLAN_DB, JOBS)
social_publisher.start_scheduler()


def _autopilot_enqueue_job(cfg: dict) -> str:
    """Enqueue an automated background render job under the owner identity."""
    job_id = uuid.uuid4().hex
    owner_user = {"sub": "admin_key", "email": _owner_email(), "name": "Autopilot", "role": "owner"}
    tpl = cfg.get("viral_template") if cfg.get("viral_template") in ("none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow") else "music_glow"
    is_clean_viral = tpl in ("clipx_hd", "viral_hook", "rounded_cinema", "music_glow")
    auto_silence_cut = bool(cfg.get("auto_silence_cut", True))
    hook_title_val = str(cfg.get("hook_title") or "").strip() or None
    req = VideoRequest(
        url=str(cfg.get("url") or "").strip(),
        framing="smart",
        quality="high",
        processing_mode="clipping" if auto_silence_cut else "music",
        max_clips=max(1, min(5, int(cfg.get("max_clips") or 2))),
        target_clip_seconds=max(15, min(60, int(cfg.get("target_clip_seconds") or 35))),
        min_clip_seconds=max(0, min(60, int(cfg.get("min_clip_seconds") or 0))),
        max_clip_seconds=max(0, min(90, int(cfg.get("max_clip_seconds") or 0))),
        viral_template=tpl,
        ultra_quality=bool(cfg.get("ultra_quality", True)),
        auto_silence_cut=auto_silence_cut,
        voice_boost=bool(cfg.get("voice_boost", True)),
        caption_size=cfg.get("caption_size") if cfg.get("caption_size") in ("small", "medium", "large", "xlarge") else "large",
        watermark_text=str(cfg.get("watermark_text") if cfg.get("watermark_text") is not None else "@clipraag_ai")[:48],
        hook_title=hook_title_val,
        show_hook_title=(tpl in ("viral_hook", "pro_cinema", "glass_tweet", "music_glow") or bool(hook_title_val)),
        logo_data_url=str(cfg.get("logo_data_url") or "") or None,
        logo_position=cfg.get("logo_position") if cfg.get("logo_position") in ("top-right", "top-left", "bottom-right", "bottom-left", "custom") else "top-right",
        progress_bar=not is_clean_viral,
        caption_pill=False if is_clean_viral else True,
        rhythm_zoom=True,
        mood_auto=False if is_clean_viral else True,
    )
    source_type = "twitch" if valid_twitch_url(req.url) else "youtube"
    _dispatch_queued_job(req, owner_user, None, job_id, source_type, req.url)
    return job_id


def _autopilot_billing_ready() -> bool:
    from app.billing import _billing_ready
    return _billing_ready(_plan_connection)


autopilot_engine = AutopilotEngine(
    PLAN_DB,
    JOBS,
    enqueue_cb=_autopilot_enqueue_job,
    social_publisher=social_publisher,
    billing_ready_fn=_autopilot_billing_ready,
)
autopilot_engine.start()


def _active_plan(row) -> str:
    plan, active_until = row
    if plan in PLAN_LIMITS and active_until and active_until > datetime.now(timezone.utc).isoformat():
        return plan
    return "free"


def _plan_connection():
    db = sqlite3.connect(PLAN_DB, timeout=30)
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("CREATE TABLE IF NOT EXISTS accounts (user_id TEXT PRIMARY KEY, plan TEXT NOT NULL DEFAULT 'free', pro_until TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS clip_usage (job_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, month TEXT NOT NULL, clips INTEGER NOT NULL, state TEXT NOT NULL)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS managed_users (
            email TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
            updated_at TEXT NOT NULL
        )
    """)
    db.execute("CREATE TABLE IF NOT EXISTS managed_identities (email TEXT PRIMARY KEY, user_id TEXT NOT NULL UNIQUE)")
    return db


def _owner_email() -> str:
    return os.environ.get("ATRONIX_ADMIN_EMAIL", "sickgenixmusic@gmail.com").strip().lower()


def _is_owner_user(user_id: str, email: str = "") -> bool:
    owner = _owner_email()
    target_emails = {owner, "sickgenixmusic@gmail.com"}
    if email and email.strip().lower() in target_emails:
        return True
    if user_id in ("admin_key", "admin_cookie", "user_owner"):
        return True
    try:
        with _plan_connection() as db:
            row = db.execute("SELECT email FROM managed_identities WHERE user_id = ?", (user_id,)).fetchone()
            if row and row[0].strip().lower() in target_emails:
                return True
    except Exception:
        pass
    return False


def _check_account_access(user: dict) -> None:
    email = str(user.get("email", "")).strip().lower()
    if email and email not in (_owner_email(), "sickgenixmusic@gmail.com"):
        with _plan_connection() as db:
            row = db.execute("SELECT enabled FROM managed_users WHERE email = ?", (email,)).fetchone()
        if row is not None and not row[0]:
            raise HTTPException(403, "This account's access is disabled")


ADMIN_SECRET_KEY = os.environ.get("ADMIN_SECRET_KEY", "").strip()
if not ADMIN_SECRET_KEY:
    log.warning("ADMIN_SECRET_KEY is not set; admin passkey login is disabled until configured in .env.")

def admin_user(request: Request) -> dict:
    admin_key = request.headers.get("x-admin-key", "").strip()
    auth_header = request.headers.get("authorization", "").strip()
    if auth_header.startswith("Bearer "):
        admin_key = auth_header[7:].strip()
    if admin_key and ADMIN_SECRET_KEY and hmac.compare_digest(admin_key, ADMIN_SECRET_KEY):
        return {"sub": "admin_key", "email": _owner_email(), "name": "System Admin", "role": "owner"}

    cookie_key = request.cookies.get("clipcraft_admin_key", "").strip()
    if cookie_key and ADMIN_SECRET_KEY and hmac.compare_digest(cookie_key, ADMIN_SECRET_KEY):
        return {"sub": "admin_cookie", "email": _owner_email(), "name": "System Admin", "role": "owner"}

    try:
        user = current_user(request)
        user_email = str(user.get("email", "")).strip().lower()
        if user_email in (_owner_email(), "sickgenixmusic@gmail.com") or user.get("role") == "owner":
            return user
    except Exception:
        pass

    raise HTTPException(403, "Owner access is required. Sign in as owner or provide admin passkey.")


from app.content_rewards import create_content_rewards_router
app.include_router(create_content_rewards_router(_plan_connection, current_user, admin_user, autopilot_engine=autopilot_engine))

from app.acapella import AcapellaEngine, create_acapella_router
acapella_engine = AcapellaEngine(
    PLAN_DB,
    JOBS,
    plan_connection_fn=_plan_connection,
    is_owner_fn=_is_owner_user,
    active_plan_fn=_active_plan,
)
app.include_router(create_acapella_router(acapella_engine, current_user, valid_video_url))

from app.longform_engine import LongFormEngine, create_longform_router
from app.toon3d_router import create_toon3d_router
longform_engine = LongFormEngine(PLAN_DB, JOBS, social_publisher=social_publisher)
longform_engine.start()
app.include_router(create_longform_router(longform_engine, admin_user))
app.include_router(create_toon3d_router(admin_user))


class UserAccessChange(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    enabled: bool


@app.get("/api/admin/users")
def list_managed_users(_: dict = Depends(admin_user)):
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    owner = _owner_email()
    with _plan_connection() as db:
        rows = db.execute("""
            SELECT m.email, m.enabled, m.updated_at, i.user_id,
                   COALESCE(a.plan, 'free'), a.pro_until, COALESCE(u.used, 0)
            FROM managed_users m
            LEFT JOIN managed_identities i ON i.email = m.email
            LEFT JOIN accounts a ON a.user_id = i.user_id
            LEFT JOIN (
                SELECT user_id, SUM(clips) AS used FROM clip_usage
                WHERE month = ? AND state IN ('reserved', 'completed') GROUP BY user_id
            ) u ON u.user_id = i.user_id ORDER BY m.email
        """, (month,)).fetchall()
        jobs = dict(db.execute("SELECT state, COUNT(*) FROM clip_usage GROUP BY state").fetchall())
    users = []
    seen_owner = False
    for email, enabled, updated_at, user_id, assigned_plan, expiry, used in rows:
        is_owner = email in (owner, "sickgenixmusic@gmail.com")
        if is_owner:
            seen_owner = True
            active = "scale"
            limit = 999999
            remaining = 999999
        else:
            active = _active_plan((assigned_plan, expiry))
            limit = PLAN_LIMITS[active]
            remaining = max(0, limit - used) if user_id else None
        users.append({
            "email": email, "enabled": bool(enabled), "updated_at": updated_at,
            "linked": bool(user_id or is_owner), "plan": active, "assigned_plan": active if is_owner else assigned_plan,
            "expires_at": "2099-12-31T23:59:59Z" if is_owner else expiry,
            "monthly_limit": limit,
            "used": used or 0,
            "remaining": remaining,
            "is_owner": is_owner,
        })
    if not seen_owner:
        users.insert(0, {
            "email": "sickgenixmusic@gmail.com",
            "enabled": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "linked": True,
            "plan": "scale",
            "assigned_plan": "scale",
            "expires_at": "2099-12-31T23:59:59Z",
            "monthly_limit": 999999,
            "used": 0,
            "remaining": 999999,
            "is_owner": True,
        })
    return {"users": users, "jobs": jobs}


class AdminPlanChange(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    plan: Literal["free", "mini", "music_pro", "starter", "pro", "scale"]
    days: int = Field(default=30, ge=1, le=365)


@app.post("/api/admin/users/plan")
def change_managed_plan(change: AdminPlanChange, _: dict = Depends(admin_user)):
    email = change.email.strip().lower()
    is_owner = email in (_owner_email(), "sickgenixmusic@gmail.com")
    expiry = "2099-12-31T23:59:59Z" if is_owner else (
        None if change.plan == "free" else (
            datetime.now(timezone.utc) + timedelta(days=change.days)
        ).isoformat()
    )
    with _plan_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        identity = db.execute(
            "SELECT user_id FROM managed_identities WHERE email = ?", (email,)
        ).fetchone()
        if identity is None:
            # Auto-provision user_id so admins can assign a plan to ANY email immediately
            user_id = f"user_{hashlib.md5(email.encode()).hexdigest()[:12]}"
            db.execute(
                "INSERT OR IGNORE INTO managed_users (email, enabled, updated_at) VALUES (?, 1, ?)",
                (email, datetime.now(timezone.utc).isoformat())
            )
            db.execute(
                "INSERT INTO managed_identities (email, user_id) VALUES (?, ?) ON CONFLICT(email) DO UPDATE SET user_id=excluded.user_id",
                (email, user_id)
            )
            identity = (user_id,)
        db.execute("""
            INSERT INTO accounts (user_id, plan, pro_until) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, pro_until=excluded.pro_until
        """, (identity[0], "scale" if is_owner else change.plan, expiry))
    return {"plan": "scale" if is_owner else change.plan, "expires_at": expiry, "email": email}


@app.post("/api/admin/users")
def change_user_access(change: UserAccessChange, _: dict = Depends(admin_user)):
    email = change.email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Enter a valid Google account email")
    with _plan_connection() as db:
        db.execute("""
            INSERT INTO managed_users (email, enabled, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
        """, (email, int(change.enabled), datetime.now(timezone.utc).isoformat()))
    return {"email": email, "enabled": change.enabled}


class AdminVerifyRequest(BaseModel):
    admin_key: str = ""


@app.post("/api/admin/auth/verify")
def verify_admin_auth(request: Request, body: AdminVerifyRequest = AdminVerifyRequest()):
    key = body.admin_key.strip()
    if key and ADMIN_SECRET_KEY and hmac.compare_digest(key, ADMIN_SECRET_KEY):
        res = Response(content=json.dumps({"authenticated": True, "method": "passkey", "name": "System Admin"}), media_type="application/json")
        cookie_samesite = os.environ.get("CLIPCRAFT_COOKIE_SAMESITE", "none" if os.environ.get("RENDER") else "lax").lower()
        cookie_secure = os.environ.get("CLIPCRAFT_COOKIE_SECURE", "1" if (os.environ.get("RENDER") or cookie_samesite == "none") else "0") == "1"
        if cookie_samesite == "none":
            cookie_secure = True
        res.set_cookie("clipcraft_admin_key", key, httponly=True, secure=cookie_secure, samesite=cookie_samesite, max_age=86400 * 7)
        return res

    user = admin_user(request)
    return {"authenticated": True, "method": "session", "user": user}


class VisitEvent(BaseModel):
    path: str = Field(default="/", max_length=200)
    referrer: str = Field(default="", max_length=500)


@app.post("/api/analytics/visit")
def track_site_visit(request: Request, body: VisitEvent = VisitEvent()):
    client_ip = (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "127.0.0.1")
    )
    ua = request.headers.get("user-agent", "")
    job_queue.record_pageview(
        path=body.path,
        referrer=body.referrer,
        client_ip=client_ip,
        user_agent=ua,
    )
    return {"ok": True}


@app.get("/api/admin/metrics")
def admin_metrics(_: dict = Depends(admin_user)):
    return get_system_metrics(job_queue)


@app.get("/api/admin/jobs")
def admin_list_jobs(_: dict = Depends(admin_user), limit: int = 50):
    with get_db() as db:
        rows = db.execute("""
            SELECT job_id, user_id, status, stage, source_type, source_info,
                   created_at, started_at, completed_at, duration_seconds, clip_count, error_message
            FROM render_jobs
            ORDER BY created_at DESC
            LIMIT ?
        """, (limit,)).fetchall()
    
    jobs = []
    for r in rows:
        item = dict(r)
        live = job_queue.get_job_status(item["job_id"])
        if live:
            item["status"] = live.get("status", item["status"])
            item["stage"] = live.get("stage", item["stage"])
            if "queue_position" in live:
                item["queue_position"] = live["queue_position"]
        jobs.append(item)
    return {"jobs": jobs, "total": len(jobs)}


@app.post("/api/admin/jobs/{job_id}/cancel")
def admin_cancel_job(job_id: str, _: dict = Depends(admin_user)):
    cancelled = job_queue.cancel_job(job_id)
    return {"status": "cancelled", "job_id": job_id, "success": cancelled}


@app.get("/api/admin/errors")
def admin_list_errors(_: dict = Depends(admin_user), resolved: Optional[int] = None, limit: int = 50):
    query = "SELECT * FROM system_errors"
    params = []
    if resolved is not None:
        query += " WHERE resolved = ?"
        params.append(resolved)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    
    with get_db() as db:
        rows = db.execute(query, params).fetchall()
    return {"errors": [dict(r) for r in rows]}


@app.post("/api/admin/errors/{error_id}/resolve")
def admin_resolve_error(error_id: int, _: dict = Depends(admin_user)):
    with get_db() as db:
        db.execute("UPDATE system_errors SET resolved = 1 WHERE id = ?", (error_id,))
    return {"status": "resolved", "id": error_id}


@app.post("/api/admin/errors/clear")
def admin_clear_resolved_errors(_: dict = Depends(admin_user)):
    with get_db() as db:
        deleted = db.execute("DELETE FROM system_errors WHERE resolved = 1").rowcount
    return {"status": "cleared", "deleted_count": deleted}


class ConcurrencyUpdate(BaseModel):
    workers: int = Field(ge=1, le=8)


@app.post("/api/admin/system/concurrency")
def admin_update_concurrency(data: ConcurrencyUpdate, _: dict = Depends(admin_user)):
    new_limit = job_queue.set_max_concurrency(data.workers)
    return {"max_concurrency": new_limit}


class MaintenanceUpdate(BaseModel):
    enabled: bool


@app.post("/api/admin/system/maintenance")
def admin_toggle_maintenance(data: MaintenanceUpdate, _: dict = Depends(admin_user)):
    status = job_queue.set_maintenance_mode(data.enabled)
    return {"maintenance_mode": status}


@app.post("/api/admin/system/cleanup")
def admin_trigger_cleanup(_: dict = Depends(admin_user), hours: int = 1):
    result = job_queue.purge_temp_storage(hours=hours)
    return {"status": "success", "result": result}


def _monthly_plan(user_id: str, email: str = "") -> dict:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    if _is_owner_user(user_id, email):
        return {
            "plan": "scale",
            "monthly_limit": 999999,
            "used": 0,
            "remaining": 999999,
            "month_utc": month,
            "pro_until": "2099-12-31T23:59:59Z",
            "is_owner": True,
        }
    with _plan_connection() as db:
        db.execute("INSERT OR IGNORE INTO accounts (user_id) VALUES (?)", (user_id,))
        row = db.execute("SELECT plan, pro_until FROM accounts WHERE user_id=?", (user_id,)).fetchone()
        plan = _active_plan(row)
        used = db.execute("SELECT COALESCE(SUM(clips),0) FROM clip_usage WHERE user_id=? AND month=? AND state IN ('reserved','completed')", (user_id, month)).fetchone()[0]
    return {"plan": plan, "monthly_limit": PLAN_LIMITS[plan], "used": used, "remaining": max(0, PLAN_LIMITS[plan] - used), "month_utc": month}


def _reserve_clips(user_id: str, job_id: str, count: int, required_plan: str = "free") -> None:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    if _is_owner_user(user_id):
        with _plan_connection() as db:
            db.execute("INSERT INTO clip_usage (job_id,user_id,month,clips,state) VALUES (?,?,?,?,?)", (job_id,user_id,month,count,'reserved'))
        return
    with _plan_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO accounts (user_id) VALUES (?)", (user_id,))
        row = db.execute("SELECT plan, pro_until FROM accounts WHERE user_id=?", (user_id,)).fetchone()
        plan = _active_plan(row)
        if PLAN_ORDER[plan] < PLAN_ORDER[required_plan]:
            raise HTTPException(403, f"This template requires an active {PLAN_NAMES[required_plan]} plan")
        used = db.execute("SELECT COALESCE(SUM(clips),0) FROM clip_usage WHERE user_id=? AND month=? AND state IN ('reserved','completed')", (user_id, month)).fetchone()[0]
        if used + count > PLAN_LIMITS[plan]:
            raise HTTPException(403, f"{PLAN_NAMES[plan]} plan allows {PLAN_LIMITS[plan]} clips per UTC month; {max(0, PLAN_LIMITS[plan] - used)} remaining")
        db.execute("INSERT INTO clip_usage (job_id,user_id,month,clips,state) VALUES (?,?,?,?,?)", (job_id,user_id,month,count,'reserved'))


def _finish_clips(job_id: str, count: int, success: bool) -> None:
    with _plan_connection() as db:
        db.execute("UPDATE clip_usage SET clips=?,state=? WHERE job_id=?", (count if success else 0, 'completed' if success else 'failed', job_id))


@app.get("/api/account/plan")
def account_plan(user: dict = Depends(current_user)):
    return _monthly_plan(user["sub"], user.get("email", ""))


class UpgradePlanRequest(BaseModel):
    plan: Literal["mini", "music_pro", "starter", "pro", "scale"] = "starter"
    days: int = Field(default=30, ge=1, le=365)
    utr: Optional[str] = None
    amount: Optional[int] = None
    upi_id: Optional[str] = None
    currency: Literal["INR", "USD"] = "INR"
    payment_method: Optional[str] = None


@app.post("/api/account/upgrade")
def self_upgrade_plan(body: UpgradePlanRequest, user: dict = Depends(current_user)):
    """Record manual UPI/transfer upgrade claims as pending verification (never auto-activates unpaid plans)."""
    user_id = user["sub"]
    plan = body.plan if body.plan in PLAN_LIMITS else "starter"
    default_inr = {"mini": 299, "music_pro": 499, "starter": 599, "pro": 1199, "scale": 1499}
    default_usd = {"mini": 4, "music_pro": 6, "starter": 7, "pro": 14, "scale": 19}
    now_iso = datetime.now(timezone.utc).isoformat()
    inv_id = f"INV-{datetime.now(timezone.utc).year}-CR-{uuid.uuid4().hex[:6].upper()}"
    user_email = user.get("email", "")
    fallback_amount = default_usd.get(plan, 7) if body.currency == "USD" else default_inr.get(plan, 599)
    utr_clean = (body.utr or "").strip()
    if not utr_clean or utr_clean.upper() == "N/A":
        raise HTTPException(400, "Valid payment reference / UTR is required. Use Razorpay checkout for instant activation.")
    with _plan_connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS payment_receipts (
                invoice_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                email TEXT NOT NULL,
                plan TEXT NOT NULL,
                amount INTEGER NOT NULL,
                utr TEXT,
                upi_id TEXT,
                created_at TEXT NOT NULL
            )
        """)
        cols = {r[1] for r in db.execute("PRAGMA table_info(payment_receipts)").fetchall()}
        if "status" not in cols:
            db.execute("ALTER TABLE payment_receipts ADD COLUMN status TEXT NOT NULL DEFAULT 'pending_verification'")
        db.execute("""
            INSERT OR REPLACE INTO payment_receipts (invoice_id, user_id, email, plan, amount, utr, upi_id, created_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_verification')
        """, (inv_id, user_id, user_email, plan, body.amount or fallback_amount, utr_clean[:80], body.upi_id or body.payment_method or "upi_manual", now_iso))
    return {
        "status": "pending_verification",
        "message": "Payment reference submitted. Your plan will activate once verified by admin or Razorpay.",
        "plan": plan,
        "currency": body.currency,
        "user_id": user_id,
        "invoice_id": inv_id,
    }


@app.get("/api/account/receipts")
def get_user_receipts(user: dict = Depends(current_user)):
    user_id = user["sub"]
    with _plan_connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS payment_receipts (
                invoice_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                email TEXT NOT NULL,
                plan TEXT NOT NULL,
                amount INTEGER NOT NULL,
                utr TEXT,
                upi_id TEXT,
                created_at TEXT NOT NULL
            )
        """)
        rows = db.execute(
            "SELECT invoice_id, plan, amount, utr, upi_id, created_at FROM payment_receipts WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,)
        ).fetchall()
    return [{"invoice_id": r[0], "plan": r[1], "amount": r[2], "utr": r[3], "upi_id": r[4], "created_at": r[5]} for r in rows]


class GoogleLoginRequest(BaseModel):
    credential: str = Field(min_length=50, max_length=10000)


@app.post("/api/auth/google")
@app.post("/api/auth/google/")
def google_login(body: GoogleLoginRequest, response: Response):
    if not GOOGLE_CLIENT_ID or not SESSION_SECRET or len(SESSION_SECRET) < 32:
        raise HTTPException(503, "Set GOOGLE_CLIENT_ID and a strong CLIPCRAFT_SESSION_SECRET")
    try:
        from google.oauth2 import id_token
        from google.auth.transport import requests as google_requests
    except ImportError as exc:
        raise HTTPException(503, f"Google auth import failed: {type(exc).__name__}: {exc}") from exc
    try:
        claims = id_token.verify_oauth2_token(body.credential, google_requests.Request(), GOOGLE_CLIENT_ID)
    except Exception as exc:
        raise HTTPException(401, "Google sign-in verification failed") from exc
    if claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com") or not claims.get("email_verified") or not claims.get("sub"):
        raise HTTPException(401, "Google account is not verified")
    user = {k: claims.get(k, "") for k in ("sub", "email", "name", "picture")}
    email = str(user["email"]).strip().lower()
    is_owner = email in (_owner_email(), "sickgenixmusic@gmail.com")
    if is_owner:
        user["role"] = "owner"
        user["plan"] = "scale"
    _check_account_access(user)
    with _plan_connection() as db:
        db.execute(
            "INSERT OR IGNORE INTO managed_users (email, enabled, updated_at) VALUES (?, 1, ?)",
            (email, datetime.now(timezone.utc).isoformat()),
        )
        if is_owner:
            db.execute("""
                INSERT INTO accounts (user_id, plan, pro_until) VALUES (?, 'scale', '2099-12-31T23:59:59Z')
                ON CONFLICT(user_id) DO UPDATE SET plan='scale', pro_until='2099-12-31T23:59:59Z'
            """, (user["sub"],))
        old_identity = db.execute("SELECT user_id FROM managed_identities WHERE email = ?", (email,)).fetchone()
        if old_identity and old_identity[0] != user["sub"]:
            db.execute("UPDATE OR IGNORE accounts SET user_id = ? WHERE user_id = ?", (user["sub"], old_identity[0]))
            db.execute("UPDATE OR IGNORE clip_usage SET user_id = ? WHERE user_id = ?", (user["sub"], old_identity[0]))
            db.execute("DELETE FROM accounts WHERE user_id = ?", (old_identity[0],))
        db.execute("DELETE FROM managed_identities WHERE user_id = ? AND email <> ?", (user["sub"], email))
        db.execute("""
            INSERT INTO managed_identities (email, user_id) VALUES (?, ?)
            ON CONFLICT(email) DO UPDATE SET user_id=excluded.user_id
        """, (email, user["sub"]))
    cookie_samesite = os.environ.get("CLIPCRAFT_COOKIE_SAMESITE", "none" if os.environ.get("RENDER") else "lax").lower()
    cookie_secure = os.environ.get("CLIPCRAFT_COOKIE_SECURE", "1" if (os.environ.get("RENDER") or cookie_samesite == "none") else "0") == "1"
    if cookie_samesite == "none":
        cookie_secure = True
    response.set_cookie(SESSION_COOKIE, _encode_session(user), max_age=24 * 3600,
                        httponly=True, secure=cookie_secure,
                        samesite=cookie_samesite, path="/")
    return {"user": {
        "email": user["email"],
        "name": user["name"],
        "picture": user["picture"],
        "role": user.get("role", "member"),
        "plan": user.get("plan", "scale" if is_owner else "free"),
    }}


@app.get("/api/auth/google")
@app.get("/api/auth/google/")
def google_login_info():
    return {"status": "ok", "message": "Google auth endpoint active. Send POST with Google credential."}


class DemoLoginRequest(BaseModel):
    name: str | None = "ClipCraft Admin"
    email: str | None = "sickgenixmusic@gmail.com"


@app.post("/api/auth/demo-login")
def demo_login(response: Response, body: DemoLoginRequest | None = None):
    if os.environ.get("ENABLE_DEMO_LOGIN", "0") != "1":
        raise HTTPException(403, "Demo login is disabled. Please sign in with Google.")
    email = (body.email if body and body.email else "sickgenixmusic@gmail.com").strip().lower()
    name = (body.name if body and body.name else "ClipCraft Admin").strip()
    is_owner = email in (_owner_email(), "sickgenixmusic@gmail.com")
    user_id = f"user_{hashlib.md5(email.encode()).hexdigest()[:10]}"
    user = {
        "sub": user_id,
        "email": email,
        "name": name,
        "picture": "https://api.dicebear.com/7.x/bottts/svg?seed=ClipCraftAdmin",
        "role": "owner" if is_owner else "member",
        "plan": "scale" if is_owner else "pro",
    }
    with _plan_connection() as db:
        db.execute(
            "INSERT OR IGNORE INTO managed_users (email, enabled, updated_at) VALUES (?, 1, ?)",
            (email, datetime.now(timezone.utc).isoformat()),
        )
        db.execute("""
            INSERT INTO managed_identities (email, user_id) VALUES (?, ?)
            ON CONFLICT(email) DO UPDATE SET user_id=excluded.user_id
        """, (email, user_id))
        expiry = "2099-12-31T23:59:59Z" if is_owner else (datetime.now(timezone.utc) + timedelta(days=365)).isoformat()
        db.execute("""
            INSERT INTO accounts (user_id, plan, pro_until) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, pro_until=excluded.pro_until
        """, (user_id, 'scale' if is_owner else 'pro', expiry))
    cookie_secure = os.environ.get("CLIPCRAFT_COOKIE_SECURE", "1" if os.environ.get("RENDER") else "0") == "1"
    cookie_samesite = os.environ.get("CLIPCRAFT_COOKIE_SAMESITE", "none" if os.environ.get("RENDER") else "lax")
    response.set_cookie(SESSION_COOKIE, _encode_session(user), max_age=30 * 24 * 3600,
                        httponly=True, secure=cookie_secure,
                        samesite=cookie_samesite, path="/")
    return {"user": {k: user[k] for k in ("email", "name", "picture", "role", "plan")}}


@app.get("/api/auth/me")
def auth_me(request: Request):
    token = request.cookies.get(SESSION_COOKIE, "")
    if token and SESSION_SECRET:
        try:
            payload, signature = token.split(".", 1)
            if hmac.compare_digest(_sign(payload), signature):
                user = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                if isinstance(user, dict) and user.get("sub") and int(user.get("exp", 0)) > time.time():
                    email = str(user.get("email", "")).strip().lower()
                    is_owner = email in (_owner_email(), "sickgenixmusic@gmail.com") or user.get("role") == "owner"
                    role = "owner" if is_owner else user.get("role", "member")
                    plan = "scale" if is_owner else user.get("plan", "free")
                    return {"user": {
                        "email": email,
                        "name": user.get("name", "User"),
                        "picture": user.get("picture", ""),
                        "role": role,
                        "plan": plan,
                    }}
        except Exception:
            pass
    return {"user": None}


@app.post("/api/auth/logout")
def auth_logout(response: Response):
    cookie_secure = os.environ.get("CLIPCRAFT_COOKIE_SECURE", "1" if os.environ.get("RENDER") else "0") == "1"
    cookie_samesite = os.environ.get("CLIPCRAFT_COOKIE_SAMESITE", "none" if os.environ.get("RENDER") else "lax")
    response.delete_cookie(SESSION_COOKIE, path="/", samesite=cookie_samesite, secure=cookie_secure)
    return {"status": "signed_out"}


@app.get("/")
def root():
    return {"status": "running", "app": "AI Creator Studio", "version": "2.1"}


@app.get("/healthz")
def healthz():
    return {"status": "healthy"}



@app.get("/api/jobs/history")
def jobs_history(user: dict = Depends(current_user)):
    with _plan_connection() as db:
        rows = db.execute(
            """
            SELECT job_id, month, clips
            FROM clip_usage
            WHERE user_id = ? AND state = 'completed'
            ORDER BY rowid DESC
            LIMIT 100
            """,
            (user["sub"],)
        ).fetchall()

    history = []

    for job_id, month, clip_count in rows:
        result_path = JOBS / job_id / "result.json"

        if not result_path.is_file():
            continue

        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue

        if result.get("status") != "success":
            continue

        history.append({
            "job_id": job_id,
            "month": month,
            "total_clips": result.get("total_clips", clip_count),
            "youtube_url": result.get("youtube_url", ""),
            "clips": [
                {
                    "number": clip.get("number"),
                    "download_url": clip.get("download_url"),
                    "start": clip.get("start"),
                    "end": clip.get("end"),
                }
                for clip in result.get("clips", [])
            ],
        })

    return {"jobs": history, "total": len(history)}


@app.get("/api/jobs/{job_id}")
def job_details(job_id: str, user: dict = Depends(current_user)):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")

    # 1. Check live queue / active state
    live_status = job_queue.get_job_status(job_id)
    if live_status is not None:
        if live_status.get("status") in ["queued", "running"]:
            return live_status
        elif live_status.get("status") == "failed":
            status_code = int(live_status.get("http_status") or 500)
            detail = {
                "job_id": job_id,
                "status": "failed",
                "message": live_status.get("message") or "Clip processing failed",
            }
            if live_status.get("code"):
                detail["code"] = live_status["code"]
            raise HTTPException(status_code, detail=detail)
        elif live_status.get("status") == "success":
            return live_status

    with _plan_connection() as db:
        owner = db.execute(
            "SELECT user_id FROM clip_usage WHERE job_id = ?",
            (job_id,)
        ).fetchone()

    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Job not found")

    result_path = JOBS / job_id / "result.json"

    if not result_path.is_file():
        raise HTTPException(404, "Job result not found")

    return json.loads(result_path.read_text(encoding="utf-8"))

    if not re.fullmatch(r"[a-f0-9]{32}", job_id):

        raise HTTPException(400, "Invalid job ID")

    result_path = JOBS / job_id / "result.json"

    if not result_path.is_file():

        raise HTTPException(404, "Job result not found")




SEO_LANGUAGES = {
    "en": "English", "gu": "Gujarati", "hi": "Hindi",
    "es": "Spanish", "fr": "French", "ar": "Arabic",
}


class SeoDraft(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    title_options: list[str] = Field(default_factory=list)
    description: str = Field(min_length=1, max_length=5000)
    tags: list[str] = Field(min_length=1, max_length=15)
    hashtags: list[str] = Field(min_length=1, max_length=10)
    instagram_caption: str = Field(min_length=1, max_length=2200)


def _smart_seo_fallback(excerpt: str, hook_title: str = "", source_url: str = "", language: str = "en") -> dict:
    clean_excerpt = " ".join((excerpt or hook_title or "Epic Gaming Highlight").split())
    words = [w for w in re.findall(r"[A-Za-z0-9\u0900-\u097F\u0A80-\u0AFF]+", clean_excerpt) if len(w) >= 3]
    stop = {"this", "that", "with", "from", "have", "what", "when", "your", "they", "them", "will", "just", "here", "there"}
    keywords = [w.lower() for w in words if w.lower() not in stop]
    is_gta = any(k in clean_excerpt.lower() for k in ("gta", "vice", "leonida", "police", "heist", "drift", "rp", "car", "chase"))

    base_title = (hook_title or " ".join(clean_excerpt.split()[:10])).strip(" .,:;")[:86]
    if not base_title:
        base_title = "Insane GTA Stream Moment"
    title_1 = f"{base_title} #Shorts"[:100]
    title_2 = f"WAIT FOR THE END 😱 {base_title[:72]} #Shorts"[:100]
    title_3 = f"Unbelievable Clutch 🔥 {base_title[:70]} #Gaming"[:100]

    extracted_tags = []
    for l, r in zip(keywords[:20], keywords[1:20]):
        pair = f"{l} {r}"
        if pair not in extracted_tags:
            extracted_tags.append(pair)
    for kw in keywords[:10]:
        if kw not in extracted_tags:
            extracted_tags.append(kw)

    gaming_tags = [
        "gta 6", "gta 5 rp", "gta gameplay", "gaming shorts",
        "viral gaming clips", "stream highlights", "youtube shorts", "instagram reels",
    ] if is_gta else [
        "viral shorts", "youtube shorts", "instagram reels",
        "stream highlights", "gaming clips", "trending video", "short form content",
    ]
    tags = list(dict.fromkeys(extracted_tags + gaming_tags))[:12]

    hashtags = (
        ["#GTA6", "#GTAV", "#GTARP", "#GamingShorts", "#Shorts", "#Reels", "#Viral", "#Gaming"]
        if is_gta
        else ["#Shorts", "#YouTubeShorts", "#Reels", "#InstagramReels", "#Viral", "#Trending", "#Clips"]
    )[:8]

    yt_desc = (
        f"{title_1}\n\n"
        f"{clean_excerpt[:400]}\n\n"
        f"🔥 Watch till the end for the craziest moment!\n"
        f"📌 Tags: {', '.join(tags[:8])}\n\n"
        f"{' '.join(hashtags)}"
    )[:5000]

    ig_cap = (
        f"{base_title} 🔥👀\n\n"
        f"{clean_excerpt[:300]}\n\n"
        f"Save & Share with your squad! 👇\n\n"
        f"{' '.join(hashtags)}"
    )[:2200]

    return SeoDraft(
        title=title_1,
        title_options=[title_1, title_2, title_3],
        description=yt_desc,
        tags=tags or ["viral shorts", "gaming clips"],
        hashtags=hashtags,
        instagram_caption=ig_cap,
    ).model_dump() | {"draft_mode": "smart", "language": language}


@app.post("/api/jobs/{job_id}/clips/{clip_number}/seo")
def generate_seo(
    job_id: str,
    clip_number: int,
    language: Literal["en", "gu", "hi", "es", "fr", "ar"] = "en",
    user: dict = Depends(current_user),
):
    result = job_details(job_id, user)
    clip = next((c for c in result.get("clips", []) if (c.get("number") == clip_number or c.get("clip_index") == clip_number)), None)
    if clip is None:
        raise HTTPException(404, "Clip not found")

    start, end = clip["start"], clip["end"]
    job_dir = JOBS / job_id
    transcript_file = job_dir / "transcript.json"
    excerpt = str(clip.get("caption") or clip.get("hook_title") or "")
    transcript = {"language": "auto", "segments": [], "words": []}
    if transcript_file.is_file():
        try:
            transcript = json.loads(transcript_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    if not _has_transcript_range(transcript, start, end):
        raw_clip = _ensure_raw_clip(job_dir, clip_number)
        if raw_clip is not None and raw_clip.is_file():
            slice_tr = _transcribe_slice_audio(
                raw_clip,
                job_dir / f"seo_clip_{clip_number}.wav",
                0.0,
                float(clip.get("duration") or max(5.0, end - start)),
                None,
            )
            if slice_tr and (slice_tr.get("segments") or slice_tr.get("words")):
                spoken = _merge_transcript_slice(transcript, slice_tr, float(start))
                if spoken:
                    excerpt = spoken
                try:
                    transcript_file.write_text(json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError:
                    pass
    words = []
    for word in transcript.get("words", []):
        try:
            if float(word["start"]) < end and float(word["end"]) > start:
                words.append(str(word["word"]).strip())
        except (KeyError, TypeError, ValueError):
            continue
    excerpt = " ".join(words).strip() or excerpt

    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()

    prompt_payload = {
        "language": SEO_LANGUAGES[language],
        "hook_title": clip.get("hook_title") or "",
        "transcript": (excerpt or clip.get("hook_title") or "Gaming stream viral highlight")[:4500],
    }

    if gemini_key:
        try:
            sys_prompt = (
                "Generate high-CTR social video SEO metadata for YouTube Shorts and Instagram Reels as JSON with fields: "
                "title (<=100 chars), title_options (array of 3 catchy titles), description (engaging + keywords), "
                "tags (array of 12 searchable phrases), hashtags (array of 8 #tags), instagram_caption (hook + CTA). "
                f"Respond strictly in {SEO_LANGUAGES[language]} (keep gaming/GTA terms natural)."
            )
            g_body = {
                "contents": [{"parts": [{"text": f"{sys_prompt}\n\nInput:\n{json.dumps(prompt_payload, ensure_ascii=False)}"}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            }
            gemini_model = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash").strip()
            g_req = UrlRequest(
                f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent?key={gemini_key}",
                data=json.dumps(g_body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(g_req, timeout=18) as resp:
                g_data = json.load(resp)
            raw_text = g_data["candidates"][0]["content"]["parts"][0]["text"]
            return SeoDraft.model_validate_json(raw_text).model_dump() | {"draft_mode": "gemini"}
        except Exception as exc:
            log.warning("Gemini SEO fallback (%s)", type(exc).__name__)

    if openai_key:
        body = {
            "model": os.environ.get("CLIPCRAFT_SEO_MODEL", "gpt-5-mini"),
            "response_format": {"type": "json_object"},
            "max_completion_tokens": 2400,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Write a factual social-video SEO draft grounded in the supplied clip transcript. "
                        "Return JSON fields title, title_options (3 items), description, tags (up to 12), hashtags (up to 8), instagram_caption. "
                        "Use the requested language."
                    ),
                },
                {"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)},
            ],
        }
        request = UrlRequest(
            "https://api.openai.com/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=25) as response:
                completion = json.load(response)
            return SeoDraft.model_validate_json(completion["choices"][0]["message"]["content"]).model_dump() | {"draft_mode": "openai"}
        except (URLError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
            log.warning("OpenAI SEO fallback (%s)", type(exc).__name__)

    return _smart_seo_fallback(excerpt, str(clip.get("hook_title") or ""), str(result.get("youtube_url") or ""), language)


class SocialConnectRequest(BaseModel):
    account_name: str = ""
    account_id: str = ""
    client_id: str = ""
    client_secret: str = ""
    access_token: str = ""
    refresh_token: str = ""
    redirect_uri: str = ""
    target_id: str = ""
    label: str = ""
    is_default: bool = False


class PublishClipRequest(BaseModel):
    platforms: list[Literal["youtube", "instagram"]] = Field(min_length=1)
    title: str = Field(min_length=1, max_length=100)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    hashtags: str = ""
    instagram_caption: str = ""
    privacy_status: Literal["public", "unlisted", "private"] = "public"
    category_id: str = "20"
    scheduled_at: Optional[str] = None
    target_youtube_id: str = ""
    target_instagram_id: str = ""


@app.get("/api/social/status")
def public_social_status(_: dict = Depends(current_user)):
    accounts = social_publisher.get_accounts_summary()
    res = {
        p: {
            "connected": bool(accounts.get(p, {}).get("connected")),
            "account_name": accounts.get(p, {}).get("account_name") or "",
        }
        for p in ("youtube", "instagram")
    }
    for key in ("youtube_channels", "instagram_channels"):
        res[key] = [
            {
                "id": ch.get("id", ""),
                "account_name": ch.get("account_name", ""),
                "connected": bool(ch.get("connected")),
                "is_default": bool(ch.get("is_default")),
            }
            for ch in (accounts.get(key) or [])
            if ch.get("connected")
        ]
    return res


@app.get("/api/admin/social/accounts")
def admin_social_accounts(_: dict = Depends(admin_user)):
    return {"accounts": social_publisher.get_accounts_summary()}


@app.post("/api/admin/social/{platform}/connect")
def admin_social_connect(
    platform: Literal["youtube", "instagram"],
    body: SocialConnectRequest,
    _: dict = Depends(admin_user),
):
    try:
        saved = social_publisher.save_account(
            platform,
            target_id=body.target_id,
            label=body.label,
            is_default=body.is_default,
            account_name=body.account_name,
            account_id=body.account_id,
            client_id=body.client_id,
            client_secret=body.client_secret,
            access_token=body.access_token,
            refresh_token=body.refresh_token,
            redirect_uri=body.redirect_uri,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"status": "connected" if saved["connected"] else "saved", "account": saved}


@app.post("/api/admin/social/{platform}/disconnect")
def admin_social_disconnect(
    platform: Literal["youtube", "instagram"],
    target_id: str = "",
    delete_row: bool = False,
    _: dict = Depends(admin_user),
):
    key = (target_id or "").strip() or platform
    return {"status": "disconnected", "account": social_publisher.disconnect_account(key, delete_row=delete_row)}


@app.post("/api/admin/social/channels/{channel_id}/default")
def admin_social_set_default_channel(channel_id: str, _: dict = Depends(admin_user)):
    updated = social_publisher.set_default_channel(channel_id)
    if not updated:
        raise HTTPException(404, "Social channel not found")
    return {"status": "updated", "account": updated}


@app.delete("/api/admin/social/channels/{channel_id}")
def admin_social_delete_channel(channel_id: str, _: dict = Depends(admin_user)):
    account = social_publisher.disconnect_account(channel_id, delete_row=True)
    return {"status": "deleted", "account": account}


def _public_origin(request: Request) -> str:
    """Resolve the public HTTPS site origin across Cloudflare Pages proxy and Nginx HTTP hop."""
    pub_origin = (request.headers.get("x-public-origin") or "").strip().rstrip("/")
    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if pub_origin and "203.174.18.94" not in pub_origin:
        base = pub_origin
        if base.startswith("http://") and not base.startswith(("http://localhost", "http://127.0.0.1")):
            base = "https://" + base[7:]
        return base
    if fwd_host and "203.174.18.94" not in fwd_host:
        is_local = fwd_host.startswith(("localhost", "127.0.0.1"))
        return f"{'http' if is_local else 'https'}://{fwd_host}"
    if origin and "203.174.18.94" not in origin:
        return origin
    raw_base = str(request.base_url).rstrip("/")
    if "203.174.18.94" in raw_base or raw_base.startswith("http://127.0.0.1"):
        return os.environ.get("PUBLIC_SITE_URL", "https://clipcraft-ai-studio.pages.dev").strip().rstrip("/")
    return raw_base


def _oauth_redirect_uri(request: Request, platform: str) -> str:
    return f"{_public_origin(request)}/api/social/{platform}/callback"


def _encode_oauth_state(platform: str, target_id: str = "") -> str:
    raw = json.dumps({"p": platform, "t": target_id or "", "exp": int(time.time()) + 1800}, separators=(",", ":"))
    b64 = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return f"{b64}.{_sign(b64)}"


def _decode_oauth_state(state: str) -> dict:
    if not state or "." not in state:
        return {}
    try:
        b64, sig = state.split(".", 1)
        if not hmac.compare_digest(_sign(b64), sig):
            return {}
        data = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
        if isinstance(data, dict) and int(data.get("exp", 0)) > time.time():
            return data
    except Exception:
        pass
    return {}


@app.get("/api/admin/social/{platform}/auth-url")
def admin_social_auth_url(
    platform: Literal["youtube", "instagram"],
    request: Request,
    target_id: str = "",
    _: dict = Depends(admin_user),
):
    redirect_uri = _oauth_redirect_uri(request, platform)
    state = _encode_oauth_state(platform, target_id=target_id.strip())
    try:
        url = social_publisher.build_oauth_url(platform, redirect_uri, state, target_id=target_id.strip())
        return {"auth_url": url, "redirect_uri": redirect_uri}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/social/{platform}/callback")
def social_oauth_callback(
    platform: Literal["youtube", "instagram"],
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
):
    if error:
        from urllib.parse import quote
        return RedirectResponse(f"/admin?social_error={quote(str(error)[:160])}", status_code=302)
    if not code:
        raise HTTPException(400, "Missing OAuth authorization code")
    redirect_uri = _oauth_redirect_uri(request, platform)
    state_data = _decode_oauth_state(state)
    target_id = str(state_data.get("t") or "")
    try:
        saved = social_publisher.exchange_oauth_code(platform, code, redirect_uri, target_id=target_id)
        from urllib.parse import quote
        ch_name = quote(str(saved.get("account_name") or platform)[:80])
        return RedirectResponse(f"/admin?social_connected={platform}&channel={ch_name}", status_code=302)
    except Exception as exc:
        from urllib.parse import quote
        return RedirectResponse(f"/admin?social_error={quote(str(exc)[:180])}", status_code=302)


@app.get("/api/admin/social/schedule")
def admin_list_schedule(_: dict = Depends(admin_user), limit: int = 50):
    return {"posts": social_publisher.list_posts(limit=limit)}


@app.post("/api/jobs/{job_id}/clips/{clip_number}/publish")
def publish_or_schedule_clip(
    job_id: str,
    clip_number: int,
    body: PublishClipRequest,
    request: Request,
    user: dict = Depends(current_user),
):
    # Verify clip exists and belongs to user (or owner)
    result = job_details(job_id, user)
    clip = next((c for c in result.get("clips", []) if (c.get("number") == clip_number or c.get("clip_index") == clip_number)), None)
    if clip is None:
        raise HTTPException(404, "Clip not found")

    public_base = os.environ.get("PUBLIC_API_URL", "").strip() or _public_origin(request)
    target_accounts = {
        k: v
        for k, v in (("youtube", body.target_youtube_id), ("instagram", body.target_instagram_id))
        if v
    }
    created = social_publisher.create_or_publish(
        job_id=job_id,
        clip_number=clip_number,
        platforms=list(body.platforms),
        title=body.title,
        description=body.description,
        tags=body.tags,
        hashtags=body.hashtags,
        instagram_caption=body.instagram_caption,
        privacy_status=body.privacy_status,
        category_id=body.category_id,
        scheduled_at=body.scheduled_at,
        created_by=user.get("email") or user.get("sub", ""),
        public_base_url=public_base,
        target_accounts=target_accounts or None,
    )
    return {"status": "ok", "posts": created}


@app.post("/api/admin/social/schedule/{post_id}/retry")
def admin_retry_scheduled_post(post_id: str, request: Request, _: dict = Depends(admin_user)):
    public_base = os.environ.get("PUBLIC_API_URL", "").strip() or _public_origin(request)
    updated = social_publisher.retry_post(post_id, public_base_url=public_base)
    if not updated:
        raise HTTPException(404, "Scheduled post not found")
    return {"status": "ok", "post": updated}


@app.delete("/api/admin/social/schedule/{post_id}")
def admin_delete_scheduled_post(post_id: str, _: dict = Depends(admin_user)):
    ok = social_publisher.delete_post(post_id)
    if not ok:
        raise HTTPException(404, "Scheduled post not found")
    return {"status": "deleted", "id": post_id}


class AutopilotSettingsUpdate(BaseModel):
    enabled: bool | None = None
    poll_interval_minutes: int | None = Field(default=None, ge=15, le=1440)
    default_stagger_hours: int | None = Field(default=None, ge=1, le=48)
    auto_traffic_cta: str | None = Field(default=None, max_length=300)
    night_window_only: bool | None = None
    shorts_per_day: int | None = Field(default=None, ge=1, le=15)
    short_slots_ist: str | None = Field(default=None, max_length=160)
    clipping_youtube_id: str | None = Field(default=None, max_length=64)
    clipping_instagram_id: str | None = Field(default=None, max_length=64)
    clipping_template: Literal["none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow"] | None = None
    clipping_watermark: str | None = Field(default=None, max_length=48)
    auto_content_rewards: bool | None = None
    clipping_hourly_mode: bool | None = None
    clipping_shorts_per_day: int | None = Field(default=None, ge=1, le=15)
    clipping_slots_ist: str | None = Field(default=None, max_length=160)


class AutopilotChannelCreate(BaseModel):
    channel_input: str = Field(min_length=2, max_length=240)
    channel_name: str = Field(default="", max_length=80)
    channel_mode: Literal["clipping", "music", ""] = ""
    viral_template: Literal["none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow"] = "music_glow"
    ultra_quality: bool = True
    auto_silence_cut: bool = True
    voice_boost: bool = True
    caption_size: Literal["small", "medium", "large", "xlarge"] = "large"
    max_clips: int = Field(default=2, ge=1, le=5)
    target_clip_seconds: int = Field(default=35, ge=15, le=60)
    min_clip_seconds: int = Field(default=0, ge=0, le=60)
    max_clip_seconds: int = Field(default=0, ge=0, le=90)
    watermark_text: str = Field(default="@clipraag_ai", max_length=48)
    hook_title: str = Field(default="", max_length=90)
    required_hashtags: str = Field(default="", max_length=180)
    required_mention: str = Field(default="", max_length=80)
    campaign_id: str = Field(default="", max_length=64)
    platforms: list[Literal["youtube", "instagram"]] = Field(default_factory=lambda: ["youtube"])
    auto_publish: bool = True
    target_social_id: str = Field(default="", max_length=64)
    target_instagram_id: str = Field(default="", max_length=64)


class AutopilotClipSourceRequest(BaseModel):
    source_url: str = Field(min_length=4, max_length=400)
    title: str = Field(default="", max_length=140)
    channel_name: str = Field(default="", max_length=80)
    viral_template: Literal["none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow"] = "music_glow"
    max_clips: int = Field(default=2, ge=1, le=5)
    target_clip_seconds: int = Field(default=35, ge=15, le=60)
    watermark_text: str = Field(default="", max_length=48)
    hook_title: str = Field(default="", max_length=90)
    required_hashtags: str = Field(default="", max_length=180)
    required_mention: str = Field(default="", max_length=80)
    platforms: list[Literal["youtube", "instagram"]] = Field(default_factory=lambda: ["youtube"])
    auto_publish: bool = True
    target_social_id: str = Field(default="", max_length=64)
    target_instagram_id: str = Field(default="", max_length=64)
    force_reclip: bool = False


class AutopilotToggleRequest(BaseModel):
    enabled: bool


class AutopilotChannelTargetRequest(BaseModel):
    target_social_id: Optional[str] = Field(default=None, max_length=64)
    target_instagram_id: Optional[str] = Field(default=None, max_length=64)


@app.get("/api/admin/autopilot/overview")
def admin_autopilot_overview(_: dict = Depends(admin_user)):
    return autopilot_engine.get_overview()


@app.post("/api/admin/autopilot/settings")
def admin_autopilot_settings(body: AutopilotSettingsUpdate, _: dict = Depends(admin_user)):
    updated = autopilot_engine.update_settings(
        enabled=body.enabled,
        poll_interval_minutes=body.poll_interval_minutes,
        default_stagger_hours=body.default_stagger_hours,
        auto_traffic_cta=body.auto_traffic_cta,
        night_window_only=body.night_window_only,
        shorts_per_day=body.shorts_per_day,
        short_slots_ist=body.short_slots_ist,
        clipping_youtube_id=body.clipping_youtube_id,
        clipping_instagram_id=body.clipping_instagram_id,
        clipping_template=body.clipping_template,
        clipping_watermark=body.clipping_watermark,
        auto_content_rewards=body.auto_content_rewards,
        clipping_hourly_mode=body.clipping_hourly_mode,
        clipping_shorts_per_day=body.clipping_shorts_per_day,
        clipping_slots_ist=body.clipping_slots_ist,
    )
    return {"status": "saved", "settings": updated}


@app.post("/api/admin/autopilot/clip-source")
def admin_autopilot_clip_source(body: AutopilotClipSourceRequest, _: dict = Depends(admin_user)):
    try:
        return autopilot_engine.queue_clipping_source(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/autopilot/channels")
def admin_autopilot_add_channel(body: AutopilotChannelCreate, _: dict = Depends(admin_user)):
    try:
        ch = autopilot_engine.add_channel(body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"status": "created", "channel": ch}


@app.post("/api/admin/autopilot/channels/{row_id}/toggle")
def admin_autopilot_toggle_channel(row_id: str, body: AutopilotToggleRequest, _: dict = Depends(admin_user)):
    ch = autopilot_engine.toggle_channel(row_id, body.enabled)
    if not ch:
        raise HTTPException(404, "Autopilot channel not found")
    return {"status": "updated", "channel": ch}


@app.post("/api/admin/autopilot/channels/{row_id}/target")
def admin_autopilot_target_channel(row_id: str, body: AutopilotChannelTargetRequest, _: dict = Depends(admin_user)):
    ch = autopilot_engine.update_channel_target(
        row_id,
        target_social_id=body.target_social_id,
        target_instagram_id=body.target_instagram_id,
    )
    if not ch:
        raise HTTPException(404, "Autopilot channel not found")
    return {"status": "updated", "channel": ch}


@app.post("/api/admin/autopilot/channels/{row_id}/run")
def admin_autopilot_run_channel(row_id: str, _: dict = Depends(admin_user)):
    try:
        return autopilot_engine.run_channel_now(row_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/admin/autopilot/channels/{row_id}")
def admin_autopilot_delete_channel(row_id: str, _: dict = Depends(admin_user)):
    if not autopilot_engine.delete_channel(row_id):
        raise HTTPException(404, "Autopilot channel not found")
    return {"status": "deleted", "id": row_id}


@app.post("/api/admin/autopilot/tick")
def admin_autopilot_tick(_: dict = Depends(admin_user)):
    return autopilot_engine.tick(force=True)


@app.get("/api/jobs/{job_id}/batch.zip")
def download_batch(job_id: str):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")
    folder = JOBS / job_id / "clips_with_captions"
    paths = list(folder.glob("clip_*_captioned.mp4")) if folder.is_dir() else []
    if not paths:
        raw_folder = JOBS / job_id / "clips"
        paths = list(raw_folder.glob("clip_*.mp4")) if raw_folder.is_dir() else []
    if not paths:
        raise HTTPException(404, "Batch clips not found")

    with NamedTemporaryFile(prefix="clipcraft_", suffix=".zip", dir=JOBS, delete=False) as output:
        archive = Path(output.name)
    try:
        with ZipFile(archive, "w") as batch:
            for path in sorted(paths, key=lambda p: p.name):
                batch.write(path, arcname=path.name)
    except (OSError, ValueError):
        archive.unlink(missing_ok=True)
        raise
    return FileResponse(
        archive,
        media_type="application/zip",
        filename=f"clipraag-{job_id[:8]}.zip",
        background=BackgroundTask(archive.unlink, missing_ok=True),
    )


@app.get("/api/jobs/{job_id}/clips/{clip_number}")
def download_clip(
    job_id: str,
    clip_number: int,
):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")

    if not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid clip number")

    clip = (
        JOBS / job_id / "clips_with_captions"
        / f"clip_{clip_number}_captioned.mp4"
    )

    if not clip.is_file():
        clip = JOBS / job_id / "clips" / f"clip_{clip_number}.mp4"

    if not clip.is_file():
        raise HTTPException(404, "Clip not found")

    return FileResponse(
        clip,
        media_type="video/mp4",
        filename=clip.name,
        content_disposition_type="inline",
    )


def _resolve_full_source_video(job_dir: Path) -> Path | None:
    """Return full uncropped source video path if present locally or in YouTube cache."""
    source_file = job_dir / "source_video.mp4"
    if source_file.is_file() and source_file.stat().st_size > 10240:
        return source_file
    result_file = job_dir / "result.json"
    if result_file.is_file():
        try:
            result = json.loads(result_file.read_text(encoding="utf-8"))
            src_url = (result.get("source_url") or result.get("youtube_url") or "").strip()
            vid_id = _extract_source_id(src_url) if src_url else ""
            if vid_id:
                cached = _cached_source_path(vid_id)
                if cached.is_file() and cached.stat().st_size > 10240:
                    return cached
        except Exception:
            pass
    return None


@app.get("/api/jobs/{job_id}/logo")
def get_job_logo(job_id: str):
    """Stream the job's brand logo PNG overlay if present."""
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")
    logo_file = JOBS / job_id / "campaign_logo.png"
    if not logo_file.is_file():
        raise HTTPException(404, "Logo not found")
    return FileResponse(logo_file, media_type="image/png", filename="campaign_logo.png", content_disposition_type="inline")


@app.delete("/api/jobs/{job_id}/logo")
def delete_job_logo(job_id: str, user: dict = Depends(current_user)):
    """Remove the brand logo PNG overlay from a job."""
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")
    with _plan_connection() as db:
        owner = db.execute("SELECT user_id FROM clip_usage WHERE job_id = ?", (job_id,)).fetchone()
    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Job not found")
    job_dir = JOBS / job_id
    (job_dir / "campaign_logo.png").unlink(missing_ok=True)
    result_file = job_dir / "result.json"
    if result_file.is_file():
        try:
            data = json.loads(result_file.read_text(encoding="utf-8"))
            data["has_logo"] = False
            result_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return {"status": "deleted"}


@app.get("/api/jobs/{job_id}/clips/{clip_number}/source-preview")
def source_preview(job_id: str, clip_number: int, full: bool = False):
    """Stream the uncropped clip (or full source video when full=true) for the editor; browser byte-range requests are supported."""
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid job or clip ID")
    job_dir = JOBS / job_id
    raw = _resolve_full_source_video(job_dir) if full else None
    if raw is None:
        raw = _ensure_raw_clip(job_dir, clip_number)
    if raw is None or not raw.is_file():
        raw = job_dir / "clips_with_captions" / f"clip_{clip_number}_captioned.mp4"
    if not raw.is_file():
        raise HTTPException(404, "Original preview not found")
    return FileResponse(
        raw,
        media_type="video/mp4",
        filename=raw.name,
        content_disposition_type="inline",
    )


def _resolve_raw_frame_source(job_dir: Path, clip_number: int) -> tuple[Path | None, float]:
    """Return (uncropped_video_path, base_start_sec) for fast still frame extraction, never returning captioned output."""
    raw = job_dir / "clips" / f"clip_{clip_number}.mp4"
    if raw.is_file() and raw.stat().st_size > 1024:
        return raw, 0.0
    slice_file = job_dir / f"slice_{clip_number}.mp4"
    if slice_file.is_file() and slice_file.stat().st_size > 1024:
        return slice_file, 0.0

    result_file = job_dir / "result.json"
    if not result_file.is_file():
        return None, 0.0
    try:
        result = json.loads(result_file.read_text(encoding="utf-8"))
        entry = next(
            (c for c in result.get("clips", []) if c.get("number") == clip_number or c.get("clip_index") == clip_number),
            None,
        )
        start = max(0.0, float(entry["start"])) if entry and "start" in entry else 0.0
        source_file = job_dir / "source_video.mp4"
        if source_file.is_file() and source_file.stat().st_size > 10240:
            return source_file, start
        src_url = (result.get("source_url") or result.get("youtube_url") or "").strip()
        vid_id = _extract_source_id(src_url) if src_url else ""
        if vid_id:
            cached = _cached_source_path(vid_id)
            if cached.is_file() and cached.stat().st_size > 10240:
                return cached, start
    except Exception:
        pass
    return None, 0.0


@app.get("/api/jobs/{job_id}/clips/{clip_number}/source-frame")
def source_frame(job_id: str, clip_number: int, t: float = 2.0):
    """Return a fast JPEG still from the uncropped clip/source so the user can interactively drag & resize the face region."""
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid job or clip ID")
    job_dir = JOBS / job_id
    media_src, base_offset = _resolve_raw_frame_source(job_dir, clip_number)
    if media_src is None:
        media_src = _ensure_raw_clip(job_dir, clip_number)
        base_offset = 0.0
    if media_src is None or not media_src.is_file():
        raise HTTPException(404, "Uncropped source frame not available for this job")

    seek_t = max(0.0, min(60.0, float(t or 0.0)))
    frame_dir = job_dir / "work"
    frame_dir.mkdir(parents=True, exist_ok=True)
    frame_path = frame_dir / f"raw_frame_{clip_number}_{int(round(seek_t * 10))}.jpg"
    if not frame_path.is_file() or frame_path.stat().st_size < 512:
        abs_seek = max(0.0, base_offset + seek_t)
        try:
            command(
                [
                    "ffmpeg", "-hide_banner", "-nostdin", "-y",
                    "-ss", f"{abs_seek:.2f}",
                    "-i", media_src,
                    "-frames:v", "1",
                    "-vf", "scale=960:-2:flags=bilinear",
                    "-q:v", "3",
                    frame_path,
                ],
                f"Extract raw frame clip {clip_number}",
                30,
            )
        except Exception:
            frame_path = frame_dir / f"raw_frame_{clip_number}_0.jpg"
            if not frame_path.is_file() or frame_path.stat().st_size < 512:
                command(
                    [
                        "ffmpeg", "-hide_banner", "-nostdin", "-y",
                        "-ss", f"{max(0.0, base_offset):.2f}",
                        "-i", media_src,
                        "-frames:v", "1",
                        "-vf", "scale=960:-2:flags=bilinear",
                        "-q:v", "3",
                        frame_path,
                    ],
                    f"Extract raw frame 0 clip {clip_number}",
                    30,
                )
    if not frame_path.is_file():
        raise HTTPException(404, "Unable to extract source frame")
    return FileResponse(frame_path, media_type="image/jpeg", content_disposition_type="inline")


@app.post("/api/process-upload")
def process_upload(
    file: UploadFile = File(...),
    max_clips: int = Form(3, ge=1, le=15),
    target_clip_seconds: int = Form(0),
    min_clip_seconds: int = Form(0),
    max_clip_seconds: int = Form(0),
    show_hook_title: bool = Form(False),
    hook_title: str | None = Form(None),
    watermark_text: str | None = Form(None),
    logo_data_url: str | None = Form(None),
    logo_position: str = Form("top-right"),
    logo_x_pct: float | None = Form(None),
    logo_y_pct: float | None = Form(None),
    logo_scale: float = Form(1.0),
    logo_opacity: float = Form(1.0),
    logo_blend: str = Form("normal"),
    manual_ranges: str | None = Form(None),
    caption_font: str = Form("Arial Black"),
    caption_style: str = Form("Karaoke"),
    caption_color: str = Form("#FACC15"),
    caption_animation: str = Form("pop"),
    caption_language: str = Form("auto"),
    caption_position: Literal["bottom", "top", "middle"] = Form("bottom"),
    caption_size: Literal["small", "medium", "large", "xlarge"] = Form("medium"),
    caption_uppercase: bool = Form(True),
    quality: ExportQuality = Form("standard"),
    template: ClipTemplate | None = Form(None),
    framing: Literal["fit", "crop", "smart", "split"] | None = Form(None),
    reaction_position: ReactionPosition = Form("auto"),
    split_ratio: float = Form(0.50),
    processing_mode: str = Form("auto"),
    cinematic: bool = Form(False),
    viral_template: Literal["none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow"] = Form("none"),
    ultra_quality: bool = Form(False),
    auto_silence_cut: bool = Form(False),
    voice_boost: bool = Form(False),
    progress_bar: bool = Form(False),
    caption_pill: bool = Form(False),
    rhythm_zoom: bool = Form(False),
    floating_callout: bool = Form(False),
    user: dict = Depends(current_user),
):
    if not file.filename or not file.filename.lower().endswith((".mp4", ".mov", ".webm", ".mkv")):
        raise HTTPException(400, "Upload a valid video file (.mp4, .mov, .webm)")

    if job_queue.maintenance_mode:
        raise HTTPException(503, "System is temporarily in maintenance mode. Please try again shortly.")

    job_id = uuid.uuid4().hex
    job_dir = JOBS / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    source_file = job_dir / "source_video.mp4"
    with source_file.open("wb") as output:
        shutil.copyfileobj(file.file, output, length=1024 * 1024)

    parsed_manual: list[ManualClipRange] = []
    if manual_ranges and manual_ranges.strip():
        try:
            raw_list = json.loads(manual_ranges)
            if isinstance(raw_list, list):
                parsed_manual = [ManualClipRange(**item) for item in raw_list[:15]]
        except Exception as exc:
            raise HTTPException(400, f"Invalid manual_ranges JSON: {exc}") from exc

    request = VideoRequest(
        url="mp4-upload",
        max_clips=len(parsed_manual) if parsed_manual else max_clips,
        target_clip_seconds=target_clip_seconds,
        min_clip_seconds=min_clip_seconds,
        max_clip_seconds=max_clip_seconds,
        processing_mode=processing_mode or "auto",
        manual_ranges=parsed_manual,
        show_hook_title=show_hook_title,
        hook_title=hook_title,
        watermark_text=watermark_text,
        logo_data_url=logo_data_url,
        logo_position=logo_position if logo_position in ("top-right", "top-left", "top-center", "bottom-right", "bottom-left", "bottom-center", "custom") else "top-right",
        logo_x_pct=max(3.0, min(97.0, float(logo_x_pct))) if logo_x_pct is not None else None,
        logo_y_pct=max(3.0, min(95.0, float(logo_y_pct))) if logo_y_pct is not None else None,
        logo_scale=max(0.4, min(2.2, float(logo_scale or 1.0))),
        logo_opacity=max(0.1, min(1.0, float(logo_opacity or 1.0))),
        logo_blend=logo_blend if logo_blend in ("normal", "overlay", "softlight", "screen", "lighten", "hardlight", "multiply") else "normal",
        caption_font=caption_font,
        caption_style=caption_style,
        caption_color=caption_color,
        caption_animation=caption_animation,
        caption_language=caption_language,
        caption_position=caption_position,
        caption_size=caption_size,
        caption_uppercase=caption_uppercase,
        quality=quality,
        template=template,
        framing=framing,
        reaction_position=reaction_position,
        split_ratio=max(0.25, min(0.70, float(split_ratio or 0.50))),
        cinematic=cinematic,
        viral_template=viral_template,
        ultra_quality=ultra_quality,
        auto_silence_cut=auto_silence_cut,
        voice_boost=voice_boost,
        progress_bar=progress_bar,
        caption_pill=caption_pill,
        rhythm_zoom=rhythm_zoom,
        floating_callout=floating_callout,
    )
    return _dispatch_queued_job(request, user, source_file, job_id, "upload", file.filename)


@app.get("/api/video-meta")
def video_meta(url: str):
    clean_url = (url or "").strip()
    if not valid_video_url(clean_url):
        raise HTTPException(400, "Use a valid HTTPS YouTube or Twitch (VOD / Clip) URL")
    platform = "twitch" if valid_twitch_url(clean_url) else "youtube"
    try:
        info = _probe_source_fast(clean_url, preferred_lang="auto", max_height=1080)
        return {
            "platform": platform,
            "video_id": info.get("video_id") or "",
            "title": info.get("title") or ("Twitch Video" if platform == "twitch" else "YouTube Video"),
            "author": info.get("author") or ("Twitch Creator" if platform == "twitch" else "Creator"),
            "thumbnail": info.get("thumbnail") or "",
            "duration": float(info.get("duration") or 0.0),
        }
    except Exception as exc:
        log.warning("video_meta probe fallback for %s: %s", clean_url, exc)
        return {
            "platform": platform,
            "video_id": _extract_source_id(clean_url),
            "title": "Selected Twitch Video" if platform == "twitch" else "Selected YouTube Video",
            "author": "Twitch" if platform == "twitch" else "YouTube",
            "thumbnail": "",
            "duration": 0.0,
        }


@app.post("/api/process-video")
def process_video(request: VideoRequest, user: dict = Depends(current_user)):
    if not valid_video_url(request.url):
        raise HTTPException(400, "Use a valid HTTPS YouTube or Twitch (VOD / Clip) URL")

    if job_queue.maintenance_mode:
        raise HTTPException(503, "System is temporarily in maintenance mode. Please try again shortly.")

    job_id = uuid.uuid4().hex
    source_type = "twitch" if valid_twitch_url(request.url) else "youtube"
    return _dispatch_queued_job(request, user, None, job_id, source_type, request.url)


def _youtube_runtime():
    configured = os.environ.get("ATRONIX_DENO_PATH", "").strip()
    candidates = (
        configured,
        shutil.which("deno"),
        str(Path.home() / ".deno" / "bin" / ("deno.exe" if os.name == "nt" else "deno")),
        "/opt/render/.deno/bin/deno",
        shutil.which("node"),
        r"C:\Program Files\nodejs\node.exe",
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            if "node" in Path(candidate).name.lower():
                return f"node:{candidate}"
            return f"deno:{candidate}"
    if shutil.which("node"):
        return "node"
    return "deno"


def _yt_dlp_platform_args(url: str) -> list[str]:
    if valid_youtube_url(url):
        rt = _youtube_runtime()
        return ["--js-runtimes", rt] if ":" in rt or shutil.which(rt) else []
    return []


def _source_platform_label(url: str) -> str:
    return "Twitch" if valid_twitch_url(url) else "YouTube"


def _download_source(url: str, source: Path, *, speculative: bool = False, max_height: int = 1080) -> None:
    label = _source_platform_label(url)
    fmt = (
        f"bv*[height<={max_height}][vcodec^=avc1]+ba[ext=m4a]/"
        f"bv*[height<={max_height}]+ba/"
        f"b[height<={max_height}][ext=mp4]/b"
    )
    command(
        [sys.executable, "-m", "yt_dlp",
         *_yt_dlp_platform_args(url),
         "--no-playlist", "--no-progress",
         "--socket-timeout", "10", "--retries", "2",
         "--concurrent-fragments", "12",
         *(["--max-filesize", "600M"] if speculative else []),
         "-f", fmt,
         "--merge-output-format", "mp4",
         "-o", source, "--", url],
        f"{label} download", 600,
    )
    if not source.is_file():
        raise RuntimeError(f"{label} download failed: no source file was produced")


_download_youtube = _download_source


def _download_source_with_retry(url: str, source: Path, *, max_retries: int = 2, speculative: bool = False, max_height: int = 1080) -> None:
    label = _source_platform_label(url)
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            _download_source(url, source, speculative=speculative, max_height=max_height)
            if source.is_file() and source.stat().st_size > 1024:
                return
        except Exception as e:
            last_err = e
            log.warning("%s download attempt %d/%d failed: %s", label, attempt, max_retries, e)
            if attempt < max_retries:
                time.sleep(1.5 * attempt)
    raise RuntimeError(f"{label} download failed after {max_retries} attempts: {last_err}")


_download_youtube_with_retry = _download_source_with_retry


def _parse_vtt_subs(content: str) -> dict:
    """Parse VTT/SRT subtitle text into standard transcript dict, handling YouTube rolling cues & word timings."""
    time_re = re.compile(r'(\d{1,2}:)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(\d{1,2}:)?(\d{2}):(\d{2})[.,](\d{3})')
    inline_ts_re = re.compile(r'<(\d{1,2}:)?(\d{2}):(\d{2})[.,](\d{3})>')
    tag_re = re.compile(r'<[^>]+>')

    def to_secs(h, m, s, ms):
        hours = int(h.replace(':', '')) if h else 0
        return hours * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

    segments = []
    all_words = []
    blocks = re.split(r'\r?\n\s*\r?\n', content.strip())

    last_text = ""
    for block in blocks:
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        time_match = None
        raw_lines = []
        for line in lines:
            m = time_re.search(line)
            if m:
                time_match = m
            elif not line.startswith(('NOTE', 'WEBVTT', 'Kind:', 'Language:')) and not line.isdigit():
                raw_lines.append(line)

        if not time_match or not raw_lines:
            continue

        g = time_match.groups()
        start = to_secs(g[0], g[1], g[2], g[3])
        end = to_secs(g[4], g[5], g[6], g[7])
        if end <= start:
            continue

        # YouTube auto-subs repeat the prior line on line 1 and put inline <ts> on the active line
        has_inline = any(inline_ts_re.search(l) for l in raw_lines)
        active_line = next((l for l in reversed(raw_lines) if inline_ts_re.search(l)), raw_lines[-1]) if (has_inline or len(raw_lines) > 1) else raw_lines[0]
        clean_text = ' '.join(html.unescape(tag_re.sub('', active_line)).split())
        if not clean_text or clean_text == last_text:
            continue
        # Skip ultra-short YouTube transition cues (<0.12s) that only flush rolling display
        if end - start < 0.12 and not has_inline:
            continue
        last_text = clean_text
        seg_end_refined = end

        # Extract exact inline word timestamps if present (YouTube VTT <HH:MM:SS.mmm><c> word</c>)
        cue_words = []
        if inline_ts_re.search(active_line):
            parts = inline_ts_re.split(active_line)
            # parts = [prefix, h, m, s, ms, chunk, h, m, s, ms, chunk, ...]
            timed_chunks = []
            prefix_txt = ' '.join(html.unescape(tag_re.sub('', parts[0])).split())
            first_inline_ts = (
                to_secs(parts[1], parts[2], parts[3], parts[4])
                if len(parts) >= 5
                else start
            )
            if prefix_txt:
                prefix_start = max(start, first_inline_ts - 0.32 * max(1, len(prefix_txt.split())))
                timed_chunks.append((prefix_start, prefix_txt))
            idx = 1
            while idx + 4 < len(parts):
                w_ts = to_secs(parts[idx], parts[idx + 1], parts[idx + 2], parts[idx + 3])
                w_txt = ' '.join(html.unescape(tag_re.sub('', parts[idx + 4])).split())
                if w_txt:
                    timed_chunks.append((max(start, min(end, w_ts)), w_txt))
                idx += 5
            for c_i, (c_start, c_txt) in enumerate(timed_chunks):
                c_end = timed_chunks[c_i + 1][0] if (c_i + 1 < len(timed_chunks) and timed_chunks[c_i + 1][0] > c_start) else max(c_start + 0.18, min(end, c_start + 0.45))
                sub_words = c_txt.split()
                if sub_words:
                    w_dur = max(0.05, (c_end - c_start) / len(sub_words))
                    for wi, w in enumerate(sub_words):
                        ws = c_start + wi * w_dur
                        w_item = {'word': w, 'start': round(ws, 2), 'end': round(ws + w_dur, 2)}
                        all_words.append(w_item)
                        cue_words.append(w_item)
            if cue_words:
                seg_end_refined = min(end, max(start + 0.2, cue_words[-1]['end'] + 0.12))
        else:
            words = clean_text.split()
            if words:
                w_dur = (end - start) / len(words)
                for idx, w in enumerate(words):
                    ws = start + idx * w_dur
                    w_item = {'word': w, 'start': round(ws, 2), 'end': round(ws + w_dur, 2)}
                    all_words.append(w_item)
                    cue_words.append(w_item)

        segments.append({
            'start': round(start, 2),
            'end': round(seg_end_refined, 2),
            'text': clean_text,
            'words': cue_words,
        })

    # Clamp overlapping rolling VTT segment ends so real pauses aren't hidden
    for i in range(len(segments) - 1):
        nxt_s = segments[i + 1]['start']
        if segments[i]['end'] > nxt_s > segments[i]['start'] + 0.15:
            segments[i]['end'] = round(nxt_s, 2)

    return {
        'language': 'auto',
        'source': 'vtt',
        'segments': segments,
        'words': all_words,
        'total_words': len(all_words)
    }


def _fetch_youtube_cloud_transcript(url: str, job_dir: Path, preferred_lang: str = "auto") -> tuple[dict | None, float | None]:
    """Fetch YouTube cloud auto-generated or manual subtitles in ~1s without downloading video."""
    try:
        sub_prefix = str(job_dir / "cloud_sub")
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--js-runtimes", _youtube_runtime(),
            "--no-playlist", "--no-progress",
            "--extractor-args", "youtube:player_client=android,web",
            "--skip-download",
            "--write-auto-subs", "--write-subs",
            "--sub-langs", "en.*,hi.*,gu.*,mr.*,bn.*,ta.*,te.*,ur.*,all,-live_chat",
            "--sub-format", "vtt/srt/best",
            "--print", "%(duration)s",
            "-o", f"{sub_prefix}.%(ext)s",
            "--", url,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=40)

        # Parse duration from stdout
        duration = None
        for line in res.stdout.splitlines():
            line = line.strip()
            try:
                val = float(line)
                if val > 0:
                    duration = val
                    break
            except ValueError:
                continue

        # Look for downloaded subtitle files
        sub_files = list(job_dir.glob("cloud_sub*.vtt")) + list(job_dir.glob("cloud_sub*.srt"))
        if not sub_files:
            log.info("No cloud subtitles found for %s (exit code %s)", url, res.returncode)
            return None, duration

        # Pick best subtitle file based on preference
        chosen_sub = sub_files[0]
        pref = (preferred_lang or "auto").strip().lower()
        if pref not in ("auto", ""):
            for sf in sub_files:
                if f".{pref}" in sf.name.lower():
                    chosen_sub = sf
                    break
        else:
            # Default priority: Hindi > English > Gujarati > first available
            for lang_tag in ["hi", "en", "gu"]:
                found = False
                for sf in sub_files:
                    if f".{lang_tag}" in sf.name.lower():
                        chosen_sub = sf
                        found = True
                        break
                if found:
                    break

        vtt_content = chosen_sub.read_text(encoding="utf-8", errors="ignore")
        transcript = _parse_vtt_subs(vtt_content)
        if transcript and transcript.get("segments") and len(transcript["segments"]) >= 2:
            log.info("Extracted %d segments and %d words from cloud subtitles: %s",
                     len(transcript["segments"]), len(transcript.get("words", [])), chosen_sub.name)
            return transcript, duration
        return None, duration
    except Exception as e:
        log.warning("Cloud subtitle extraction failed: %s", e)
        return None, None


def _extract_youtube_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else ""


def _extract_twitch_id(url: str) -> str:
    raw = (url or "").strip()
    if not valid_twitch_url(raw):
        return ""
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host == "clips.twitch.tv":
        m_q = re.search(r"(?:^|[?&])clip=([^&]+)", parsed.query)
        slug = m_q.group(1) if m_q else path.strip("/").split("/")[-1]
        clean = re.sub(r"[^A-Za-z0-9_-]", "", slug)[:64]
        return f"tw_clip_{clean}" if clean else ""
    if host == "player.twitch.tv":
        m_v = re.search(r"(?:^|[?&])video=v?(\d+)", parsed.query)
        return f"tw_vod_{m_v.group(1)}" if m_v else ""
    m_vod = re.match(r"^/(?:[^/]+/v(?:ideo)?|videos)/(\d+)/?$", path)
    if m_vod:
        return f"tw_vod_{m_vod.group(1)}"
    m_clip = re.match(r"^/(?:[^/]+/)?clip/([^/?#&]+)/?$", path)
    if m_clip:
        clean = re.sub(r"[^A-Za-z0-9_-]", "", m_clip.group(1))[:64]
        return f"tw_clip_{clean}" if clean else ""
    return f"tw_{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def _extract_source_id(url: str) -> str:
    if valid_twitch_url(url):
        return _extract_twitch_id(url)
    return _extract_youtube_id(url)


def _pick_direct_stream_urls(info: dict, max_height: int = 1080) -> tuple[str | None, str | None]:
    """Select direct CDN HD video & audio URLs (<=max_height mp4/m4a) from yt-dlp info JSON."""
    formats = info.get("formats") or []
    best_video = None
    best_audio = None
    best_muxed = None

    for fmt in formats:
        url = fmt.get("url")
        if not url or not str(url).startswith("http"):
            continue
        ext = (fmt.get("ext") or "").lower()
        note = (fmt.get("format_note") or "").lower()
        if ext == "mhtml" or note == "storyboard":
            continue
        raw_vcodec = fmt.get("vcodec")
        raw_acodec = fmt.get("acodec")
        vcodec = raw_vcodec or "none"
        acodec = raw_acodec or "none"
        proto = (fmt.get("protocol") or "").lower()
        height = fmt.get("height") or 0
        tbr = fmt.get("tbr") or 0
        is_https = proto == "https" or (not proto and ".m3u8" not in str(url).lower())
        is_hls = "m3u8" in proto or ".m3u8" in str(url).lower()
        is_h264 = vcodec.startswith("avc") or "h264" in vcodec.lower()
        is_portrait = str(fmt.get("format_id") or "").startswith("portrait")

        # Twitch Clips and some extractors omit vcodec/acodec on muxed MP4/HLS formats
        implicit_muxed = (
            raw_vcodec is None
            and raw_acodec is None
            and (height > 0 or ext == "mp4" or ".mp4" in str(url).lower() or is_hls)
        )

        if implicit_muxed or (vcodec != "none" and acodec != "none"):
            if height <= max_height:
                score = (not is_portrait, height, is_https and not is_hls, is_h264, ext == "mp4", tbr)
                if best_muxed is None or score > best_muxed[0]:
                    best_muxed = (score, url)
        elif vcodec != "none" and acodec == "none":
            if height <= max_height and ext == "mp4":
                # Prefer H.264 + direct HTTPS range-seekable URLs for instant 5s -c copy
                score = (is_https, is_h264, height, tbr)
                if best_video is None or score > best_video[0]:
                    best_video = (score, url)
        elif acodec != "none" and vcodec == "none":
            if ext in ("m4a", "mp4", "webm"):
                score = (is_https, ext == "m4a", tbr)
                if best_audio is None or score > best_audio[0]:
                    best_audio = (score, url)

    if best_video and best_audio:
        return best_video[1], best_audio[1]
    if best_muxed:
        return best_muxed[1], None
    return None, None


def _fetch_sub_from_info(info: dict, preferred_lang: str = "auto") -> dict | None:
    """Download & parse VTT subtitle directly from yt-dlp JSON subtitle map in ~0.3s."""
    sub_maps = [info.get("subtitles") or {}, info.get("automatic_captions") or {}]
    pref = (preferred_lang or "auto").strip().lower()
    lang_order = [pref] if pref not in ("auto", "") else []
    lang_order.extend(["hi", "en", "en-orig", "en-US", "gu", "hi-orig"])

    chosen_url = None
    for sub_map in sub_maps:
        if not isinstance(sub_map, dict):
            continue
        for lang in lang_order:
            tracks = sub_map.get(lang) or next(
                (v for k, v in sub_map.items() if k.lower().startswith(lang.split("-")[0])),
                None,
            )
            if isinstance(tracks, list):
                vtt_track = next((t for t in tracks if t.get("ext") == "vtt" and t.get("url")), None)
                if not vtt_track:
                    vtt_track = next((t for t in tracks if t.get("ext") == "srt" and t.get("url")), None)
                if vtt_track:
                    chosen_url = vtt_track["url"]
                    break
        if chosen_url:
            break

    if not chosen_url:
        return None

    try:
        req = UrlRequest(chosen_url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(req, timeout=8) as resp:
            content = resp.read().decode("utf-8", errors="ignore")
        parsed = _parse_vtt_subs(content)
        if parsed and len(parsed.get("segments", [])) >= 2:
            return parsed
    except Exception as exc:
        log.debug("Direct subtitle URL fetch failed: %s", exc)
    return None


def _probe_source_fast(url: str, preferred_lang: str = "auto", max_height: int = 1080) -> dict:
    """1-shot yt-dlp --dump-single-json with disk cache for 1-2s repeat lookups."""
    vid_id = _extract_source_id(url)
    meta_file = (YT_CACHE / f"meta_{vid_id}_{max_height}.json") if vid_id else None
    now = time.time()

    if meta_file and meta_file.is_file():
        try:
            cached = json.loads(meta_file.read_text(encoding="utf-8"))
            # Stream URLs stay fresh ~90 minutes; metadata & heatmap cached long-term
            if now - float(cached.get("cached_at", 0)) < 5400 and cached.get("video_url"):
                log.info("Fast cache hit for %s", vid_id)
                return cached
        except Exception:
            pass

    cmd = [
        sys.executable, "-m", "yt_dlp",
        *_yt_dlp_platform_args(url),
        "--no-playlist", "--no-warnings", "--skip-download",
        "--socket-timeout", "10",
        "--dump-single-json",
        "--", url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"Fast probe failed: {(res.stderr or '')[-500:]}")

    info = json.loads(res.stdout)
    video_url, audio_url = _pick_direct_stream_urls(info, max_height=max_height)
    transcript = _fetch_sub_from_info(info, preferred_lang=preferred_lang)
    thumbs = info.get("thumbnails") or []
    best_thumb = info.get("thumbnail") or (thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else "")
    data = {
        "video_id": info.get("id") or vid_id,
        "title": info.get("title") or "",
        "author": info.get("uploader") or info.get("channel") or "",
        "thumbnail": best_thumb or "",
        "duration": float(info.get("duration") or 0.0),
        "heatmap": info.get("heatmap") or [],
        "chapters": info.get("chapters") or [],
        "transcript": transcript,
        "video_url": video_url,
        "audio_url": audio_url,
        "cached_at": now,
    }
    if meta_file:
        try:
            meta_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return data


_probe_youtube_fast = _probe_source_fast


def _resolve_hls_uri_tag(line: str, base_url: str) -> str:
    return re.sub(r'URI="([^"]+)"', lambda m: f'URI="{urljoin(base_url, m.group(1))}"', line)


def _fetch_hls_text(url: str) -> str:
    req = UrlRequest(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=12) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _build_hls_slice_playlist(
    m3u8_url: str,
    start: float,
    end: float,
    out_m3u8: Path,
    *,
    max_height: int = 1080,
) -> float | None:
    """Create a local mini-playlist containing only the HLS segments covering [start, end]."""
    text = _fetch_hls_text(m3u8_url)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    # Follow master playlist to the highest-quality variant <= max_height if needed.
    if any(ln.startswith("#EXT-X-STREAM-INF:") for ln in lines):
        variants: list[tuple[tuple[int, int, int], str]] = []
        i = 0
        while i < len(lines):
            ln = lines[i]
            if ln.startswith("#EXT-X-STREAM-INF:") and i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                m_res = re.search(r"RESOLUTION=\d+x(\d+)", ln)
                m_bw = re.search(r"BANDWIDTH=(\d+)", ln)
                h = int(m_res.group(1)) if m_res else 0
                bw = int(m_bw.group(1)) if m_bw else 0
                variants.append(((1 if (h == 0 or h <= max_height) else 0, h if h <= max_height else -h, bw), urljoin(m3u8_url, lines[i + 1])))
                i += 2
                continue
            i += 1
        if not variants:
            return None
        variants.sort(key=lambda item: item[0], reverse=True)
        m3u8_url = variants[0][1]
        lines = [ln.strip() for ln in _fetch_hls_text(m3u8_url).splitlines() if ln.strip()]

    out: list[str] = []
    cur_map: str | None = None
    cur_key: str | None = None
    first_t: float | None = None
    cur_t = 0.0
    pad_before = 2.5
    pad_after = 2.0
    pending_byterange: str | None = None
    pending_discontinuity = False

    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith(("#EXTM3U", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-INDEPENDENT-SEGMENTS")):
            out.append(ln)
        elif ln.startswith("#EXT-X-MAP:"):
            cur_map = _resolve_hls_uri_tag(ln, m3u8_url)
            if first_t is not None:
                out.append(cur_map)
        elif ln.startswith("#EXT-X-KEY:"):
            cur_key = _resolve_hls_uri_tag(ln, m3u8_url)
            if first_t is not None:
                out.append(cur_key)
        elif ln.startswith("#EXT-X-DISCONTINUITY"):
            if first_t is not None:
                pending_discontinuity = True
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            pending_byterange = ln
        elif ln.startswith("#EXTINF:"):
            try:
                seg_dur = float(ln.split(":", 1)[1].split(",", 1)[0])
            except (ValueError, IndexError):
                seg_dur = 10.0
            j = i + 1
            seg_br = pending_byterange
            pending_byterange = None
            while j < len(lines) and lines[j].startswith("#"):
                if lines[j].startswith("#EXT-X-BYTERANGE:"):
                    seg_br = lines[j]
                j += 1
            if j < len(lines):
                seg_uri = urljoin(m3u8_url, lines[j])
                if cur_t + seg_dur > start - pad_before and cur_t < end + pad_after:
                    if first_t is None:
                        first_t = cur_t
                        if cur_map:
                            out.append(cur_map)
                        if cur_key:
                            out.append(cur_key)
                    if pending_discontinuity:
                        out.append("#EXT-X-DISCONTINUITY")
                        pending_discontinuity = False
                    out.append(ln)
                    if seg_br:
                        out.append(seg_br)
                    out.append(seg_uri)
                cur_t += seg_dur
                i = j + 1
                continue
        i += 1

    if first_t is None:
        return None
    out.append("#EXT-X-ENDLIST")
    out_m3u8.write_text("\n".join(out) + "\n", encoding="utf-8")
    return max(0.0, start - first_t)


def _download_direct_copy_slice(
    video_url: str,
    audio_url: str | None,
    start: float,
    end: float,
    target_file: Path,
) -> bool:
    """Frame-accurate slice directly from YouTube/Twitch CDN (uses mini-playlist stream copy for HLS VODs)."""
    tmp_file = target_file.with_name(f".{target_file.stem}.tmp.mp4")
    mini_m3u8 = target_file.with_name(f".{target_file.stem}.mini.m3u8")
    tmp_file.unlink(missing_ok=True)
    mini_m3u8.unlink(missing_ok=True)
    target_file.unlink(missing_ok=True)
    try:
        s_start = max(0.0, float(start))
        s_end = max(s_start + 2.0, float(end))
        dur = s_end - s_start

        if ".m3u8" in video_url.lower() and not audio_url:
            seek_in = _build_hls_slice_playlist(video_url, s_start, s_end, mini_m3u8)
            if seek_in is not None and mini_m3u8.is_file():
                hls_timeout = max(45, min(120, int(dur * 2.0)))
                slice_enc = get_fast_video_encoder(threads=2, quality="compact")
                cmd = [
                    "ffmpeg", "-hide_banner", "-nostdin", "-y",
                    "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                    "-ss", f"{seek_in:.3f}",
                    "-i", str(mini_m3u8),
                    "-t", f"{dur:.3f}",
                    "-map", "0:v:0", "-map", "0:a?",
                    "-vf", "setpts=PTS-STARTPTS",
                    "-af", "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS",
                    *slice_enc, "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(tmp_file),
                ]
                command(cmd, f"HLS slice {s_start:.1f}s", hls_timeout)
                if tmp_file.is_file() and tmp_file.stat().st_size > 2048:
                    info = probe(tmp_file)
                    if "video" in info.get("streams", []):
                        tmp_file.replace(target_file)
                        return True
                tmp_file.unlink(missing_ok=True)
                return False

        slice_timeout = max(45, min(120, int(dur * 2.2)))
        net_opts = ["-rw_timeout", "10000000", "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"]
        slice_enc = get_fast_video_encoder(threads=2, quality="compact")
        if audio_url:
            cmd = [
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                *net_opts, "-ss", f"{s_start:.3f}", "-i", video_url,
                *net_opts, "-ss", f"{s_start:.3f}", "-i", audio_url,
                "-t", f"{dur:.3f}",
                "-map", "0:v:0", "-map", "1:a:0",
                "-vf", "setpts=PTS-STARTPTS",
                "-af", "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS",
                *slice_enc, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                str(tmp_file),
            ]
        else:
            cmd = [
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                *net_opts, "-ss", f"{s_start:.3f}", "-i", video_url,
                "-t", f"{dur:.3f}",
                "-map", "0:v:0", "-map", "0:a?",
                "-vf", "setpts=PTS-STARTPTS",
                "-af", "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS",
                *slice_enc, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                str(tmp_file),
            ]
        command(cmd, f"Accurate CDN slice {s_start:.1f}s", slice_timeout)
        if not tmp_file.is_file() or tmp_file.stat().st_size <= 2048:
            tmp_file.unlink(missing_ok=True)
            return False
        # Validate moov atom & streams before committing slice file
        info = probe(tmp_file)
        if "video" not in info.get("streams", []):
            tmp_file.unlink(missing_ok=True)
            return False
        tmp_file.replace(target_file)
        return True
    except Exception as exc:
        tmp_file.unlink(missing_ok=True)
        target_file.unlink(missing_ok=True)
        log.warning("Direct copy slice failed (%.1fs-%.1fs): %s", start, end, exc)
        return False
    finally:
        mini_m3u8.unlink(missing_ok=True)


_cache_io_lock = Lock()


def _cached_source_path(vid_id: str) -> Path:
    return YT_CACHE / f"source_{vid_id}.mp4"


def _get_cached_source(vid_id: str, destination: Path) -> bool:
    """Reuse cached YouTube source MP4 via hardlink/copy so repeat links don't re-download."""
    if not vid_id:
        return False
    cached = _cached_source_path(vid_id)
    if not cached.is_file() or cached.stat().st_size < 10240:
        return False
    # Expire cached source after 24 hours
    if time.time() - cached.stat().st_mtime > 86400:
        return False
    try:
        destination.unlink(missing_ok=True)
        try:
            os.link(cached, destination)
        except OSError:
            shutil.copyfile(cached, destination)
        return destination.is_file() and destination.stat().st_size > 10240
    except OSError:
        return False


def _save_cached_source(vid_id: str, source_file: Path) -> None:
    if not vid_id or not source_file.is_file() or source_file.stat().st_size < 10240:
        return
    cached = _cached_source_path(vid_id)
    with _cache_io_lock:
        if cached.is_file() and cached.stat().st_size == source_file.stat().st_size:
            return
        tmp = YT_CACHE / f".source_{vid_id}_{uuid.uuid4().hex[:6]}.tmp.mp4"
        try:
            try:
                os.link(source_file, tmp)
            except OSError:
                shutil.copyfile(source_file, tmp)
            tmp.replace(cached)
        except OSError:
            tmp.unlink(missing_ok=True)


def _cached_transcript_path(vid_id: str, lang: str) -> Path:
    clean_lang = re.sub(r"[^a-z0-9_-]", "", (lang or "auto").strip().lower()) or "auto"
    return YT_CACHE / f"transcript_{vid_id}_{clean_lang}.json"


def _get_cached_transcript(vid_id: str, lang: str) -> dict | None:
    if not vid_id:
        return None
    path = _cached_transcript_path(vid_id, lang)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("segments"):
            return data
    except Exception:
        pass
    return None


def _save_cached_transcript(vid_id: str, lang: str, transcript: dict) -> None:
    if not vid_id or not isinstance(transcript, dict) or not transcript.get("segments"):
        return
    path = _cached_transcript_path(vid_id, lang)
    try:
        path.write_text(json.dumps(transcript, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _used_ranges_path(user_id: str, vid_id: str) -> Path:
    key = hashlib.sha256(f"{user_id}:{vid_id}".encode()).hexdigest()[:16]
    return YT_CACHE / f"used_{key}.json"


def _get_used_ranges(user_id: str, vid_id: str) -> list[tuple[float, float]]:
    if not vid_id:
        return []
    path = _used_ranges_path(user_id, vid_id)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [
            (float(item[0]), float(item[1]))
            for item in raw
            if isinstance(item, (list, tuple)) and len(item) == 2 and float(item[1]) > float(item[0])
        ]
    except Exception:
        return []


def _record_used_ranges(user_id: str, vid_id: str, clips: list[dict], duration: float) -> None:
    if not vid_id or not clips:
        return
    path = _used_ranges_path(user_id, vid_id)
    with _cache_io_lock:
        existing = _get_used_ranges(user_id, vid_id)
        new_items = [(float(c["start"]), float(c["end"])) for c in clips if "start" in c and "end" in c]
        # If nearly all of the video has already been covered, reset history to only the newest clips so it cycles cleanly
        merged = existing + new_items
        if duration > 0:
            covered = sum(e - s for s, e in merged)
            if covered >= duration * 0.85 and len(existing) >= len(new_items):
                merged = new_items
        merged = merged[-30:]
        try:
            path.write_text(json.dumps(merged), encoding="utf-8")
        except Exception:
            pass


def _compute_audio_peaks(audio_path: Path, top_k: int = 12) -> list[tuple[float, float]]:
    """Fast ~50ms RMS energy spike detector on 16kHz PCM WAV to locate hype/reaction moments."""
    if not audio_path.is_file() or audio_path.stat().st_size < 32000:
        return []
    try:
        import wave
        import numpy as np

        with wave.open(str(audio_path), "rb") as wf:
            rate = wf.getframerate() or 16000
            channels = wf.getnchannels() or 1
            raw = wf.readframes(wf.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16)
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
        sec_len = int(rate)
        n_secs = len(samples) // sec_len
        if n_secs < 4:
            return []
        trimmed = samples[: n_secs * sec_len].reshape(n_secs, sec_len).astype(np.float32)
        rms = np.sqrt(np.mean(trimmed * trimmed, axis=1))
        med = float(np.median(rms)) or 1.0
        peak_max = float(np.max(rms)) or med
        if peak_max <= med * 1.1:
            return []
        # Score relative loudness spikes
        rel = np.clip((rms - med) / max(1.0, peak_max - med), 0.0, 1.0)
        order = np.argsort(rel)[::-1]
        peaks: list[tuple[float, float]] = []
        for idx in order:
            t = float(idx)
            val = float(rel[idx])
            if val < 0.25:
                break
            if any(abs(t - pt) < 8.0 for pt, _ in peaks):
                continue
            peaks.append((round(t, 2), round(val, 3)))
            if len(peaks) >= top_k:
                break
        return peaks
    except Exception:
        return []


def _compute_audio_silences(audio_path: Path, frame_ms: int = 100) -> list[float]:
    """Return timestamps (in seconds) of quiet speech pauses in 16kHz PCM WAV."""
    if not audio_path.is_file() or audio_path.stat().st_size < 32000:
        return []
    try:
        import wave
        import numpy as np

        with wave.open(str(audio_path), "rb") as wf:
            rate = wf.getframerate() or 16000
            channels = wf.getnchannels() or 1
            raw = wf.readframes(wf.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16)
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
        win = max(160, int(rate * frame_ms / 1000))
        n_wins = len(samples) // win
        if n_wins < 10:
            return []
        frames = samples[: n_wins * win].reshape(n_wins, win).astype(np.float32)
        rms = np.sqrt(np.mean(frames * frames, axis=1))
        med = float(np.median(rms)) or 1.0
        p20 = float(np.percentile(rms, 22))
        thresh = max(p20 * 1.35, med * 0.42)
        quiet = rms <= thresh

        silences: list[float] = []
        run_start: int | None = None
        min_run = max(2, round(200 / frame_ms))
        for idx, is_q in enumerate(quiet):
            if is_q and run_start is None:
                run_start = idx
            elif not is_q and run_start is not None:
                if idx - run_start >= min_run:
                    mid_idx = (run_start + idx) / 2.0
                    silences.append(round((mid_idx * win) / rate, 2))
                run_start = None
        if run_start is not None and n_wins - run_start >= min_run:
            mid_idx = (run_start + n_wins) / 2.0
            silences.append(round((mid_idx * win) / rate, 2))
        return silences
    except Exception:
        return []


def _snap_time_to_silence(target: float, silences: list[float], max_shift: float = 4.5) -> float:
    if not silences:
        return target
    best = target
    best_dist = max_shift
    for st in silences:
        d = abs(st - target)
        if d < best_dist:
            best_dist = d
            best = st
    return best


def _pick_fallback_highlights(
    duration: float,
    desired_clips: int,
    clip_dur: float,
    exclude_ranges: list[tuple[float, float]] | None = None,
    label_prefix: str = "Viral Scene",
    audio_peaks: list[tuple[float, float]] | None = None,
    audio_silences: list[float] | None = None,
) -> list[dict]:
    """Pick varied non-overlapping windows across the video, preferring loud audio peaks and snapping cuts to pauses."""
    dur = max(6.0, float(duration or 60.0))
    c_len = min(dur, max(8.0, float(clip_dur)))
    max_start = max(0.0, dur - c_len)

    candidates: list[tuple[float, float, float, float]] = []
    # First include windows starting 2s before detected audio excitement peaks
    if audio_peaks:
        for t, val in audio_peaks:
            s = round(min(max_start, max(0.0, t - 2.5)), 2)
            e = round(min(dur, s + c_len), 2)
            if audio_silences:
                s = round(max(0.0, _snap_time_to_silence(s, audio_silences, max_shift=4.0)), 2)
                e = round(min(dur, _snap_time_to_silence(e, audio_silences, max_shift=4.5)), 2)
            if e - s < 4.0:
                continue
            overlap_used = 0.0
            if exclude_ranges:
                for us, ue in exclude_ranges:
                    inter = min(e, ue) - max(s, us)
                    if inter > 0:
                        overlap_used = max(overlap_used, inter / max(1.0, e - s))
            candidates.append((overlap_used, -float(val), s, e))

    # Also add evenly distributed candidate offsets (with phase offsets so repeat calls explore new spots)
    run_idx = len(exclude_ranges) if exclude_ranges else 0
    num_candidates = max(desired_clips * 4, 16)
    for k in range(num_candidates):
        frac = ((k + (run_idx * 0.37)) % num_candidates) / num_candidates
        s = round(min(max_start, max(0.0, max_start * frac)), 2)
        e = round(min(dur, s + c_len), 2)
        if audio_silences:
            s = round(max(0.0, _snap_time_to_silence(s, audio_silences, max_shift=4.0)), 2)
            e = round(min(dur, _snap_time_to_silence(e, audio_silences, max_shift=4.5)), 2)
        if e - s < 4.0:
            continue
        overlap_used = 0.0
        if exclude_ranges:
            for us, ue in exclude_ranges:
                inter = min(e, ue) - max(s, us)
                if inter > 0:
                    overlap_used = max(overlap_used, inter / max(1.0, e - s))
        candidates.append((overlap_used, 0.0, s, e))

    candidates.sort(key=lambda item: (round(item[0], 2), item[1], item[2]))
    chosen: list[tuple[float, float]] = []
    for _, _, s, e in candidates:
        if any(s < ce and e > cs for cs, ce in chosen):
            continue
        chosen.append((s, e))
        if len(chosen) >= desired_clips:
            break

    chosen.sort(key=lambda x: x[0])
    results = []
    for idx, (s_time, e_time) in enumerate(chosen, 1):
        results.append({
            "start": s_time,
            "end": e_time,
            "text": f"{label_prefix} #{idx}",
            "score": round(8.5 + (idx % 3) * 0.3, 2),
            "virality_score": 87 + (idx % 9),
            "hook_title": f"{label_prefix} #{idx}",
            "seo": {
                "title": f"Insane Stream Highlight #{idx} #Shorts",
                "hashtags": "#GTA6 #GTAV #Gaming #Shorts #Viral",
            },
        })
    return results


def _pick_popular_music_highlights(
    duration: float,
    desired_clips: int,
    clip_dur: float,
    yt_chapters: list[dict] | None = None,
    audio_peaks: list[tuple[float, float]] | None = None,
    exclude_ranges: list[tuple[float, float]] | None = None,
    yt_title: str = "",
) -> list[dict]:
    """Select chorus/drop highlights from YouTube chapters or RMS audio energy peaks (skipping boring intros)."""
    dur = max(12.0, float(duration or 60.0))
    c_len = max(12.0, min(dur, float(clip_dur or 35.0)))
    candidates: list[tuple[float, float, float, str]] = []
    clean_base = re.sub(r"\s*[-|]\s*(?:Atronix|Choursh).*$", "", (yt_title or "").strip(), flags=re.I)[:48] or "Highlight"

    for ch in (yt_chapters or []):
        if not isinstance(ch, dict):
            continue
        try:
            cs = float(ch.get("start_time", 0.0))
            ce = float(ch.get("end_time", 0.0))
        except (TypeError, ValueError):
            continue
        ch_dur = ce - cs
        if ch_dur < 18.0:
            continue
        # Aim ~25-28% into the track so our 65s vocal hook probe catches the exact chorus drop
        s = round(max(0.0, min(max(0.0, dur - c_len), cs + min(18.0, ch_dur * 0.26))), 2)
        e = round(min(dur, s + c_len), 2)
        ch_title = " ".join(str(ch.get("title") or "").split())[:42] or clean_base
        candidates.append((0.0, -ch_dur, s, e, ch_title))

    intro_floor = min(dur * 0.15, 20.0) if dur > 60.0 else 5.0
    outro_ceil = max(intro_floor + c_len, dur - 12.0) if dur > 45.0 else dur
    if audio_peaks:
        for t, val in sorted(audio_peaks, key=lambda x: x[1], reverse=True):
            if t < intro_floor or t > outro_ceil:
                continue
            s = round(max(intro_floor if dur > 60.0 else 0.0, min(max(0.0, dur - c_len), t - c_len * 0.25)), 2)
            e = round(min(dur, s + c_len), 2)
            candidates.append((0.0, -float(val) - 500.0, s, e, clean_base))

    if not candidates:
        return _pick_fallback_highlights(
            dur, desired_clips, c_len,
            exclude_ranges=exclude_ranges, label_prefix=clean_base,
            audio_peaks=audio_peaks,
        )

    scored: list[tuple[float, float, float, float, str]] = []
    for _, neg_score, s, e, label in candidates:
        overlap_used = 0.0
        for us, ue in (exclude_ranges or []):
            inter = min(e, ue) - max(s, us)
            if inter > 0:
                overlap_used = max(overlap_used, inter / max(1.0, e - s))
        scored.append((round(overlap_used, 2), neg_score, s, e, label))

    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    chosen = []
    for _, neg_score, s, e, label in scored:
        if any(s < it["end"] and e > it["start"] for it in chosen):
            continue
        idx = len(chosen) + 1
        chosen.append({
            "start": s,
            "end": e,
            "text": label,
            "score": 9.4,
            "virality_score": 92,
            "hook_title": label if label != clean_base else f"{clean_base} (Part {idx})",
            "seo": metadata(label, idx),
        })
        if len(chosen) >= desired_clips:
            break
    chosen.sort(key=lambda x: x["start"])
    return chosen


def _download_source_section(url: str, start: float, end: float, target_file: Path, *, force_keyframes: bool = True, max_height: int = 1080) -> bool:
    """Download only a specific time slice (e.g. 30s) directly from YouTube or Twitch using yt-dlp."""
    target_file.unlink(missing_ok=True)
    try:
        s_start = max(0.0, float(start))
        s_end = max(s_start + 1.0, float(end))
        if valid_twitch_url(url):
            try:
                info = _probe_source_fast(url, max_height=max_height)
                v_url = info.get("video_url")
                if v_url and _download_direct_copy_slice(v_url, info.get("audio_url"), s_start, s_end, target_file):
                    return True
            except Exception as tw_exc:
                log.warning("Twitch HLS slice fallback failed (%s-%s): %s", start, end, tw_exc)
        section_arg = f"*{s_start:.2f}-{s_end:.2f}"
        fmt = (
            f"bv*[height<={max_height}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={max_height}]+ba/"
            f"b[height<={max_height}][ext=mp4]/b"
        )
        cmd = [
            sys.executable, "-m", "yt_dlp",
            *_yt_dlp_platform_args(url),
            "--no-playlist", "--no-progress", "--force-overwrites",
            "--socket-timeout", "10", "--concurrent-fragments", "8",
            "--download-sections", section_arg,
            *(["--force-keyframes-at-cuts"] if force_keyframes else []),
            "-f", fmt,
            "--merge-output-format", "mp4",
            "-o", str(target_file),
            "--", url
        ]
        command(cmd, f"Direct slice download {start:.1f}s-{end:.1f}s", 75)
        if not target_file.is_file():
            # Check for possible alternative extensions
            candidates = list(target_file.parent.glob(f"{target_file.stem}*"))
            for c in candidates:
                if c.is_file() and c.stat().st_size > 1024 and c.suffix.lower() in ('.mp4', '.mkv', '.webm'):
                    if c != target_file:
                        c.replace(target_file)
                    break
        if not target_file.is_file() or target_file.stat().st_size <= 1024:
            return False
        info = probe(target_file)
        return "video" in info.get("streams", [])
    except Exception as e:
        target_file.unlink(missing_ok=True)
        log.warning("Direct section download failed for %s (%s-%s): %s", url, start, end, e)
        return False


_download_youtube_section = _download_source_section


_preparation_lock = Lock()
_preparation_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="video-source")
_prepared_sources = {}


def _expire_preparation(user_id, entry):
    with _preparation_lock:
        if _prepared_sources.get(user_id) is not entry:
            return
        del _prepared_sources[user_id]
    entry[1].cleanup()


@app.post("/api/prepare-video", status_code=202)
def prepare_video(request: YoutubeSource, user: dict = Depends(current_user), start: bool = True):
    url = request.url.strip()
    if not valid_video_url(url):
        raise HTTPException(400, "Use a valid HTTPS YouTube or Twitch (VOD / Clip) URL")
    vid_id = _extract_source_id(url)
    if vid_id and _cached_source_path(vid_id).is_file() and _cached_source_path(vid_id).stat().st_size > 10240:
        return {"status": "ready"}
    user_id = user["sub"]
    with _preparation_lock:
        entry = _prepared_sources.get(user_id)
        if entry and entry[0] == url:
            future = entry[2]
            if not future.done():
                return {"status": "preparing"}
            return {"status": "ready" if future.exception() is None else "unavailable"}
        if not start or entry or len(_prepared_sources) >= 2:
            return {"status": "unavailable"}
        directory = TemporaryDirectory(prefix="clipraag-source-", dir=DOWNLOADS)
        target_path = Path(directory.name) / "source_video.mp4"

        def _bg_prepare():
            # Fast 1-shot probe first so metadata, heatmap, transcript & CDN URLs are cached in ~2s
            try:
                info = _probe_source_fast(url, preferred_lang="auto", max_height=1080)
                dur = float(info.get("duration") or 0.0)
                has_subs = bool((info.get("transcript") or {}).get("segments"))
                # Only download full MP4 in background for short videos (<3 min) without cloud subs/CDN URLs
                if dur > 0 and dur <= 180 and not (has_subs and info.get("video_url")):
                    _download_source(url, target_path, speculative=True, max_height=1080)
                    if vid_id:
                        _save_cached_source(vid_id, target_path)
            except Exception:
                _download_source(url, target_path, speculative=True, max_height=1080)
                if vid_id:
                    _save_cached_source(vid_id, target_path)

        future = _preparation_pool.submit(_bg_prepare)
        entry = (url, directory, future)
        _prepared_sources[user_id] = entry

    def schedule_cleanup(_):
        timer = Timer(120, _expire_preparation, (user_id, entry))
        timer.daemon = True
        timer.start()

    future.add_done_callback(schedule_cleanup)
    return {"status": "preparing"}


def _use_prepared_source(user_id: str, url: str, destination: Path) -> bool:
    with _preparation_lock:
        entry = _prepared_sources.get(user_id)
        if not entry or entry[0] != url:
            return False
    try:
        entry[2].result()
    except Exception:
        _expire_preparation(user_id, entry)
        return False
    with _preparation_lock:
        if _prepared_sources.get(user_id) is not entry:
            return False
        src_file = Path(entry[1].name) / "source_video.mp4"
        del _prepared_sources[user_id]
    if not src_file.is_file() or src_file.stat().st_size < 10240:
        entry[1].cleanup()
        return False
    src_file.replace(destination)
    entry[1].cleanup()
    return True


def _dispatch_queued_job(request: VideoRequest, user: dict, source_file: Path | None, job_id: str, source_type: str, source_info: str):
    if request.manual_ranges:
        request = request.model_copy(update={"max_clips": len(request.manual_ranges)})
    required_plan = "free"
    framing = "crop"
    if request.template is not None:
        required_plan, style, font, color, animation, framing = CLIP_TEMPLATES[request.template]
        request = request.model_copy(update={
            "caption_style": style,
            "caption_font": font,
            "caption_color": color,
            "caption_animation": animation,
        })
    framing = request.framing or framing
    _reserve_clips(user["sub"], job_id, request.max_clips, required_plan)

    options = request.model_dump()
    options.pop("logo_data_url", None)
    options["has_logo"] = bool(request.logo_data_url)
    options["framing"] = framing

    def pipeline_worker(j_id: str, j_data: dict, abort_event: threading.Event):
        return _execute_video_pipeline(j_id, request, user, source_file, framing, abort_event)

    state = job_queue.enqueue_job(
        job_id=job_id,
        user_id=user["sub"],
        source_type=source_type,
        source_info=source_info,
        options=options,
        worker_func=pipeline_worker,
    )
    return state


_transcript_merge_lock = Lock()


def _has_spoken_text(value: str | None) -> bool:
    cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", str(value or "")).strip()
    return bool(re.search(r"[\w\u0900-\u0d7f]", cleaned, flags=re.UNICODE))


def _has_transcript_range(transcript: dict | None, start: float, end: float) -> bool:
    if not isinstance(transcript, dict):
        return False
    for w in transcript.get("words") or []:
        try:
            if float(w["end"]) > start + 0.1 and float(w["start"]) < end - 0.1 and _has_spoken_text(w.get("word")):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    for seg in transcript.get("segments") or []:
        try:
            if float(seg["end"]) > start + 0.1 and float(seg["start"]) < end - 0.1 and _has_spoken_text(seg.get("text")):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def _transcribe_slice_audio(
    media: Path,
    wav_path: Path,
    seek_start: float,
    clip_dur: float,
    language: str | None = None,
) -> dict | None:
    try:
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y"]
        if seek_start > 0.0:
            cmd.extend(["-ss", f"{seek_start:.3f}"])
        cmd.extend([
            "-i", str(media),
            "-t", f"{max(1.0, clip_dur):.3f}",
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            str(wav_path),
        ])
        command(cmd, "Extract clip audio", 30)
        if not wav_path.is_file() or wav_path.stat().st_size <= 1024:
            return None
        lang = None if not language or language == "auto" else language
        with _transcription_lock:
            model = transcriber()
            return model.transcribe(str(wav_path), language=lang)
    except Exception as exc:
        log.warning("Slice transcription failed (%s): %s", media.name, exc)
        return None
    finally:
        wav_path.unlink(missing_ok=True)


def _merge_transcript_slice(
    base_transcript: dict,
    slice_tr: dict,
    offset_sec: float,
    *,
    clip_dur: float | None = None,
    replace_range: bool = False,
) -> str:
    """Shift slice segments/words by offset_sec and merge into base_transcript."""
    if not isinstance(slice_tr, dict):
        return ""
    texts: list[str] = []
    with _transcript_merge_lock:
        if not base_transcript.get("language") or base_transcript.get("language") in ("auto", "unknown"):
            if slice_tr.get("language"):
                base_transcript["language"] = slice_tr["language"]
        segs = base_transcript.setdefault("segments", [])
        words = base_transcript.setdefault("words", [])
        if replace_range and clip_dur and clip_dur > 0:
            r_start = offset_sec - 0.5
            r_end = offset_sec + clip_dur + 0.5
            segs[:] = [
                s for s in segs
                if float(s.get("end", 0)) < r_start or float(s.get("start", 0)) > r_end
            ]
            words[:] = [
                w for w in words
                if float(w.get("end", 0)) < r_start or float(w.get("start", 0)) > r_end
            ]
        for seg in slice_tr.get("segments") or []:
            txt = " ".join(str(seg.get("text") or "").split())
            if not txt:
                continue
            texts.append(txt)
            w_adj = [
                {
                    **wd,
                    "start": round(float(wd["start"]) + offset_sec, 3),
                    "end": round(float(wd["end"]) + offset_sec, 3),
                }
                for wd in (seg.get("words") or [])
                if wd.get("start") is not None and wd.get("end") is not None
            ]
            segs.append({
                "start": round(float(seg["start"]) + offset_sec, 3),
                "end": round(float(seg["end"]) + offset_sec, 3),
                "text": txt,
                "words": w_adj,
                "synced": True,
            })
            words.extend(w_adj)
        if not slice_tr.get("segments") and slice_tr.get("words"):
            for wd in slice_tr.get("words") or []:
                w_txt = str(wd.get("word") or "").strip()
                if not w_txt:
                    continue
                texts.append(w_txt)
                words.append({
                    **wd,
                    "start": round(float(wd["start"]) + offset_sec, 3),
                    "end": round(float(wd["end"]) + offset_sec, 3),
                })
        segs.sort(key=lambda s: float(s.get("start", 0)))
        words.sort(key=lambda w: float(w.get("start", 0)))
        base_transcript["total_words"] = len(words)
    return " ".join(texts).strip()


def _process_video(request: VideoRequest, user: dict, uploaded_source: Path | None = None):
    job_id = uuid.uuid4().hex
    source_type = "upload" if uploaded_source else ("twitch" if valid_twitch_url(request.url) else "youtube")
    source_info = uploaded_source.name if uploaded_source else request.url
    return _dispatch_queued_job(request, user, uploaded_source, job_id, source_type, source_info)


def _sanitize_reaction_box(
    raw_box: list[float] | tuple[float, float, float, float] | None,
) -> tuple[float, float, float, float] | None:
    """Validate and clamp a normalized [x, y, w, h] manual face crop box within [0, 1]."""
    if not raw_box or len(raw_box) != 4:
        return None
    try:
        bx, by, bw, bh = (float(v) for v in raw_box)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (bx, by, bw, bh)):
        return None
    bx = max(0.0, min(0.94, bx))
    by = max(0.0, min(0.94, by))
    bw = max(0.06, min(1.0 - bx, bw))
    bh = max(0.06, min(1.0 - by, bh))
    return (round(bx, 4), round(by, 4), round(bw, 4), round(bh, 4))


def _resolve_reaction_crop(
    reaction_position: str,
    cx: float,
    cy: float,
    has_face: bool,
    cam_box: tuple[float, float, float, float] | None = None,
    custom_box: tuple[float, float, float, float] | None = None,
) -> tuple[float, float, float, float, str | None, float]:
    """Return (cw_frac, ch_frac, target_cx, target_cy, cam_side, cam_edge_x) for the split panels."""
    pos = (reaction_position or "auto").strip().lower()
    if custom_box is not None and pos in ("custom", "auto"):
        bx, by, bw, bh = custom_box
        tcx = bx + bw / 2.0
        tcy = by + bh / 2.0
        cam_side: str | None = None
        cam_edge_x = 0.0
        if bx <= 0.05 and (bx + bw) <= 0.38:
            cam_side, cam_edge_x = "left", bx + bw
        elif (bx + bw) >= 0.95 and bx >= 0.62:
            cam_side, cam_edge_x = "right", bx
        return bw, bh, tcx, tcy, cam_side, cam_edge_x
    if pos == "top-left":
        return 0.22, 0.26, 0.11, 0.13, "left", 0.22
    if pos == "mid-left":
        return 0.215, 0.25, 0.1075, 0.265, "left", 0.215
    if pos == "top-right":
        return 0.22, 0.26, 0.89, 0.13, "right", 0.78
    if pos == "mid-right":
        return 0.215, 0.25, 0.8925, 0.265, "right", 0.785
    if pos == "bottom-left":
        return 0.22, 0.26, 0.11, 0.87, "left", 0.22
    if pos == "bottom-right":
        return 0.22, 0.26, 0.89, 0.87, "right", 0.78
    if pos == "top-half":
        return 1.0, 0.50, 0.50, 0.25, None, 0.0
    if cam_box is not None:
        x1, y1, x2, y2 = cam_box
        cw = max(0.12, min(0.45, x2 - x1))
        ch = max(0.14, min(0.45, y2 - y1))
        tcx = (x1 + x2) / 2.0
        tcy = (y1 + y2) / 2.0
        if x1 <= 0.04 and x2 <= 0.36:
            return cw, ch, tcx, tcy, "left", x2
        if x2 >= 0.96 and x1 >= 0.64:
            return cw, ch, tcx, tcy, "right", x1
        return cw, ch, tcx, tcy, None, 0.0
    if has_face:
        in_corner_or_edge = cx < 0.35 or cx > 0.65 or cy < 0.35 or cy > 0.65
        if in_corner_or_edge:
            side = "left" if cx < 0.35 else ("right" if cx > 0.65 else None)
            edge = min(0.32, cx + 0.12) if side == "left" else (max(0.68, cx - 0.12) if side == "right" else 0.0)
            return 0.24, 0.28, cx, cy, side, edge
        return 0.52, 0.54, cx, cy, None, 0.0
    return 0.54, 0.50, 0.50, 0.40, None, 0.0


def _build_split_reaction_graph(
    width: int,
    height: int,
    reaction_position: str,
    cx: float,
    cy: float,
    has_face: bool,
    *,
    cam_box: tuple[float, float, float, float] | None = None,
    custom_box: tuple[float, float, float, float] | None = None,
    game_box: tuple[float, float, float, float] | None = None,
    split_ratio: float = 0.50,
    pre_filters: list[str] | None = None,
    post_filters: list[str] | None = None,
    bot_zoom: float = 1.0,
    bot_offset_x: float = 0.0,
    bot_offset_y: float = 0.0,
    out_label: str = "vout",
) -> str:
    """Build an FFmpeg customizable split filtergraph placing the streamer reaction on top and gameplay/video on bottom."""
    div_h = 2
    sr = max(0.25, min(0.70, float(split_ratio or 0.50)))
    top_h = max(2, (int(round(height * sr)) // 2) * 2)
    bot_h = max(2, height - div_h - top_h)
    if bot_h % 2:
        bot_h -= 1
        top_h += 1

    cw, ch, tcx, tcy, cam_side, cam_edge_x = _resolve_reaction_crop(
        reaction_position, cx, cy, has_face, cam_box=cam_box, custom_box=custom_box,
    )
    safe_zoom = max(1.0, float(bot_zoom or 1.0))
    ox = max(-1.0, min(1.0, float(bot_offset_x or 0.0)))
    oy = max(-1.0, min(1.0, float(bot_offset_y or 0.0)))

    pre_chain = f"{','.join(pre_filters)}," if pre_filters else ""
    post_chain = f",{','.join(post_filters)}" if post_filters else ""

    top_crop = (
        f"crop=w='max(2,trunc(iw*{cw:.4f}/2)*2)':h='max(2,trunc(ih*{ch:.4f}/2)*2)':"
        f"x='min(max(0,iw*{tcx:.4f}-ow/2),iw-ow)':y='min(max(0,ih*{tcy:.4f}-oh/2),ih-oh)',"
        f"scale={width}:{top_h}:force_original_aspect_ratio=increase:flags=bilinear,"
        f"crop={width}:{top_h}:(iw-{width})/2:(ih-{top_h})/2,setsar=1,"
        f"pad={width}:{top_h + div_h}:0:0:#090d16"
    )
    if game_box is not None:
        gx, gy, gw, gh = game_box
        gcx, gcy = gx + gw / 2.0, gy + gh / 2.0
        bot_crop = (
            f"crop=w='max(2,trunc(iw*{gw:.4f}/2)*2)':h='max(2,trunc(ih*{gh:.4f}/2)*2)':"
            f"x='min(max(0,iw*{gcx:.4f}-ow/2),iw-ow)':y='min(max(0,ih*{gcy:.4f}-oh/2),ih-oh)',"
            f"scale={width}:{bot_h}:force_original_aspect_ratio=increase:flags=bilinear,"
            f"scale=trunc(iw*{safe_zoom:.4f}/2)*2:trunc(ih*{safe_zoom:.4f}/2)*2,"
            f"crop={width}:{bot_h}:(iw-{width})/2:(ih-{bot_h})/2,setsar=1"
        )
    else:
        if abs(ox) < 0.01 and cam_side == "left" and 0.0 < cam_edge_x <= 0.36:
            bot_x_expr = f"min(in_w-out_w,max(in_w*{cam_edge_x:.4f},(in_w-out_w)*0.5))"
        elif abs(ox) < 0.01 and cam_side == "right" and 0.64 <= cam_edge_x < 1.0:
            bot_x_expr = f"max(0,min(in_w*{cam_edge_x:.4f}-out_w,(in_w-out_w)*0.5))"
        else:
            bot_x_expr = f"(in_w-out_w)*(0.5+({ox:.4f})*0.5)"

        bot_crop = (
            f"scale={width}:{bot_h}:force_original_aspect_ratio=increase:flags=bilinear,"
            f"scale=trunc(iw*{safe_zoom:.4f}/2)*2:trunc(ih*{safe_zoom:.4f}/2)*2,"
            f"crop={width}:{bot_h}:x='{bot_x_expr}':y='(in_h-out_h)*(0.5+({oy:.4f})*0.5)',"
            "setsar=1"
        )
    return (
        f"[0:v:0]{pre_chain}split=2[src_top][src_bot];"
        f"[src_top]{top_crop}[top_panel];"
        f"[src_bot]{bot_crop}[bot_panel];"
        f"[top_panel][bot_panel]vstack=inputs=2{post_chain}[{out_label}]"
    )


def _save_campaign_logo(data_url: str | None, out_path: Path) -> bool:
    raw = (data_url or "").strip()
    if not raw or ";base64," not in raw:
        return False
    try:
        from io import BytesIO
        from PIL import Image
        b64 = raw.split(";base64,", 1)[1]
        img_bytes = base64.b64decode(b64, validate=True)
        if not 0 < len(img_bytes) <= 2 * 1024 * 1024:
            return False
        with Image.open(BytesIO(img_bytes)) as im:
            im = im.convert("RGBA")
            if im.width > 720:
                ratio = 720 / im.width
                im = im.resize((720, max(1, round(im.height * ratio))), Image.Resampling.LANCZOS)
            im.save(out_path, format="PNG")
        return out_path.is_file()
    except Exception as exc:
        log.warning("Skipping invalid campaign logo: %s", exc)
        return False


def _resolve_logo_overlay_params(
    logo_position: str = "top-right",
    logo_x_pct: float | None = None,
    logo_y_pct: float | None = None,
    logo_scale: float = 1.0,
    render_w: int = 1080,
) -> tuple[str, str, int]:
    pos_map = {
        "top-left": ("24", "34"),
        "top-right": ("W-w-24", "34"),
        "top-center": ("(W-w)/2", "30"),
        "bottom-left": ("24", "H-h-145"),
        "bottom-right": ("W-w-24", "H-h-145"),
        "bottom-center": ("(W-w)/2", "H-h-145"),
    }
    ox, oy = pos_map.get(logo_position, ("W-w-24", "34"))
    if logo_x_pct is not None:
        xp = max(3.0, min(97.0, float(logo_x_pct))) / 100.0
        ox = f"'max(0,min(W-w,W*{xp:.4f}-w/2))'"
    if logo_y_pct is not None:
        yp = max(3.0, min(95.0, float(logo_y_pct))) / 100.0
        oy = f"'max(0,min(H-h,H*{yp:.4f}-h/2))'"
    safe_scale = max(0.4, min(2.2, float(logo_scale or 1.0)))
    logo_w = max(48, round(200 * (render_w / 1080.0) * safe_scale / 2) * 2)
    return ox, oy, logo_w


_ALLOWED_LOGO_BLENDS = {"normal", "overlay", "softlight", "screen", "lighten", "hardlight", "multiply"}


def _build_logo_overlay_filter(
    base_label: str,
    logo_idx: int,
    ox: str,
    oy: str,
    logo_w: int,
    render_w: int,
    render_h: int,
    logo_opacity: float = 1.0,
    logo_blend: str = "normal",
    out_label: str = "vout",
) -> str:
    """Build FFmpeg filtergraph fragment to position, resize, fade, and blend an RGBA logo over [base_label]."""
    opacity = max(0.1, min(1.0, float(logo_opacity if logo_opacity is not None else 1.0)))
    blend_mode = (logo_blend or "normal").strip().lower()
    if blend_mode not in _ALLOWED_LOGO_BLENDS:
        blend_mode = "normal"

    logo_steps = [f"scale={logo_w}:-1:flags=lanczos", "format=rgba"]
    if opacity < 0.995:
        logo_steps.append(f"colorchannelmixer=aa={opacity:.3f}")
    logo_prep = ",".join(logo_steps)

    if blend_mode == "normal":
        return (
            f"[{logo_idx}:v:0]{logo_prep}[logo];"
            f"[{base_label}][logo]overlay=x={ox}:y={oy}:format=auto[{out_label}]"
        )

    return (
        f"[{base_label}]format=rgba,split[b0][b1];"
        f"[{logo_idx}:v:0]{logo_prep}[lg];"
        f"color=c=black@0.0:s={render_w}x{render_h}:r=1:d=1,format=rgba[lbg];"
        f"[lbg][lg]overlay=x={ox}:y={oy}:format=rgb[lcan];"
        f"[lcan]split[lrgb][la];"
        f"[la]alphaextract[lmask];"
        f"[b0][lrgb]blend=all_mode={blend_mode}:repeatlast=1[bl];"
        f"[bl][lmask]alphamerge[bl_a];"
        f"[b1][bl_a]overlay=0:0:format=auto:shortest=1,format=yuv420p[{out_label}]"
    )


def _resolve_job_logo_for_edit(
    job_dir: Path,
    logo_data_url: str | None,
    remove_logo: bool,
) -> Path | None:
    logo_file = job_dir / "campaign_logo.png"
    if remove_logo or (logo_data_url is not None and logo_data_url.strip() == ""):
        logo_file.unlink(missing_ok=True)
        return None
    if logo_data_url and ";base64," in logo_data_url:
        if _save_campaign_logo(logo_data_url, logo_file):
            return logo_file
        return None
    return logo_file if logo_file.is_file() and logo_file.stat().st_size > 0 else None


def _execute_video_pipeline(job_id: str, request: VideoRequest, user: dict, uploaded_source: Path | None, framing: str, abort_event: threading.Event | None = None):

    job_dir = JOBS / job_id

    raw_dir = job_dir / "clips"

    captioned_dir = job_dir / "clips_with_captions"

    source = job_dir / "source_video.mp4"

    audio = job_dir / "audio.wav"


    started_at = time.perf_counter()

    def report_stage(stage: str, progress: int = 0) -> None:
        elapsed = time.perf_counter() - started_at
        log.info("Job %s: %s (+%.1fs) [%d%%]", job_id, stage, elapsed, progress)
        job_queue.update_job_stage(job_id, stage, progress)

    try:
        # Directory creation is part of the reserved job: refund on filesystem failure.
        raw_dir.mkdir(parents=True, exist_ok=True)
        captioned_dir.mkdir(parents=True, exist_ok=True)

        use_fast_slicing = False
        is_turbo = (request.processing_mode or "").strip().lower() == "turbo"
        target_h = 720 if request.quality in ("compact", "sprint") else 1080
        render_w, render_h = (720, 1280) if request.quality in ("compact", "sprint") else (1080, 1920)
        duration = 60.0
        transcript = None
        yt_heatmap = []
        yt_chapters = []
        yt_title = ""
        yt_video_url = None
        yt_audio_url = None
        highlights = []
        vid_id = ""
        exclude_ranges: list[tuple[float, float]] = []

        parsed_manual_ranges = []
        for idx_r, mr in enumerate(request.manual_ranges or [], 1):
            try:
                s_val = parse_timestamp_seconds(mr.start)
                e_val = parse_timestamp_seconds(mr.end)
            except ValueError:
                continue
            if e_val - s_val >= 3.0:
                parsed_manual_ranges.append({
                    "start": round(s_val, 2),
                    "end": round(e_val, 2),
                    "custom_hook": (mr.hook_title or "").strip(),
                    "index": idx_r,
                })

        if uploaded_source is not None and uploaded_source != source:
            uploaded_source.replace(source)
            report_stage("Uploaded source ready", 15)
        elif uploaded_source is None:
            yt_url = request.url.strip()
            is_twitch = valid_twitch_url(yt_url)
            platform_label = "Twitch" if is_twitch else "YouTube"
            vid_id = _extract_source_id(yt_url)
            exclude_ranges = _get_used_ranges(user["sub"], vid_id) if vid_id else []

            # Check if we already have the source video cached locally or prepared in background
            have_local_source = False
            if vid_id and _get_cached_source(vid_id, source):
                have_local_source = True
                report_stage("Using cached source video (instant)", 15)
            elif _use_prepared_source(user["sub"], yt_url, source):
                have_local_source = True
                if vid_id:
                    _save_cached_source(vid_id, source)
                report_stage("Pre-loaded source ready", 15)

            if have_local_source:
                # Reuse cached probe metadata (heatmap/cloud subs) if present without waiting on network
                meta_file = (YT_CACHE / f"meta_{vid_id}_{target_h}.json") if vid_id else None
                if (not meta_file or not meta_file.is_file()) and vid_id:
                    meta_file = YT_CACHE / f"meta_{vid_id}_1080.json"
                if meta_file and meta_file.is_file():
                    try:
                        fast_info = json.loads(meta_file.read_text(encoding="utf-8"))
                        duration = float(fast_info.get("duration") or 0.0) or 60.0
                        yt_heatmap = fast_info.get("heatmap") or []
                        yt_chapters = fast_info.get("chapters") or []
                        yt_title = fast_info.get("title") or ""
                        if not transcript:
                            transcript = fast_info.get("transcript")
                    except Exception:
                        pass
                cached_tr = _get_cached_transcript(vid_id, request.caption_language)
                if cached_tr:
                    transcript = cached_tr
            else:
                # 1-SHOT FAST PROBE (metadata + heatmap + captions + direct CDN URLs)
                report_stage(
                    f"Scanning {platform_label} {'stream & hooks' if is_twitch else 'replay heatmap & hooks'} (1-shot)",
                    8,
                )
                fast_info = None
                try:
                    fast_info = _probe_source_fast(yt_url, preferred_lang=request.caption_language, max_height=target_h)
                except Exception as probe_err:
                    log.warning("1-shot probe fallback: %s", probe_err)

                if fast_info:
                    duration = float(fast_info.get("duration") or 0.0) or (60.0 if is_twitch else 600.0)
                    yt_heatmap = fast_info.get("heatmap") or []
                    yt_chapters = fast_info.get("chapters") or []
                    yt_title = fast_info.get("title") or ""
                    yt_video_url = fast_info.get("video_url")
                    yt_audio_url = fast_info.get("audio_url")
                    cloud_transcript = fast_info.get("transcript")
                elif not is_twitch:
                    cloud_transcript, cloud_duration = _fetch_youtube_cloud_transcript(
                        yt_url, job_dir, preferred_lang=request.caption_language
                    )
                    duration = cloud_duration or 600.0
                else:
                    cloud_transcript = None
                    duration = 60.0

                cached_tr = _get_cached_transcript(vid_id, request.caption_language) if vid_id else None
                if cached_tr:
                    cloud_transcript = cached_tr

                has_cloud_subs = bool(cloud_transcript and cloud_transcript.get("segments") and len(cloud_transcript["segments"]) >= 2)
                if parsed_manual_ranges:
                    log.info("Manual clip ranges enabled (%d clips); using direct slice download!", len(parsed_manual_ranges))
                    transcript = cloud_transcript or {"language": "auto", "segments": [], "words": [], "total_words": 0}
                    max_end = max(r["end"] for r in parsed_manual_ranges)
                    duration = max(duration or 0.0, max_end + 5.0)
                    use_fast_slicing = True
                    report_stage(f"Slicing {len(parsed_manual_ranges)} custom timestamp clips directly", 20)
                elif has_cloud_subs and (yt_video_url or is_turbo or duration > 300.0):
                    log.info("Fast range slicing enabled! Found %d segments + %d heatmap points", len(cloud_transcript["segments"]), len(yt_heatmap))
                    transcript = cloud_transcript
                    duration = duration or (cloud_transcript["segments"][-1]["end"] + 5.0)
                    use_fast_slicing = True
                    report_stage("Heatmap & captions ready; selecting top moments", 20)
                elif (is_turbo and duration > 120.0) or (yt_heatmap and duration > 600.0) or duration > 900.0:
                    log.info("Fast stream slicing enabled (duration=%.1fs, heatmap=%d, turbo=%s)", duration, len(yt_heatmap), is_turbo)
                    transcript = cloud_transcript or {"language": "auto", "segments": [], "words": [], "total_words": 0}
                    use_fast_slicing = True
                    if yt_heatmap:
                        report_stage("Most-replayed heatmap detected; picking fresh peak moments", 20)
                    else:
                        desired_clips = min(request.max_clips, 5)
                        clip_dur = int(request.target_clip_seconds) if (request.target_clip_seconds and 15 <= int(request.target_clip_seconds) <= 120) else 35
                        highlights = _pick_fallback_highlights(
                            duration, desired_clips, clip_dur,
                            exclude_ranges=exclude_ranges,
                            label_prefix="Peak Moment",
                        )
                        report_stage("Peak timestamps selected; slicing directly", 20)
                else:
                    # Short/medium video (or Twitch Clip) without cloud subs: download compact MP4 once & cache it
                    log.info("Downloading compact %dp MP4 source (duration=%.1fs)", target_h, duration)
                    if not _use_prepared_source(user["sub"], yt_url, source):
                        report_stage(f"Downloading {platform_label} source ({target_h}p)", 10)
                        _download_source_with_retry(yt_url, source, max_height=target_h)
                    if vid_id:
                        _save_cached_source(vid_id, source)
                    if cloud_transcript and cloud_transcript.get("segments"):
                        transcript = cloud_transcript

        if not use_fast_slicing:
            report_stage("Source ready", 20)
            source_info = probe(source)
            duration = source_info["duration"]
            if "audio" not in source_info["streams"]:
                raise HTTPException(422, "This video has no audio track. Upload a video with speech for AI captions.")

            if not (transcript and transcript.get("segments") and len(transcript["segments"]) >= 2):
                cached_tr = _get_cached_transcript(vid_id, request.caption_language) if vid_id else None
                if cached_tr:
                    transcript = cached_tr
                    report_stage("Loaded cached AI transcript (instant)", 58)
                elif parsed_manual_ranges and duration > 5.0:
                    # Manual ranges target exact timestamps; let _render_single transcribe only those slices.
                    report_stage("Manual clip timestamps set; skipping full-video transcription", 58)
                elif request.hook_start is not None and duration > 5.0:
                    # Hook mode targets one exact timestamp; let _render_single transcribe just that slice.
                    report_stage("Hook timestamp set; skipping full-video transcription", 58)
                elif is_turbo and duration > 25.0:
                    # Turbo mode extracts audio peaks fast (~0.5s) and transcribes only selected slices in parallel.
                    report_stage("Scanning audio peaks for Turbo highlights", 30)
                    try:
                        command(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", source,
                                 "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", audio],
                                "Turbo audio peak scan", 90)
                    except Exception as peak_err:
                        log.warning("Turbo audio peak scan skipped: %s", peak_err)
                    report_stage("Turbo peak scan ready; slicing highlights", 58)
                elif duration > 240.0:
                    # Parallel audio sampling + Whisper for longer videos (>4 min) without cloud subs
                    report_stage("Sampling speech across long video", 30)
                    language = None if request.caption_language == "auto" else request.caption_language
                    win_len = float(max(35, min(65, (request.target_clip_seconds or 35) + 5)))
                    num_windows = min(5, max(3, request.max_clips + 1))
                    phase = (len(exclude_ranges) * 0.13) % 0.6
                    merged_segs = []
                    merged_words = []
                    detected_lang = language or "en"

                    window_specs = []
                    for w_idx in range(num_windows):
                        frac = (0.06 + phase + (w_idx / max(1, num_windows)) * 0.85) % 0.92
                        w_start = round(max(0.0, min(max(0.0, duration - win_len), duration * frac)), 2)
                        window_specs.append((w_idx, w_start, job_dir / f"sample_{w_idx}.wav"))

                    def _extract_sample(spec):
                        w_idx, w_start, w_audio = spec
                        try:
                            command([
                                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                                "-ss", str(w_start), "-i", source, "-t", str(win_len),
                                "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", w_audio
                            ], f"Sample audio {w_idx + 1}", 30)
                            return w_idx, w_start, w_audio
                        except Exception as seg_err:
                            log.warning("Sample audio %d failed: %s", w_idx, seg_err)
                            w_audio.unlink(missing_ok=True)
                            return w_idx, w_start, None

                    with ThreadPoolExecutor(max_workers=min(4, len(window_specs))) as sample_pool:
                        extracted = list(sample_pool.map(_extract_sample, window_specs))

                    if _transcription_lock.acquire(blocking=True, timeout=20):
                        try:
                            model = transcriber()
                            for w_idx, w_start, w_audio in extracted:
                                if w_audio is None:
                                    continue
                                try:
                                    if w_audio.is_file() and w_audio.stat().st_size > 1024:
                                        part = model.transcribe(str(w_audio), language=language)
                                        detected_lang = part.get("language") or detected_lang
                                        for seg in part.get("segments", []):
                                            s_adj = round(float(seg["start"]) + w_start, 3)
                                            e_adj = round(float(seg["end"]) + w_start, 3)
                                            w_adj = [
                                                {**wd, "start": round(float(wd["start"]) + w_start, 3), "end": round(float(wd["end"]) + w_start, 3)}
                                                for wd in seg.get("words", [])
                                            ]
                                            merged_segs.append({"start": s_adj, "end": e_adj, "text": seg["text"], "words": w_adj})
                                            merged_words.extend(w_adj)
                                except Exception as seg_err:
                                    log.warning("Sample window %d failed: %s", w_idx, seg_err)
                                finally:
                                    w_audio.unlink(missing_ok=True)
                        finally:
                            _transcription_lock.release()
                    else:
                        for _, _, w_audio in extracted:
                            if w_audio is not None:
                                w_audio.unlink(missing_ok=True)
                    merged_segs.sort(key=lambda s: s["start"])
                    merged_words.sort(key=lambda w: w["start"])
                    transcript = {
                        "language": detected_lang,
                        "segments": merged_segs,
                        "words": merged_words,
                        "total_words": len(merged_words),
                    }
                    report_stage("Fast speech sampling complete", 60)
                else:
                    report_stage("Extracting audio", 25)
                    command(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", source,
                             "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", audio],
                            "Audio extraction", 180)

                    if not audio.is_file() or audio.stat().st_size < 1024:
                        raise RuntimeError("Audio extraction produced an empty file")

                    report_stage("Waiting for AI transcription slot", 30)
                    if not _transcription_lock.acquire(blocking=True, timeout=20):
                        log.warning("Transcription slot busy after 20s; continuing with visual scene highlights")
                        transcript = {"language": "en", "segments": [], "words": [], "total_words": 0}
                    else:
                        try:
                            report_stage("Transcribing speech with AI", 38)
                            model = transcriber()
                            language = None if request.caption_language == "auto" else request.caption_language
                            try:
                                transcript = model.transcribe(str(audio), language=language)
                                if vid_id and transcript.get("segments"):
                                    _save_cached_transcript(vid_id, request.caption_language, transcript)
                            except Exception as tr_err:
                                log.warning("Whisper transcription error: %s; falling back to visual scene highlights", tr_err)
                                transcript = {"language": "en", "segments": [], "words": [], "total_words": 0}
                            report_stage("Transcription complete", 60)
                        finally:
                            _transcription_lock.release()

        if transcript is None:
            transcript = {"language": "auto", "segments": [], "words": [], "total_words": 0}

        (job_dir / "transcript.json").write_text(
            json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")

        if parsed_manual_ranges:
            highlights = [
                {
                    "start": r["start"],
                    "end": min(duration, r["end"]) if duration > r["start"] + 3.0 else r["end"],
                    "text": r["custom_hook"] or f"Custom Clip #{r['index']}",
                    "score": 9.8,
                    "virality_score": 96,
                    "custom_hook": r["custom_hook"],
                    "hook_title": r["custom_hook"] or (request.hook_title or f"Custom Clip #{r['index']}").strip(),
                    "seo": metadata(r["custom_hook"] or f"Custom Clip #{r['index']}", r["index"]),
                }
                for r in parsed_manual_ranges
            ]
        elif request.hook_start is not None and duration > 5.0:
            clip_len = float(request.target_clip_seconds) if (request.target_clip_seconds and 10 <= request.target_clip_seconds <= 120) else 35.0
            h_start = max(0.0, min(max(0.0, duration - 4.0), float(request.hook_start)))
            h_end = min(duration, h_start + clip_len)
            highlights = [{
                "start": round(h_start, 2),
                "end": round(h_end, 2),
                "text": "Custom Hook Highlight",
                "score": 9.5,
                "virality_score": 94,
                "hook_title": (request.hook_title or "Custom Viral Hook").strip() or "Custom Viral Hook",
                "seo": metadata("Custom Viral Hook", 1),
            }]

        audio_peaks = _compute_audio_peaks(audio) if audio.is_file() else []
        audio_silences = _compute_audio_silences(audio) if audio.is_file() else []
        min_sec = 0 if parsed_manual_ranges else int(request.min_clip_seconds or 0)
        max_sec = 0 if parsed_manual_ranges else int(request.max_clip_seconds or 0)

        yt_title_low = (yt_title or "").lower()
        looks_like_spoken_clip = any(
            k in yt_title_low for k in ("podcast", "interview", "episode", "reaction", "explained", "documentary")
        )
        if request.processing_mode == "music":
            is_music_track = True
        elif request.processing_mode == "clipping":
            is_music_track = False
        else:
            is_music_track = (not looks_like_spoken_clip) and any(
                k in yt_title_low
                for k in ("mashup", "chillout", "lofi", "lo-fi", "remix", "jukebox", "non-stop", "atronix", "choursh", "slowed", "reverb")
            )
        if is_music_track and not yt_heatmap and not audio_peaks and source.is_file() and duration > 20.0:
            try:
                command(
                    ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", source, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", audio],
                    "Music peak scan", 90,
                )
                audio_peaks = _compute_audio_peaks(audio) if audio.is_file() else []
            except Exception as peak_err:
                log.warning("Music audio peak scan skipped: %s", peak_err)

        if not highlights:
            has_strong_hm = bool(
                yt_heatmap
                and max(float(p.get("value", 0) or 0) for p in yt_heatmap if isinstance(p, dict)) >= 0.45
            )
            if is_music_track and not has_strong_hm:
                clip_dur_m = float(request.target_clip_seconds) if (request.target_clip_seconds and 15 <= int(request.target_clip_seconds) <= 120) else 35.0
                highlights = _pick_popular_music_highlights(
                    duration, request.max_clips, clip_dur_m,
                    yt_chapters=yt_chapters, audio_peaks=audio_peaks,
                    exclude_ranges=exclude_ranges, yt_title=yt_title,
                )
            else:
                highlights = detect_highlights(
                    transcript,
                    max_highlights=request.max_clips,
                    target_duration=request.target_clip_seconds,
                    heatmap=yt_heatmap,
                    duration=duration,
                    exclude_ranges=exclude_ranges,
                    audio_peaks=audio_peaks,
                    min_duration=min_sec,
                    max_duration=max_sec,
                )

        if not highlights:
            log.info("No speech highlights detected; generating fresh peak slices for video duration %.1fs", duration)
            desired_clips = min(request.max_clips, max(1, int(duration // 12)))
            clip_dur = int(request.target_clip_seconds) if (request.target_clip_seconds and 15 <= int(request.target_clip_seconds) <= 120) else min(40.0, max(12.0, duration / max(1, desired_clips)))
            highlights = _pick_fallback_highlights(
                duration, desired_clips, clip_dur,
                exclude_ranges=exclude_ranges,
                label_prefix="Viral Scene",
                audio_peaks=audio_peaks,
                audio_silences=audio_silences,
            )

        valid = []
        dialogue_units = _build_dialogue_units(
            transcript.get("segments") or [],
            transcript.get("words") or [],
        ) if isinstance(transcript, dict) else []
        for h in highlights:
            try:
                start = max(0.0, float(h["start"]))
                end = min(duration, float(h["end"]))
            except (KeyError, ValueError, TypeError):
                continue

            if not parsed_manual_ranges and request.hook_start is None:
                # Always snap spoken clips to clean sentence/dialogue bounds and music clips to pause dips — never chop mid-word!
                eff_min_s = max(10.0, float(min_sec or 14.0))
                eff_max_s = float(max_sec or (58.0 if (end - start) <= 58.0 else max(45.0, end - start + 4.0)))
                if not is_music_track and dialogue_units:
                    start, end = _snap_to_segment_bounds(
                        start, end, dialogue_units, duration,
                        min_len=eff_min_s,
                        max_len=eff_max_s,
                        units=dialogue_units,
                    )
                elif audio_silences:
                    start = max(0.0, _snap_time_to_silence(start, audio_silences, max_shift=4.0))
                    end = min(duration, max(start + eff_min_s, _snap_time_to_silence(end, audio_silences, max_shift=4.5)))

                grace_max = max_sec + 6 if max_sec >= 5 else 0
                if grace_max and (end - start) > grace_max:
                    target_e = start + max_sec
                    if dialogue_units:
                        start, end = _snap_to_segment_bounds(
                            start, target_e, dialogue_units, duration,
                            min_len=max(10.0, float(min_sec or 12.0)),
                            max_len=float(max_sec),
                            units=dialogue_units,
                        )
                    elif audio_silences:
                        end = min(duration, max(start + 8.0, _snap_time_to_silence(target_e, audio_silences, max_shift=5.0)))
                    else:
                        end = min(duration, start + max_sec)

                if min_sec >= 5 and (end - start) < min_sec and duration >= min_sec:
                    deficit = min_sec - (end - start)
                    cand_s = max(0.0, start - deficit * 0.5)
                    cand_e = min(duration, cand_s + min_sec)
                    if (cand_e - cand_s) < min_sec:
                        cand_s = max(0.0, cand_e - min_sec)
                    if dialogue_units:
                        start, end = _snap_to_segment_bounds(
                            cand_s, cand_e, dialogue_units, duration,
                            min_len=float(min_sec),
                            max_len=float(max_sec or min_sec + 12),
                            units=dialogue_units,
                        )
                    elif audio_silences:
                        start = max(0.0, _snap_time_to_silence(cand_s, audio_silences, max_shift=4.5))
                        end = min(duration, _snap_time_to_silence(cand_e, audio_silences, max_shift=4.5))
                    else:
                        start, end = cand_s, cand_e

            if end - start < 3:
                continue
            valid.append({**h, "start": round(start, 2), "end": round(end, 2)})

        if not valid:
            desired_clips = min(request.max_clips, max(1, int(duration // 12)))
            clip_dur = min(40.0, max(12.0, duration / max(1, desired_clips)))
            valid = _pick_fallback_highlights(
                duration, desired_clips, clip_dur,
                exclude_ranges=exclude_ranges,
                label_prefix="Viral Scene",
                audio_peaks=audio_peaks,
                audio_silences=audio_silences,
            )

        (job_dir / "highlights.json").write_text(
            json.dumps(valid, ensure_ascii=False, indent=2), encoding="utf-8")

        if use_fast_slicing:
            src_label = _source_platform_label(request.url)
            report_stage(f"{'Turbo 5s' if is_turbo else 'Fast'} downloading {len(valid)} viral slices directly from {src_label}", 38)
            download_failed = False

            def _fetch_slice_fast(item):
                idx, h = item
                out_file = job_dir / f"slice_{idx}.mp4"
                if yt_video_url:
                    if _download_direct_copy_slice(yt_video_url, yt_audio_url, h["start"], h["end"], out_file):
                        return True
                return _download_source_section(request.url.strip(), h["start"], h["end"], out_file, force_keyframes=True, max_height=target_h)

            with ThreadPoolExecutor(max_workers=min(len(valid), 5)) as pool:
                futures = {
                    pool.submit(_fetch_slice_fast, (idx, h)): idx
                    for idx, h in enumerate(valid, 1)
                }
                for fut in as_completed(futures):
                    idx = futures[fut]
                    try:
                        ok = fut.result()
                        if not ok:
                            download_failed = True
                    except Exception as err:
                        log.warning("Slice download %d failed: %s", idx, err)
                        download_failed = True

            # Only fall back to full source download for short videos (<=10m); for long VODs retry missing slices in parallel
            missing_slices = [
                (idx, valid[idx - 1])
                for idx in range(1, len(valid) + 1)
                if not (job_dir / f"slice_{idx}.mp4").is_file()
            ]
            if missing_slices and duration > 600.0:
                def _retry_missing_slice(item):
                    idx, h = item
                    out_file = job_dir / f"slice_{idx}.mp4"
                    return _download_source_section(
                        request.url.strip(), h["start"], h["end"], out_file,
                        force_keyframes=True, max_height=min(target_h, 720),
                    )
                with ThreadPoolExecutor(max_workers=min(len(missing_slices), 3)) as retry_pool:
                    list(retry_pool.map(_retry_missing_slice, missing_slices))
                missing_slices = [
                    (idx, valid[idx - 1])
                    for idx in range(1, len(valid) + 1)
                    if not (job_dir / f"slice_{idx}.mp4").is_file()
                ]
            if (download_failed or missing_slices) and duration <= 600.0:
                log.warning("Some direct slices failed; falling back to local source")
                if not (vid_id and _get_cached_source(vid_id, source)) and not _use_prepared_source(user["sub"], request.url.strip(), source):
                    fb_h = 720 if request.quality in ("compact", "sprint") else 1080
                    report_stage(f"Downloading {src_label} source ({fb_h}p)", 45)
                    _download_source_with_retry(request.url.strip(), source, max_height=fb_h)
                if vid_id:
                    _save_cached_source(vid_id, source)
                use_fast_slicing = False
            elif use_fast_slicing and missing_slices:
                missing_labels = ", ".join(f"#{idx}" for idx, _ in missing_slices)
                raise RuntimeError(
                    f"{src_label} download failed for clip slice(s) {missing_labels}."
                )

        report_stage("Highlights selected; rendering started", 68)
        generated = []

        total_clips = len(valid)
        uses_nvenc = "h264_nvenc" in get_fast_video_encoder()
        max_workers = min(total_clips, 6 if uses_nvenc else 4)
        threads_per_job = max(2, (os.cpu_count() or 4) // max(1, max_workers))
        report_stage(
            f"{'Turbo rendering' if is_turbo else 'Rendering'} {total_clips} clips in parallel",
            72,
        )

        logo_file = job_dir / "campaign_logo.png"
        has_logo_file = _save_campaign_logo(request.logo_data_url, logo_file)

        def _build_ffmpeg_render_cmd(
            seek_start: float,
            render_source: Path,
            clip_duration: float,
            vf_str: str,
            fast_encoder: list[str],
            audio_options: list[str],
            target_out: Path,
            logo_width: int,
            *,
            is_filter_complex: bool = False,
            template_png: Path | None = None,
            post_overlay_vf: str = "",
        ) -> list[str]:
            cmd = [
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                "-fflags", "+genpts+discardcorrupt",
                "-ss", str(seek_start),
                "-i", render_source,
            ]
            use_tpl = template_png is not None and template_png.is_file()
            if has_logo_file or use_tpl or (is_filter_complex and post_overlay_vf):
                chain = [vf_str if is_filter_complex else f"[0:v:0]{vf_str}[base]"]
                cur_lbl = "base"
                next_in = 1
                if use_tpl:
                    cmd.extend(["-i", template_png])
                    chain.append(
                        f"[{next_in}:v:0]scale={render_w}:{render_h},format=rgba[tpl_ov];"
                        f"[{cur_lbl}][tpl_ov]overlay=0:0:format=auto[after_tpl]"
                    )
                    cur_lbl = "after_tpl"
                    next_in += 1
                if post_overlay_vf:
                    clean_post = post_overlay_vf.lstrip(",")
                    chain.append(f"[{cur_lbl}]{clean_post}[after_post]")
                    cur_lbl = "after_post"
                if has_logo_file:
                    ox, oy, scaled_logo_w = _resolve_logo_overlay_params(
                        request.logo_position,
                        request.logo_x_pct,
                        request.logo_y_pct,
                        request.logo_scale,
                        render_w,
                    )
                    cmd.extend(["-i", logo_file])
                    chain.append(_build_logo_overlay_filter(
                        cur_lbl, next_in, ox, oy, scaled_logo_w, render_w, render_h,
                        request.logo_opacity, request.logo_blend, out_label="vout",
                    ))
                    cur_lbl = "vout"
                cmd.extend([
                    "-t", str(clip_duration),
                    "-filter_complex", ";".join(chain),
                    "-map", f"[{cur_lbl}]", "-map", "0:a?",
                ])
            elif is_filter_complex:
                cmd.extend([
                    "-t", str(clip_duration),
                    "-filter_complex", vf_str,
                    "-map", "[base]", "-map", "0:a?",
                ])
            else:
                full_vf = f"{vf_str},{post_overlay_vf.lstrip(',')}" if post_overlay_vf else vf_str
                cmd.extend([
                    "-t", str(clip_duration),
                    "-map", "0:v:0", "-map", "0:a?",
                    "-vf", full_vf,
                ])
            cmd.extend([
                *fast_encoder,
                "-pix_fmt", "yuv420p",
                *audio_options,
                "-movflags", "+faststart",
                target_out,
            ])
            return cmd

        def _link_slice_to_raw(slice_file: Path, raw: Path) -> None:
            if not slice_file.is_file() or slice_file.stat().st_size <= 1024:
                return
            try:
                os.link(slice_file, raw)
            except OSError:
                try:
                    shutil.copyfile(slice_file, raw)
                except OSError:
                    pass

        _split_cam_lock = Lock()
        _shared_split_detect: dict[str, object] = {"done": False, "cam_box": None, "face": (0.5, 0.5, False)}

        def _detect_split_cam_shared(media_path: Path, s_sec: float, e_sec: float):
            with _split_cam_lock:
                if _shared_split_detect["done"]:
                    return _shared_split_detect["cam_box"], *_shared_split_detect["face"]
            cam_box = None
            cx, cy, has_face = 0.5, 0.5, False
            try:
                cam_box = detect_webcam_box(str(media_path), s_sec, e_sec, samples=4)
            except Exception:
                cam_box = None
            if cam_box is None:
                try:
                    cx, cy, has_face = detect_clip_face_center(str(media_path), s_sec, e_sec, samples=3)
                except Exception:
                    cx, cy, has_face = 0.5, 0.5, False
            if cam_box is not None or has_face:
                with _split_cam_lock:
                    if not _shared_split_detect["done"]:
                        _shared_split_detect["cam_box"] = cam_box
                        _shared_split_detect["face"] = (cx, cy, has_face)
                        _shared_split_detect["done"] = True
            return cam_box, cx, cy, has_face

        def _render_single(item):
            index, h = item
            start, end = h["start"], h["end"]
            clip_duration = end - start

            raw = raw_dir / f"clip_{index}.mp4"
            final = captioned_dir / f"clip_{index}_captioned.mp4"
            caption = " ".join(str(h.get("text") or "Highlight").split())[:100]

            slice_file = job_dir / f"slice_{index}.mp4"
            if slice_file.is_file() and slice_file.stat().st_size > 1024:
                render_source = slice_file
                seek_start = 0.0
            else:
                render_source = source
                seek_start = start

            effective_hook_title = (
                (h.get("custom_hook") or "").strip()
                or (request.hook_title.strip() if (request.show_hook_title and request.hook_title and request.hook_title.strip()) else None)
            )
            hook_text = (effective_hook_title or (h.get("hook_title") or f"Viral Scene #{index}"))
            ass_file = job_dir / f"karaoke_{index}.ass"

            clip_transcript = transcript
            sub_start, sub_end = start, end
            is_vtt_source = transcript.get("source") == "vtt"
            if not _has_transcript_range(transcript, start, end) or (is_vtt_source and clip_duration <= 95.0):
                slice_wav = job_dir / f"slice_{index}.wav"
                lang = None if request.caption_language == "auto" else request.caption_language
                slice_tr = _transcribe_slice_audio(render_source, slice_wav, seek_start, clip_duration, lang)
                if slice_tr and (slice_tr.get("segments") or slice_tr.get("words")):
                    clip_transcript = slice_tr
                    sub_start, sub_end = 0.0, clip_duration
                    spoken_text = _merge_transcript_slice(
                        transcript, slice_tr, start, clip_dur=clip_duration, replace_range=True,
                    )
                    if spoken_text:
                        caption = spoken_text[:100]
                        if not effective_hook_title:
                            short_hook = spoken_text[:45].strip()
                            if len(spoken_text) > 45:
                                short_hook += "..."
                            hook_text = short_hook

            if request.show_hook_title and not effective_hook_title and hook_text:
                effective_hook_title = hook_text[:65]

            is_clipx = request.viral_template == "clipx_hd"
            is_viral_hook = request.viral_template == "viral_hook"
            is_rounded = request.viral_template == "rounded_cinema"
            is_music_glow = request.viral_template == "music_glow"
            is_custom_viral = is_clipx or is_viral_hook or is_rounded or is_music_glow
            mood_cfg = _resolve_mood_profile(yt_title or hook_text, caption) if (request.mood_auto and not is_custom_viral) else None
            eff_caption_font = "DejaVu Sans" if (is_rounded or is_music_glow) else ("Arial Black" if is_clipx else (mood_cfg["caption_font"] if mood_cfg else request.caption_font))
            eff_caption_style = "Minimal Style" if is_music_glow else ("Viral Shorts" if (is_clipx or is_rounded) else (mood_cfg["caption_style"] if mood_cfg else request.caption_style))
            eff_caption_color = "#FACC15" if (is_rounded or is_music_glow) else ("#22C55E" if is_clipx else (mood_cfg["caption_color"] if mood_cfg else request.caption_color))
            eff_caption_anim = "fade_in" if is_music_glow else ("none" if is_rounded else ("pop" if is_clipx else (mood_cfg["caption_animation"] if mood_cfg else request.caption_animation)))
            eff_caption_italic = False if (is_rounded or is_music_glow) else (True if is_clipx else (mood_cfg["caption_italic"] if mood_cfg else None))
            eff_rhythm_zoom = True if (is_clipx or is_rounded or is_music_glow) else (mood_cfg["rhythm_zoom"] if mood_cfg else request.rhythm_zoom)
            eff_bar_color = mood_cfg["bar_color"] if mood_cfg else None
            eff_accent_rgb = mood_cfg["accent_rgb"] if mood_cfg else (250, 204, 21)
            eff_grade_vf = _HD_CLIPX_VF if is_custom_viral else (mood_cfg["vf"] if mood_cfg else (_ULTRA_SILK_VF if request.ultra_quality else ""))
            eff_framing = (
                "fit"
                if (framing != "split" and (is_clipx or is_viral_hook or is_music_glow or (mood_cfg and mood_cfg["prefer_blur_fit"])))
                else ("smart" if (is_rounded and framing != "split") else framing)
            )
            eff_blur_fit = eff_framing == "fit" and not is_viral_hook and not is_rounded and (is_music_glow or bool(mood_cfg) or request.viral_template != "none")
            eff_voice_boost = True if is_custom_viral else (request.voice_boost if request.mood_auto else (request.voice_boost or request.ultra_quality))
            eff_fg_ratio = 0.84 if is_clipx else (0.78 if is_music_glow else 0.72)
            eff_scale_flags = "lanczos+accurate_rnd+full_chroma_int" if (is_custom_viral or request.ultra_quality) else "bicubic"
            eff_show_progress = False if is_custom_viral else bool(request.progress_bar or request.viral_template != "none")
            eff_caption_pill = False if is_custom_viral else request.caption_pill
            eff_wm_top_center = is_clipx
            eff_max_words = 5 if is_music_glow else (2 if (is_clipx or is_rounded) else 3)
            eff_margin_v = 300 if is_rounded else (175 if is_clipx else (245 if is_viral_hook else None))
            eff_editorial_duo = is_rounded

            tpl_png_path = None
            if is_music_glow and not is_music_track:
                tpl_png_path = build_music_glow_clipping_overlay_png(
                    job_dir / f"tpl_{index}.png",
                    render_w,
                    render_h,
                    title=(effective_hook_title or hook_text or yt_title or "Viral Highlight"),
                    watermark_text=str(request.watermark_text or ""),
                )
            elif request.viral_template in ("pro_cinema", "glass_tweet", "viral_hook", "rounded_cinema"):
                clean_src_hdr = re.sub(r"\s*[-|]\s*(?:Atronix|Choursh).*$", "", (yt_title or "").strip(), flags=re.I)
                overlay_hook = (
                    (f"{clean_src_hdr[:42].strip()} • Part {index}" if is_music_track and clean_src_hdr else (effective_hook_title or hook_text))
                )
                tpl_png_path = _build_viral_template_overlay_png(
                    render_w, render_h, request.viral_template,
                    hook_text=overlay_hook,
                    watermark_text=request.watermark_text or "@clipraag_ai",
                    out_path=job_dir / f"tpl_{index}.png",
                    accent_rgb=eff_accent_rgb,
                )

            custom_box = _sanitize_reaction_box(request.reaction_box) if eff_framing == "split" else None
            cam_box = None
            cx, cy, has_face = 0.5, 0.5, False
            cx_expr: str | None = None
            if eff_framing == "split" and custom_box is None and request.reaction_position in ("auto", "custom"):
                cam_box, cx, cy, has_face = _detect_split_cam_shared(render_source, seek_start, seek_start + clip_duration)
            elif eff_framing in ("crop", "smart") or (eff_blur_fit and is_clipx):
                try:
                    face_tl, cx, cy, has_face = detect_face_timeline(
                        str(render_source), seek_start, seek_start + clip_duration, interval_sec=1.6,
                    )
                    if has_face and face_tl:
                        cx_expr = build_smart_face_crop_expr(face_tl, fallback_cx=cx)
                except Exception:
                    cx, cy, has_face, cx_expr = 0.5, 0.5, False, None
            h["face_detected"] = has_face
            h["face_cx"] = cx
            h["face_cy"] = cy

            # MUSIC VISUAL MODE: Full-bleed 9:16 aesthetic sky/B-roll + crisp title overlay + Roman Hindi (Hinglish) lyrics
            if is_music_track and eff_framing != "split":
                clean_music_hdr = (
                    re.sub(r"\s*[-|]\s*(?:Atronix|Choursh).*$", "", (yt_title or "").strip(), flags=re.I)
                    or yt_title
                    or hook_text
                    or ""
                )
                eff_seek = seek_start
                eff_dur = clip_duration
                probe_span = (
                    min(65.0, max(clip_duration + 22.0, duration - seek_start))
                    if render_source == source
                    else clip_duration
                )
                roman_tr = transcribe_roman_hindi_lyrics(
                    render_source, eff_seek, probe_span, title=clean_music_hdr
                )
                lyrics_tr = clip_transcript
                lyr_start, lyr_end = sub_start, sub_end
                lyrics_usable = False
                music_hook_line = ""
                if roman_tr and roman_tr.get("segments"):
                    raw_segs = roman_tr["segments"]
                    music_hook_line = str(roman_tr.get("hook_line") or raw_segs[0]["text"]).strip()
                    # Snap clip start cleanly right onto the catchiest sung hook/chorus line (zero dead instrumental intro!)
                    if render_source == source and raw_segs:
                        hook_target = float(roman_tr.get("hook_start") or raw_segs[0]["start"])
                        hook_cands = [
                            seg["start"] for seg in raw_segs
                            if (probe_span - seg["start"]) >= 16.0 and seg["start"] >= max(0.0, hook_target - 1.0)
                        ]
                        anchor_s = (
                            hook_cands[0]
                            if hook_cands
                            else (raw_segs[0]["start"] if (probe_span - raw_segs[0]["start"]) >= 16.0 else None)
                        )
                        if anchor_s is not None and anchor_s > 0.7:
                            shift_s = max(0.0, round(anchor_s - 0.35, 2))
                            eff_seek += shift_s
                            raw_segs = [
                                {
                                    **seg,
                                    "start": round(max(0.0, seg["start"] - shift_s), 2),
                                    "end": round(max(0.4, seg["end"] - shift_s), 2),
                                }
                                for seg in raw_segs
                                if seg["end"] > shift_s + 0.3
                            ]
                    # Snap clip end cleanly right after a completed lyric line (no mid-word cutoff!)
                    min_ok = max(16.0, clip_duration * 0.58)
                    max_ok = clip_duration + 6.0 if render_source == source else clip_duration
                    complete_ends = [
                        seg["end"] for seg in raw_segs
                        if min_ok <= seg["end"] <= max_ok
                    ]
                    if complete_ends:
                        best_end = min(complete_ends, key=lambda t: abs(t - clip_duration))
                        eff_dur = round(min(max_ok, best_end + 0.9), 2)
                        raw_segs = [seg for seg in raw_segs if seg["start"] < (eff_dur - 0.7)]
                        for seg in raw_segs:
                            seg["end"] = min(seg["end"], eff_dur - 0.35)
                    lyrics_tr = {"language": "hi-Latn", "segments": raw_segs, "words": []}
                    lyr_start, lyr_end = 0.0, eff_dur
                    lyrics_usable = bool(raw_segs)
                else:
                    slice_words = [
                        w for w in (clip_transcript.get("words") or [])
                        if float(w.get("end") or 0) > sub_start and float(w.get("start") or 0) < sub_end and str(w.get("word") or "").strip()
                    ]
                    probs = [float(w.get("probability") or 0.0) for w in slice_words if w.get("probability") is not None]
                    avg_prob = (sum(probs) / len(probs)) if probs else 0.0
                    if slice_words and (avg_prob == 0.0 or avg_prob >= 0.58):
                        roman_words = []
                        for w in slice_words:
                            rw = devanagari_to_roman(str(w.get("word") or "").strip())
                            rw = re.sub(r"[^\x20-\x7e]+", "", rw).strip()
                            if rw:
                                roman_words.append({**w, "word": rw})
                        if roman_words:
                            lyrics_tr = {"language": "hi-Latn", "words": roman_words, "segments": []}
                            lyrics_usable = True

                music_ass_ok = (
                    make_karaoke_ass(
                        lyrics_tr,
                        lyr_start,
                        lyr_end,
                        ass_file,
                        caption_font="DejaVu Sans",
                        caption_style="Minimal Style",
                        caption_color="#FACC15",
                        caption_animation="fade_in",
                        hook_title=None,
                        caption_position="middle",
                        watermark_text="",
                        caption_size="small",
                        caption_uppercase=True,
                        caption_italic=False,
                        caption_y_pct=77.0,
                        caption_scale=0.68,
                        caption_pill=False,
                        max_words_per_group=5,
                        colorful_music=True,
                    )
                    if lyrics_usable
                    else False
                )
                try:
                    mv_enc = get_fast_video_encoder(threads=threads_per_job, quality="high")
                    used_mood, used_mode = render_music_visual_short(
                        source_media=render_source,
                        seek_start=eff_seek,
                        duration=eff_dur,
                        title=clean_music_hdr,
                        lyrics_text=caption,
                        ass_file=ass_file if music_ass_ok else None,
                        out_mp4=final,
                        work_dir=job_dir / f"music_vis_{index}",
                        db_path=PLAN_DB,
                        width=render_w,
                        height=render_h,
                        encoder_args=mv_enc,
                    )
                    clip_duration = eff_dur
                    probe(final)
                    _link_slice_to_raw(slice_file, raw)
                    return {
                        "number": index,
                        "clip_index": index,
                        "start": start,
                        "end": end,
                        "duration": round(clip_duration, 2),
                        "caption": caption,
                        "file": str(final),
                        "download_url": f"/api/jobs/{job_id}/clips/{index}",
                        "resolution": f"{render_w}x{render_h}",
                        "virality_score": h.get("virality_score", 95),
                        "hook_title": music_hook_line or hook_text or h.get("hook_title", ""),
                        "music_emotion": used_mood,
                        "music_visual_mode": used_mode,
                        "seo": metadata(music_hook_line or caption, index),
                    }
                except Exception as mv_exc:
                    log.warning("Music visual replacement fallback to standard clip %s: %s", index, mv_exc)

            # TURBO MODE: Fast HD encode (1080x1920 Full HD or 720p compact) WITH captions, smart face track & 9:16 framing
            if is_turbo:
                has_captions = make_karaoke_ass(
                    clip_transcript,
                    sub_start,
                    sub_end,
                    ass_file,
                    caption_font=eff_caption_font,
                    caption_style=eff_caption_style,
                    caption_color=eff_caption_color,
                    caption_animation=eff_caption_anim,
                    hook_title=effective_hook_title if (not tpl_png_path and not is_clipx and (request.show_hook_title or h.get("custom_hook"))) else None,
                    caption_position=request.caption_position,
                    watermark_text="" if tpl_png_path else (request.watermark_text or ("@clipraag_ai" if is_clipx else "")),
                    caption_size=request.caption_size,
                    caption_uppercase=True if is_clipx else request.caption_uppercase,
                    split_layout=(eff_framing == "split"),
                    caption_italic=eff_caption_italic,
                    split_ratio=request.split_ratio,
                    caption_y_pct=request.caption_y_pct,
                    caption_scale=request.caption_scale,
                    caption_offset_sec=request.caption_offset_sec,
                    caption_pill=eff_caption_pill,
                    watermark_top_center=eff_wm_top_center,
                    max_words_per_group=eff_max_words,
                    custom_margin_v=eff_margin_v,
                    editorial_duo=eff_editorial_duo,
                )
                turbo_post_parts: list[str] = []
                if has_captions:
                    turbo_post_parts.append(f"ass=filename='{ffmpeg_filter_path(ass_file)}'")
                if eff_show_progress:
                    turbo_post_parts.append(_progress_bar_filter(render_w, render_h, clip_duration, request.viral_template, request.ultra_quality, bar_color=eff_bar_color).lstrip(","))
                turbo_post_vf = ",".join(turbo_post_parts)

                if eff_framing == "split":
                    custom_game_box = _sanitize_reaction_box(request.game_box)
                    turbo_graph = _build_split_reaction_graph(
                        render_w, render_h, request.reaction_position, cx, cy, has_face,
                        cam_box=cam_box,
                        custom_box=custom_box,
                        game_box=custom_game_box,
                        split_ratio=request.split_ratio,
                        pre_filters=["fps=30"],
                        post_filters=["setsar=1", "format=yuv420p"],
                        out_label="base",
                    )
                    turbo_fc = True
                elif eff_blur_fit:
                    post_list = ["fps=30"]
                    if eff_grade_vf:
                        post_list.append(eff_grade_vf)
                    if eff_rhythm_zoom and (is_clipx or is_music_glow):
                        post_list.append(_rhythm_zoom_filter(render_w, render_h, use_lanczos=True).lstrip(","))
                    if mood_cfg and mood_cfg.get("fade"):
                        post_list.extend(["fade=t=in:st=0:d=0.35", f"fade=t=out:st={max(0.5, clip_duration - 0.35):.3f}:d=0.35"])
                    post_list.extend(["setsar=1", "format=yuv420p"])
                    turbo_graph = _blurred_fit_filter_fc(
                        "0:v:0", render_w, render_h,
                        post_vf=",".join(post_list),
                        out_label="base",
                        fg_ratio=eff_fg_ratio,
                        scale_flags=eff_scale_flags,
                        cx_expr=cx_expr,
                    )
                    turbo_fc = True
                else:
                    turbo_crop_x = f"min(max(0,iw*({cx_expr})-ow/2),iw-ow)" if cx_expr else (f"min(max(0,iw*{cx:.4f}-ow/2),iw-ow)" if has_face else "(iw-ow)/2")
                    turbo_filters = (
                        [
                            f"scale={render_w}:{render_h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags={eff_scale_flags}",
                            f"pad={render_w}:{render_h}:(ow-iw)/2:(oh-ih)/2",
                        ]
                        if eff_framing == "fit"
                        else [
                            (
                                "crop=w='if(gt(iw/ih,9/16),trunc(ih*9/16/2)*2,iw)':"
                                "h='if(gt(iw/ih,9/16),trunc(ih/2)*2,trunc(iw*16/9/2)*2)':"
                                f"x='{turbo_crop_x}':y='(ih-oh)/2'"
                            ),
                            f"scale={render_w}:{render_h}:flags={eff_scale_flags}",
                        ]
                    )
                    turbo_filters.insert(0, "fps=30")
                    if eff_grade_vf:
                        turbo_filters.append(eff_grade_vf)
                    if eff_rhythm_zoom:
                        turbo_filters.append(_rhythm_zoom_filter(render_w, render_h, use_lanczos=(is_clipx or request.ultra_quality)).lstrip(","))
                    turbo_filters.extend(["setsar=1", "format=yuv420p"])
                    turbo_graph = ",".join(turbo_filters)
                    turbo_fc = False

                fast_encoder = get_fast_video_encoder(
                    threads=threads_per_job,
                    quality="high" if (request.ultra_quality or is_custom_viral) else request.quality,
                )
                turbo_audio = (
                    ["-af", _VOICE_BOOST_AF, "-c:a", "aac", "-b:a", "192k"]
                    if eff_voice_boost
                    else ["-c:a", "aac", "-b:a", "192k"]
                )
                command(_build_ffmpeg_render_cmd(
                    seek_start,
                    render_source,
                    clip_duration,
                    turbo_graph,
                    fast_encoder,
                    turbo_audio,
                    final,
                    logo_width=max(120, round(200 * render_w / 1080)),
                    is_filter_complex=turbo_fc,
                    template_png=tpl_png_path,
                    post_overlay_vf=turbo_post_vf,
                ), f"Turbo clip {index}", 180)
                probe(final)
                _link_slice_to_raw(slice_file, raw)

                return {
                    "number": index,
                    "clip_index": index,
                    "start": start,
                    "end": end,
                    "duration": round(clip_duration, 2),
                    "caption": caption,
                    "file": str(final),
                    "download_url": f"/api/jobs/{job_id}/clips/{index}",
                    "resolution": f"{render_w}x{render_h}",
                    "virality_score": h.get("virality_score", 92),
                    "hook_title": hook_text or h.get("hook_title", ""),
                    "turbo": True,
                    "seo": metadata(caption, index),
                }

            has_captions = make_karaoke_ass(
                clip_transcript,
                sub_start,
                sub_end,
                ass_file,
                caption_font=eff_caption_font,
                caption_style=eff_caption_style,
                caption_color=eff_caption_color,
                caption_animation=eff_caption_anim,
                hook_title=effective_hook_title if (not tpl_png_path and not is_clipx and (request.show_hook_title or h.get("custom_hook"))) else None,
                caption_position=request.caption_position,
                watermark_text="" if tpl_png_path else (request.watermark_text or ("@clipraag_ai" if is_clipx else "")),
                caption_size="small" if is_music_glow else request.caption_size,
                caption_uppercase=True if (is_clipx or is_music_glow) else request.caption_uppercase,
                split_layout=(eff_framing == "split"),
                caption_italic=eff_caption_italic,
                split_ratio=request.split_ratio,
                caption_y_pct=77.0 if is_music_glow else request.caption_y_pct,
                caption_scale=0.68 if is_music_glow else request.caption_scale,
                caption_offset_sec=request.caption_offset_sec,
                caption_pill=eff_caption_pill,
                watermark_top_center=eff_wm_top_center,
                max_words_per_group=eff_max_words,
                custom_margin_v=eff_margin_v,
                editorial_duo=eff_editorial_duo,
                colorful_music=is_music_glow,
            )

            std_post_parts: list[str] = []
            if has_captions:
                std_post_parts.append(f"ass=filename='{ffmpeg_filter_path(ass_file)}'")
            if eff_show_progress:
                std_post_parts.append(_progress_bar_filter(render_w, render_h, clip_duration, request.viral_template, request.ultra_quality, bar_color=eff_bar_color).lstrip(","))
            std_post_vf = ",".join(std_post_parts)

            if eff_framing == "split":
                custom_game_box = _sanitize_reaction_box(request.game_box)
                pre_f = ["fps=30"] if request.quality != "high" else []
                post_f: list[str] = []
                if request.cinematic:
                    post_f.extend([
                        "eq=contrast=1.04:saturation=1.06",
                        "fade=t=in:st=0:d=0.12",
                        f"fade=t=out:st={clip_duration - 0.18:.3f}:d=0.18",
                    ])
                post_f.extend(["setsar=1", "format=yuv420p"])
                render_graph = _build_split_reaction_graph(
                    render_w, render_h, request.reaction_position, cx, cy, has_face,
                    cam_box=cam_box,
                    custom_box=custom_box,
                    game_box=custom_game_box,
                    split_ratio=request.split_ratio,
                    pre_filters=pre_f,
                    post_filters=post_f,
                    out_label="base",
                )
                use_fc = True
            elif eff_blur_fit:
                post_list = ["fps=30"] if request.quality != "high" else []
                if eff_grade_vf:
                    post_list.append(eff_grade_vf)
                if eff_rhythm_zoom and (is_clipx or is_music_glow):
                    post_list.append(_rhythm_zoom_filter(render_w, render_h, use_lanczos=True).lstrip(","))
                if request.cinematic or (mood_cfg and mood_cfg.get("fade")):
                    post_list.extend([
                        "fade=t=in:st=0:d=0.35",
                        f"fade=t=out:st={max(0.5, clip_duration - 0.35):.3f}:d=0.35",
                    ])
                post_list.extend(["setsar=1", "format=yuv420p"])
                render_graph = _blurred_fit_filter_fc(
                    "0:v:0", render_w, render_h,
                    post_vf=",".join(post_list),
                    out_label="base",
                    fg_ratio=eff_fg_ratio,
                    scale_flags=eff_scale_flags,
                    cx_expr=cx_expr,
                )
                use_fc = True
            else:
                if eff_framing == "fit":
                    filters = [
                        f"scale={render_w}:{render_h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags={eff_scale_flags}",
                        f"pad={render_w}:{render_h}:(ow-iw)/2:(oh-ih)/2",
                    ]
                else:
                    # Smart face-tracking crop BEFORE scaling so FFmpeg scales 3x fewer pixels on 16:9 sources
                    std_crop_x = f"min(max(0,iw*({cx_expr})-ow/2),iw-ow)" if cx_expr else (f"min(max(0,iw*{cx:.4f}-ow/2),iw-ow)" if has_face else "(iw-ow)/2")
                    filters = [
                        (
                            "crop=w='if(gt(iw/ih,9/16),trunc(ih*9/16/2)*2,iw)':"
                            "h='if(gt(iw/ih,9/16),trunc(ih/2)*2,trunc(iw*16/9/2)*2)':"
                            f"x='{std_crop_x}':y='(ih-oh)/2'"
                        ),
                        f"scale={render_w}:{render_h}:flags={eff_scale_flags}",
                    ]
                if request.quality != "high":
                    filters.append("fps=30")
                if request.cinematic or (mood_cfg and mood_cfg.get("fade")):
                    if eff_framing != "fit":
                        cine_w = round(render_w * 1.045 / 2) * 2
                        cine_h = round(render_h * 1.045 / 2) * 2
                        filters.extend([
                            f"scale={cine_w}:{cine_h}:flags={eff_scale_flags}",
                            f"crop={render_w}:{render_h}:x='(in_w-out_w)*(0.5+0.30*sin(t))':y='(in_h-out_h)*(0.5+0.15*sin(t))'",
                        ])
                    filters.extend([
                        "eq=contrast=1.04:saturation=1.06",
                        "fade=t=in:st=0:d=0.18",
                        f"fade=t=out:st={max(0.5, clip_duration - 0.25):.3f}:d=0.25",
                    ])
                if eff_grade_vf:
                    filters.append(eff_grade_vf)
                if eff_rhythm_zoom:
                    filters.append(_rhythm_zoom_filter(render_w, render_h, use_lanczos=(is_custom_viral or request.ultra_quality)).lstrip(","))
                filters.extend(["setsar=1", "format=yuv420p"])
                render_graph = ",".join(filters)
                use_fc = False

            audio_options = ["-c:a", "aac", "-b:a", "192k"]
            if eff_voice_boost:
                audio_options = ["-af", _VOICE_BOOST_AF, "-c:a", "aac", "-b:a", "192k"]
            elif request.cinematic:
                audio_options = ["-af", "acompressor=threshold=0.125:ratio=2:makeup=1.25,alimiter=limit=0.95:level=0", "-c:a", "aac", "-b:a", "192k"]

            fast_encoder = get_fast_video_encoder(
                threads=threads_per_job,
                quality="high" if (request.ultra_quality or is_custom_viral) else request.quality,
            )
            command(_build_ffmpeg_render_cmd(
                seek_start,
                render_source,
                clip_duration,
                render_graph,
                fast_encoder,
                audio_options,
                final,
                logo_width=max(120, round(200 * render_w / 1080)),
                is_filter_complex=use_fc,
                template_png=tpl_png_path,
                post_overlay_vf=std_post_vf,
            ), f"Render clip {index}", 300)

            probe(final)
            _link_slice_to_raw(slice_file, raw)

            return {
                "number": index,
                "clip_index": index,
                "start": start,
                "end": end,
                "duration": round(clip_duration, 2),
                "caption": caption,
                "file": str(final),
                "download_url": f"/api/jobs/{job_id}/clips/{index}",
                "resolution": f"{render_w}x{render_h}",
                "virality_score": h.get("virality_score", 88),
                "hook_title": hook_text or h.get("hook_title", ""),
                "seo": metadata(caption, index),
            }

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            generated = list(executor.map(_render_single, enumerate(valid, 1)))
        generated.sort(key=lambda x: x["number"])

        if transcript.get("segments") or transcript.get("words"):
            transcript["segments"] = sorted(transcript.get("segments") or [], key=lambda s: float(s.get("start", 0)))
            transcript["words"] = sorted(transcript.get("words") or [], key=lambda w: float(w.get("start", 0)))
            (job_dir / "transcript.json").write_text(
                json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8"
            )


        is_twitch_src = uploaded_source is None and valid_twitch_url(request.url)
        result = {"status": "success", "job_id": job_id,

                  "youtube_url": request.url, "source_url": request.url,
                  "source_platform": "upload" if uploaded_source is not None else ("twitch" if is_twitch_src else "youtube"),
                  "source_duration": round(duration, 2),

                  "template": request.template,
                  "framing": framing,
                  "quality": request.quality,
                  "resolution": f"{render_w}x{render_h}",
                  "cinematic": request.cinematic,
                  "transcript_language": transcript.get("language", "unknown"),

                  "total_clips": len(generated), "clips": generated,
                  "has_logo": has_logo_file,
                  "logo_position": request.logo_position,
                  "logo_x_pct": request.logo_x_pct,
                  "logo_y_pct": request.logo_y_pct,
                  "logo_scale": request.logo_scale,
                  "logo_opacity": request.logo_opacity,
                  "logo_blend": request.logo_blend,
                   "caption_settings": {"caption_font": request.caption_font,
                                        "caption_style": request.caption_style,
                                        "caption_color": request.caption_color,
                                        "caption_animation": request.caption_animation,
                                        "caption_size": request.caption_size,
                                        "caption_uppercase": request.caption_uppercase,
                                        "viral_template": request.viral_template,
                                        "ultra_quality": request.ultra_quality,
                                        "auto_silence_cut": request.auto_silence_cut,
                                        "voice_boost": request.voice_boost,
                                        "progress_bar": request.progress_bar,
                                        "caption_pill": request.caption_pill,
                                        "rhythm_zoom": request.rhythm_zoom,
                                        "floating_callout": request.floating_callout},

                  "note": "Karaoke captions use Whisper word timings; review lyric accuracy before publishing."}

        try:
            (job_dir / "transcript.json").write_text(
                json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass

        (job_dir / "result.json").write_text(

            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

        if uploaded_source is None and vid_id:
            _record_used_ranges(user["sub"], vid_id, valid, duration)

        _finish_clips(job_id, len(generated), True)
        report_stage("Ready for download", 100)
        return result

    except HTTPException:
        _finish_clips(job_id, 0, False)
        raise
    except Exception as exc:
        # Release reserved credits even for unexpected processing failures.
        _finish_clips(job_id, 0, False)
        log.exception("Job %s failed", job_id)
        err_low = str(exc).lower()
        category = (
            "twitch_download" if "twitch" in err_low
            else "youtube_download" if "youtube" in err_low
            else "ffmpeg_process" if "ffmpeg" in err_low
            else "runtime_error"
        )
        src_info = request.url if uploaded_source is None else getattr(uploaded_source, "name", "upload")
        log_system_error(category=category, message=str(exc), job_id=job_id, source_info=src_info, tb=traceback.format_exc())
        try:
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / "error.txt").write_text(str(exc), encoding="utf-8")
        except OSError:
            log.exception("Could not write error report for job %s", job_id)
        if uploaded_source is None and str(exc).startswith(("YouTube download failed", "Twitch download failed")):
            is_tw_err = str(exc).startswith("Twitch download failed")
            raise HTTPException(502, detail={
                "job_id": job_id,
                "code": "twitch_download_failed" if is_tw_err else "youtube_download_failed",
                "message": "Twitch download failed. Upload an MP4 to continue." if is_tw_err else "YouTube download failed. Upload an MP4 to continue.",
            }) from exc
        raise HTTPException(500, detail={
            "job_id": job_id,
            "message": f"Clip processing failed. Job ID: {job_id}.",
        }) from exc




def _ensure_raw_clip(job_dir: Path, clip_number: int) -> Path | None:
    """Return uncropped clip_N.mp4, lazily cutting from source_video.mp4 if omitted during fast render."""
    raw = job_dir / "clips" / f"clip_{clip_number}.mp4"
    if raw.is_file() and raw.stat().st_size > 1024:
        return raw
    slice_file = job_dir / f"slice_{clip_number}.mp4"
    if slice_file.is_file() and slice_file.stat().st_size > 1024:
        raw.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(slice_file, raw)
        except OSError:
            shutil.copyfile(slice_file, raw)
        return raw if raw.is_file() else None
    source_file = job_dir / "source_video.mp4"
    result_file = job_dir / "result.json"
    if not result_file.is_file():
        return raw if raw.is_file() else None
    try:
        result = json.loads(result_file.read_text(encoding="utf-8"))
        if not source_file.is_file():
            src_url = (result.get("source_url") or result.get("youtube_url") or "").strip()
            vid_id = _extract_source_id(src_url) if src_url else ""
            if vid_id:
                cached = _cached_source_path(vid_id)
                if cached.is_file() and cached.stat().st_size > 10240:
                    source_file = cached
        if not source_file.is_file():
            return raw if raw.is_file() else None
        entry = next(
            (c for c in result.get("clips", []) if c.get("number") == clip_number or c.get("clip_index") == clip_number),
            None,
        )
        if not entry:
            return None
        start = max(0.0, float(entry["start"]))
        dur = max(1.0, float(entry["end"]) - start)
        raw.parent.mkdir(parents=True, exist_ok=True)
        slice_enc = get_fast_video_encoder(threads=2, quality="compact")
        command([
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-ss", f"{start:.3f}",
            "-i", source_file,
            "-t", f"{dur:.3f}",
            "-map", "0:v:0", "-map", "0:a?",
            "-vf", "setpts=PTS-STARTPTS",
            "-af", "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS",
            *slice_enc, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            raw,
        ], f"Extract raw clip {clip_number}", 120)
        return raw if raw.is_file() and raw.stat().st_size > 1024 else None
    except Exception as exc:
        log.warning("Lazy raw clip extraction failed for clip %d: %s", clip_number, exc)
        raw.unlink(missing_ok=True)
        return None


def _original_clip_and_captions(job_dir: Path, clip_number: int, trim_start: float = 0.0,
                                trim_end: float | None = None,
                                caption_position: str = "bottom",
                                include_hook_title: bool = True,
                                regenerate_captions: bool = True,
                                caption_size: str = "medium",
                                caption_color: str | None = None,
                                caption_uppercase: bool | None = None,
                                play_res: tuple[int, int] = (720, 1280),
                                split_layout: bool = False,
                                hook_title_override: str | None = None,
                                caption_style_override: str | None = None,
                                caption_font_override: str | None = None,
                                split_ratio: float = 0.50,
                                caption_y_pct: float | None = None,
                                caption_scale: float | None = None,
                                caption_offset_sec: float = 0.0,
                                original_source: bool = False,
                                caption_pill: bool = False,
                                auto_silence_cut: bool = False) -> tuple[Path, Path | None, float]:
    """Use uncropped source segment; rebuild captions after framing, never transform burned text."""
    raw = _resolve_full_source_video(job_dir) if original_source else _ensure_raw_clip(job_dir, clip_number)
    if raw is None or not raw.is_file():
        raise HTTPException(404, "Original clip is unavailable; regenerate the clip for source-based editing")
    result_file = job_dir / "result.json"
    transcript_file = job_dir / "transcript.json"
    if not result_file.is_file():
        raise HTTPException(404, "Original caption metadata is unavailable")
    result = json.loads(result_file.read_text(encoding="utf-8"))
    clips = result.get("clips", [])
    entry = next((c for c in clips if c.get("number") == clip_number), None)
    if entry is None:
        raise HTTPException(404, "Clip metadata not found")
    original_start = 0.0 if original_source else float(entry["start"])
    clip_duration = probe(raw)["duration"]
    final_end = min(
        clip_duration,
        trim_end if trim_end is not None else (min(clip_duration, trim_start + 60.0) if original_source else clip_duration),
    )
    if final_end - trim_start < 0.5:
        raise HTTPException(400, "Trim must retain at least 0.5 seconds")
    if original_source and final_end - trim_start > 120.0:
        raise HTTPException(400, "Recut range cannot exceed 120 seconds")
    transcript = json.loads(transcript_file.read_text(encoding="utf-8")) if transcript_file.is_file() else {}
    r_s = original_start + trim_start
    r_e = original_start + final_end
    sync_start = trim_start if original_source else 0.0
    sync_dur = (final_end - trim_start) if original_source else clip_duration
    has_synced_range = any(
        s.get("synced") and float(s.get("end", 0)) > r_s and float(s.get("start", 0)) < r_e
        for s in (transcript.get("segments") or [])
    )
    needs_sync = regenerate_captions and (
        not _has_transcript_range(transcript, r_s, r_e)
        or (transcript.get("source") == "vtt" and not has_synced_range and sync_dur <= 95.0)
    )
    if needs_sync:
        slice_tr = _transcribe_slice_audio(
            raw,
            job_dir / "edited" / f"cap_audio_{clip_number}_{uuid.uuid4().hex[:8]}.wav",
            sync_start,
            sync_dur,
            None,
        )
        if slice_tr and (slice_tr.get("segments") or slice_tr.get("words")):
            _merge_transcript_slice(
                transcript, slice_tr, original_start + sync_start, clip_dur=sync_dur, replace_range=True,
            )
            try:
                transcript_file.write_text(json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
    settings = result.get("caption_settings", {})
    caption_path = job_dir / "edited" / f"caption_{clip_number}_{uuid.uuid4().hex[:12]}.ass"
    caption_path.parent.mkdir(parents=True, exist_ok=True)
    effective_hook = (
        hook_title_override.strip()
        if (hook_title_override and hook_title_override.strip())
        else (entry.get("hook_title") if include_hook_title else None)
    )
    render_source = raw
    cap_start_abs = original_start + trim_start
    cap_end_abs = original_start + final_end
    cap_transcript = transcript
    if auto_silence_cut:
        compacted = _compact_speech_source(
            raw, trim_start, final_end, transcript, original_start, job_dir / "edited", clip_number,
        )
        if compacted is not None:
            render_source, cap_transcript, new_dur = compacted
            cap_start_abs = 0.0
            cap_end_abs = new_dur
            final_end = trim_start + new_dur

    has_caption = make_karaoke_ass(
        cap_transcript, cap_start_abs, cap_end_abs, caption_path,
        caption_font=caption_font_override or settings.get("caption_font", "Arial Black"),
        caption_style=caption_style_override or settings.get("caption_style", "Karaoke"),
        caption_color=caption_color or settings.get("caption_color", "#FACC15"),
        caption_animation=settings.get("caption_animation", "pop"),
        hook_title=effective_hook,
        caption_position=caption_position,
        caption_size=caption_size,
        caption_uppercase=settings.get("caption_uppercase", True) if caption_uppercase is None else caption_uppercase,
        play_res=play_res,
        split_layout=split_layout,
        split_ratio=split_ratio,
        caption_y_pct=caption_y_pct,
        caption_scale=caption_scale,
        caption_offset_sec=caption_offset_sec,
        caption_pill=caption_pill,
    )
    return render_source, caption_path if has_caption else None, final_end


def _default_drawtext_font() -> str:
    """Return a valid TrueType font path for FFmpeg drawtext on Windows and Linux."""
    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]
    for candidate in candidates:
        p = Path(candidate)
        if p.is_file():
            return ffmpeg_filter_path(p)
    return ""


def _caption_filter(path: Path | None) -> str:
    return f",ass=filename='{ffmpeg_filter_path(path)}'" if path is not None else ""

def _resolve_top_title_drawtext_params(
    width: int,
    title_x_pct: float | None = None,
    title_y_pct: float | None = None,
    title_scale: float = 1.0,
) -> tuple[int, int, str, str]:
    safe_scale = max(0.5, min(2.2, float(title_scale or 1.0)))
    font_px = max(16, round((width / 20.0) * safe_scale))
    box_pad = max(6, round(12 * safe_scale))
    if title_x_pct is not None:
        xp = max(3.0, min(97.0, float(title_x_pct))) / 100.0
        tx = f"'max({box_pad},min(w-tw-{box_pad},w*{xp:.4f}-tw/2))'"
    else:
        tx = "(w-tw)/2"
    if title_y_pct is not None:
        yp = max(3.0, min(95.0, float(title_y_pct))) / 100.0
        ty = f"'max({box_pad},min(h-th-{box_pad},h*{yp:.4f}-th/2))'"
    else:
        ty = "h*0.07"
    return font_px, box_pad, tx, ty


def _compact_speech_source(
    source: Path,
    trim_start: float,
    trim_end: float,
    transcript: dict,
    original_start: float,
    work_dir: Path,
    clip_number: int,
    min_gap: float = 0.42,
    pad: float = 0.10,
) -> tuple[Path, dict, float] | None:
    """Remove >=0.42s dead-air silences using word timings and return (compacted_mp4, remapped_transcript, new_dur)."""
    clip_dur = max(0.0, trim_end - trim_start)
    if clip_dur < 3.0:
        return None
    abs_s = original_start + trim_start
    abs_e = original_start + trim_end
    raw_words = []
    for item in transcript.get("words", []):
        try:
            wa, wb = float(item["start"]), float(item["end"])
            txt = str(item["word"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if txt and wb > abs_s and wa < abs_e and wb > wa:
            raw_words.append((max(abs_s, wa) - abs_s, min(abs_e, wb) - abs_s, txt))
    raw_words.sort(key=lambda w: w[0])
    if len(raw_words) < 3:
        return None

    speech_spans: list[list[float]] = []
    for wa, wb, _ in raw_words:
        sa = max(0.0, wa - pad)
        sb = min(clip_dur, wb + pad)
        if not speech_spans or sa - speech_spans[-1][1] > min_gap:
            speech_spans.append([sa, sb])
        else:
            speech_spans[-1][1] = max(speech_spans[-1][1], sb)

    kept_total = sum(s[1] - s[0] for s in speech_spans)
    saved = clip_dur - kept_total
    if len(speech_spans) < 2 or saved < 0.75 or kept_total < max(1.5, clip_dur * 0.40):
        return None

    # Cap segments to avoid oversized FFmpeg filtergraphs on long clips
    while len(speech_spans) > 20:
        best_i = min(range(len(speech_spans) - 1), key=lambda i: speech_spans[i + 1][0] - speech_spans[i][1])
        speech_spans[best_i][1] = speech_spans[best_i + 1][1]
        speech_spans.pop(best_i + 1)

    has_audio = "audio" in probe(source).get("streams", [])
    fc_parts = []
    concat_inputs = []
    for idx, (ka, kb) in enumerate(speech_spans):
        t0, t1 = trim_start + ka, trim_start + kb
        fc_parts.append(f"[0:v]trim=start={t0:.3f}:end={t1:.3f},setpts=PTS-STARTPTS[cv{idx}]")
        concat_inputs.append(f"[cv{idx}]")
        if has_audio:
            fc_parts.append(f"[0:a]atrim=start={t0:.3f}:end={t1:.3f},asetpts=PTS-STARTPTS[ca{idx}]")
            concat_inputs.append(f"[ca{idx}]")

    a_opt = 1 if has_audio else 0
    fc_parts.append(f"{''.join(concat_inputs)}concat=n={len(speech_spans)}:v=1:a={a_opt}[vout]" + ("[aout]" if has_audio else ""))
    compacted_path = work_dir / f"silcut_{clip_number}_{uuid.uuid4().hex[:10]}.mp4"
    work_dir.mkdir(parents=True, exist_ok=True)
    enc = ["-c:v", "libx264", "-threads", "0", "-preset", "ultrafast", "-crf", "14"]
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", source, "-filter_complex", ";".join(fc_parts), "-map", "[vout]"]
    if has_audio:
        cmd.extend(["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"])
    cmd.extend([*enc, "-pix_fmt", "yuv420p", str(compacted_path)])
    try:
        command(cmd, f"Auto silence cut clip {clip_number}", 150)
        new_dur = probe(compacted_path)["duration"]
    except Exception:
        compacted_path.unlink(missing_ok=True)
        return None

    remapped_words = []
    cursor = 0.0
    for ka, kb in speech_spans:
        span_len = kb - ka
        for wa, wb, txt in raw_words:
            if wb > ka and wa < kb:
                na = cursor + max(0.0, wa - ka)
                nb = cursor + min(span_len, max(0.05, wb - ka))
                if nb > na:
                    remapped_words.append({"start": round(na, 3), "end": round(nb, 3), "word": txt})
        cursor += span_len

    return compacted_path, {"words": remapped_words, "segments": []}, max(0.5, new_dur)


_ULTRA_SILK_VF = "hqdn3d=1.2:0.9:2.0:1.6,unsharp=3:3:0.32:3:3:0.12,eq=contrast=1.08:brightness=0.03:saturation=1.28:gamma=1.04,colorbalance=rs=0.03:gs=0.01:bs=-0.02"
_HD_CLIPX_VF = "hqdn3d=1.0:0.75:1.8:1.4,unsharp=5:5:0.85:3:3:0.40,eq=contrast=1.07:saturation=1.14:brightness=0.015"
_VISUAL_EFFECTS_VF = {
    "lofi": "eq=contrast=0.90:brightness=0.04:saturation=0.76,colorbalance=rs=0.05:bs=-0.05",
    "sad": "eq=contrast=0.96:brightness=-0.04:saturation=0.62,colorbalance=bs=0.07:gs=0.01:rs=-0.03",
    "romantic": "eq=contrast=0.98:brightness=0.03:saturation=1.14,colorbalance=rs=0.06:gs=0.02:bs=-0.03",
    "mono": "hue=s=0",
    "vivid": "eq=contrast=1.15:saturation=1.35",
    "ultra_silk": _ULTRA_SILK_VF,
}
_VOICE_BOOST_AF = "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS,highpass=f=75,acompressor=threshold=0.14:ratio=2.4:makeup=1.65,alimiter=limit=0.95:level=0"


def _resolve_mood_profile(title_text: str = "", transcript_text: str = "") -> dict:
    """Choose visual color grade, caption typography, framing, and animation matching video mood."""
    combined = f"{title_text or ''} {transcript_text or ''}".lower()
    sad_kw = (
        "sad", "heartbreak", "missing", "ek tarfa", "agar tum", "dard", "bewafa",
        "alone", "broken", "judai", "yaad", "cry", "pain", "tute", "tanhai",
        "ashq", "aansu", "emotional", "breakup", "gham", "adhoora",
    )
    rom_kw = (
        "love", "ishq", "pyaar", "pyar", "romantic", "mohabbat", "dream",
        "haqeeqat", "chillout", "lofi", "lo-fi", "night", "mashup", "naina",
        "haseen", "dil", "sanam", "chand", "slowed", "reverb",
    )
    if any(k in combined for k in sad_kw):
        return {
            "mood": "sad",
            "vf": _VISUAL_EFFECTS_VF["sad"],
            "caption_style": "Minimal Style",
            "caption_font": "Fraunces",
            "caption_color": "#FDA4AF",
            "accent_rgb": (253, 164, 175),
            "bar_color": "#FDA4AF",
            "caption_animation": "fade_in",
            "caption_italic": True,
            "rhythm_zoom": False,
            "prefer_blur_fit": True,
            "fade": True,
        }
    if any(k in combined for k in rom_kw):
        return {
            "mood": "romantic",
            "vf": _VISUAL_EFFECTS_VF["romantic"],
            "caption_style": "Creator Style",
            "caption_font": "Poppins",
            "caption_color": "#FDE68A",
            "accent_rgb": (253, 230, 138),
            "bar_color": "#FDE68A",
            "caption_animation": "fade_in",
            "caption_italic": True,
            "rhythm_zoom": False,
            "prefer_blur_fit": True,
            "fade": True,
        }
    return {
        "mood": "hype",
        "vf": _ULTRA_SILK_VF,
        "caption_style": "Viral Shorts",
        "caption_font": "Arial Black",
        "caption_color": "#FACC15",
        "accent_rgb": (250, 204, 21),
        "bar_color": "#FACC15",
        "caption_animation": "pop",
        "caption_italic": True,
        "rhythm_zoom": True,
        "prefer_blur_fit": False,
        "fade": False,
    }


def _blurred_fit_filter_fc(
    in_label: str,
    width: int,
    height: int,
    *,
    post_vf: str = "",
    out_label: str = "base",
    fg_ratio: float = 0.72,
    scale_flags: str = "bicubic",
    cx_expr: str | None = None,
) -> str:
    """Build 9:16 atmospheric blurred background behind sharp center/face-tracked foreground."""
    fg_h = round(height * max(0.45, min(0.92, fg_ratio)) / 2) * 2
    bg_eq = ",eq=brightness=-0.16:saturation=0.95"
    crop_x = f"min(max(0,iw*({cx_expr})-ow/2),iw-ow)" if cx_expr else "(iw-ow)/2"
    fg_chain = (
        f"[{in_label}]split=2[_bg][_fg];"
        f"[_bg]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},gblur=sigma=24{bg_eq}[_bgb];"
        f"[_fg]scale={width}:{fg_h}:force_original_aspect_ratio=increase:flags={scale_flags},crop={width}:{fg_h}:'{crop_x}':(ih-oh)/2,setsar=1[_fgs];"
        f"[_bgb][_fgs]overlay=(W-w)/2:(H-h)/2"
    )
    if post_vf:
        return f"{fg_chain},{post_vf}[{out_label}]"
    return f"{fg_chain}[{out_label}]"


def _rhythm_zoom_filter(width: int, height: int, *, use_lanczos: bool = False) -> str:
    """Return subtle rhythmic push-zoom crop filtergraph fragment safely scaled to target dimensions."""
    pulse_w = round(width * 1.07 / 2) * 2
    pulse_h = round(height * 1.07 / 2) * 2
    s_flag = "lanczos" if use_lanczos else "fast_bilinear"
    return (
        f",scale={pulse_w}:{pulse_h}:flags={s_flag},"
        f"crop=w={width}:h={height}:"
        "x='trunc((in_w-out_w)*0.5*(1+0.42*sin(t*1.5)))':"
        "y='trunc((in_h-out_h)*0.5*(1+0.30*cos(t*1.5)))'"
    )


def _progress_bar_filter(
    width: int,
    height: int,
    duration: float,
    viral_template: str = "none",
    ultra_quality: bool = False,
    bar_color: str | None = None,
) -> str:
    bar_h = max(6, round(height * 0.006))
    bar_y = height - bar_h
    bar_col = bar_color or ("#FACC15" if viral_template == "pro_cinema" or ultra_quality else "#EF4444")
    dur = max(0.5, float(duration or 1.0))
    return (
        f",drawbox=x=0:y={bar_y}:w={width}:h={bar_h}:color=white@0.18:t=fill,"
        f"drawbox=x=0:y={bar_y}:w='max(6,trunc({width}*t/{dur:.3f}))':h={bar_h}:color={bar_col}:t=fill"
    )


def _build_floating_callout_png(
    width: int,
    height: int,
    title: str,
    subtitle: str,
    out_path: Path,
) -> Path:
    """Build sleek Premiere-style frosted callout card with vector bolt icon."""
    from PIL import Image, ImageDraw

    scale_f = width / 720.0
    card_h = max(84, round(106 * scale_f))
    img = Image.new("RGBA", (width, card_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    sans_bold = [r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\arialbd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
    sans_reg = [r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]

    mx = round(84 * scale_f)
    pad_y = round(8 * scale_f)
    draw.rounded_rectangle(
        [mx, pad_y, width - mx, card_h - pad_y],
        radius=round(20 * scale_f),
        fill=(10, 15, 28, 226),
        outline=(250, 204, 21, 210),
        width=max(1, round(2 * scale_f)),
    )
    bx0 = mx + round(16 * scale_f)
    by0 = pad_y + round(14 * scale_f)
    bs = round(54 * scale_f)
    draw.rounded_rectangle([bx0, by0, bx0 + bs, by0 + bs], radius=round(12 * scale_f), fill=(250, 204, 21, 48))
    # Crisp vector lightning bolt
    cx_b, cy_b = bx0 + bs * 0.52, by0 + bs * 0.48
    draw.polygon(
        [
            (cx_b + 5 * scale_f, cy_b - 15 * scale_f),
            (cx_b - 10 * scale_f, cy_b + 3 * scale_f),
            (cx_b + 1 * scale_f, cy_b + 3 * scale_f),
            (cx_b - 5 * scale_f, cy_b + 17 * scale_f),
            (cx_b + 12 * scale_f, cy_b - 2 * scale_f),
            (cx_b + 1 * scale_f, cy_b - 2 * scale_f),
        ],
        fill=(250, 204, 21, 255),
    )
    tx = bx0 + bs + round(14 * scale_f)
    draw.text((tx, by0 + round(2 * scale_f)), title[:36], font=_pick_pil_font(sans_bold, max(16, round(23 * scale_f))), fill=(255, 255, 255, 255))
    draw.text((tx, by0 + round(32 * scale_f)), subtitle[:48], font=_pick_pil_font(sans_reg, max(13, round(17 * scale_f))), fill=(203, 213, 225, 255))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return out_path


def _pick_pil_font(candidates: list[str], size: int):
    from PIL import ImageFont
    for p in candidates:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _pick_contextual_emoji(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("fail", "win", "success", "mindset", "discipline", "people", "trust", "respect", "lesson")):
        return "💯"
    if any(k in low for k in ("money", "paid", "pay", "billion", "million", "dollar", "rich", "salary", "business", "cost")):
        return "💰"
    if any(k in low for k in ("secret", "hidden", "shock", "crazy", "never", "mistake", "bug", "glitch", "wtf")):
        return "🤯"
    if any(k in low for k in ("music", "song", "mashup", "lofi", "remix", "beat")):
        return "🎧"
    if any(k in low for k in ("podcast", "interview", "asked", "question", "truth")):
        return "🎙️"
    return "🔥"


def _draw_inline_emoji(
    img,
    draw,
    emoji_char: str,
    x: float,
    y: float,
    size: int,
) -> None:
    """Render crisp color emoji via system emoji font or custom vector fallback (never □)."""
    from PIL import ImageFont
    emoji_fonts = [
        r"C:\Windows\Fonts\seguiemj.ttf",
        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/noto/NotoColorEmoji.ttf",
    ]
    for fp in emoji_fonts:
        if os.path.isfile(fp):
            try:
                f_em = ImageFont.truetype(fp, size=max(16, size))
                draw.text((x, y), emoji_char, font=f_em, embedded_color=True)
                return
            except Exception:
                try:
                    f_em = ImageFont.truetype(fp, size=109)
                    draw.text((x, y), emoji_char, font=f_em, embedded_color=True)
                    return
                except Exception:
                    continue
    # Vector fallback (clean on headless Linux even without NotoColorEmoji)
    cx, cy = x + size * 0.5, y + size * 0.5
    if emoji_char == "💯":
        f_100 = _pick_pil_font([r"C:\Windows\Fonts\segoeuib.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"], max(14, round(size * 0.58)))
        draw.text((x + size * 0.04, y + size * 0.05), "100", font=f_100, fill=(239, 68, 68, 255))
        draw.line([(x + size * 0.06, y + size * 0.72), (x + size * 0.96, y + size * 0.66)], fill=(239, 68, 68, 255), width=max(2, round(size * 0.09)))
        draw.line([(x + size * 0.08, y + size * 0.86), (x + size * 0.94, y + size * 0.80)], fill=(239, 68, 68, 255), width=max(2, round(size * 0.09)))
    else:
        # Crisp glowing accent flame/bolt badge
        draw.polygon(
            [
                (cx + size * 0.08, y + size * 0.06),
                (cx - size * 0.28, cy + size * 0.06),
                (cx + size * 0.02, cy + size * 0.06),
                (cx - size * 0.12, y + size * 0.94),
                (cx + size * 0.30, cy - size * 0.04),
                (cx + size * 0.02, cy - size * 0.04),
            ],
            fill=(251, 146, 60, 255),
        )


def _build_viral_template_overlay_png(
    width: int,
    height: int,
    template_name: str,
    hook_text: str = "",
    watermark_text: str = "",
    out_path: Path | None = None,
    accent_rgb: tuple[int, int, int] = (250, 204, 21),
) -> Path | None:
    """Build transparent RGBA cinema/tweet overlay PNG sized cleanly to (width x height) for any aspect ratio."""
    if template_name not in ("pro_cinema", "glass_tweet", "viral_hook", "rounded_cinema") or out_path is None:
        return None
    from PIL import Image, ImageDraw

    sans_bold = [
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]
    sans_reg = [
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    ]
    serif_ital = [
        r"C:\Windows\Fonts\georgiai.ttf",
        r"C:\Windows\Fonts\timesbi.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-BoldItalic.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-BoldItalic.ttf",
        *sans_bold,
    ]
    clean_hook = " ".join((hook_text or "").split())[:72]
    has_indic_hook = any("\u0900" <= ch <= "\u0d7f" for ch in clean_hook)
    if has_indic_hook:
        indic_chain = [
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
            r"C:\Windows\Fonts\NirmalaB.ttf",
            r"C:\Windows\Fonts\mangalb.ttf",
            *sans_bold,
        ]
        sans_bold = indic_chain
        serif_ital = indic_chain

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    scale_f = width / 720.0
    clean_handle = " ".join((watermark_text or "@ClipRaag.AI").split())[:32]
    if not clean_handle.startswith("@"):
        clean_handle = f"@{clean_handle}"

    if template_name == "rounded_cinema":
        # 7OFk-OdkAWo (9.7M views): Pure black 9:16 outer frame with centered rounded-corner portrait window + wide-tracked green/white watermark
        from PIL import ImageChops
        card_w = round(width * 0.92 / 2) * 2
        card_h = round(height * 0.70 / 2) * 2
        x0 = (width - card_w) // 2
        y0 = round(height * 0.145)
        rad = round(38 * scale_f)
        img = Image.new("RGBA", (width, height), (0, 0, 0, 255))
        hole = Image.new("L", (width, height), 255)
        hdraw = ImageDraw.Draw(hole)
        hdraw.rounded_rectangle([x0, y0, x0 + card_w, y0 + card_h], radius=rad, fill=0)
        img.putalpha(hole)
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([x0, y0, x0 + card_w, y0 + card_h], radius=rad, outline=(255, 255, 255, 24), width=max(1, round(2 * scale_f)))

        # Wide-tracked bottom watermark inside rounded window (first & last token in emerald green, center in white)
        raw_wm = re.sub(r"[^A-Za-z0-9]", "", clean_handle.lstrip("@")).upper() or "CLIPRAAG"
        spaced = " ".join(list(raw_wm[:16]))
        f_wm = _pick_pil_font(sans_bold, max(12, round(15 * scale_f)))
        wm_w = draw.textlength(spaced, font=f_wm)
        wx = (width - wm_w) / 2
        wy = y0 + card_h - round(34 * scale_f)
        chars = spaced.split(" ")
        cur_x = wx
        adv_space = draw.textlength(" ", font=f_wm)
        for ci, ch in enumerate(chars):
            col = (74, 222, 128, 240) if (ci == 0 or ci >= len(chars) - 3) else (248, 250, 252, 235)
            draw.text((cur_x + 1, wy + 1), ch, font=f_wm, fill=(0, 0, 0, 210))
            draw.text((cur_x, wy), ch, font=f_wm, fill=col)
            cur_x += draw.textlength(ch, font=f_wm) + adv_space
    elif template_name == "viral_hook":
        # Clean black letterbox framing + 2-line white/yellow bold display hook directly above center video + subtle bottom watermark
        from textwrap import wrap
        top_band_end = round(height * 0.30)
        bot_band_start = round(height * 0.70)
        draw.rectangle([0, 0, width, top_band_end], fill=(0, 0, 0, 255))
        draw.rectangle([0, bot_band_start, width, height], fill=(0, 0, 0, 255))
        if clean_hook:
            em_match = re.search(r"([\U0001F300-\U0001FAFF\u2600-\u27BF]+)\s*$", clean_hook)
            hook_emoji = em_match.group(1)[:2] if em_match else _pick_contextual_emoji(clean_hook)
            hook_body = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]+", "", clean_hook).strip() or clean_hook

            f_hook = _pick_pil_font(sans_bold, max(22, round(38 * scale_f)))
            hook_lines = wrap(hook_body, width=30)[:2]
            while hook_lines and max(draw.textlength(ln, font=f_hook) for ln in hook_lines) > width * 0.88:
                cur_sz = getattr(f_hook, "size", 36)
                if cur_sz <= 20:
                    break
                f_hook = _pick_pil_font(sans_bold, cur_sz - 3)
            # If 2 lines still truncated a 3rd line, wrap wider so punch word isn't dropped
            if len(wrap(hook_body, width=30)) > 2:
                hook_lines = wrap(hook_body, width=36)[:2]
                while hook_lines and max(draw.textlength(ln, font=f_hook) for ln in hook_lines) > width * 0.88:
                    cur_sz = getattr(f_hook, "size", 32)
                    if cur_sz <= 18:
                        break
                    f_hook = _pick_pil_font(sans_bold, cur_sz - 3)
            line_h = round(46 * scale_f)
            em_sz = round(getattr(f_hook, "size", 34) * 1.05)
            start_y = top_band_end - round(22 * scale_f) - len(hook_lines) * line_h
            for li, line in enumerate(hook_lines):
                is_last = li == len(hook_lines) - 1
                w_ln = draw.textlength(line, font=f_hook)
                total_w = w_ln + (em_sz * 1.15 if is_last else 0)
                tx = (width - total_w) / 2
                ty = start_y + li * line_h
                col = (250, 204, 21, 255) if (is_last and len(hook_lines) > 1) else (255, 255, 255, 255)
                draw.text((tx, ty), line, font=f_hook, fill=col)
                if is_last and hook_emoji:
                    _draw_inline_emoji(img, draw, hook_emoji, tx + w_ln + round(8 * scale_f), ty - round(2 * scale_f), em_sz)
        f_wm = _pick_pil_font(sans_bold, max(14, round(20 * scale_f)))
        wm_up = clean_handle.upper()
        w_wm = draw.textlength(wm_up, font=f_wm)
        draw.text(((width - w_wm) / 2, bot_band_start - round(34 * scale_f)), wm_up, font=f_wm, fill=(250, 204, 21, 210))
    elif template_name == "pro_cinema":
        top_h = round(height * 0.25)
        bot_start = round(height * 0.72)
        for y in range(top_h):
            alpha = int(218 * ((1.0 - y / max(1, top_h)) ** 1.3))
            draw.line([(0, y), (width, y)], fill=(5, 7, 14, alpha))
        for y in range(bot_start, height):
            alpha = int(224 * (((y - bot_start) / max(1, height - bot_start)) ** 1.25))
            draw.line([(0, y), (width, y)], fill=(5, 7, 14, alpha))

        if clean_hook:
            f_main = _pick_pil_font(sans_bold, max(22, round(40 * scale_f)))
            f_serif = _pick_pil_font(serif_ital, max(24, round(46 * scale_f)))
            words = clean_hook.split()
            split_idx = max(1, len(words) - (2 if len(words) >= 4 else 1))
            lead = " ".join(words[:split_idx])
            tail = " ".join(words[split_idx:])
            y_pos = round(height * 0.048)
            w_lead = draw.textlength(lead, font=f_main)
            if w_lead > width * 0.88:
                f_main = _pick_pil_font(sans_bold, max(18, round(32 * scale_f)))
                w_lead = draw.textlength(lead, font=f_main)
            draw.text(((width - w_lead) / 2, y_pos), lead, font=f_main, fill=(248, 250, 252, 255))

            if tail:
                w_tail = draw.textlength(tail, font=f_serif)
                tx = (width - w_tail) / 2
                ty = y_pos + round(46 * scale_f)
                pad_x = round(10 * scale_f)
                draw.rounded_rectangle(
                    [tx - pad_x, ty, tx + w_tail + pad_x, ty + round(54 * scale_f)],
                    radius=round(10 * scale_f),
                    fill=(*accent_rgb, 50),
                )
                draw.line(
                    [(tx, ty + round(52 * scale_f)), (tx + w_tail, ty + round(50 * scale_f))],
                    fill=(*accent_rgb, 240),
                    width=max(3, round(4 * scale_f)),
                )
                draw.text((tx, ty), tail, font=f_serif, fill=(*accent_rgb, 255))
    else:
        # glass_tweet frosted X/Twitter style header card safely tucked at top
        mx = round(width * 0.045)
        my = round(height * 0.025)
        card_h = round(max(130, height * (0.155 if clean_hook else 0.085)))
        rad = round(22 * scale_f)
        draw.rounded_rectangle(
            [mx, my, width - mx, my + card_h],
            radius=rad,
            fill=(10, 14, 24, 232),
            outline=(255, 255, 255, 58),
            width=max(1, round(2 * scale_f)),
        )
        av_s = round(44 * scale_f)
        av_x = mx + round(18 * scale_f)
        av_y = my + round(16 * scale_f)
        draw.ellipse([av_x, av_y, av_x + av_s, av_y + av_s], fill=(16, 185, 129, 255))
        draw.text((av_x + round(10 * scale_f), av_y + round(10 * scale_f)), "CR", font=_pick_pil_font(sans_bold, max(12, round(18 * scale_f))), fill=(5, 10, 18, 255))

        f_nm = _pick_pil_font(sans_bold, max(14, round(20 * scale_f)))
        f_hd = _pick_pil_font(sans_reg, max(12, round(15 * scale_f)))
        tx0 = av_x + av_s + round(12 * scale_f)
        brand_label = clean_handle.lstrip("@").title()[:18] or "ClipRaag Viral"
        draw.text((tx0, av_y + round(2 * scale_f)), brand_label, font=f_nm, fill=(248, 250, 252, 255))
        tick_x = round(tx0 + draw.textlength(brand_label, font=f_nm) + 8 * scale_f)
        tick_s = round(18 * scale_f)
        draw.ellipse([tick_x, av_y + round(4 * scale_f), tick_x + tick_s, av_y + round(4 * scale_f) + tick_s], fill=(29, 155, 240, 255))
        draw.text((tx0, av_y + round(25 * scale_f)), clean_handle, font=f_hd, fill=(148, 163, 184, 255))

        if clean_hook:
            from textwrap import wrap
            f_hk = _pick_pil_font(sans_bold, max(16, round(25 * scale_f)))
            lines = wrap(clean_hook, width=32)[:2]
            hy = av_y + av_s + round(14 * scale_f)
            for li, line in enumerate(lines):
                draw.text((av_x, hy + li * round(30 * scale_f)), line, font=f_hk, fill=(250, 204, 21, 255) if li == len(lines) - 1 else (255, 255, 255, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return out_path


class EditRequest(BaseModel):
    background: Literal["black", "white", "blur"] = "black"
    visual_effect: Literal["original", "lofi", "sad", "romantic", "mono", "vivid", "ultra_silk"] = "original"
    viral_template: Literal["none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow"] = "none"
    auto_silence_cut: bool = False
    progress_bar: bool = False
    voice_boost: bool = False
    ultra_quality: bool = False
    caption_pill: bool = False
    rhythm_zoom: bool = False
    floating_callout: bool = False
    mood_auto: bool = False
    title_style: Literal["light", "dark"] = "light"
    top_title: str = Field(default="", max_length=80)
    title_x_pct: float | None = Field(default=None, ge=3.0, le=97.0)
    title_y_pct: float | None = Field(default=None, ge=3.0, le=95.0)
    title_scale: float = Field(default=1.0, ge=0.5, le=2.2)
    zoom: float = Field(default=1.0, ge=0.5, le=3.0)
    offset_x: float = Field(default=0.0, ge=-1.0, le=1.0)
    offset_y: float = Field(default=0.0, ge=-1.0, le=1.0)
    trim_start: float = Field(default=0.0, ge=0.0)
    trim_end: float | None = Field(default=None, gt=0.0)
    aspect: str = "9:16"
    video_fit: str = Field(default="cover", pattern="^(cover|contain|split)$")
    reaction_position: ReactionPosition = "auto"
    reaction_box: list[float] | None = Field(default=None, min_length=4, max_length=4)
    game_box: list[float] | None = Field(default=None, min_length=4, max_length=4)
    split_ratio: float = Field(default=0.50, ge=0.25, le=0.70)
    caption_position: Literal["bottom", "top", "middle"] = "bottom"
    caption_size: Literal["small", "medium", "large", "xlarge"] = "medium"
    caption_color: str | None = Field(default=None, max_length=16)
    caption_font: str | None = Field(default=None, max_length=40)
    caption_uppercase: bool | None = None
    caption_y_pct: float | None = Field(default=None, ge=8.0, le=92.0)
    caption_scale: float | None = Field(default=None, ge=0.6, le=1.8)
    caption_offset_sec: float = Field(default=0.0, ge=-1.5, le=1.5)
    commentary_audio: str = Field(default="", max_length=11_184_812)
    commentary_format: Literal["mp3", "wav", "mov"] = "wav"
    fast_export: bool = False
    original_source: bool = False
    logo_data_url: str | None = Field(default=None, max_length=1_500_000)
    logo_position: LogoPosition = "top-right"
    logo_x_pct: float | None = Field(default=None, ge=3.0, le=97.0)
    logo_y_pct: float | None = Field(default=None, ge=3.0, le=95.0)
    logo_scale: float = Field(default=1.0, ge=0.4, le=2.2)
    logo_opacity: float = Field(default=1.0, ge=0.1, le=1.0)
    logo_blend: LogoBlendMode = "normal"
    remove_logo: bool = False


@app.post("/api/jobs/{job_id}/clips/{clip_number}/edit")
def edit_clip(
    job_id: str,
    clip_number: int,
    request: EditRequest,
    user: dict = Depends(current_user)
):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid job or clip ID")

    with _plan_connection() as db:
        owner = db.execute(
            "SELECT user_id FROM clip_usage WHERE job_id = ?",
            (job_id,)
        ).fetchone()

    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Clip not found")

    job_dir = JOBS / job_id
    edited_dir = job_dir / "edited"
    edited_dir.mkdir(parents=True, exist_ok=True)

    sizes = {"9:16": (1080, 1920), "1:1": (1080, 1080), "16:9": (1920, 1080)}
    play_res_map = {"9:16": (720, 1280), "1:1": (720, 720), "16:9": (1280, 720)}
    if request.aspect not in sizes:
        raise HTTPException(400, "Unsupported aspect ratio")
    width, height = sizes[request.aspect]
    if request.fast_export:
        width = ((width * 2 // 3) // 2) * 2
        height = ((height * 2 // 3) // 2) * 2

    source, captions, end = _original_clip_and_captions(
        job_dir, clip_number, request.trim_start, request.trim_end,
        caption_position=request.caption_position,
        include_hook_title=False,
        regenerate_captions=not request.fast_export,
        caption_size=request.caption_size,
        caption_color=request.caption_color,
        caption_uppercase=request.caption_uppercase,
        play_res=play_res_map[request.aspect],
        split_layout=(request.video_fit == "split"),
        caption_font_override=request.caption_font,
        split_ratio=request.split_ratio,
        caption_y_pct=request.caption_y_pct,
        caption_scale=request.caption_scale,
        caption_offset_sec=request.caption_offset_sec,
        original_source=request.original_source,
        caption_pill=request.caption_pill,
        auto_silence_cut=request.auto_silence_cut,
    )
    is_compacted = source.name.startswith("silcut_")
    trim_seek = 0.0 if is_compacted else request.trim_start
    render_duration = max(0.5, end - request.trim_start)

    look = _VISUAL_EFFECTS_VF.get(request.visual_effect)
    if request.viral_template in ("clipx_hd", "viral_hook") and not look:
        look = _HD_CLIPX_VF
    use_ultra = bool(request.ultra_quality or request.visual_effect == "ultra_silk" or request.viral_template in ("clipx_hd", "viral_hook")) and not request.fast_export
    use_voice_boost = bool(request.voice_boost or request.ultra_quality or request.visual_effect == "ultra_silk" or request.viral_template in ("clipx_hd", "viral_hook"))
    show_progress = False if request.viral_template in ("clipx_hd", "viral_hook") else bool(request.progress_bar or request.viral_template != "none")
    # Scale to cover the canvas, then crop at the requested normalized position.
    zoom = request.zoom
    x = max(-1.0, min(1.0, request.offset_x))
    y = max(-1.0, min(1.0, request.offset_y))
    use_split_fc = request.video_fit == "split"
    if use_split_fc:
        custom_box = _sanitize_reaction_box(request.reaction_box)
        custom_game_box = _sanitize_reaction_box(request.game_box)
        cam_box = None
        cx, cy, has_face = 0.5, 0.5, False
        if custom_box is None and request.reaction_position in ("auto", "custom"):
            try:
                cam_box = detect_webcam_box(str(source), request.trim_start, end, samples=3)
            except Exception:
                cam_box = None
            if cam_box is None:
                try:
                    cx, cy, has_face = detect_clip_face_center(str(source), request.trim_start, end, samples=2)
                except Exception:
                    cx, cy, has_face = 0.5, 0.5, False
        pre_f = ["setpts=PTS-STARTPTS"]
        if request.fast_export:
            pre_f.append("fps=30")
        post_f = []
        if look:
            post_f.append(look)
        post_f.extend(["setsar=1", "format=yuv420p"])
        filters = _build_split_reaction_graph(
            width, height, request.reaction_position, cx, cy, has_face,
            cam_box=cam_box,
            custom_box=custom_box,
            game_box=custom_game_box,
            split_ratio=request.split_ratio,
            pre_filters=pre_f,
            post_filters=post_f,
            bot_zoom=zoom,
            bot_offset_x=x,
            bot_offset_y=y,
            out_label="vout",
        )
    else:
        if request.video_fit == "contain" or zoom < 1.0:
            # Keep the entire source visible at 1x; pad unused canvas space.
            # Zoom below 1x shows a smaller full frame with black padding.
            foreground = (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=fast_bilinear,"
                f"scale=trunc(iw*{zoom:.4f}/2)*2:trunc(ih*{zoom:.4f}/2)*2:flags=fast_bilinear,"
                f"crop=w='min(iw,{width})':h='min(ih,{height})':"
                f"x='(in_w-out_w)*(0.5+({x:.4f})*0.5)':"
                f"y='(in_h-out_h)*(0.5+({y:.4f})*0.5)',setsar=1"
            )
            px, py = 0.5 + x * 0.5, 0.5 + y * 0.5
            if request.background == "blur":
                filters = (
                    "split[back][front];"
                    f"[back]scale={width // 4}:{height // 4}:force_original_aspect_ratio=increase:flags=fast_bilinear,"
                    f"crop={width // 4}:{height // 4},boxblur=4:2,"
                    f"scale={width}:{height}:flags=fast_bilinear,setsar=1[blurred];"
                    f"[front]{foreground}[sharp];"
                    f"[blurred][sharp]overlay=(W-w)*{px:.6f}:(H-h)*{py:.6f},format=yuv420p"
                )
            else:
                filters = (
                    f"{foreground},pad={width}:{height}:(ow-iw)*{px:.6f}:(oh-ih)*{py:.6f}:"
                    f"{request.background},format=yuv420p"
                )
        else:
            # Crop BEFORE scaling when zoom >= 1.0 so FFmpeg scales far fewer pixels
            ar_num, ar_den = (int(v) for v in request.aspect.split(":"))
            scale_flag = "lanczos" if use_ultra else ("fast_bilinear" if request.fast_export else "bicubic")
            filters = (
                f"crop=w='max(2,trunc(if(gt(iw/ih,{ar_num}/{ar_den}),ih*{ar_num}/{ar_den},iw)/{zoom:.4f}/2)*2)':"
                f"h='max(2,trunc(if(gt(iw/ih,{ar_num}/{ar_den}),ih,iw*{ar_den}/{ar_num})/{zoom:.4f}/2)*2)':"
                f"x='(iw-ow)*(0.5+({x:.4f})*0.5)':"
                f"y='(ih-oh)*(0.5+({y:.4f})*0.5)',"
                f"scale={width}:{height}:flags={scale_flag},"
                "setsar=1,format=yuv420p"
            )
        if request.fast_export:
            filters = f"fps=30,{filters}"
        if look:
            filters = f"{filters},{look}"
        filters = f"setpts=PTS-STARTPTS,{filters}"
    edit_id = uuid.uuid4().hex[:12]
    target = edited_dir / f"clip_{clip_number}_{edit_id}.mp4"
    title_file = edited_dir / f"title_{edit_id}.txt"
    commentary_file = edited_dir / f"commentary_{edit_id}.audio"
    template_overlay_file = edited_dir / f"tpl_{edit_id}.png"
    callout_overlay_file = edited_dir / f"callout_{edit_id}.png"
    template_png: Path | None = None
    callout_png: Path | None = None
    try:
        title = " ".join(request.top_title.split())
        if request.viral_template in ("pro_cinema", "glass_tweet", "viral_hook", "rounded_cinema"):
            template_png = _build_viral_template_overlay_png(
                width, height, request.viral_template, hook_text=title, out_path=template_overlay_file,
            )
        if request.floating_callout and render_duration >= 2.4:
            co_title = "0.3s Silence Removed" if is_compacted else "Pro Retention Engine"
            co_sub = "Zero dead-air keeps watch time above 90%" if is_compacted else "Pacing & framing optimized for full watch"
            callout_png = _build_floating_callout_png(width, height, co_title, co_sub, callout_overlay_file)

        post_overlay = ""
        if request.rhythm_zoom:
            post_overlay += _rhythm_zoom_filter(width, height)
        if captions is not None and template_png is None and callout_png is None:
            post_overlay += _caption_filter(captions)
        if title and template_png is None:
            from textwrap import fill
            title_file.write_text(fill(title, width=28), encoding="utf-8")
            title_path = ffmpeg_filter_path(title_file)
            font_color, box_color = ("black", "white@0.95") if request.title_style == "light" else ("white", "black@0.72")
            font_path = _default_drawtext_font()
            font_opt = f"fontfile='{font_path}':" if font_path else ""
            font_px, box_pad, tx_expr, ty_expr = _resolve_top_title_drawtext_params(
                width, request.title_x_pct, request.title_y_pct, request.title_scale,
            )
            post_overlay += (
                f",drawtext={font_opt}textfile='{title_path}':expansion=none:fontcolor={font_color}:"
                f"fontsize={font_px}:x={tx_expr}:y={ty_expr}:box=1:boxcolor={box_color}:boxborderw={box_pad}"
            )
        if use_split_fc:
            if post_overlay:
                filters = filters[:-len("[vout]")] + post_overlay + "[vout]"
        else:
            filters += post_overlay
        fast_encoder = get_fast_video_encoder(
            quality="compact" if request.fast_export else ("high" if use_ultra else "standard")
        )
        commentary_input = []
        audio_graph = ""
        voice_filter = _VOICE_BOOST_AF if use_voice_boost else "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS"
        audio_mapping = ["-map", "0:a:0?", "-af", voice_filter]
        if request.commentary_audio:
            try:
                commentary = base64.b64decode(request.commentary_audio, validate=True)
                if not 0 < len(commentary) <= 8 * 1024 * 1024:
                    raise ValueError("Invalid commentary size")
            except ValueError as exc:
                raise HTTPException(400, "Choose a valid commentary file up to 8 MB") from exc
            commentary_file.write_bytes(commentary)
            commentary_input = ["-protocol_whitelist", "file", "-f", request.commentary_format, "-i", commentary_file]
            if "audio" in probe(source)["streams"]:
                audio_graph = "[0:a:0]aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS,volume=0.2[bed];[bed][1:a:0]amix=inputs=2:normalize=0,alimiter=limit=0.95:level=0,apad[voice]"
                audio_mapping = ["-map", "[voice]"]
            else:
                audio_mapping = ["-map", "1:a:0", "-af", "apad"]
        logo_file = _resolve_job_logo_for_edit(job_dir, request.logo_data_url, request.remove_logo)
        extra_inputs = [*commentary_input]
        next_idx = 2 if commentary_input else 1

        if template_png is not None or callout_png is not None:
            cur_lbl = "tpl_base"
            base_fc = (filters[:-len("[vout]")] + f"[{cur_lbl}]") if use_split_fc else f"[0:v:0]{filters}[{cur_lbl}]"
            chain_parts = [base_fc]
            if template_png is not None:
                tpl_idx = next_idx
                extra_inputs.extend(["-i", template_png])
                next_idx += 1
                chain_parts.append(
                    f"[{tpl_idx}:v:0]scale={width}:{height},format=rgba[tpl_ov];"
                    f"[{cur_lbl}][tpl_ov]overlay=0:0:format=auto[after_tpl]"
                )
                cur_lbl = "after_tpl"
            if callout_png is not None:
                co_idx = next_idx
                extra_inputs.extend(["-i", callout_png])
                next_idx += 1
                co_start = min(1.1, render_duration * 0.22)
                co_end = min(co_start + 1.8, render_duration * 0.78)
                co_y = round(height * 0.62)
                chain_parts.append(
                    f"[{co_idx}:v:0]format=rgba[co_ov];"
                    f"[{cur_lbl}][co_ov]overlay=0:{co_y}:enable='between(t,{co_start:.2f},{co_end:.2f})':format=auto[after_co]"
                )
                cur_lbl = "after_co"
            cap_after_ov = _caption_filter(captions).lstrip(",") if captions is not None else ""
            if cap_after_ov:
                chain_parts.append(f"[{cur_lbl}]{cap_after_ov}[vout]")
            else:
                chain_parts[-1] = chain_parts[-1][:-len(f"[{cur_lbl}]")] + "[vout]"
            filters = ";".join(chain_parts)
            use_split_fc = True

        if show_progress:
            prog_expr = _progress_bar_filter(width, height, render_duration, request.viral_template, use_ultra)
            if use_split_fc:
                filters = filters[:-len("[vout]")] + prog_expr + "[vout]"
            else:
                filters += prog_expr

        if logo_file is not None:
            logo_idx = next_idx
            extra_inputs.extend(["-i", logo_file])
            next_idx += 1
            ox, oy, logo_w = _resolve_logo_overlay_params(
                request.logo_position,
                request.logo_x_pct,
                request.logo_y_pct,
                request.logo_scale,
                width,
            )
            if use_split_fc:
                base_fc = filters[:-len("[vout]")] + "[base]"
            else:
                base_fc = f"[0:v:0]{filters}[base]"
            logo_graph = _build_logo_overlay_filter(
                "base", logo_idx, ox, oy, logo_w, width, height,
                request.logo_opacity, request.logo_blend, out_label="vout",
            )
            filters = f"{base_fc};{logo_graph}"
            use_split_fc = True
        if use_split_fc:
            fc = f"{filters};{audio_graph}" if audio_graph else filters
            filter_args = ["-filter_complex", fc, "-map", "[vout]"]
        else:
            filter_args = (["-filter_complex", audio_graph] if audio_graph else []) + ["-map", "0:v:0", "-vf", filters]
        command(["ffmpeg", "-hide_banner", "-nostdin", "-y",
                 "-threads", "0", "-ss", str(trim_seek), "-i", source,
                 *extra_inputs, "-t", str(render_duration), *filter_args, *audio_mapping,
                 *fast_encoder,
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", target],
                "Export edited clip", 300)
        probe(target)
    except (RuntimeError, OSError, ValueError) as exc:
        target.unlink(missing_ok=True)
        raise HTTPException(500, str(exc)) from exc
    finally:
        title_file.unlink(missing_ok=True)
        commentary_file.unlink(missing_ok=True)
        template_overlay_file.unlink(missing_ok=True)
        callout_overlay_file.unlink(missing_ok=True)
        if is_compacted:
            source.unlink(missing_ok=True)
        if captions is not None:
            captions.unlink(missing_ok=True)
    return {"status": "success", "download_url": f"/api/jobs/{job_id}/edited/{target.name}"}


@app.get("/api/jobs/{job_id}/edited/{filename}")
def download_edited_clip(job_id: str, filename: str, user: dict = Depends(current_user)):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")
    if not re.fullmatch(r"clip_[1-9][0-9]?_[a-f0-9]{12}\.mp4", filename):
        raise HTTPException(400, "Invalid file name")
    with _plan_connection() as db:
        owner = db.execute(
            "SELECT user_id FROM clip_usage WHERE job_id = ?",
            (job_id,)
        ).fetchone()

    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Edited clip not found")
    path = JOBS / job_id / "edited" / filename
    if not path.is_file():
        raise HTTPException(404, "Edited clip not found")
    return FileResponse(path, media_type="video/mp4", filename=filename)

@app.post("/api/jobs/{job_id}/clips/{clip_number}/auto-edit")
def auto_edit_clip(job_id: str, clip_number: int, user: dict = Depends(current_user)):
    with _plan_connection() as db:
        owner = db.execute(
            "SELECT user_id FROM clip_usage WHERE job_id = ?",
            (job_id,)
        ).fetchone()

    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Clip not found")
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")

    if not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid clip number")

    clip = (
        JOBS / job_id / "clips_with_captions"
        / f"clip_{clip_number}_captioned.mp4"
    )

    if not clip.is_file():
        raise HTTPException(404, "Clip not found")

    try:
        settings = auto_frame(str(clip))
    except Exception as exc:
        log.exception("Auto Edit failed")
        raise HTTPException(500, "Auto Edit failed") from exc

    return {"status": "success", "settings": settings}


@app.post("/api/jobs/{job_id}/clips/{clip_number}/magic-edit")
def magic_edit_clip(job_id: str, clip_number: int, user: dict = Depends(current_user)):
    """Render a one-click cinematic pass in 1080p Full HD. Does not consume generation credits."""
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid job or clip ID")
    job_dir = JOBS / job_id
    with _plan_connection() as db:
        owner = db.execute(
            "SELECT user_id FROM clip_usage WHERE job_id = ?",
            (job_id,)
        ).fetchone()

    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Clip not found")
    edited_dir = job_dir / "edited"
    edited_dir.mkdir(parents=True, exist_ok=True)
    source, captions, _ = _original_clip_and_captions(job_dir, clip_number)
    # The original source remains untouched; each magic render gets its own filename.
    edited_dir = job_dir / "edited"
    edited_dir.mkdir(parents=True, exist_ok=True)
    target = edited_dir / f"clip_{clip_number}_{uuid.uuid4().hex[:12]}.mp4"
    try:
        log.warning("Magic Edit started for job %s clip %s", job_id, clip_number)
        probe(source)
        # Keep motion deliberately subtle so burned-in captions remain readable.
        # Crop expressions are evaluated per frame; n is the current frame index.
        # 1.06x enlargement provides a small safe travel area for gentle panning in 1080p Full HD.
        vf = (
            "scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=bicubic,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
            "scale=trunc(iw*1.06/2)*2:trunc(ih*1.06/2)*2,"
            "crop=w=trunc(iw/1.06/2)*2:h=trunc(ih/1.06/2)*2:"
            "x='(in_w-out_w)*(0.5+0.20*sin(n/65))':"
            "y='(in_h-out_h)*(0.5+0.12*sin(n/90))',"
            "scale=1080:1920:flags=bicubic,"
            "eq=contrast=1.045:saturation=1.08:brightness=0.005,"
            "format=yuv420p"
        )
        vf += _caption_filter(captions)
        fast_encoder = get_fast_video_encoder(quality="standard")
        command([
            "ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", source,
            "-map", "0:v:0", "-map", "0:a?", "-vf", vf,
            "-af", "acompressor=threshold=0.125:ratio=2:makeup=1.25,alimiter=limit=0.95:level=0",
            *fast_encoder,
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", target,
        ], "One-click cinematic render", 180)
        probe(target)
        log.warning("Magic Edit completed for job %s clip %s", job_id, clip_number)
    except (RuntimeError, OSError, ValueError) as exc:
        target.unlink(missing_ok=True)
        log.exception("Magic Edit failed for job %s clip %s", job_id, clip_number)
        raise HTTPException(500, "Magic Edit export failed; check backend logs") from exc
    finally:
        if captions is not None:
            captions.unlink(missing_ok=True)
    return {
        "status": "success",
        "download_url": f"/api/jobs/{job_id}/edited/{target.name}",
        "effects": ["gentle pan", "subtle zoom", "color enhancement", "audio leveling", "1080p HD"],
    }


def _build_before_after_overlay_png(width: int, height: int, out_path: Path) -> Path:
    """Build crisp BEFORE (Raw) vs AFTER (ClipRaag AI Pro) 9:16 split overlay badge PNG."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    scale_f = width / 720.0
    sans_bold = [
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    f_badge = _pick_pil_font(sans_bold, max(16, round(24 * scale_f)))

    # Top BEFORE badge
    pad_x = round(24 * scale_f)
    pad_y = round(28 * scale_f)
    draw.rounded_rectangle(
        [pad_x, pad_y, pad_x + round(235 * scale_f), pad_y + round(44 * scale_f)],
        radius=round(12 * scale_f),
        fill=(220, 38, 38, 232),
        outline=(255, 255, 255, 160),
        width=max(1, round(2 * scale_f)),
    )
    draw.text((pad_x + round(14 * scale_f), pad_y + round(9 * scale_f)), "BEFORE · RAW", font=f_badge, fill=(255, 255, 255, 255))

    # Glowing center divider
    mid_y = height // 2
    div_h = max(4, round(6 * scale_f))
    draw.rectangle([0, mid_y - div_h // 2, width, mid_y + div_h // 2], fill=(16, 185, 129, 255))

    # Bottom AFTER badge right below center seam
    after_y = mid_y + round(18 * scale_f)
    draw.rounded_rectangle(
        [pad_x, after_y, pad_x + round(310 * scale_f), after_y + round(44 * scale_f)],
        radius=round(12 * scale_f),
        fill=(16, 185, 129, 240),
        outline=(250, 204, 21, 210),
        width=max(1, round(2 * scale_f)),
    )
    draw.text((pad_x + round(14 * scale_f), after_y + round(9 * scale_f)), "AFTER · CLIPRAAG AI", font=f_badge, fill=(5, 16, 20, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return out_path


@app.post("/api/jobs/{job_id}/clips/{clip_number}/before-after")
def before_after_promo_clip(job_id: str, clip_number: int, user: dict = Depends(current_user)):
    """Render a 1080x1920 Before vs After comparison Promo Reel (Top: Raw 16:9, Bottom: Ultra Silk + Pill Captions)."""
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid job or clip ID")
    job_dir = JOBS / job_id
    with _plan_connection() as db:
        owner = db.execute("SELECT user_id FROM clip_usage WHERE job_id = ?", (job_id,)).fetchone()
    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Clip not found")

    edited_dir = job_dir / "edited"
    edited_dir.mkdir(parents=True, exist_ok=True)
    source, captions, final_end = _original_clip_and_captions(
        job_dir,
        clip_number,
        caption_position="bottom",
        include_hook_title=False,
        regenerate_captions=True,
        caption_size="large",
        play_res=(720, 1280),
        caption_pill=True,
    )
    edit_id = uuid.uuid4().hex[:12]
    target = edited_dir / f"clip_{clip_number}_{edit_id}.mp4"
    badge_png = edited_dir / f"ba_{edit_id}.png"
    try:
        width, height = 1080, 1920
        half_h = height // 2
        dur = min(20.0, max(1.0, float(final_end)))
        _build_before_after_overlay_png(width, height, badge_png)
        cap_filter = _caption_filter(captions) if captions is not None else ""
        prog_filter = _progress_bar_filter(width, height, dur, "pro_cinema", True)
        fc = (
            f"[0:v:0]split=2[raw_in][pro_in];"
            f"[raw_in]scale={width}:{half_h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=fast_bilinear,"
            f"pad={width}:{half_h}:(ow-iw)/2:(oh-ih)/2:black[top_raw];"
            f"[pro_in]scale={width}:{half_h}:force_original_aspect_ratio=increase:flags=bicubic,"
            f"crop={width}:{half_h},setsar=1,{_ULTRA_SILK_VF}[bot_pro];"
            f"[top_raw][bot_pro]vstack=inputs=2,setsar=1,format=yuv420p[stacked];"
            f"[1:v:0]scale={width}:{height},format=rgba[badges];"
            f"[stacked][badges]overlay=0:0:format=auto{cap_filter}{prog_filter}[vout]"
        )
        fast_encoder = get_fast_video_encoder(quality="high")
        command(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                "-threads", "0", "-t", f"{dur:.3f}", "-i", source, "-i", badge_png,
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "0:a?",
                "-af", _VOICE_BOOST_AF,
                *fast_encoder,
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", target,
            ],
            f"Render Before/After Promo Reel {clip_number}",
            240,
        )
        probe(target)
    except (RuntimeError, OSError, ValueError) as exc:
        target.unlink(missing_ok=True)
        raise HTTPException(500, f"Before/After promo export failed: {exc}") from exc
    finally:
        badge_png.unlink(missing_ok=True)
        if captions is not None:
            captions.unlink(missing_ok=True)
    return {
        "status": "success",
        "download_url": f"/api/jobs/{job_id}/edited/{target.name}",
        "effects": ["Before / After Split", "Ultra Silk Glow", "Solid Pill Captions", "Voice Boost", "Retention Bar"],
    }


class Upscale4KRequest(BaseModel):
    edited_filename: str | None = Field(default=None, max_length=64)
    viral_mode: bool = False
    reaction_position: ReactionPosition = "auto"
    reaction_box: list[float] | None = Field(default=None, min_length=4, max_length=4)
    game_box: list[float] | None = Field(default=None, min_length=4, max_length=4)
    split_ratio: float = Field(default=0.50, ge=0.25, le=0.70)
    hook_title: str | None = Field(default=None, max_length=65)
    caption_color: str | None = Field(default=None, max_length=16)
    caption_font: str | None = Field(default=None, max_length=40)
    caption_uppercase: bool | None = None
    caption_y_pct: float | None = Field(default=None, ge=8.0, le=92.0)
    caption_scale: float | None = Field(default=None, ge=0.6, le=1.8)
    caption_offset_sec: float = Field(default=0.0, ge=-1.5, le=1.5)
    visual_enhance: bool = True
    logo_data_url: str | None = Field(default=None, max_length=1_500_000)
    logo_position: LogoPosition = "top-right"
    logo_x_pct: float | None = Field(default=None, ge=3.0, le=97.0)
    logo_y_pct: float | None = Field(default=None, ge=3.0, le=95.0)
    logo_scale: float = Field(default=1.0, ge=0.4, le=2.2)
    logo_opacity: float = Field(default=1.0, ge=0.1, le=1.0)
    logo_blend: LogoBlendMode = "normal"
    remove_logo: bool = False


@app.post("/api/jobs/{job_id}/clips/{clip_number}/convert-4k")
def convert_clip_4k(
    job_id: str,
    clip_number: int,
    body: Upscale4KRequest | None = None,
    user: dict = Depends(current_user),
):
    """Convert a rendered/edited clip to crisp 4K UHD, optionally applying Viral Split + Hook Banner + High-Quality Polish."""
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not 1 <= clip_number <= 15:
        raise HTTPException(400, "Invalid job or clip ID")

    with _plan_connection() as db:
        owner = db.execute(
            "SELECT user_id FROM clip_usage WHERE job_id = ?",
            (job_id,),
        ).fetchone()

    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "Clip not found")

    job_dir = JOBS / job_id
    req = body or Upscale4KRequest()
    uhd_dir = job_dir / "uhd_4k"
    uhd_dir.mkdir(parents=True, exist_ok=True)
    target = uhd_dir / f"clip_{clip_number}_4k_{uuid.uuid4().hex[:12]}.mp4"
    encoder_4k = get_fast_video_encoder(quality="4k")

    if req.viral_mode:
        # Render directly from uncropped raw source into 2160x3840 4K UHD Viral Split Layout
        captions = None
        try:
            source, captions, end = _original_clip_and_captions(
                job_dir,
                clip_number,
                0.0,
                None,
                caption_position="middle",
                include_hook_title=True,
                regenerate_captions=True,
                caption_size="large",
                caption_color=req.caption_color or "#FACC15",
                caption_uppercase=True if req.caption_uppercase is None else req.caption_uppercase,
                play_res=(720, 1280),
                split_layout=True,
                hook_title_override=req.hook_title,
                caption_style_override="Viral Shorts",
                caption_font_override=req.caption_font or "Arial Black",
                split_ratio=req.split_ratio,
                caption_y_pct=req.caption_y_pct,
                caption_scale=req.caption_scale,
                caption_offset_sec=req.caption_offset_sec,
            )
            custom_box = _sanitize_reaction_box(req.reaction_box)
            custom_game_box = _sanitize_reaction_box(req.game_box)
            cam_box = None
            cx, cy, has_face = 0.5, 0.5, False
            if custom_box is None and req.reaction_position in ("auto", "custom"):
                try:
                    cam_box = detect_webcam_box(str(source), 0.0, end, samples=4)
                except Exception:
                    cam_box = None
                if cam_box is None:
                    try:
                        cx, cy, has_face = detect_clip_face_center(str(source), 0.0, end, samples=3)
                    except Exception:
                        cx, cy, has_face = 0.5, 0.5, False
            pre_f = ["eq=contrast=1.08:saturation=1.18:brightness=0.015"] if req.visual_enhance else []
            post_f = ["unsharp=5:5:0.80:3:3:0.35", "setsar=1", "format=yuv420p"]
            if captions is not None:
                post_f.append(f"ass=filename='{ffmpeg_filter_path(captions)}'")
            fc_graph = _build_split_reaction_graph(
                2160, 3840, req.reaction_position, cx, cy, has_face,
                cam_box=cam_box,
                custom_box=custom_box,
                game_box=custom_game_box,
                split_ratio=req.split_ratio,
                pre_filters=pre_f,
                post_filters=post_f,
                out_label="vout",
            )
            logo_file = _resolve_job_logo_for_edit(job_dir, req.logo_data_url, req.remove_logo)
            logo_input = []
            if logo_file is not None:
                logo_input = ["-i", logo_file]
                ox, oy, logo_w = _resolve_logo_overlay_params(
                    req.logo_position,
                    req.logo_x_pct,
                    req.logo_y_pct,
                    req.logo_scale,
                    2160,
                )
                logo_graph = _build_logo_overlay_filter(
                    "base", 1, ox, oy, logo_w, 2160, 3840,
                    req.logo_opacity, req.logo_blend, out_label="vout",
                )
                fc_graph = fc_graph[:-len("[vout]")] + f"[base];{logo_graph}"
            command(
                [
                    "ffmpeg", "-hide_banner", "-nostdin", "-y",
                    "-fflags", "+genpts+discardcorrupt",
                    "-i", source,
                    *logo_input,
                    "-filter_complex", fc_graph,
                    "-map", "[vout]", "-map", "0:a?",
                    "-af", "acompressor=threshold=0.125:ratio=2:makeup=1.25,alimiter=limit=0.95:level=0",
                    *encoder_4k,
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "256k",
                    "-movflags", "+faststart",
                    target,
                ],
                f"Viral Split 4K render clip {clip_number}",
                480,
            )
            probe(target)
        except (RuntimeError, OSError, ValueError) as exc:
            target.unlink(missing_ok=True)
            log.exception("Viral 4K conversion failed for job %s clip %s", job_id, clip_number)
            raise HTTPException(500, f"Viral 4K conversion failed: {exc}") from exc
        finally:
            if captions is not None:
                captions.unlink(missing_ok=True)
        size_mb = round(target.stat().st_size / (1024 * 1024), 2)
        return {
            "status": "success",
            "clip_number": clip_number,
            "download_url": f"/api/jobs/{job_id}/4k/{target.name}",
            "filename": target.name,
            "width": 2160,
            "height": 3840,
            "resolution": "2160x3840",
            "viral_mode": True,
            "size_mb": size_mb,
        }

    src_clip: Path | None = None
    edited_name = (req.edited_filename or "").strip()
    if edited_name and re.fullmatch(r"clip_[1-9][0-9]?_[a-f0-9]{12}\.mp4", edited_name):
        cand = job_dir / "edited" / edited_name
        if cand.is_file() and cand.stat().st_size > 1024:
            src_clip = cand

    if src_clip is None:
        cand_cap = job_dir / "clips_with_captions" / f"clip_{clip_number}_captioned.mp4"
        cand_raw = job_dir / "clips" / f"clip_{clip_number}.mp4"
        if cand_cap.is_file() and cand_cap.stat().st_size > 1024:
            src_clip = cand_cap
        elif cand_raw.is_file() and cand_raw.stat().st_size > 1024:
            src_clip = cand_raw

    if src_clip is None:
        raise HTTPException(404, "Rendered clip not found for 4K conversion")

    src_w, src_h = probe_dimensions(src_clip)
    if src_h > src_w:
        target_w, target_h = 2160, 3840
    elif src_w == src_h:
        target_w, target_h = 2160, 2160
    else:
        target_w, target_h = 3840, 2160

    try:
        vf_parts = []
        if src_w != target_w or src_h != target_h:
            vf_parts.append(f"scale={target_w}:{target_h}:flags=lanczos+accurate_rnd+full_chroma_int")
        if req.visual_enhance:
            vf_parts.extend([
                "unsharp=5:5:0.85:3:3:0.40",
                "eq=contrast=1.06:saturation=1.12:brightness=0.01",
            ])
        vf_parts.extend(["setsar=1", "format=yuv420p"])
        vf = ",".join(vf_parts)
        command(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                "-i", src_clip,
                "-map", "0:v:0", "-map", "0:a?",
                "-vf", vf,
                "-af", "acompressor=threshold=0.125:ratio=2:makeup=1.25,alimiter=limit=0.95:level=0",
                *encoder_4k,
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "256k",
                "-movflags", "+faststart",
                target,
            ],
            f"Convert clip {clip_number} to 4K HD",
            420,
        )
        probe(target)
    except (RuntimeError, OSError, ValueError) as exc:
        target.unlink(missing_ok=True)
        log.exception("4K conversion failed for job %s clip %s", job_id, clip_number)
        raise HTTPException(500, f"4K HD conversion failed: {exc}") from exc

    size_mb = round(target.stat().st_size / (1024 * 1024), 2)
    return {
        "status": "success",
        "clip_number": clip_number,
        "download_url": f"/api/jobs/{job_id}/4k/{target.name}",
        "filename": target.name,
        "width": target_w,
        "height": target_h,
        "resolution": f"{target_w}x{target_h}",
        "viral_mode": False,
        "size_mb": size_mb,
    }


@app.get("/api/jobs/{job_id}/4k/{filename}")
def download_4k_clip(job_id: str, filename: str, user: dict = Depends(current_user)):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise HTTPException(400, "Invalid job ID")
    if not re.fullmatch(r"clip_[1-9][0-9]?_4k_[a-f0-9]{12}\.mp4", filename):
        raise HTTPException(400, "Invalid 4K file name")
    with _plan_connection() as db:
        owner = db.execute(
            "SELECT user_id FROM clip_usage WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    if owner is None or owner[0] != user["sub"]:
        raise HTTPException(404, "4K clip not found")
    path = JOBS / job_id / "uhd_4k" / filename
    if not path.is_file():
        raise HTTPException(404, "4K clip not found")
    return FileResponse(path, media_type="video/mp4", filename=filename, content_disposition_type="inline")


class ParseRequirementsRequest(BaseModel):
    prompt: str = Field(min_length=2, max_length=6000)
    mode: Literal["setup", "edit", "both"] = "both"


class EnhancePromptRequest(BaseModel):
    prompt: str = Field(min_length=2, max_length=4000)
    mode: Literal["setup", "edit", "both"] = "both"


_REQ_ALLOWED_ENUMS = {
    "processing_mode": {"turbo", "auto", "manual"},
    "template": {"classic", "clean", "viral", "creator", "studio"},
    "caption_style": {"Karaoke", "Viral Shorts", "Creator Style", "Minimal Style"},
    "caption_position": {"bottom", "top", "middle"},
    "caption_size": {"small", "medium", "large", "xlarge"},
    "caption_language": {"auto", "en", "hi", "gu", "es", "fr", "de"},
    "caption_font": {"Arial Black", "Impact", "Anton", "Montserrat", "Poppins"},
    "caption_animation": {"pop", "bounce", "fade"},
    "framing": {"smart", "fit", "crop", "split"},
    "reaction_position": {"auto", "custom", "top-left", "mid-left", "top-right", "mid-right", "bottom-left", "bottom-right", "top-half"},
    "aspect": {"9:16", "1:1", "16:9"},
    "video_fit": {"contain", "cover", "split"},
    "background": {"blur", "black", "white"},
    "visual_effect": {"original", "lofi", "sad", "romantic", "mono", "vivid", "ultra_silk"},
    "viral_template": {"none", "pro_cinema", "glass_tweet", "clipx_hd", "viral_hook", "rounded_cinema", "music_glow"},
    "title_style": {"light", "dark"},
    "quality": {"standard", "high", "compact"},
    "logo_position": {"top-right", "top-left", "top-center", "bottom-right", "bottom-left", "bottom-center", "custom"},
    "logo_blend": {"normal", "overlay", "softlight", "screen", "lighten", "hardlight", "multiply"},
}

_ALLOWED_CAPTION_COLORS = {"#22C55E", "#FACC15", "#EF4444", "#38BDF8", "#A855F7", "#FFFFFF"}


def _extract_top_text_from_prompt(text: str) -> str | None:
    patterns = [
        r'(?:top\s*text|top\s*title|header|banner|headline|hook\s*title|upar\s*text|upar\s*lakhjo|heading)\s*[:=\-]?\s*["\']([^"\']{2,75})["\']',
        r'(?:top\s*text|top\s*title|header|banner|headline|hook\s*title|upar\s*text|upar\s*lakhjo|heading)\s*[:=]\s*([^\n,;|]{2,75})',
        r'(?:write|add|put|set|lakhjo)\s+["\']([^"\']{3,75})["\']\s+(?:on\s+top|at\s+top|as\s+top|above|upar)',
    ]
    for pat in patterns:
        m = re.search(pat, text, re.I)
        if m:
            candidate = re.sub(r"\s+", " ", m.group(1)).strip(" .\"'")
            if candidate and not re.match(r"^(?:style|light|dark|white|black|none|off|no)$", candidate, re.I):
                return candidate[:75]
    return None


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(round(sec)))
    h, rem = divmod(s, 3600)
    m, sec_rem = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec_rem:02d}" if h > 0 else f"{m}:{sec_rem:02d}"


def _smart_parse_requirements(prompt: str, mode: str = "both") -> dict:
    """Deterministic multilingual (English / Hinglish / Gujarati / Whop brief) requirement parser."""
    text = " ".join((prompt or "").split())
    low = text.lower()
    setup: dict = {}
    edit: dict = {}

    # 1. Timestamp ranges (e.g. "1:20 to 1:55", "2:46:35 - 2:47:10", "1m20s to 1m55s", "10s thi 45s")
    ts_pat = r"(\d{1,2}:\d{2}(?::\d{2})?)\s*(?:-|–|—|->|to|thi|se)\s*(\d{1,2}:\d{2}(?::\d{2})?)"
    ranges = []
    for s_raw, e_raw in re.findall(ts_pat, low):
        try:
            s_sec = parse_timestamp_seconds(s_raw)
            e_sec = parse_timestamp_seconds(e_raw)
            if e_sec - s_sec >= 0.5:
                ranges.append({"start": s_raw, "end": e_raw, "hook_title": "", "s_sec": s_sec, "e_sec": e_sec})
        except Exception:
            continue
    # Also support "1m20s to 1m55s" style timestamps
    ms_pat = r"(\d{1,2})m\s*(\d{1,2})s?\s*(?:-|–|—|->|to|thi|se)\s*(\d{1,2})m\s*(\d{1,2})s?"
    for sm, ss, em, es in re.findall(ms_pat, low):
        s_sec = int(sm) * 60 + int(ss)
        e_sec = int(em) * 60 + int(es)
        if e_sec - s_sec >= 0.5:
            ranges.append({
                "start": f"{int(sm)}:{int(ss):02d}",
                "end": f"{int(em)}:{int(es):02d}",
                "hook_title": "",
                "s_sec": float(s_sec),
                "e_sec": float(e_sec),
            })

    # Direct seconds-based trim/cut range (e.g., "trim 3s to 28s", "cut 5 thi 35 sec", "start 4s end 28s")
    m_trim = (
        re.search(r"(?:trim|cut|slice|from)\s+(?:from\s+)?(\d{1,4}(?:\.\d+)?)\s*s?(?:ec|ecs|econds?)?\s*(?:-|–|—|->|to|thi|se)\s*(\d{1,4}(?:\.\d+)?)\s*s?(?:ec|ecs|econds?)?(?:\s*(?:sudhi|tak))?\b", low)
        or re.search(r"\bstart\s*[:=]?\s*(\d{1,4}(?:\.\d+)?)\s*s?(?:ec|ecs|econds?)?\s*[, ]+\s*end\s*[:=]?\s*(\d{1,4}(?:\.\d+)?)\s*s?(?:ec|ecs|econds?)?\b", low)
    )
    if mode != "edit" and not ranges and m_trim:
        ts_a, ts_b = float(m_trim.group(1)), float(m_trim.group(2))
        if ts_b - ts_a >= 3.0 and "clip" not in low[m_trim.end():m_trim.end() + 12]:
            ranges.append({
                "start": _fmt_mmss(ts_a),
                "end": _fmt_mmss(ts_b),
                "hook_title": "",
                "s_sec": ts_a,
                "e_sec": ts_b,
            })

    if ranges and mode != "edit":
        valid_manual = [
            {"start": r["start"], "end": r["end"], "hook_title": r["hook_title"]}
            for r in ranges[:15]
            if (r["e_sec"] - r["s_sec"]) >= 3.0
        ]
        if valid_manual:
            setup["processing_mode"] = "manual"
            setup["manual_ranges"] = valid_manual
            setup["max_clips"] = len(valid_manual)

    # Single-clip trim commands for post-generation editor (never pollute setup manual_ranges in edit mode)
    if m_trim and (mode == "edit" or not setup.get("manual_ranges")):
        ts_a, ts_b = float(m_trim.group(1)), float(m_trim.group(2))
        if ts_b - ts_a >= 0.5:
            edit["trim_start"] = round(ts_a, 2)
            edit["trim_end"] = round(ts_b, 2)
    elif len(ranges) == 1 and mode == "edit":
        edit["trim_start"] = round(ranges[0]["s_sec"], 2)
        edit["trim_end"] = round(ranges[0]["e_sec"], 2)

    m_cut_first = re.search(r"(?:cut|trim|remove|skip)\s+(?:first|starting|start|shuru\s*na|chalu\s*ma|agadi\s*na)\s+(\d{1,3}(?:\.\d+)?)\s*(?:s|sec|secs|seconds?)\b", low)
    if m_cut_first and "trim_start" not in edit:
        edit["trim_start"] = round(max(0.0, float(m_cut_first.group(1))), 2)

    m_cut_last = re.search(r"(?:cut|trim|remove|skip)\s+(?:last|ending|end|chella|pachhal\s*na)\s+(\d{1,3}(?:\.\d+)?)\s*(?:s|sec|secs|seconds?)\b", low) or re.search(r"(?:end|last|chella)\s*(?:mathi|se|from)?\s*(\d{1,3}(?:\.\d+)?)\s*(?:s|sec|secs|seconds?)\s*(?:cut|trim|remove)\b", low)
    if m_cut_last:
        edit["cut_last_seconds"] = round(max(0.5, float(m_cut_last.group(1))), 2)

    # 2. Explicit speed / AI mode
    if not setup.get("manual_ranges"):
        if any(k in low for k in ("turbo", "5s cut", "fast cut", "quick cut", "heatmap")):
            setup["processing_mode"] = "turbo"
        elif any(k in low for k in ("ai clip", "karaoke", "subtitle", "caption", "9:16", "shorts", "reels")):
            setup["processing_mode"] = "auto"

    # 3. Clip count (e.g. "5 clips", "make 3 shorts", "5 clip banavo")
    if "max_clips" not in setup:
        m_cnt = re.search(r"\b(\d{1,2})\s*(?:clips?|shorts?|reels?|videos?|clip\s*banavo|clip\s*bnavo)\b", low)
        if m_cnt:
            setup["max_clips"] = max(1, min(15, int(m_cnt.group(1))))

    # 4. Clip duration / range (preserve exact requested seconds rather than rounding 45s -> 60s)
    m_range = re.search(r"(\d{1,3})\s*(?:-|to|–|thi)\s*(\d{1,3})\s*(?:s|sec|secs|seconds|second)\b", low)
    if m_range and not m_trim and "trim_start" not in edit and not setup.get("manual_ranges"):
        a, b = int(m_range.group(1)), int(m_range.group(2))
        if 5 <= a < b <= 180:
            setup["min_clip_seconds"] = a
            setup["max_clip_seconds"] = b
            setup["target_clip_seconds"] = max(10, min(120, round((a + b) / 2)))
    else:
        m_dur = re.search(r"\b(\d{1,3})\s*(?:s|sec|secs|seconds|second)\s*(?:clips?|each|long|length|duration|nu|na)?\b", low)
        if m_dur and "trim_start" not in edit and "cut_last_seconds" not in edit and not setup.get("manual_ranges"):
            sec = int(m_dur.group(1))
            if 10 <= sec <= 120:
                setup["target_clip_seconds"] = sec
                if "max_clip_seconds" not in setup:
                    setup["max_clip_seconds"] = max(15, min(180, sec + 10))
                    setup["min_clip_seconds"] = max(10, sec - 10)

    # 5. Aspect ratio (word-safe so timestamps like 11:10 don't match 1:1)
    if re.search(r"(?<!\d)1:1(?!\d)", low) or "square" in low:
        edit["aspect"] = "1:1"
    elif re.search(r"(?<!\d)16:9(?!\d)", low) or any(k in low for k in ("landscape", "wide", "widescreen", "youtube horizontal")):
        edit["aspect"] = "16:9"
    elif re.search(r"(?<!\d)9:16(?!\d)", low) or any(k in low for k in ("vertical", "portrait", "shorts", "reels", "tiktok")):
        edit["aspect"] = "9:16"

    # 6. Framing, Split Ratio & Background
    if any(k in low for k in (
        "split screen", "split-screen", "split layout", "reaction top", "top reaction",
        "upar reaction", "upar face", "niche video", "niche game", "gameplay", "cam on top",
        "face on top", "webcam top", "streamer upar", "stemer", "streamer", "split karo",
    )) and any(k in low for k in ("split", "reaction", "upar", "top", "niche", "gameplay", "game")):
        edit["video_fit"] = "split"
        setup["framing"] = "split"
        setup.setdefault("caption_position", "middle")
        edit.setdefault("caption_position", "middle")
        split_cam_low = re.sub(r"\blogo\b[^,;|]*", "", low)
        if "mid left" in split_cam_low or "mid-left" in split_cam_low:
            setup["reaction_position"] = "mid-left"
            edit["reaction_position"] = "mid-left"
        elif "mid right" in split_cam_low or "mid-right" in split_cam_low:
            setup["reaction_position"] = "mid-right"
            edit["reaction_position"] = "mid-right"
        elif "top right" in split_cam_low or "top-right" in split_cam_low:
            setup["reaction_position"] = "top-right"
            edit["reaction_position"] = "top-right"
        elif "top left" in split_cam_low or "top-left" in split_cam_low:
            setup["reaction_position"] = "top-left"
            edit["reaction_position"] = "top-left"
        elif "bottom right" in split_cam_low or "bottom-right" in split_cam_low:
            setup["reaction_position"] = "bottom-right"
            edit["reaction_position"] = "bottom-right"
        elif "bottom left" in split_cam_low or "bottom-left" in split_cam_low:
            setup["reaction_position"] = "bottom-left"
            edit["reaction_position"] = "bottom-left"
    elif any(k in low for k in ("full frame", "letterbox", "fit video", "fit screen", "contain", "no crop", "dont crop", "don't crop", "akho video", "aakho video", "poora video")):
        edit["video_fit"] = "contain"
        setup["framing"] = "fit"
    elif any(k in low for k in ("fill screen", "fill 9:16", "cover", "face track", "face-track", "center crop", "crop")):
        edit["video_fit"] = "cover"
        setup["framing"] = "crop" if "center crop" in low else "smart"

    m_split_ratio = re.search(r"\b(2[5-9]|[3-6]\d|70)\s*/\s*(?:[3-7]\d)\b", low) or re.search(r"face\s*(\d{2})\s*%", low)
    if m_split_ratio:
        pct = int(m_split_ratio.group(1))
        if 25 <= pct <= 70:
            sr = round(pct / 100.0, 2)
            setup["split_ratio"] = sr
            edit["split_ratio"] = sr

    if any(k in low for k in ("blur bg", "blur background", "blurred", "blur video", "blur rakho")):
        edit["background"] = "blur"
        edit.setdefault("video_fit", "contain")
    elif any(k in low for k in ("white bg", "white background", "safed background")):
        edit["background"] = "white"
        edit.setdefault("video_fit", "contain")
    elif any(k in low for k in ("black bg", "black background", "dark bg", "dark background")):
        edit["background"] = "black"

    # 7. Filter / Visual Effect & Million-View Templates
    if any(k in low for k in ("ultra silk", "silk glow", "ultra quality", "ultra hd", "high ultra quality", "best look", "soft and saturated", "smooth glow")):
        edit["visual_effect"] = "ultra_silk"
        edit["ultra_quality"] = True
        edit["voice_boost"] = True
        edit["progress_bar"] = True
        setup["ultra_quality"] = True
        setup["voice_boost"] = True
        setup["progress_bar"] = True
    elif any(k in low for k in ("lofi", "lo-fi", "vintage", "retro")):
        edit["visual_effect"] = "lofi"
    elif any(k in low for k in ("black and white", "black & white", "b&w", "monochrome", "mono", "grayscale")):
        edit["visual_effect"] = "mono"
    elif any(k in low for k in ("warm", "romantic", "golden", "sunset")):
        edit["visual_effect"] = "romantic"
    elif any(k in low for k in ("cool", "cold", "sad", "blue tone", "moody")):
        edit["visual_effect"] = "sad"
    elif any(k in low for k in ("vivid", "vibrant", "punchy", "colorful", "bright", "saturated")):
        edit["visual_effect"] = "vivid"
    elif any(k in low for k in ("original look", "no filter", "remove filter")):
        edit["visual_effect"] = "original"

    if any(k in low for k in ("glass tweet", "tweet card", "x card", "twitter card")):
        edit["viral_template"] = "glass_tweet"
        edit["progress_bar"] = True
        setup["viral_template"] = "glass_tweet"
        setup["progress_bar"] = True
    elif any(k in low for k in ("pro cinema", "iman", "documentary", "cinema scrim")):
        edit["viral_template"] = "pro_cinema"
        edit["progress_bar"] = True
        edit["rhythm_zoom"] = True
        edit["floating_callout"] = True
        setup["viral_template"] = "pro_cinema"
        setup["progress_bar"] = True
        setup["rhythm_zoom"] = True
        setup["floating_callout"] = True
    if any(k in low for k in ("silence cut", "remove silence", "cut silence", "no silence", "dead air")):
        edit["auto_silence_cut"] = True
        setup["auto_silence_cut"] = True
    if any(k in low for k in ("rhythm zoom", "zoom pulse", "pulse zoom")):
        edit["rhythm_zoom"] = True
        setup["rhythm_zoom"] = True
    if any(k in low for k in ("callout", "floating card", "pop card")):
        edit["floating_callout"] = True
        setup["floating_callout"] = True
    if any(k in low for k in ("progress bar", "retention bar")):
        edit["progress_bar"] = True
        setup["progress_bar"] = True
    if any(k in low for k in ("voice boost", "loudness", "clear voice")):
        edit["voice_boost"] = True
        setup["voice_boost"] = True
    if any(k in low for k in ("pill caption", "pill captions", "solid pill", "highlight box")):
        edit["caption_pill"] = True
        setup["caption_pill"] = True

    # 8. Caption position, size, style, font, color, case & animation
    if any(k in low for k in ("caption top", "captions top", "captions on top", "subtitles top", "subtitles on top", "top captions", "caption upar", "captions upar")):
        setup["caption_position"] = "top"
        edit["caption_position"] = "top"
    elif any(k in low for k in ("caption middle", "caption center", "captions middle", "captions center", "middle captions", "center captions", "vachhe")):
        setup["caption_position"] = "middle"
        edit["caption_position"] = "middle"
    elif any(k in low for k in ("caption bottom", "captions bottom", "bottom captions", "caption niche")):
        setup["caption_position"] = "bottom"
        edit["caption_position"] = "bottom"

    if any(k in low for k in ("extra large caption", "xlarge", "xl caption", "huge caption", "mega caption", "bahuj mota", "bahut bada", "max caption")):
        setup["caption_size"] = "xlarge"
        edit["caption_size"] = "xlarge"
    elif any(k in low for k in ("large caption", "big caption", "bigger caption", "large subtitle", "big subtitle", "mota caption", "moti caption", "mota font", "mota akshar", "size moti", "bade caption")):
        setup["caption_size"] = "large"
        edit["caption_size"] = "large"
    elif any(k in low for k in ("small caption", "tiny caption", "small subtitle", "nana caption", "chote caption", "size nani")):
        setup["caption_size"] = "small"
        edit["caption_size"] = "small"
    elif "medium caption" in low or "normal caption" in low:
        setup["caption_size"] = "medium"
        edit["caption_size"] = "medium"

    if any(k in low for k in ("clean caption", "minimal caption", "no caption", "without caption", "minimal style")):
        setup["template"] = "clean"
        setup["caption_style"] = "Minimal Style"
    elif any(k in low for k in ("creator style", "purple caption")):
        setup["template"] = "creator"
        setup["caption_style"] = "Creator Style"
    elif any(k in low for k in ("karaoke", "classic caption")):
        setup["template"] = "classic"
        setup["caption_style"] = "Karaoke"
    elif any(k in low for k in ("viral", "hormozi", "bold yellow", "bold caption")):
        setup["template"] = "viral"
        setup["caption_style"] = "Viral Shorts"

    for font_kw, font_name in (
        (("impact",), "Impact"),
        (("anton",), "Anton"),
        (("montserrat",), "Montserrat"),
        (("poppins",), "Poppins"),
        (("arial black", "heavy bold"), "Arial Black"),
    ):
        if any(k in low for k in font_kw):
            setup["caption_font"] = font_name
            edit["caption_font"] = font_name
            break

    for color_kws, color_hex in (
        (("neon green", "green caption", "green color", "lilo color", "hara"), "#22C55E"),
        (("yellow", "pilo", "peela", "gold caption"), "#FACC15"),
        (("red caption", "hype red", "lal color", "lal"), "#EF4444"),
        (("cyan", "sky blue", "blue caption", "neon blue"), "#38BDF8"),
        (("purple caption", "neon purple", "violet"), "#A855F7"),
        (("white caption", "pure white", "safed caption"), "#FFFFFF"),
    ):
        if any(k in low for k in color_kws):
            setup["caption_color"] = color_hex
            edit["caption_color"] = color_hex
            break

    if any(k in low for k in ("lowercase", "normal case", "small letters", "no caps")):
        setup["caption_uppercase"] = False
        edit["caption_uppercase"] = False
    elif any(k in low for k in ("all caps", "full capital", "uppercase", "capital letters")):
        setup["caption_uppercase"] = True
        edit["caption_uppercase"] = True

    if "bounce" in low:
        setup["caption_animation"] = "bounce"
    elif "fade" in low:
        setup["caption_animation"] = "fade"
    elif "pop" in low:
        setup["caption_animation"] = "pop"

    # 9. Language
    lang_map = [
        (("hindi", "hinglish"), "hi"),
        (("gujarati",), "gu"),
        (("english",), "en"),
        (("spanish", "espanol"), "es"),
        (("french",), "fr"),
        (("german", "deutsch"), "de"),
    ]
    for kws, code in lang_map:
        if any(k in low for k in kws):
            setup["caption_language"] = code
            break

    # 10. Watermark (@handle)
    mentions = re.findall(r"@[A-Za-z0-9_.]{2,30}", text)
    if mentions:
        setup["watermark_text"] = mentions[0]

    # 11. Logo Position, Blend Filter, Opacity & Size
    logo_ctx = " ".join(re.findall(r"\blogo\b[^,;|]*", low)) or low
    if "logo" in low or any(k in low for k in ("soft light", "softlight", "hard light", "hardlight", "multiply filter", "overlay filter", "screen light")):
        if any(k in logo_ctx for k in ("soft light", "softlight", "soft-light")):
            setup["logo_blend"] = "softlight"
            edit["logo_blend"] = "softlight"
        elif any(k in logo_ctx for k in ("hard light", "hardlight", "hard-light")):
            setup["logo_blend"] = "hardlight"
            edit["logo_blend"] = "hardlight"
        elif "multiply" in logo_ctx:
            setup["logo_blend"] = "multiply"
            edit["logo_blend"] = "multiply"
        elif "lighten" in logo_ctx:
            setup["logo_blend"] = "lighten"
            edit["logo_blend"] = "lighten"
        elif "overlay" in logo_ctx:
            setup["logo_blend"] = "overlay"
            edit["logo_blend"] = "overlay"
        elif "screen" in logo_ctx or ("logo" in logo_ctx and "light" in logo_ctx):
            setup["logo_blend"] = "screen"
            edit["logo_blend"] = "screen"
        elif "normal" in logo_ctx and "logo" in logo_ctx:
            setup["logo_blend"] = "normal"
            edit["logo_blend"] = "normal"

    if "logo" in low:
        for lp_kws, lp_val in (
            (("top right", "top-right", "upar right"), "top-right"),
            (("top left", "top-left", "upar left"), "top-left"),
            (("top center", "top-center", "upar center"), "top-center"),
            (("bottom right", "bottom-right", "niche right"), "bottom-right"),
            (("bottom left", "bottom-left", "niche left"), "bottom-left"),
            (("bottom center", "bottom-center", "niche center"), "bottom-center"),
        ):
            if any(k in low for k in lp_kws):
                setup["logo_position"] = lp_val
                edit["logo_position"] = lp_val
                break
        m_op = re.search(r"(?:logo\s*)?(?:opacity|alpha|transparent)\s*(?:to|at|:|=)?\s*(\d{2,3})\s*%?", low) or re.search(r"(\d{2,3})\s*%\s*(?:opacity|logo)", low)
        if m_op:
            op = max(10, min(100, int(m_op.group(1)))) / 100.0
            setup["logo_opacity"] = round(op, 2)
            edit["logo_opacity"] = round(op, 2)
        elif any(k in low for k in ("transparent logo", "halko logo", "light logo", "watermark style")):
            setup["logo_opacity"] = 0.65
            edit["logo_opacity"] = 0.65

        m_ls = re.search(r"logo\s*(?:size|scale)?\s*(?:to|at|:|=)?\s*(\d(?:\.\d+)?)\s*x\b", low)
        if m_ls:
            ls = max(0.4, min(2.2, float(m_ls.group(1))))
            setup["logo_scale"] = round(ls, 2)
            edit["logo_scale"] = round(ls, 2)
        elif any(k in low for k in ("big logo", "large logo", "moto logo")):
            setup["logo_scale"] = 1.4
            edit["logo_scale"] = 1.4
        elif any(k in low for k in ("small logo", "tiny logo", "nano logo")):
            setup["logo_scale"] = 0.7
            edit["logo_scale"] = 0.7

    # 12. Top Text / Banner
    if any(k in low for k in ("no top text", "remove top text", "hide top text", "without top text", "no header", "no banner")):
        setup["show_hook_title"] = False
        edit["show_top_title"] = False
        edit["top_title"] = ""
    else:
        top_txt = _extract_top_text_from_prompt(text)
        if top_txt:
            setup["show_hook_title"] = True
            setup["hook_title"] = top_txt[:65]
            edit["show_top_title"] = True
            edit["top_title"] = top_txt[:80]
        if any(k in low for k in ("black banner", "dark banner", "black box", "dark header", "dark top text")):
            edit["title_style"] = "dark"
            edit["show_top_title"] = True
        elif any(k in low for k in ("white banner", "light banner", "white box", "light header", "white top text")):
            edit["title_style"] = "light"
            edit["show_top_title"] = True

    # 13. Zoom & Pan & Quality
    m_zoom = re.search(r"\bzoom\s*(?:to|at|:|=)?\s*(\d(?:\.\d+)?)\s*x?\b", low) or re.search(r"\b(\d(?:\.\d+)?)\s*x\s*zoom\b", low)
    if m_zoom:
        z = float(m_zoom.group(1))
        if 0.5 <= z <= 3.0:
            edit["zoom"] = round(z, 2)
    elif "zoom in" in low:
        edit["zoom"] = 1.3
    elif "zoom out" in low:
        edit["zoom"] = 0.85

    if "shift left" in low or "move left" in low:
        edit["offset_x"] = -0.35
    elif "shift right" in low or "move right" in low:
        edit["offset_x"] = 0.35
    if "shift up" in low or "move up" in low:
        edit["offset_y"] = -0.35
    elif "shift down" in low or "move down" in low:
        edit["offset_y"] = 0.35

    if any(k in low for k in ("high quality", "ultra hd", "studio quality", "max bitrate", "best quality")):
        setup["quality"] = "high"
    elif any(k in low for k in ("720p", "fast export", "compact")):
        setup["quality"] = "compact"
    if "cinematic" in low:
        setup["cinematic"] = True

    return {"setup": setup, "edit": edit}


def _sanitize_ai_requirements(raw: dict, fallback: dict) -> dict:
    """Validate optional LLM JSON output strictly against allowed workspace/editor fields."""
    setup_out = dict(fallback.get("setup") or {})
    edit_out = dict(fallback.get("edit") or {})

    raw_setup = raw.get("setup") if isinstance(raw.get("setup"), dict) else {}
    raw_edit = raw.get("edit") if isinstance(raw.get("edit"), dict) else {}

    for key in (
        "processing_mode", "template", "caption_style", "caption_position", "caption_size",
        "caption_language", "caption_font", "caption_animation", "framing", "reaction_position",
        "quality", "logo_position", "logo_blend",
    ):
        val = raw_setup.get(key)
        if isinstance(val, str) and val in _REQ_ALLOWED_ENUMS[key] and key not in setup_out:
            setup_out[key] = val

    if isinstance(raw_setup.get("max_clips"), (int, float)) and "max_clips" not in setup_out:
        setup_out["max_clips"] = max(1, min(15, int(raw_setup["max_clips"])))
    if isinstance(raw_setup.get("target_clip_seconds"), (int, float)) and "target_clip_seconds" not in setup_out:
        sec = int(raw_setup["target_clip_seconds"])
        if sec == 0 or (10 <= sec <= 120):
            setup_out["target_clip_seconds"] = sec
    if isinstance(raw_setup.get("split_ratio"), (int, float)) and "split_ratio" not in setup_out:
        setup_out["split_ratio"] = round(max(0.25, min(0.70, float(raw_setup["split_ratio"]))), 2)
    if isinstance(raw_setup.get("caption_color"), str) and raw_setup["caption_color"].upper() in _ALLOWED_CAPTION_COLORS and "caption_color" not in setup_out:
        setup_out["caption_color"] = raw_setup["caption_color"].upper()
    if isinstance(raw_setup.get("caption_uppercase"), bool) and "caption_uppercase" not in setup_out:
        setup_out["caption_uppercase"] = raw_setup["caption_uppercase"]
    if isinstance(raw_setup.get("cinematic"), bool) and "cinematic" not in setup_out:
        setup_out["cinematic"] = raw_setup["cinematic"]
    if isinstance(raw_setup.get("logo_opacity"), (int, float)) and "logo_opacity" not in setup_out:
        setup_out["logo_opacity"] = round(max(0.1, min(1.0, float(raw_setup["logo_opacity"]))), 2)
    if isinstance(raw_setup.get("logo_scale"), (int, float)) and "logo_scale" not in setup_out:
        setup_out["logo_scale"] = round(max(0.4, min(2.2, float(raw_setup["logo_scale"]))), 2)
    if isinstance(raw_setup.get("show_hook_title"), bool) and "show_hook_title" not in setup_out:
        setup_out["show_hook_title"] = raw_setup["show_hook_title"]
    if isinstance(raw_setup.get("hook_title"), str) and raw_setup["hook_title"].strip() and "hook_title" not in setup_out:
        setup_out["hook_title"] = raw_setup["hook_title"].strip()[:65]
        setup_out.setdefault("show_hook_title", True)
    if isinstance(raw_setup.get("watermark_text"), str) and raw_setup["watermark_text"].strip() and "watermark_text" not in setup_out:
        setup_out["watermark_text"] = raw_setup["watermark_text"].strip()[:42]

    for key in (
        "aspect", "video_fit", "reaction_position", "background", "visual_effect", "viral_template",
        "caption_position", "caption_size", "caption_font", "title_style",
        "logo_position", "logo_blend",
    ):
        val = raw_edit.get(key)
        if isinstance(val, str) and val in _REQ_ALLOWED_ENUMS[key] and key not in edit_out:
            edit_out[key] = val

    for bkey in ("auto_silence_cut", "progress_bar", "voice_boost", "ultra_quality", "caption_pill", "rhythm_zoom", "floating_callout"):
        if isinstance(raw_edit.get(bkey), bool) and bkey not in edit_out:
            edit_out[bkey] = raw_edit[bkey]
        if isinstance(raw_setup.get(bkey), bool) and bkey not in setup_out:
            setup_out[bkey] = raw_setup[bkey]
    if isinstance(raw_setup.get("viral_template"), str) and raw_setup["viral_template"] in _REQ_ALLOWED_ENUMS["viral_template"] and "viral_template" not in setup_out:
        setup_out["viral_template"] = raw_setup["viral_template"]

    if isinstance(raw_edit.get("caption_color"), str) and raw_edit["caption_color"].upper() in _ALLOWED_CAPTION_COLORS and "caption_color" not in edit_out:
        edit_out["caption_color"] = raw_edit["caption_color"].upper()
    if isinstance(raw_edit.get("caption_uppercase"), bool) and "caption_uppercase" not in edit_out:
        edit_out["caption_uppercase"] = raw_edit["caption_uppercase"]
    if isinstance(raw_edit.get("split_ratio"), (int, float)) and "split_ratio" not in edit_out:
        edit_out["split_ratio"] = round(max(0.25, min(0.70, float(raw_edit["split_ratio"]))), 2)
    if isinstance(raw_edit.get("logo_opacity"), (int, float)) and "logo_opacity" not in edit_out:
        edit_out["logo_opacity"] = round(max(0.1, min(1.0, float(raw_edit["logo_opacity"]))), 2)
    if isinstance(raw_edit.get("logo_scale"), (int, float)) and "logo_scale" not in edit_out:
        edit_out["logo_scale"] = round(max(0.4, min(2.2, float(raw_edit["logo_scale"]))), 2)
    if isinstance(raw_edit.get("trim_start"), (int, float)) and "trim_start" not in edit_out:
        edit_out["trim_start"] = round(max(0.0, float(raw_edit["trim_start"])), 2)
    if isinstance(raw_edit.get("trim_end"), (int, float)) and "trim_end" not in edit_out:
        edit_out["trim_end"] = round(max(0.5, float(raw_edit["trim_end"])), 2)
    if isinstance(raw_edit.get("cut_last_seconds"), (int, float)) and "cut_last_seconds" not in edit_out:
        edit_out["cut_last_seconds"] = round(max(0.5, float(raw_edit["cut_last_seconds"])), 2)
    if isinstance(raw_edit.get("zoom"), (int, float)) and "zoom" not in edit_out:
        edit_out["zoom"] = round(max(0.5, min(3.0, float(raw_edit["zoom"]))), 2)
    for axis in ("offset_x", "offset_y"):
        if isinstance(raw_edit.get(axis), (int, float)) and axis not in edit_out:
            edit_out[axis] = round(max(-1.0, min(1.0, float(raw_edit[axis]))), 2)
    if isinstance(raw_edit.get("show_top_title"), bool) and "show_top_title" not in edit_out:
        edit_out["show_top_title"] = raw_edit["show_top_title"]
    if isinstance(raw_edit.get("top_title"), str) and raw_edit["top_title"].strip() and "top_title" not in edit_out:
        edit_out["top_title"] = raw_edit["top_title"].strip()[:80]
        edit_out.setdefault("show_top_title", True)

    return {"setup": setup_out, "edit": edit_out}


def _describe_parsed_changes(s_cfg: dict, e_cfg: dict) -> list[dict]:
    items: list[dict] = []
    if s_cfg.get("manual_ranges"):
        items.append({"label": "Cuts", "value": f"{len(s_cfg['manual_ranges'])} Manual Ranges"})
    elif s_cfg.get("max_clips"):
        items.append({"label": "Clips", "value": f"{s_cfg['max_clips']} Clips"})
    if s_cfg.get("target_clip_seconds"):
        items.append({"label": "Length", "value": f"{s_cfg['target_clip_seconds']}s"})
    if s_cfg.get("processing_mode"):
        items.append({"label": "Mode", "value": s_cfg["processing_mode"].title()})
    if e_cfg.get("aspect"):
        items.append({"label": "Aspect", "value": e_cfg["aspect"]})
    if e_cfg.get("video_fit") or s_cfg.get("framing"):
        items.append({"label": "Layout", "value": e_cfg.get("video_fit") or s_cfg.get("framing")})
    if e_cfg.get("split_ratio") or s_cfg.get("split_ratio"):
        sr = float(e_cfg.get("split_ratio") or s_cfg.get("split_ratio"))
        items.append({"label": "Split", "value": f"{round(sr * 100)}/{100 - round(sr * 100)}"})
    if e_cfg.get("background"):
        items.append({"label": "BG", "value": e_cfg["background"].title()})
    if e_cfg.get("visual_effect"):
        items.append({"label": "Filter", "value": e_cfg["visual_effect"].replace("_", " ").title()})
    if e_cfg.get("viral_template") and e_cfg["viral_template"] != "none":
        items.append({"label": "Template", "value": e_cfg["viral_template"].replace("_", " ").title()})
    if e_cfg.get("ultra_quality"):
        items.append({"label": "Quality", "value": "Ultra HD (CRF 16)"})
    if e_cfg.get("auto_silence_cut"):
        items.append({"label": "Retention", "value": "Auto Silence Cut"})
    if e_cfg.get("caption_pill") or s_cfg.get("caption_pill"):
        items.append({"label": "Captions", "value": "Solid Highlight Pill"})
    if e_cfg.get("rhythm_zoom") or s_cfg.get("rhythm_zoom"):
        items.append({"label": "Motion", "value": "Rhythm Zoom-Pulse"})
    if e_cfg.get("floating_callout") or s_cfg.get("floating_callout"):
        items.append({"label": "Callout", "value": "Mid-Clip Card"})
    if e_cfg.get("caption_font") or s_cfg.get("caption_font"):
        items.append({"label": "Font", "value": e_cfg.get("caption_font") or s_cfg.get("caption_font")})
    if e_cfg.get("caption_size") or s_cfg.get("caption_size"):
        items.append({"label": "Size", "value": (e_cfg.get("caption_size") or s_cfg.get("caption_size")).title()})
    if e_cfg.get("caption_position") or s_cfg.get("caption_position"):
        items.append({"label": "Captions", "value": (e_cfg.get("caption_position") or s_cfg.get("caption_position")).title()})
    if e_cfg.get("caption_color") or s_cfg.get("caption_color"):
        items.append({"label": "Color", "value": e_cfg.get("caption_color") or s_cfg.get("caption_color")})
    if e_cfg.get("logo_blend") or s_cfg.get("logo_blend"):
        items.append({"label": "Logo Filter", "value": (e_cfg.get("logo_blend") or s_cfg.get("logo_blend")).title()})
    if e_cfg.get("logo_position") or s_cfg.get("logo_position"):
        items.append({"label": "Logo Pos", "value": e_cfg.get("logo_position") or s_cfg.get("logo_position")})
    if e_cfg.get("logo_opacity") or s_cfg.get("logo_opacity"):
        op = float(e_cfg.get("logo_opacity") or s_cfg.get("logo_opacity"))
        items.append({"label": "Logo Opacity", "value": f"{round(op * 100)}%"})
    if e_cfg.get("logo_scale") or s_cfg.get("logo_scale"):
        items.append({"label": "Logo Size", "value": f"{e_cfg.get('logo_scale') or s_cfg.get('logo_scale')}x"})
    if "trim_start" in e_cfg or "trim_end" in e_cfg:
        items.append({"label": "Trim", "value": f"{e_cfg.get('trim_start', 0)}s → {e_cfg.get('trim_end', 'end')}s"})
    if "cut_last_seconds" in e_cfg:
        items.append({"label": "End Cut", "value": f"-{e_cfg['cut_last_seconds']}s"})
    if e_cfg.get("zoom"):
        items.append({"label": "Zoom", "value": f"{e_cfg['zoom']}x"})
    if s_cfg.get("watermark_text"):
        items.append({"label": "Handle", "value": s_cfg["watermark_text"]})
    if e_cfg.get("top_title") or s_cfg.get("hook_title"):
        items.append({"label": "Top Text", "value": (e_cfg.get("top_title") or s_cfg.get("hook_title"))[:24]})
    return items


@app.post("/api/ai/parse-requirements")
def parse_ai_requirements(payload: ParseRequirementsRequest):
    prompt = payload.prompt.strip()
    smart = _smart_parse_requirements(prompt, mode=payload.mode)
    engine = "smart-parser"

    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()

    sys_prompt = (
        "Convert the user's video-clipping/editing requirements (may be English, Gujarati, Hinglish, or Whop/Content Rewards rules) "
        "into JSON with two objects: `setup` and `edit`. ONLY include keys explicitly requested or clearly implied; omit keys not mentioned.\n"
        "Allowed `setup` keys: processing_mode ('turbo'|'auto'|'manual'), max_clips (1..15), target_clip_seconds (0|30|60|90), "
        "template ('viral'|'classic'|'clean'|'creator'|'studio'), caption_style ('Viral Shorts'|'Karaoke'|'Minimal Style'|'Creator Style'), "
        "caption_position ('bottom'|'top'|'middle'), caption_size ('small'|'medium'|'large'|'xlarge'), caption_font ('Arial Black'|'Impact'|'Anton'|'Montserrat'|'Poppins'), "
        "caption_color ('#22C55E'|'#FACC15'|'#EF4444'|'#38BDF8'|'#A855F7'|'#FFFFFF'), caption_uppercase (bool), caption_animation ('pop'|'bounce'|'fade'), "
        "caption_language ('auto'|'en'|'hi'|'gu'|'es'|'fr'|'de'), framing ('smart'|'fit'|'crop'|'split'), split_ratio (0.25..0.70), "
        "reaction_position ('auto'|'top-left'|'mid-left'|'top-right'|'mid-right'|'bottom-left'|'bottom-right'|'top-half'), "
        "logo_position ('top-right'|'top-left'|'top-center'|'bottom-right'|'bottom-left'|'bottom-center'), "
        "logo_blend ('normal'|'overlay'|'softlight'|'screen'|'lighten'|'hardlight'|'multiply'), logo_opacity (0.1..1.0), logo_scale (0.4..2.2), "
        "quality ('standard'|'high'|'compact'), cinematic (bool), show_hook_title (bool), hook_title (str<=65), watermark_text (str<=42).\n"
        "Allowed `edit` keys: aspect ('9:16'|'1:1'|'16:9'), video_fit ('contain'|'cover'|'split'), split_ratio (0.25..0.70), "
        "reaction_position ('auto'|'top-left'|'mid-left'|'top-right'|'mid-right'|'bottom-left'|'bottom-right'|'top-half'), background ('blur'|'black'|'white'), "
        "visual_effect ('original'|'lofi'|'sad'|'romantic'|'mono'|'vivid'), caption_position ('bottom'|'top'|'middle'), "
        "caption_size ('small'|'medium'|'large'|'xlarge'), caption_font ('Arial Black'|'Impact'|'Anton'|'Montserrat'|'Poppins'), "
        "caption_color ('#22C55E'|'#FACC15'|'#EF4444'|'#38BDF8'|'#A855F7'|'#FFFFFF'), caption_uppercase (bool), "
        "logo_position ('top-right'|'top-left'|'top-center'|'bottom-right'|'bottom-left'|'bottom-center'), "
        "logo_blend ('normal'|'overlay'|'softlight'|'screen'|'lighten'|'hardlight'|'multiply'), logo_opacity (0.1..1.0), logo_scale (0.4..2.2), "
        "trim_start (float>=0), trim_end (float>trim_start), zoom (0.5..3.0), offset_x (-1..1), offset_y (-1..1), "
        "show_top_title (bool), top_title (str<=80), title_style ('light'|'dark'). Return valid JSON only."
    )

    if gemini_key:
        try:
            g_body = {
                "contents": [{"parts": [{"text": f"{sys_prompt}\n\nUser Requirements:\n{prompt}"}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            }
            gemini_model = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash").strip()
            g_req = UrlRequest(
                f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent?key={gemini_key}",
                data=json.dumps(g_body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(g_req, timeout=12) as resp:
                g_data = json.load(resp)
            ai_json = json.loads(g_data["candidates"][0]["content"]["parts"][0]["text"])
            if isinstance(ai_json, dict):
                smart = _sanitize_ai_requirements(ai_json, smart)
                engine = "gemini"
        except Exception as exc:
            log.warning("Gemini requirement parser fallback (%s)", type(exc).__name__)
    elif openai_key:
        try:
            o_body = {
                "model": os.environ.get("CLIPCRAFT_SEO_MODEL", "gpt-5-mini"),
                "response_format": {"type": "json_object"},
                "max_completion_tokens": 900,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": prompt},
                ],
            }
            o_req = UrlRequest(
                "https://api.openai.com/v1/chat/completions",
                data=json.dumps(o_body).encode("utf-8"),
                headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(o_req, timeout=12) as resp:
                o_data = json.load(resp)
            ai_json = json.loads(o_data["choices"][0]["message"]["content"])
            if isinstance(ai_json, dict):
                smart = _sanitize_ai_requirements(ai_json, smart)
                engine = "openai"
        except Exception as exc:
            log.warning("OpenAI requirement parser fallback (%s)", type(exc).__name__)

    s_cfg = smart.get("setup") or {}
    e_cfg = smart.get("edit") or {}
    changes = _describe_parsed_changes(s_cfg, e_cfg)
    changed = [f"{c['label']}: {c['value']}" for c in changes]

    return {
        "engine": engine,
        "summary": " · ".join(changed) if changed else "Ready — tweak sliders or refine your prompt for specific values",
        "changes": changes,
        "setup": s_cfg,
        "edit": e_cfg,
    }


@app.post("/api/ai/enhance-prompt")
def enhance_ai_prompt(payload: EnhancePromptRequest):
    """Expand a short/rough English, Hinglish, or Gujarati prompt into a crisp structured clipping brief."""
    raw = " ".join(payload.prompt.split())
    parsed = _smart_parse_requirements(raw)
    s_cfg = parsed.get("setup") or {}
    e_cfg = parsed.get("edit") or {}

    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    enhance_instruction = (
        "Rewrite and expand the user's short video-clipping instruction (may be Gujarati, Hinglish, or English) "
        "into a single crisp, powerful, unambiguous 1-2 line production prompt for ClipRaag AI. "
        "Include concrete values for clip count, length, framing (9:16 split/blur/cover), caption style/size/color/position, "
        "logo position & blend filter (normal/overlay/softlight/screen), and top banner if implied. Keep any user timestamps/handles intact. "
        "Return ONLY the enhanced prompt string (max 320 chars), no quotes or markdown."
    )

    if gemini_key:
        try:
            g_body = {
                "contents": [{"parts": [{"text": f"{enhance_instruction}\n\nMode: {payload.mode}\nUser Idea: {raw}"}]}],
            }
            gemini_model = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash").strip()
            g_req = UrlRequest(
                f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent?key={gemini_key}",
                data=json.dumps(g_body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(g_req, timeout=10) as resp:
                g_data = json.load(resp)
            enhanced = " ".join(str(g_data["candidates"][0]["content"]["parts"][0]["text"]).split()).strip("\"' ")
            if len(enhanced) >= 12:
                return {"enhanced_prompt": enhanced[:400], "engine": "gemini"}
        except Exception as exc:
            log.warning("Gemini enhance prompt fallback (%s)", type(exc).__name__)
    elif openai_key:
        try:
            o_body = {
                "model": os.environ.get("CLIPCRAFT_SEO_MODEL", "gpt-5-mini"),
                "max_completion_tokens": 180,
                "messages": [
                    {"role": "system", "content": enhance_instruction},
                    {"role": "user", "content": f"Mode: {payload.mode}\nUser Idea: {raw}"},
                ],
            }
            o_req = UrlRequest(
                "https://api.openai.com/v1/chat/completions",
                data=json.dumps(o_body).encode("utf-8"),
                headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(o_req, timeout=10) as resp:
                o_data = json.load(resp)
            enhanced = " ".join(str(o_data["choices"][0]["message"]["content"]).split()).strip("\"' ")
            if len(enhanced) >= 12:
                return {"enhanced_prompt": enhanced[:400], "engine": "openai"}
        except Exception as exc:
            log.warning("OpenAI enhance prompt fallback (%s)", type(exc).__name__)

    # Deterministic structured enhancement preserving every user preference + smart defaults
    parts = [raw]
    if payload.mode != "edit" and not s_cfg.get("max_clips") and not s_cfg.get("manual_ranges"):
        parts.append("3 clips of 30s")
    if not e_cfg.get("aspect"):
        parts.append("9:16 vertical")
    if not e_cfg.get("video_fit") and not s_cfg.get("framing"):
        parts.append("full frame blur background")
    if not e_cfg.get("caption_size") and not s_cfg.get("caption_size"):
        parts.append("Large bold yellow Viral captions")
    if not e_cfg.get("caption_position") and not s_cfg.get("caption_position"):
        parts.append("captions bottom")
    if not e_cfg.get("logo_blend") and not s_cfg.get("logo_blend"):
        parts.append("logo overlay filter 85% opacity top-right")
    if not e_cfg.get("visual_effect"):
        parts.append("vivid look")
    return {"enhanced_prompt": ", ".join(parts)[:400], "engine": "smart-enhancer"}


from app.billing import install_billing
install_billing(app, current_user, _plan_connection, admin_user)
