"""Emotion-aware Music Short Engine: Audio-only extraction + Pexels/Pixabay B-roll or 2D/3D procedural animation."""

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
            "sad rain night street neon",
            "lonely person rain window",
            "dark ocean waves night",
            "empty city street rain night",
        ],
        "sky_top": (8, 14, 34),
        "sky_bot": (18, 36, 68),
        "accent": (96, 165, 250),
        "wave_hex": "0x60A5FA",
        "grade_vf": "eq=contrast=1.08:saturation=0.72:brightness=-0.04,colorbalance=bs=0.08:gs=0.02:rs=-0.04",
        "keywords": (
            "sad", "heartbreak", "missing", "ek tarfa", "agar tum", "dard", "bewafa",
            "alone", "broken", "judai", "yaad", "cry", "pain", "tute", "tanhai",
            "ashq", "aansu", "emotional", "breakup", "gham", "adhoora",
        ),
    },
    "romantic": {
        "label": "💖 ROMANTIC VIBES",
        "queries": [
            "romantic couple sunset silhouette",
            "night city lights bokeh",
            "couple walking beach sunset",
            "starry night moonlight sky",
        ],
        "sky_top": (32, 12, 36),
        "sky_bot": (84, 24, 58),
        "accent": (251, 113, 133),
        "wave_hex": "0xFB7185",
        "grade_vf": "eq=contrast=1.08:saturation=1.18:brightness=0.02,colorbalance=rs=0.07:gs=0.02:bs=-0.02",
        "keywords": (
            "love", "ishq", "pyaar", "pyar", "romantic", "mohabbat", "dream",
            "haqeeqat", "naina", "haseen", "dil", "sanam", "chand", "tere", "mera",
        ),
    },
    "lofi": {
        "label": "🌙 LOFI NIGHT MIX",
        "queries": [
            "aesthetic night drive neon",
            "rain on window night lights",
            "tokyo night neon street",
            "cozy night city lights",
        ],
        "sky_top": (14, 10, 38),
        "sky_bot": (44, 20, 78),
        "accent": (167, 139, 250),
        "wave_hex": "0xA78BFA",
        "grade_vf": "eq=contrast=1.06:saturation=1.08:brightness=-0.02,colorbalance=rs=0.04:bs=0.07:gm=-0.02",
        "keywords": (
            "lofi", "lo-fi", "chillout", "chill", "slowed", "reverb", "night",
            "mashup", "acoustic", "unplugged", "ambient",
        ),
    },
    "hype": {
        "label": "⚡ BASS & REMIX",
        "queries": [
            "concert stage neon lights",
            "night sports car city neon",
            "abstract neon laser tunnel",
            "dj club lights smoke",
        ],
        "sky_top": (18, 10, 22),
        "sky_bot": (64, 18, 28),
        "accent": (250, 204, 21),
        "wave_hex": "0xFACC15",
        "grade_vf": "eq=contrast=1.14:saturation=1.24:brightness=0.01,colorbalance=rs=0.04:gs=0.01:bs=-0.02",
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
    count: int = 3,
) -> list[Path]:
    """Fetch up to `count` vertical/HD emotional video clips from Pixabay or Pexels."""
    key = (api_key or "").strip()
    if not key:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = EMOTION_CONFIG.get(mood, EMOTION_CONFIG["lofi"])
    queries = cfg["queries"]
    seen_urls: set[str] = set()
    saved: list[Path] = []

    if "-" in key:
        # Pixabay API key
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

    # Pexels Videos API (portrait orientation preferred for 9:16 Shorts!)
    for q in queries:
        if len(saved) >= count:
            break
        try:
            r = requests.get(
                "https://api.pexels.com/videos/search",
                headers={"Authorization": key},
                params={"query": q, "orientation": "portrait", "per_page": 6, "size": "medium"},
                timeout=12,
            )
            if not r.ok:
                continue
            for v in r.json().get("videos") or []:
                if len(saved) >= count:
                    break
                files = [f for f in (v.get("video_files") or []) if int(f.get("height") or 0) >= 720]
                files.sort(key=lambda f: int(f.get("height") or 0))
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
    width: int = 1080,
    height: int = 1920,
    fps: int = 24,
) -> Path:
    """Render a smooth 2D/3D procedural animated background (3D depth particles, horizon grid/rain/bokeh) at 1080x1920."""
    cfg = EMOTION_CONFIG.get(mood, EMOTION_CONFIG["lofi"])
    top_rgb = np.array(cfg["sky_top"], dtype=np.float32)
    bot_rgb = np.array(cfg["sky_bot"], dtype=np.float32)
    acc_rgb = cfg["accent"]

    # Build base gradient at half-res (540x960) for crisp fast rendering, then FFmpeg lanczos-upscales to 1080x1920
    rw, rh = max(360, width // 2), max(640, height // 2)
    ys = np.linspace(0.0, 1.0, rh, dtype=np.float32)[:, None, None]
    grad = np.clip((1.0 - ys) * top_rgb + ys * bot_rgb, 0, 255).astype(np.uint8)
    base_arr = np.broadcast_to(grad, (rh, rw, 3)).copy()

    rng = np.random.default_rng(42 + sum(ord(c) for c in mood))
    n_stars = 90
    stars_x = rng.uniform(-1.2, 1.2, n_stars)
    stars_y = rng.uniform(-1.4, 1.2, n_stars)
    stars_z = rng.uniform(0.15, 1.0, n_stars)

    n_rain = 55 if mood == "sad" else 28
    rain_x = rng.uniform(0, rw, n_rain)
    rain_y = rng.uniform(0, rh, n_rain)
    rain_sp = rng.uniform(14.0, 26.0, n_rain) if mood == "sad" else rng.uniform(2.0, 5.0, n_rain)

    total_frames = max(24, int(round(max(2.0, duration) * fps)))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{rw}x{rh}", "-r", str(fps), "-i", "-",
        "-vf", f"scale={width}:{height}:flags=lanczos,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        horizon_y = int(rh * 0.56)
        moon_cx, moon_cy = rw // 2, int(rh * 0.28)
        for fi in range(total_frames):
            t = fi / fps
            img = Image.fromarray(base_arr, mode="RGB")
            draw = ImageDraw.Draw(img, "RGBA")

            # Glowing retro moon / radial halo
            pulse = 1.0 + 0.06 * math.sin(t * 2.2)
            for rad, alpha in ((int(128 * pulse), 24), (int(92 * pulse), 48), (int(62 * pulse), 130)):
                draw.ellipse(
                    [moon_cx - rad, moon_cy - rad, moon_cx + rad, moon_cy + rad],
                    fill=(*acc_rgb, alpha),
                )

            # 3D perspective receding synthwave / horizon grid (for lofi & hype) or calm water reflections
            if mood in ("lofi", "hype"):
                vanish_x = rw // 2
                for gi in range(-7, 8):
                    bx = vanish_x + gi * 95
                    draw.line([(vanish_x, horizon_y), (bx, rh)], fill=(*acc_rgb, 70), width=2)
                for hi in range(1, 12):
                    prog = ((hi / 11.0) + (t * 0.35) % (1.0 / 11.0))
                    gy = horizon_y + int((prog ** 2.1) * (rh - horizon_y))
                    if horizon_y <= gy < rh:
                        draw.line([(0, gy), (rw, gy)], fill=(*acc_rgb, int(35 + 85 * prog)), width=1)

            # 3D depth starfield / flying particles (perspective projection x/z, y/z)
            stars_z -= 0.012 if mood != "hype" else 0.022
            reset_mask = stars_z <= 0.06
            if np.any(reset_mask):
                stars_z[reset_mask] = 1.0
                stars_x[reset_mask] = rng.uniform(-1.2, 1.2, int(np.sum(reset_mask)))
                stars_y[reset_mask] = rng.uniform(-1.4, 1.2, int(np.sum(reset_mask)))

            px = rw * 0.5 + (stars_x / stars_z) * (rw * 0.42)
            py = rh * 0.42 + (stars_y / stars_z) * (rh * 0.36)
            for idx in range(n_stars):
                sx, sy, sz = px[idx], py[idx], stars_z[idx]
                if 0 <= sx < rw and 0 <= sy < rh:
                    r_p = max(1, int((1.0 - sz) * 5.0))
                    al = int(min(235, max(40, (1.0 - sz) * 240)))
                    draw.ellipse([sx - r_p, sy - r_p, sx + r_p, sy + r_p], fill=(255, 255, 255, al))

            # Emotion-specific 2D/3D foreground motion: diagonal rain (sad) or floating glowing bokeh orbs
            if mood == "sad":
                rain_y = (rain_y + rain_sp) % rh
                rain_x = (rain_x - rain_sp * 0.22) % rw
                for ri in range(n_rain):
                    rx, ry = rain_x[ri], rain_y[ri]
                    draw.line([(rx, ry), (rx - 4, ry + 18)], fill=(191, 219, 254, 125), width=1)
            else:
                rain_y = (rain_y - rain_sp) % rh
                for ri in range(n_rain):
                    rx = rain_x[ri] + 10.0 * math.sin(t * 1.4 + ri)
                    ry = rain_y[ri]
                    orb_r = 6 + (ri % 10)
                    draw.ellipse([rx - orb_r, ry - orb_r, rx + orb_r, ry + orb_r], fill=(*acc_rgb, 62))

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
    """Build a 100% original 9:16 music Short using ONLY the song audio + emotional Pexels B-roll or 3D animation.

    Returns (emotion_name, visual_mode_used).
    """
    mood = detect_music_emotion(title, lyrics_text)
    cfg = EMOTION_CONFIG[mood]
    work_dir.mkdir(parents=True, exist_ok=True)
    dur = max(3.0, float(duration))

    # 1. Extract ONLY the song audio slice cleanly (discard original video!)
    song_wav = work_dir / "music_audio.wav"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-ss", f"{max(0.0, seek_start):.3f}", "-t", f"{dur:.3f}",
            "-i", str(source_media), "-vn",
            "-af", "aresample=async=1:first_pts=0,asetpts=PTS-STARTPTS,acompressor=threshold=0.14:ratio=2.0:makeup=1.3,alimiter=limit=0.95:level=0",
            "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(song_wav),
        ],
        check=True,
        capture_output=True,
        timeout=90,
    )

    # 2. Gather emotional Pexels/Pixabay clips OR render 2D/3D procedural animation
    broll_clips = list(broll_override) if broll_override else []
    if not broll_clips:
        api_key = lookup_broll_api_key(db_path)
        if api_key:
            broll_clips = fetch_emotional_broll_clips(mood, work_dir / "broll", api_key, count=3)

    enc = encoder_args or ["-c:v", "libx264", "-threads", "0", "-preset", "superfast", "-crf", "16", "-maxrate", "16000k", "-bufsize", "32000k"]
    ass_part = ""
    if ass_file and ass_file.is_file():
        ass_esc = str(ass_file.resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        ass_part = f",ass=filename='{ass_esc}'"

    # Live glowing audio-reactive waveform overlay near bottom-middle (y ~ 71%)
    wave_h = max(90, round(height * 0.065))
    wave_y = round(height * 0.71)
    wave_col = cfg["wave_hex"]
    grade_vf = cfg["grade_vf"]
    polish_vf = f"{grade_vf},unsharp=5:5:0.85:3:3:0.40,vignette=PI/5"

    if len(broll_clips) >= 2:
        mode_used = "pexels_emotional_broll"
        n_shots = min(4, max(3, len(broll_clips)))
        xf_dur = 0.45
        seg_dur = (dur + xf_dur * (n_shots - 1)) / n_shots
        inputs: list[str] = []
        fc_parts: list[str] = []
        for si in range(n_shots):
            clip_p = broll_clips[si % len(broll_clips)]
            inputs.extend(["-stream_loop", "-1", "-t", f"{seg_dur + 0.3:.2f}", "-i", str(clip_p)])
            fc_parts.append(
                f"[{si}:v]scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos+accurate_rnd+full_chroma_int,"
                f"crop={width}:{height},fps=30,trim=duration={seg_dur:.2f},setpts=PTS-STARTPTS,setsar=1,settb=AVTB,format=yuv420p[s{si}];"
            )
        audio_idx = n_shots
        inputs.extend(["-i", str(song_wav)])
        cur_lbl = "s0"
        cur_end = seg_dur
        transitions = ("dissolve", "fadeblack", "slideleft", "wipeup")
        for si in range(1, n_shots):
            off = max(0.2, cur_end - xf_dur)
            next_lbl = f"m{si}"
            fc_parts.append(f"[{cur_lbl}][s{si}]xfade=transition={transitions[si % len(transitions)]}:duration={xf_dur:.2f}:offset={off:.2f}[{next_lbl}];")
            cur_lbl = next_lbl
            cur_end = off + seg_dur
        fc_parts.append(
            f"[{cur_lbl}]trim=duration={dur:.2f},setpts=PTS-STARTPTS,{polish_vf}[bg];"
            f"[{audio_idx}:a]showwaves=s={width}x{wave_h}:mode=cline:rate=30:colors={wave_col}@0.82,format=rgba[wv];"
            f"[bg][wv]overlay=0:{wave_y}{ass_part},setsar=1,format=yuv420p[vout]"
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
        mode_used = "procedural_3d_animation"
        anim_mp4 = work_dir / "anim_3d_base.mp4"
        generate_3d_music_animation_mp4(mood, dur, anim_mp4, width=width, height=height, fps=24)
        fc = (
            f"[0:v]fps=30,{polish_vf}[bg];"
            f"[1:a]showwaves=s={width}x{wave_h}:mode=cline:rate=30:colors={wave_col}@0.85,format=rgba[wv];"
            f"[bg][wv]overlay=0:{wave_y}{ass_part},setsar=1,format=yuv420p[vout]"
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
