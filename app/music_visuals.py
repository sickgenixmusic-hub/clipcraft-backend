"""Emotion-aware Aesthetic Music Short Engine (23M-style 1:1 square B-roll on black 9:16 + clean centered lyrics)."""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import requests
from PIL import Image, ImageDraw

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


def generate_3d_music_animation_mp4(
    mood: str,
    duration: float,
    out_mp4: Path,
    *,
    size: int = 1080,
    fps: int = 24,
) -> Path:
    """Render a smooth 1:1 aesthetic 2D/3D procedural sky/moon/particle loop at `size x size`."""
    cfg = EMOTION_CONFIG.get(mood, EMOTION_CONFIG["lofi"])
    top_rgb = np.array(cfg["sky_top"], dtype=np.float32)
    bot_rgb = np.array(cfg["sky_bot"], dtype=np.float32)
    acc_rgb = cfg["accent"]

    rs = max(360, size // 2)
    ys = np.linspace(0.0, 1.0, rs, dtype=np.float32)[:, None, None]
    grad = np.clip((1.0 - ys) * top_rgb + ys * bot_rgb, 0, 255).astype(np.uint8)
    base_arr = np.broadcast_to(grad, (rs, rs, 3)).copy()

    rng = np.random.default_rng(42 + sum(ord(c) for c in mood))
    n_stars = 75
    stars_x = rng.uniform(-1.2, 1.2, n_stars)
    stars_y = rng.uniform(-1.2, 1.2, n_stars)
    stars_z = rng.uniform(0.18, 1.0, n_stars)

    n_rain = 48 if mood == "sad" else 22
    rain_x = rng.uniform(0, rs, n_rain)
    rain_y = rng.uniform(0, rs, n_rain)
    rain_sp = rng.uniform(12.0, 22.0, n_rain) if mood == "sad" else rng.uniform(1.6, 4.0, n_rain)

    total_frames = max(24, int(round(max(2.0, duration) * fps)))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{rs}x{rs}", "-r", str(fps), "-i", "-",
        "-vf", f"scale={size}:{size}:flags=lanczos,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        moon_cx, moon_cy = rs // 2, int(rs * 0.34)
        horizon_y = int(rs * 0.68)
        for fi in range(total_frames):
            t = fi / fps
            img = Image.fromarray(base_arr, mode="RGB")
            draw = ImageDraw.Draw(img, "RGBA")

            pulse = 1.0 + 0.05 * math.sin(t * 2.0)
            for rad, alpha in ((int(115 * pulse), 22), (int(82 * pulse), 44), (int(54 * pulse), 120)):
                draw.ellipse([moon_cx - rad, moon_cy - rad, moon_cx + rad, moon_cy + rad], fill=(*acc_rgb, alpha))

            if mood in ("lofi", "hype"):
                vanish_x = rs // 2
                for gi in range(-6, 7):
                    bx = vanish_x + gi * 95
                    draw.line([(vanish_x, horizon_y), (bx, rs)], fill=(*acc_rgb, 65), width=2)
                for hi in range(1, 10):
                    prog = ((hi / 9.0) + (t * 0.30) % (1.0 / 9.0))
                    gy = horizon_y + int((prog ** 2.0) * (rs - horizon_y))
                    if horizon_y <= gy < rs:
                        draw.line([(0, gy), (rs, gy)], fill=(*acc_rgb, int(30 + 75 * prog)), width=1)

            stars_z -= 0.010 if mood != "hype" else 0.018
            reset_mask = stars_z <= 0.06
            if np.any(reset_mask):
                stars_z[reset_mask] = 1.0
                stars_x[reset_mask] = rng.uniform(-1.2, 1.2, int(np.sum(reset_mask)))
                stars_y[reset_mask] = rng.uniform(-1.2, 1.2, int(np.sum(reset_mask)))

            px = rs * 0.5 + (stars_x / stars_z) * (rs * 0.42)
            py = rs * 0.46 + (stars_y / stars_z) * (rs * 0.42)
            for idx in range(n_stars):
                sx, sy, sz = px[idx], py[idx], stars_z[idx]
                if 0 <= sx < rs and 0 <= sy < rs:
                    r_p = max(1, int((1.0 - sz) * 4.5))
                    al = int(min(230, max(35, (1.0 - sz) * 235)))
                    draw.ellipse([sx - r_p, sy - r_p, sx + r_p, sy + r_p], fill=(255, 255, 255, al))

            if mood == "sad":
                rain_y = (rain_y + rain_sp) % rs
                rain_x = (rain_x - rain_sp * 0.22) % rs
                for ri in range(n_rain):
                    rx, ry = rain_x[ri], rain_y[ri]
                    draw.line([(rx, ry), (rx - 4, ry + 16)], fill=(191, 219, 254, 120), width=1)
            else:
                rain_y = (rain_y - rain_sp) % rs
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
    """Build 23M-style 1:1 aesthetic B-roll / 3D music Short on pure black 9:16 letterbox with clean centered lyrics."""
    mood = detect_music_emotion(title, lyrics_text)
    cfg = EMOTION_CONFIG[mood]
    work_dir.mkdir(parents=True, exist_ok=True)
    dur = max(3.0, float(duration))
    sq = min(width, round(width * 1.0))  # 1080x1080 centered 1:1 square window
    pad_y = max(0, (height - sq) // 2)

    # 1. Extract ONLY the song audio cleanly (discard original video!)
    song_wav = work_dir / "music_audio.wav"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-ss", f"{max(0.0, seek_start):.3f}", "-t", f"{dur:.3f}",
            "-i", str(source_media), "-vn",
            "-af", "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS,acompressor=threshold=0.14:ratio=2.0:makeup=1.25,alimiter=limit=0.95:level=0",
            "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(song_wav),
        ],
        check=True,
        capture_output=True,
        timeout=90,
    )

    # 2. Gather emotional Pexels/Pixabay clips OR render 1:1 procedural 2D/3D sky/particle animation
    broll_clips = list(broll_override) if broll_override else []
    if not broll_clips:
        api_key = lookup_broll_api_key(db_path)
        if api_key:
            broll_clips = fetch_emotional_broll_clips(mood, work_dir / "broll", api_key, count=4)

    enc = encoder_args or ["-c:v", "libx264", "-threads", "0", "-preset", "superfast", "-crf", "16", "-maxrate", "16000k", "-bufsize", "32000k"]
    ass_part = ""
    if ass_file and ass_file.is_file():
        ass_esc = str(ass_file.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        ass_part = f",ass=filename='{ass_esc}'"

    grade_vf = cfg["grade_vf"]
    polish_vf = f"{grade_vf},unsharp=5:5:0.80:3:3:0.35"

    # Brief 1.1s pure-black opening hook fade-in ("This lyrics 🫶<<<<" aesthetic vibe) + centered 1:1 square on pure black 9:16
    if len(broll_clips) >= 2:
        mode_used = "pexels_aesthetic_square"
        n_shots = max(4, min(10, int(round(dur / 2.6))))
        shot_dur = dur / n_shots
        inputs: list[str] = []
        fc_parts: list[str] = []
        concat_tags: list[str] = []
        for si in range(n_shots):
            clip_p = broll_clips[si % len(broll_clips)]
            inputs.extend(["-stream_loop", "-1", "-t", f"{shot_dur + 0.25:.2f}", "-i", str(clip_p)])
            fc_parts.append(
                f"[{si}:v]scale={sq}:{sq}:force_original_aspect_ratio=increase:flags=lanczos+accurate_rnd+full_chroma_int,"
                f"crop={sq}:{sq},fps=30,trim=duration={shot_dur:.2f},setpts=PTS-STARTPTS,setsar=1,format=yuv420p[s{si}];"
            )
            concat_tags.append(f"[s{si}]")
        audio_idx = n_shots
        inputs.extend(["-i", str(song_wav)])
        fc_parts.append(
            f"{''.join(concat_tags)}concat=n={n_shots}:v=1:a=0,"
            f"trim=duration={dur:.2f},setpts=PTS-STARTPTS,{polish_vf},"
            f"fade=t=in:st=0:d=0.45,"
            f"pad={width}:{height}:0:{pad_y}:black"
            f"{ass_part},setsar=1,format=yuv420p[vout]"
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
    else:
        mode_used = "procedural_3d_aesthetic_square"
        anim_mp4 = work_dir / "anim_3d_sq.mp4"
        generate_3d_music_animation_mp4(mood, dur, anim_mp4, size=sq, fps=24)
        fc = (
            f"[0:v]fps=30,{polish_vf},fade=t=in:st=0:d=0.45,"
            f"pad={width}:{height}:0:{pad_y}:black"
            f"{ass_part},setsar=1,format=yuv420p[vout]"
        )
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-i", str(anim_mp4), "-i", str(song_wav),
            "-filter_complex", fc,
            "-map", "[vout]", "-map", "1:a",
            "-t", f"{dur:.2f}",
            *enc, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart",
            str(out_mp4),
        ]

    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=240)
    return mood, mode_used
