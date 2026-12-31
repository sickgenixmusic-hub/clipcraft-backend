"""Emotion-aware Aesthetic Music Short Engine (Full 9:16 3D Sky/B-roll + Roman Hindi Lyrics + Clean Title Overlay)."""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import textwrap
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("creator_studio.music_visuals")

EMOTION_CONFIG: dict[str, dict[str, Any]] = {
    "sad": {
        "label": "💔 SAD & EMOTIONAL",
        "queries": [
            "night street lights rain aesthetic",
            "dark ocean waves twilight",
            "rain on window night lights",
            "lonely silhouette sunset sky",
        ],
        "sky_top": (10, 18, 42),
        "sky_bot": (26, 44, 78),
        "accent": (147, 197, 253),
        "grade_vf": "eq=contrast=1.06:saturation=0.80:brightness=-0.03,colorbalance=bs=0.06:gs=0.02:rs=-0.03",
        "keywords": (
            "sad", "heartbreak", "missing", "ek tarfa", "agar tum", "dard", "bewafa",
            "alone", "broken", "judai", "yaad", "cry", "pain", "tute", "tanhai",
            "ashq", "aansu", "emotional", "breakup", "gham", "adhoora",
        ),
    },
    "romantic": {
        "label": "💖 ROMANTIC VIBES",
        "queries": [
            "red flowers blue sky clouds",
            "golden sunset clouds trees",
            "aesthetic night city warm lights",
            "couple sunset silhouette sky",
        ],
        "sky_top": (36, 16, 44),
        "sky_bot": (98, 38, 68),
        "accent": (253, 164, 175),
        "grade_vf": "eq=contrast=1.06:saturation=1.14:brightness=0.01,colorbalance=rs=0.05:gs=0.02:bs=-0.02",
        "keywords": (
            "love", "ishq", "pyaar", "pyar", "romantic", "mohabbat", "dream",
            "haqeeqat", "naina", "haseen", "dil", "sanam", "chand", "tere", "mera", "sahiba",
        ),
    },
    "lofi": {
        "label": "🌙 LOFI NIGHT MIX",
        "queries": [
            "sunset sky pastel clouds trees",
            "night city street warm lights",
            "red flowers blue sky clouds",
            "aesthetic night drive neon",
        ],
        "sky_top": (18, 14, 46),
        "sky_bot": (54, 28, 86),
        "accent": (196, 181, 253),
        "grade_vf": "eq=contrast=1.05:saturation=1.06:brightness=-0.01,colorbalance=rs=0.03:bs=0.05:gm=-0.01",
        "keywords": (
            "lofi", "lo-fi", "chillout", "chill", "slowed", "reverb", "night",
            "mashup", "acoustic", "unplugged", "ambient",
        ),
    },
    "hype": {
        "label": "⚡ BASS & REMIX",
        "queries": [
            "night city highway lights",
            "concert stage lights aesthetic",
            "neon city street night",
            "luxury car night city",
        ],
        "sky_top": (22, 12, 28),
        "sky_bot": (72, 22, 34),
        "accent": (253, 224, 71),
        "grade_vf": "eq=contrast=1.12:saturation=1.20:brightness=0.01,colorbalance=rs=0.04:gs=0.01:bs=-0.02",
        "keywords": ("remix", "bass", "dj", "party", "phonk", "dance", "club", "beat"),
    },
}


def detect_music_emotion(title: str = "", lyrics: str = "") -> str:
    """Classify song into sad | romantic | lofi | hype based on title and lyrics."""
    text = f"{title or ''} {lyrics or ''}".lower()
    for mood in ("sad", "romantic", "lofi", "hype"):
        if any(k in text for k in EMOTION_CONFIG[mood]["keywords"]):
            return mood
    return "lofi"


def lookup_broll_api_key(db_path: Path | None = None) -> str:
    """Resolve Pixabay or Pexels API key from env or LongForm settings SQLite table."""
    for env_name in ("PEXELS_API_KEY", "PIXABAY_API_KEY"):
        val = (os.environ.get(env_name) or "").strip()
        if val:
            return val
    if db_path and db_path.is_file():
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            row = conn.execute("SELECT pexels_api_key FROM longform_settings WHERE id = 1").fetchone()
            conn.close()
            if row and (row[0] or "").strip():
                return str(row[0]).strip()
        except Exception:
            pass
    return ""


def fetch_emotional_broll_clips(
    mood: str,
    out_dir: Path,
    api_key: str,
    *,
    count: int = 4,
) -> list[Path]:
    """Fetch up to `count` aesthetic HD video clips from Pixabay or Pexels."""
    key = (api_key or "").strip()
    if not key:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = EMOTION_CONFIG.get(mood, EMOTION_CONFIG["lofi"])
    queries = cfg["queries"]
    seen_urls: set[str] = set()
    saved: list[Path] = []

    if "-" in key:
        for q in queries:
            if len(saved) >= count:
                break
            try:
                r = requests.get(
                    "https://pixabay.com/api/videos/",
                    params={"key": key, "q": q, "video_type": "film", "per_page": 6, "safesearch": "true"},
                    timeout=12,
                )
                if not r.ok:
                    continue
                for hit in r.json().get("hits") or []:
                    if len(saved) >= count:
                        break
                    vids = hit.get("videos") or {}
                    stream = vids.get("medium") or vids.get("large") or vids.get("small") or {}
                    vid_url = str(stream.get("url") or "").strip()
                    if not vid_url or vid_url in seen_urls:
                        continue
                    dl = requests.get(vid_url, timeout=30)
                    if dl.ok and len(dl.content) > 80_000:
                        seen_urls.add(vid_url)
                        dst = out_dir / f"broll_{len(saved)}.mp4"
                        dst.write_bytes(dl.content)
                        saved.append(dst)
            except Exception:
                continue
        return saved

    for q in queries:
        if len(saved) >= count:
            break
        try:
            r = requests.get(
                "https://api.pexels.com/videos/search",
                headers={"Authorization": key},
                params={"query": q, "per_page": 6, "size": "medium"},
                timeout=12,
            )
            if not r.ok:
                continue
            for v in r.json().get("videos") or []:
                if len(saved) >= count:
                    break
                files = [f for f in (v.get("video_files") or []) if int(f.get("width") or 0) >= 720 or int(f.get("height") or 0) >= 720]
                files.sort(key=lambda f: int(f.get("width") or 0) + int(f.get("height") or 0))
                if not files:
                    files = v.get("video_files") or []
                vid_url = str(files[0].get("link") or "").strip() if files else ""
                if not vid_url or vid_url in seen_urls:
                    continue
                dl = requests.get(vid_url, timeout=30)
                if dl.ok and len(dl.content) > 80_000:
                    seen_urls.add(vid_url)
                    dst = out_dir / f"broll_{len(saved)}.mp4"
                    dst.write_bytes(dl.content)
                    saved.append(dst)
        except Exception:
            continue
    return saved


_DEVA_CONS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "ng",
    "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "ny",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m",
    "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
    "ष": "sh", "स": "s", "ह": "h", "क़": "q", "ख़": "kh",
    "ग़": "gh", "ज़": "z", "ड़": "r", "ढ़": "rh", "फ़": "f",
}
_DEVA_VOWEL_IND = {
    "अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo",
    "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au", "अं": "an", "अः": "ah",
}
_DEVA_MATRA = {
    "ा": "aa", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo",
    "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au",
    "ं": "n", "ँ": "n", "ः": "h", "्": "",
}


def devanagari_to_roman(text: str) -> str:
    """Transliterate any residual Devanagari text cleanly into readable Roman Hindi (Hinglish)."""
    if not text or not any("\u0900" <= c <= "\u097f" for c in text):
        return text
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in _DEVA_VOWEL_IND:
            out.append(_DEVA_VOWEL_IND[ch])
        elif ch in _DEVA_CONS:
            base = _DEVA_CONS[ch]
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt == "्":
                out.append(base)
                i += 1
            elif nxt in _DEVA_MATRA:
                out.append(base + _DEVA_MATRA[nxt])
                i += 1
            elif nxt == "़":  # nukta
                out.append(base)
                i += 1
            else:
                out.append(base + ("a" if i + 1 < n and text[i + 1] not in (" ", ",", ".", "?", "!") else ""))
        elif ch in _DEVA_MATRA:
            out.append(_DEVA_MATRA[ch])
        elif ch in ("।", "॥"):
            out.append(".")
        elif not ("\u0900" <= ch <= "\u097f"):
            out.append(ch)
        i += 1
    return re.sub(r"\s+", " ", "".join(out)).strip()


def transcribe_roman_hindi_lyrics(
    audio_src: Path,
    seek_start: float,
    duration: float,
    *,
    title: str = "",
) -> dict[str, Any] | None:
    """Use Gemini audio understanding to produce clean, synced Roman Hindi (Hinglish) lyric lines."""
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key or not audio_src.is_file():
        return None
    dur = max(3.0, float(duration))
    try:
        with tempfile.TemporaryDirectory() as td:
            mp3_p = Path(td) / "slice.mp3"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-nostdin", "-y",
                    "-ss", f"{max(0.0, seek_start):.3f}", "-t", f"{dur:.3f}",
                    "-i", str(audio_src), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k",
                    str(mp3_p),
                ],
                check=True,
                capture_output=True,
                timeout=45,
            )
            b64 = base64.b64encode(mp3_p.read_bytes()).decode("ascii")
    except Exception as exc:
        log.warning("Roman Hindi audio prep failed: %s", exc)
        return None

    clean_t = re.sub(r"[^a-zA-Z0-9\s|\-&]+", "", title or "").strip()[:80]
    prompt = (
        f"Listen carefully to this Hindi/Bollywood song clip ({clean_t or 'Hindi Mashup'}). "
        "Transcribe ONLY the actually sung vocal lyrics in clean ROMAN HINDI (Hinglish using A-Z Latin letters ONLY, ZERO Devanagari script). "
        f"Group into short 3-6 word poetic lines with accurate start and end timestamps in seconds between 0.0 and {dur:.1f}. "
        "Do NOT invent words during instrumental music parts. "
        "Also pick `hook_start`: the exact start timestamp (in seconds) of the single catchiest, most viral chorus/hook vocal line that leaves at least 18s of song after it (or the first clean vocal line start), and `hook_line`: that 3-6 word Roman Hindi lyric hook. "
        'Return strict JSON: {"hook_start":0.5,"hook_line":"...","lines":[{"start":0.5,"end":3.8,"text":"..."}]}'
    )
    for model_name in ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3-flash-preview", "gemini-2.5-flash-lite"):
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                params={"key": api_key},
                json={
                    "contents": [{"parts": [{"text": prompt}, {"inline_data": {"mime_type": "audio/mp3", "data": b64}}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
                },
                timeout=35,
            )
            if not r.ok:
                continue
            parts = (r.json().get("candidates") or [{}])[0].get("content", {}).get("parts") or []
            raw = "".join(str(p.get("text") or "") for p in parts).strip()
            if not raw:
                continue
            parsed = json.loads(raw)
            rows = parsed if isinstance(parsed, list) else (parsed.get("lines") or parsed.get("segments") or [])
            segs: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    st = max(0.0, float(row.get("start") or 0.0))
                    en = min(dur, max(st + 0.6, float(row.get("end") or (st + 2.5))))
                except (TypeError, ValueError):
                    continue
                txt = devanagari_to_roman(str(row.get("text") or "").strip())
                txt = re.sub(r"[^\x20-\x7e]+", "", txt).strip()
                if txt and st < dur - 0.3:
                    segs.append({"start": round(st, 2), "end": round(en, 2), "text": txt[:64]})
            if segs:
                hook_line = ""
                hook_start = segs[0]["start"]
                if isinstance(parsed, dict):
                    raw_hl = devanagari_to_roman(str(parsed.get("hook_line") or "").strip())
                    hook_line = re.sub(r"[^\x20-\x7e]+", "", raw_hl).strip()[:52]
                    try:
                        hs = float(parsed.get("hook_start"))
                        if 0.0 <= hs < dur - 16.0:
                            hook_start = round(hs, 2)
                    except (TypeError, ValueError):
                        pass
                return {
                    "language": "hi-Latn",
                    "segments": segs,
                    "words": [],
                    "hook_start": hook_start,
                    "hook_line": hook_line or segs[0]["text"],
                }
        except Exception as exc:
            log.warning("Roman Hindi lyrics %s fallback: %s", model_name, exc)
    return None


def _load_music_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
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


def _build_music_overlay_png(
    out_png: Path,
    width: int,
    height: int,
    title: str,
    mood: str,
    *,
    badge_text: str | None = None,
    credit_text: str | None = None,
    with_scrim: bool = False,
) -> Path:
    """Build crisp 9:16 top mood/title card + bottom creator credit overlay (ASCII-safe)."""
    cfg = EMOTION_CONFIG.get(mood, EMOTION_CONFIG["lofi"])
    acc = cfg["accent"]
    raw_badge = badge_text if badge_text else cfg.get("label") or mood.upper()
    mood_text = re.sub(r"[^\x20-\x7e]+", "", str(raw_badge)).strip() or "VIRAL CLIP"
    clean_title = re.sub(r"\s+", " ", devanagari_to_roman(title or "Chillout Mashup")).strip()
    clean_title = re.sub(r"[^\x20-\x7e]+", "", clean_title).strip() or "VIRAL HIGHLIGHT"

    ov = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ov, "RGBA")
    if with_scrim:
        top_h = round(height * 0.24)
        bot_start = round(height * 0.70)
        for y in range(top_h):
            al = int(205 * ((1.0 - y / max(1, top_h)) ** 1.35))
            draw.line([(0, y), (width, y)], fill=(6, 9, 18, al))
        for y in range(bot_start, height):
            al = int(225 * (((y - bot_start) / max(1, height - bot_start)) ** 1.25))
            draw.line([(0, y), (width, y)], fill=(6, 9, 18, al))

    f_badge = _load_music_font(max(24, round(width * 0.026)), bold=True)
    f_title = _load_music_font(max(32, round(width * 0.042)), bold=True)
    f_cred = _load_music_font(max(22, round(width * 0.023)), bold=True)

    # Top mood badge
    top_y = round(height * 0.065)
    tb = draw.textbbox((0, 0), mood_text, font=f_badge)
    pw = (tb[2] - tb[0]) + 54
    px0 = (width - pw) // 2
    draw.rounded_rectangle([px0, top_y, px0 + pw, top_y + 52], radius=26, fill=(10, 12, 24, 210), outline=(*acc, 225), width=2)
    draw.text((px0 + 27, top_y + 12), mood_text, font=f_badge, fill=(*acc, 255))

    # Crisp title below badge (strictly above center video window)
    ty = top_y + 70
    for line in textwrap.wrap(clean_title.upper(), width=28)[:2]:
        lb = draw.textbbox((0, 0), line, font=f_title)
        lx = (width - (lb[2] - lb[0])) // 2
        draw.text((lx + 2, ty + 3), line, font=f_title, fill=(0, 0, 0, 210))
        draw.text((lx, ty), line, font=f_title, fill=(248, 250, 252, 248))
        ty += 52
    bar_w = round(width * 0.22)
    draw.rounded_rectangle([(width - bar_w) // 2, ty + 8, (width + bar_w) // 2, ty + 13], radius=3, fill=(*acc, 230))

    # Bottom credit pill (omitted when credit_text is explicitly empty, e.g. no-logo campaigns)
    raw_cred = "@Atronix_Music  |  ChourshMusic" if credit_text is None else credit_text
    cred = re.sub(r"[^\x20-\x7e]+", " ", str(raw_cred)).strip()[:40]
    if cred:
        cb = draw.textbbox((0, 0), cred, font=f_cred)
        cw = (cb[2] - cb[0]) + 56
        cx0 = (width - cw) // 2
        cy = round(height * 0.878)
        draw.rounded_rectangle([cx0, cy, cx0 + cw, cy + 50], radius=25, fill=(10, 12, 24, 205), outline=(*acc, 150), width=2)
        draw.text((cx0 + 28, cy + 12), cred, font=f_cred, fill=(241, 245, 249, 240))

    ov.save(out_png)
    return out_png


def build_music_glow_clipping_overlay_png(
    out_png: Path,
    width: int,
    height: int,
    title: str,
    watermark_text: str = "@CastVaultHQ | ClipRaag.AI",
) -> Path:
    """Build the Music-inspired glowing badge, title, and bottom credit pill for clipping Shorts."""
    low = (title or "").lower()
    mood = (
        "hype" if any(k in low for k in ("money", "rich", "paid", "crazy", "insane", "win", "million", "billion"))
        else "sad" if any(k in low for k in ("secret", "dark", "lost", "fail", "truth", "never"))
        else "romantic" if any(k in low for k in ("love", "story", "life", "dream"))
        else "lofi"
    )
    badge = (
        "HOT VIRAL MOMENT" if mood == "hype"
        else "UNTOLD TRUTH" if mood == "sad"
        else "MUST WATCH CLIP"
    )
    return _build_music_overlay_png(
        out_png,
        width,
        height,
        title=title,
        mood=mood,
        badge_text=badge,
        credit_text=(watermark_text or "").strip(),
        with_scrim=True,
    )


def generate_3d_music_animation_mp4(
    mood: str,
    duration: float,
    out_mp4: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    fps: int = 24,
) -> Path:
    """Render a smooth full 9:16 aesthetic 2D/3D procedural sky/moon/particle loop (zero black bars)."""
    cfg = EMOTION_CONFIG.get(mood, EMOTION_CONFIG["lofi"])
    top_rgb = np.array(cfg["sky_top"], dtype=np.float32)
    bot_rgb = np.array(cfg["sky_bot"], dtype=np.float32)
    acc_rgb = cfg["accent"]

    rw = max(360, width // 2)
    rh = max(640, height // 2)
    ys = np.linspace(0.0, 1.0, rh, dtype=np.float32)[:, None, None]
    grad = np.clip((1.0 - ys) * top_rgb + ys * bot_rgb, 0, 255).astype(np.uint8)
    base_arr = np.broadcast_to(grad, (rh, rw, 3)).copy()

    rng = np.random.default_rng(42 + sum(ord(c) for c in mood))
    n_stars = 90
    stars_x = rng.uniform(-1.2, 1.2, n_stars)
    stars_y = rng.uniform(-1.2, 1.2, n_stars)
    stars_z = rng.uniform(0.18, 1.0, n_stars)

    n_rain = 55 if mood == "sad" else 26
    rain_x = rng.uniform(0, rw, n_rain)
    rain_y = rng.uniform(0, rh, n_rain)
    rain_sp = rng.uniform(12.0, 22.0, n_rain) if mood == "sad" else rng.uniform(1.6, 4.0, n_rain)

    total_frames = max(24, int(round(max(2.0, duration) * fps)))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{rw}x{rh}", "-r", str(fps), "-i", "-",
        "-vf", f"scale={width}:{height}:flags=lanczos,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        moon_cx, moon_cy = rw // 2, int(rh * 0.36)
        horizon_y = int(rh * 0.72)
        for fi in range(total_frames):
            t = fi / fps
            img = Image.fromarray(base_arr, mode="RGB")
            draw = ImageDraw.Draw(img, "RGBA")

            pulse = 1.0 + 0.05 * math.sin(t * 2.0)
            for rad, alpha in ((int(135 * pulse), 22), (int(96 * pulse), 44), (int(62 * pulse), 120)):
                draw.ellipse([moon_cx - rad, moon_cy - rad, moon_cx + rad, moon_cy + rad], fill=(*acc_rgb, alpha))

            if mood in ("lofi", "hype"):
                vanish_x = rw // 2
                for gi in range(-7, 8):
                    bx = vanish_x + gi * 95
                    draw.line([(vanish_x, horizon_y), (bx, rh)], fill=(*acc_rgb, 65), width=2)
                for hi in range(1, 10):
                    prog = ((hi / 9.0) + (t * 0.30) % (1.0 / 9.0))
                    gy = horizon_y + int((prog ** 2.0) * (rh - horizon_y))
                    if horizon_y <= gy < rh:
                        draw.line([(0, gy), (rw, gy)], fill=(*acc_rgb, int(30 + 75 * prog)), width=1)

            stars_z -= 0.010 if mood != "hype" else 0.018
            reset_mask = stars_z <= 0.06
            if np.any(reset_mask):
                stars_z[reset_mask] = 1.0
                stars_x[reset_mask] = rng.uniform(-1.2, 1.2, int(np.sum(reset_mask)))
                stars_y[reset_mask] = rng.uniform(-1.2, 1.2, int(np.sum(reset_mask)))

            px = rw * 0.5 + (stars_x / stars_z) * (rw * 0.44)
            py = rh * 0.46 + (stars_y / stars_z) * (rh * 0.44)
            for idx in range(n_stars):
                sx, sy, sz = px[idx], py[idx], stars_z[idx]
                if 0 <= sx < rw and 0 <= sy < rh:
                    r_p = max(1, int((1.0 - sz) * 4.5))
                    al = int(min(230, max(35, (1.0 - sz) * 235)))
                    draw.ellipse([sx - r_p, sy - r_p, sx + r_p, sy + r_p], fill=(255, 255, 255, al))

            if mood == "sad":
                rain_y = (rain_y + rain_sp) % rh
                rain_x = (rain_x - rain_sp * 0.22) % rw
                for ri in range(n_rain):
                    rx, ry = rain_x[ri], rain_y[ri]
                    draw.line([(rx, ry), (rx - 4, ry + 18)], fill=(191, 219, 254, 120), width=1)
            else:
                rain_y = (rain_y - rain_sp) % rh
                for ri in range(n_rain):
                    rx = rain_x[ri] + 8.0 * math.sin(t * 1.4 + ri)
                    ry = rain_y[ri]
                    orb_r = 5 + (ri % 8)
                    draw.ellipse([rx - orb_r, ry - orb_r, rx + orb_r, ry + orb_r], fill=(*acc_rgb, 56))

            assert proc.stdin is not None
            proc.stdin.write(img.tobytes())
        if proc.stdin:
            proc.stdin.close()
        rc = proc.wait(timeout=120)
        if rc != 0:
            err = (proc.stderr.read().decode("utf-8", errors="ignore") if proc.stderr else "")[-300:]
            raise RuntimeError(f"3D music animation render failed: {err}")
    except Exception:
        proc.kill()
        raise
    return out_mp4


def fetch_free_aesthetic_clips(
    mood: str,
    out_dir: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    clip_dur: float = 6.0,
) -> list[Path]:
    """Build clean text-free moving HD aesthetic clips from zero-key Wikimedia atmospheric photography."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = EMOTION_CONFIG.get(mood, EMOTION_CONFIG["lofi"])
    hdr = {"User-Agent": "ChourshMusic-Visuals/1.0 (https://clipcraft-ai-studio.pages.dev)"}
    saved: list[Path] = []

    seen_urls: set[str] = set()
    wiki_queries = list(cfg["queries"]) + [
        "rainy night street lights reflection",
        "dark ocean waves twilight",
        "city lights bokeh night",
        "dramatic sunset ocean clouds",
    ]
    for q in wiki_queries:
        if len(saved) >= 5:
            break
        try:
            r = requests.get(
                "https://commons.wikimedia.org/w/api.php",
                headers=hdr,
                params={
                    "action": "query", "generator": "search", "gsrsearch": q,
                    "gsrnamespace": 6, "gsrlimit": 10, "prop": "imageinfo",
                    "iiprop": "url|mime|size", "iiurlwidth": 1280, "format": "json",
                },
                timeout=8,
            )
            if not r.ok:
                continue
            pages = (r.json().get("query") or {}).get("pages") or {}
            for page in pages.values():
                if len(saved) >= 5:
                    break
                tl = str(page.get("title") or "").lower()
                if any(b in tl for b in ("logo", "icon", "diagram", "map", "flag", "chart", "poster", "slide", "text", "newspaper", "screenshot", ".svg")):
                    continue
                info = (page.get("imageinfo") or [{}])[0]
                if str(info.get("mime") or "") not in ("image/jpeg", "image/png"):
                    continue
                w = int(info.get("width") or 0)
                u = str(info.get("thumburl") or info.get("url") or "")
                if w < 700 or not u or u in seen_urls:
                    continue
                img_res = requests.get(u, headers=hdr, timeout=12)
                if not img_res.ok or len(img_res.content) < 25_000:
                    continue
                raw_img = out_dir / f"ph_{len(saved)}.jpg"
                raw_img.write_bytes(img_res.content)
                seen_urls.add(u)
                dst = out_dir / f"free_ph_{len(saved)}.mp4"
                # Fast smooth cinematic horizontal/vertical drift crop at full HD (no slow CPU zoompan)
                dir_x = f"min(iw-{width},t*18)" if (len(saved) % 2 == 0) else f"max(0,(iw-{width})-t*18)"
                subprocess.run(
                    [
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-loop", "1", "-framerate", "24", "-t", f"{clip_dur:.1f}", "-i", str(raw_img),
                        "-vf", (
                            f"scale={width + 180}:{height}:force_original_aspect_ratio=increase,"
                            f"crop={width}:{height}:x='{dir_x}':y='(ih-{height})/2',fps=24,"
                            "eq=brightness=-0.16:contrast=1.08:saturation=0.90,vignette=PI/4,format=yuv420p"
                        ),
                        "-c:v", "libx264", "-preset", "superfast", "-crf", "22", str(dst),
                    ],
                    check=True, capture_output=True, timeout=25,
                )
                if dst.is_file() and dst.stat().st_size > 40_000:
                    saved.append(dst)
        except Exception:
            continue
    return saved


def render_music_visual_short(
    *,
    source_media: Path,
    seek_start: float,
    duration: float,
    title: str,
    lyrics_text: str,
    ass_file: Path | None,
    out_mp4: Path,
    work_dir: Path,
    db_path: Path | None = None,
    broll_override: list[Path] | None = None,
    width: int = 1080,
    height: int = 1920,
    encoder_args: list[str] | None = None,
) -> tuple[str, str]:
    """Build full-bleed 9:16 aesthetic B-roll / real photos+videos Music Short with title badge & Roman Hindi lyrics."""
    mood = detect_music_emotion(title, lyrics_text)
    cfg = EMOTION_CONFIG[mood]
    work_dir.mkdir(parents=True, exist_ok=True)
    dur = max(3.0, float(duration))

    # 1. Extract ONLY the song audio cleanly with smooth studio fade-in & fade-out (never cuts abruptly)
    song_wav = work_dir / "music_audio.wav"
    af_fade_out = max(0.5, dur - 0.95)
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-ss", f"{max(0.0, seek_start):.3f}", "-t", f"{dur:.3f}",
            "-i", str(source_media), "-vn",
            "-af", (
                "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS,"
                "acompressor=threshold=0.14:ratio=2.0:makeup=1.25,alimiter=limit=0.95:level=0,"
                f"afade=t=in:st=0:d=0.35,afade=t=out:st={af_fade_out:.3f}:d=0.95"
            ),
            "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(song_wav),
        ],
        check=True,
        capture_output=True,
        timeout=90,
    )

    overlay_png = _build_music_overlay_png(work_dir / "music_overlay.png", width, height, title, mood)

    # 2. Priority: Pexels/Pixabay clips -> Original 1080p Source Music Video (72% Pro Cinema 9:16) -> Free photos/3D fallback
    broll_clips = list(broll_override) if broll_override else []
    if not broll_clips:
        api_key = lookup_broll_api_key(db_path)
        if api_key:
            broll_clips = fetch_emotional_broll_clips(mood, work_dir / "broll", api_key, count=4)

    has_src_video = False
    if len(broll_clips) < 2 and source_media.is_file():
        try:
            pr = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(source_media)],
                capture_output=True, text=True, timeout=10,
            )
            if pr.returncode == 0 and pr.stdout.strip():
                sw = int(pr.stdout.strip().split(",")[0])
                has_src_video = sw >= 480
        except Exception:
            has_src_video = False

    if len(broll_clips) < 2 and not has_src_video:
        broll_clips.extend(fetch_free_aesthetic_clips(mood, work_dir / "free_broll", width=width, height=height, clip_dur=6.0))

    enc = encoder_args or ["-c:v", "libx264", "-threads", "0", "-preset", "superfast", "-crf", "18", "-maxrate", "12000k", "-bufsize", "24000k"]
    ass_part = ""
    if ass_file and ass_file.is_file():
        ass_esc = str(ass_file.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        ass_part = f",ass=filename='{ass_esc}'"

    grade_vf = cfg["grade_vf"]
    polish_vf = f"{grade_vf},unsharp=3:3:0.55:3:3:0.0"
    v_fade_out = max(0.5, dur - 0.65)

    if len(broll_clips) >= 2:
        mode_used = "pexels_aesthetic_9x16"
        n_shots = max(4, min(10, int(round(dur / 3.5))))
        shot_dur = dur / n_shots
        inputs: list[str] = []
        fc_parts: list[str] = []
        concat_tags: list[str] = []
        for si in range(n_shots):
            clip_p = broll_clips[si % len(broll_clips)]
            inputs.extend(["-stream_loop", "-1", "-t", f"{shot_dur + 0.25:.2f}", "-i", str(clip_p)])
            fc_parts.append(
                f"[{si}:v]scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={width}:{height},fps=30,trim=duration={shot_dur:.2f},setpts=PTS-STARTPTS,setsar=1,format=yuv420p[s{si}];"
            )
            concat_tags.append(f"[s{si}]")
        ov_idx = n_shots
        audio_idx = n_shots + 1
        inputs.extend(["-i", str(overlay_png), "-i", str(song_wav)])
        fc_parts.append(
            f"{''.join(concat_tags)}concat=n={n_shots}:v=1:a=0,"
            f"trim=duration={dur:.2f},setpts=PTS-STARTPTS,{polish_vf},"
            f"fade=t=in:st=0:d=0.40,fade=t=out:st={v_fade_out:.2f}:d=0.65[bg];"
            f"[bg][{ov_idx}:v]overlay=0:0{ass_part},setsar=1,format=yuv420p[vout]"
        )
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            *inputs,
            "-filter_complex", "".join(fc_parts),
            "-map", "[vout]", "-map", f"{audio_idx}:a",
            "-t", f"{dur:.2f}",
            *enc, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart",
            str(out_mp4),
        ]
    elif has_src_video:
        mode_used = "source_pro_cinema_9x16"
        fg_h = round(height * 0.44) & ~1
        fg_y = round(height * 0.22) & ~1
        fc = (
            "[0:v]split=2[vbg][vfg];"
            f"[vbg]scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{height},boxblur=28:5,eq=brightness=-0.26:saturation=0.88[blurred];"
            f"[vfg]crop=iw*0.86:ih*0.86:iw*0.07:ih*0.07,scale={width}:{fg_h}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{fg_h},{polish_vf}[sharp];"
            f"[blurred][sharp]overlay=0:{fg_y},fps=30,fade=t=in:st=0:d=0.40,fade=t=out:st={v_fade_out:.2f}:d=0.65[bg];"
            f"[bg][1:v]overlay=0:0{ass_part},setsar=1,format=yuv420p[vout]"
        )
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-ss", f"{max(0.0, seek_start):.3f}", "-t", f"{dur:.3f}", "-i", str(source_media),
            "-i", str(overlay_png), "-i", str(song_wav),
            "-filter_complex", fc,
            "-map", "[vout]", "-map", "2:a",
            "-t", f"{dur:.2f}",
            *enc, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart",
            str(out_mp4),
        ]
    else:
        mode_used = "procedural_3d_9x16"
        anim_mp4 = work_dir / "anim_3d_9x16.mp4"
        generate_3d_music_animation_mp4(mood, dur, anim_mp4, width=width, height=height, fps=24)
        fc = (
            f"[0:v]fps=30,{polish_vf},fade=t=in:st=0:d=0.40,fade=t=out:st={v_fade_out:.2f}:d=0.65[bg];"
            f"[bg][1:v]overlay=0:0{ass_part},setsar=1,format=yuv420p[vout]"
        )
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-i", str(anim_mp4), "-i", str(overlay_png), "-i", str(song_wav),
            "-filter_complex", fc,
            "-map", "[vout]", "-map", "2:a",
            "-t", f"{dur:.2f}",
            *enc, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart",
            str(out_mp4),
        ]

    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=240)
    return mood, mode_used
