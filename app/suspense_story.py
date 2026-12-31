"""Next-Level Multi-Character Suspense & Moral-Dilemma Story Engine (EN / HI / GU).

Outperforms standard single-narrator story generators with:
- Persistent Character & World Consistency Bible injected into every AI visual prompt
- Multi-speaker dialogue cast (Narrator, Father, Mother, Child, Stranger) with rate/pitch prosody
- 6-beat high-retention dilemma arc (Hook -> Buildup -> Escalation -> A/B Dilemma -> Real Safety Twist -> Comment-Bait Finale)
- Procedural copyright-free suspense drone BGM & tension hit SFX synthesized via FFmpeg lavfi
- Full 3-language support: English (en), Hindi/Hinglish (hi), and Gujarati (gu)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("creator_studio.suspense")

STORY_MODES = [
    {"id": "documentary", "label": "Documentary (BitLore — Single Narrator)"},
    {"id": "suspense_story", "label": "Suspense Story (Kaagaz+ — Multi-Voice Cast & Dilemma)"},
]
VALID_STORY_MODES = {m["id"] for m in STORY_MODES}

ANIMATE_3D_MODES = [
    {"id": "hook_only", "label": "Hook 3D AI Video + Free 3D Camera (Recommended)"},
    {"id": "all_scenes", "label": "All Scenes AI 3D Video (Fal.ai Wan/Kling — Max Quality)"},
    {"id": "camera_3d_free", "label": "Free 3D Camera Rig Only (₹0 API Cost)"},
]
VALID_ANIMATE_3D_MODES = {m["id"] for m in ANIMATE_3D_MODES}

VIRAL_SCENARIO_PRESETS = [
    {"label": "11:40 PM Child Left on Station (Sec 141)", "topic": "Raat 11:40, Bachcha Station Pe Chhoot Gaya: Chain Kheenchoge Ya Nahi? (Indian Railways Section 141)"},
    {"label": "2 AM Highway Car Stall (1033)", "topic": "2 AM Highway Breakdown: Step Out or Stay Locked Inside? (Helpline 1033)"},
    {"label": "ATM / UPI Fraud Golden Hour (1930)", "topic": "Rs 50,000 Gone From Account at Midnight: Wait Till Morning or Call 1930?"},
    {"label": "3 AM Knock on Door (112)", "topic": "3 AM Stranger Knocking on Your Apartment Door: Open or Call 112?"},
    {"label": "Elevator Stuck Alone", "topic": "Elevator Stuck Between Floors at Midnight: Pry Doors or Wait?"},
    {"label": "Police Refuses FIR (Zero FIR)", "topic": "Midnight Crime in Another City — Police Refuse Report: Leave or Demand Zero FIR?"},
]

# Multi-speaker voice matrix: (edge_voice, rate, pitch)
CAST_PROFILES: dict[str, dict[str, tuple[str, str, str]]] = {
    "en": {
        "NARRATOR": ("en-US-AndrewNeural", "-3%", "-2Hz"),
        "FATHER": ("en-US-GuyNeural", "+2%", "-1Hz"),
        "MOTHER": ("en-US-AriaNeural", "+2%", "+2Hz"),
        "CHILD": ("en-US-AnaNeural", "+4%", "+6Hz"),
        "STRANGER": ("en-US-ChristopherNeural", "-10%", "-8Hz"),
    },
    "hi": {
        "NARRATOR": ("hi-IN-MadhurNeural", "-4%", "-3Hz"),
        "FATHER": ("hi-IN-MadhurNeural", "+4%", "+1Hz"),
        "MOTHER": ("hi-IN-SwaraNeural", "+2%", "+1Hz"),
        "CHILD": ("hi-IN-SwaraNeural", "+10%", "+14Hz"),
        "STRANGER": ("hi-IN-MadhurNeural", "-12%", "-10Hz"),
    },
    "gu": {
        "NARRATOR": ("gu-IN-NiranjanNeural", "-4%", "-3Hz"),
        "FATHER": ("gu-IN-NiranjanNeural", "+4%", "+1Hz"),
        "MOTHER": ("gu-IN-DhwaniNeural", "+2%", "+1Hz"),
        "CHILD": ("gu-IN-DhwaniNeural", "+10%", "+14Hz"),
        "STRANGER": ("gu-IN-NiranjanNeural", "-12%", "-10Hz"),
    },
}

STYLE_LOCK_PROMPTS = {
    "3d_cinema": (
        "stylized 3D animated cinematic thriller film frame (Pixar-meets-Unreal Engine 5 HDR night lighting), "
        "expressive stylized characters, volumetric fog, wet asphalt reflections, dramatic rim lighting, shallow depth of field, NO text, NO watermark"
    ),
    "animoney_2d": (
        "dramatic 2D bold-ink graphic novel thriller illustration, thick ink outlines, high-contrast cel-shaded shadows, "
        "moody amber and teal night palette, expressive character silhouettes, NO text, NO speech bubbles"
    ),
    "2d_graphic": (
        "high-contrast 2D stylized thriller comic scene, moody atmospheric night lighting, sharp rim lights, expressive characters, NO text"
    ),
    "hybrid": (
        "photorealistic moody cinematic thriller still, rain-slicked night ambience, dramatic shadows, shallow depth of field, NO text"
    ),
}


def normalize_story_mode(mode: str | None) -> str:
    m = str(mode or "documentary").strip().lower()
    return m if m in VALID_STORY_MODES else "documentary"


def normalize_animate_3d_mode(mode: str | None) -> str:
    m = str(mode or "hook_only").strip().lower()
    return m if m in VALID_ANIMATE_3D_MODES else "hook_only"


def _load_hud_font(size: int, text: str = "", bold: bool = True) -> Any:
    """Load Unicode-safe font for Devanagari, Gujarati, and Latin HUD overlays."""
    from PIL import ImageFont

    has_devanagari = any("\u0900" <= ch <= "\u097f" for ch in text)
    has_gujarati = any("\u0a80" <= ch <= "\u0aff" for ch in text)
    candidates: list[tuple[str, int]] = []
    if has_gujarati:
        candidates += [
            (r"C:\Windows\Fonts\shrutib.ttf" if bold else r"C:\Windows\Fonts\shruti.ttf", 0),
            (r"C:\Windows\Fonts\Nirmala.ttc", 1 if bold else 0),
            ("/usr/share/fonts/truetype/noto/NotoSansGujarati-Bold.ttf", 0),
            ("/usr/share/fonts/truetype/noto/NotoSansGujarati-Regular.ttf", 0),
            ("/usr/share/fonts/truetype/lohit-gujarati/Lohit-Gujarati.ttf", 0),
        ]
    elif has_devanagari:
        candidates += [
            (r"C:\Windows\Fonts\mangalb.ttf" if bold else r"C:\Windows\Fonts\mangal.ttf", 0),
            (r"C:\Windows\Fonts\Nirmala.ttc", 1 if bold else 0),
            ("/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf", 0),
            ("/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf", 0),
            ("/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf", 0),
        ]
    candidates += (
        [
            ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
            (r"C:\Windows\Fonts\segoeuib.ttf", 0),
            (r"C:\Windows\Fonts\arialbd.ttf", 0),
        ]
        if bold
        else [
            ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
            (r"C:\Windows\Fonts\segoeui.ttf", 0),
            (r"C:\Windows\Fonts\arial.ttf", 0),
        ]
    )
    for path, idx in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size, index=idx)
            except Exception:
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    continue
    return ImageFont.load_default()


def _has_indic_script(text: str) -> bool:
    return any("\u0900" <= ch <= "\u0aff" for ch in (text or ""))


def _ass_esc_hud(text: str) -> str:
    return str(text or "").replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def _write_hud_ass(
    out_ass: Path,
    entries: list[tuple[int, int, str, int, str, int]],
    *,
    width: int = 1280,
    height: int = 720,
    font_name: str = "Nirmala UI",
    duration: float = 10.0,
) -> Path | None:
    """Write a libass overlay file so Hindi/Gujarati HUD labels render with full HarfBuzz/DirectWrite shaping."""
    if not entries:
        out_ass.unlink(missing_ok=True)
        return None
    end_h = int(duration // 3600)
    end_m = int((duration % 3600) // 60)
    end_s = duration % 60
    end_ts = f"{end_h}:{end_m:02d}:{end_s:05.2f}"
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: HudText,{font_name},22,&H00FFFFFF,&H00FFFFFF,&H00080C18,&H80000000,-1,0,0,0,100,100,0,0,1,1.6,0.8,5,0,0,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for cx, cy, txt, size, color_ass, align in entries:
        safe = _ass_esc_hud(txt)
        lines.append(
            f"Dialogue: 5,0:00:00.00,{end_ts},HudText,,0,0,0,,{{\\an{align}\\pos({cx},{cy})\\fs{size}\\c{color_ass}}}{safe}"
        )
    out_ass.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_ass


def render_scene_hud_png(
    out_png: Path,
    *,
    width: int = 1280,
    height: int = 720,
    stat_badge: str = "",
    chapter: str = "",
    is_dilemma: bool = False,
    language: str = "en",
    option_a: str = "",
    option_b: str = "",
    law_rule: str = "",
    duration: float = 10.0,
) -> Path:
    """Render sleek glowing HUD pill shapes (PNG) + companion shaping-perfect ASS file for Hindi/Gujarati text."""
    from PIL import Image, ImageDraw, features

    use_ass_for_indic = not features.check("raqm")
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    ass_entries: list[tuple[int, int, str, int, str, int]] = []

    def _est_text_w(txt: str, fsize: int) -> tuple[int, int]:
        f = _load_hud_font(fsize, txt, bold=True)
        bb = draw.textbbox((0, 0), txt, font=f)
        tw = bb[2] - bb[0]
        th = max(fsize, bb[3] - bb[1])
        if _has_indic_script(txt):
            # Indic conjuncts slightly narrower/wider conservatively so pill never clips
            tw = max(tw, int(len(txt) * fsize * 0.56))
        return tw, th

    badge_txt = re.sub(r"\s+", " ", str(stat_badge or "").strip())[:24].upper()
    chap_txt = re.sub(r"\s+", " ", str(chapter or "").strip())[:32]
    if badge_txt or chap_txt:
        px, py = 34, 28
        pill_text = f"●  {badge_txt}" if badge_txt else chap_txt
        f_badge = _load_hud_font(20, pill_text, bold=True)
        tw, th = _est_text_w(pill_text, 20)
        pill_h = th + 20
        is_alert = any(k in badge_txt for k in ("DANGER", "VS", "ALERT", "AM", "PM", "CALL", "1033", "911", "112", "139", "1930", "SEC", "ACT", "LAW", "FIR"))
        bg_col = (210, 32, 32, 235) if is_alert else (15, 23, 42, 225)
        border_col = (254, 202, 202, 230) if is_alert else (250, 204, 21, 220)
        draw.rounded_rectangle([px, py, px + tw + 34, py + pill_h], radius=12, fill=bg_col, outline=border_col, width=2)
        if use_ass_for_indic and _has_indic_script(pill_text):
            ass_entries.append((px + (tw + 34) // 2, py + pill_h // 2 + 1, pill_text, 22, "&H00FFFFFF", 5))
        else:
            draw.text((px + 16, py + 8), pill_text, font=f_badge, fill=(255, 255, 255, 255))

        if badge_txt and chap_txt:
            f_ch = _load_hud_font(19, chap_txt, bold=True)
            cw, _ = _est_text_w(chap_txt, 19)
            cx = px + tw + 46
            draw.rounded_rectangle([cx, py, cx + cw + 30, py + pill_h], radius=12, fill=(10, 15, 30, 215), outline=(226, 232, 240, 180), width=2)
            if use_ass_for_indic and _has_indic_script(chap_txt):
                ass_entries.append((cx + (cw + 30) // 2, py + pill_h // 2 + 1, chap_txt, 22, "&H00F8FAFC", 5))
            else:
                draw.text((cx + 15, py + 8), chap_txt, font=f_ch, fill=(248, 250, 252, 255))

    # Position above 2-line captions so zero overlap!
    hud_band_y = height - 252
    clean_law = re.sub(r"\s+", " ", str(law_rule or "").strip())[:90]
    if clean_law and not is_dilemma:
        lw, lh = _est_text_w(clean_law, 21)
        box_w = min(width - 64, lw + 52)
        box_h = lh + 26
        lx0 = (width - box_w) // 2
        draw.rounded_rectangle([lx0, hud_band_y, lx0 + box_w, hud_band_y + box_h], radius=14, fill=(15, 23, 42, 238), outline=(250, 204, 21, 245), width=3)
        if use_ass_for_indic and _has_indic_script(clean_law):
            ass_entries.append((width // 2, hud_band_y + box_h // 2 + 1, clean_law, 23, "&H008AF0FE", 5))
        else:
            f_law = _load_hud_font(21, clean_law, bold=True)
            bb = draw.textbbox((0, 0), clean_law, font=f_law)
            draw.text((width // 2 - (bb[2] - bb[0]) // 2, hud_band_y + 11), clean_law, font=f_law, fill=(254, 240, 138, 255))

    if is_dilemma:
        def_a, def_b = {
            "hi": ("A: तुरंत कदम उठाओ", "B: रुको और मदद बुलाओ"),
            "gu": ("A: તરત પગલું લો", "B: રાહ જુઓ / મદદ બોલાવો"),
        }.get(language, ("OPTION A: ACT NOW", "OPTION B: STAY SAFE"))
        lbl_a = re.sub(r"\s+", " ", str(option_a or "").strip())[:30] or def_a
        lbl_b = re.sub(r"\s+", " ", str(option_b or "").strip())[:30] or def_b
        wa, ha = _est_text_w(lbl_a, 24)
        wb, hb = _est_text_w(lbl_b, 24)
        box_h = max(ha, hb) + 28
        pad_x = 46
        gap = 28
        bw_a = wa + pad_x
        bw_b = wb + pad_x
        total_w = bw_a + gap + bw_b
        start_x = (width - total_w) // 2
        for (x0, bw_cur, label, border, bg, ass_col) in (
            (start_x, bw_a, lbl_a, (252, 165, 165, 245), (153, 27, 27, 235), "&H00FFFFFF"),
            (start_x + bw_a + gap, bw_b, lbl_b, (110, 231, 183, 245), (6, 95, 70, 235), "&H00FFFFFF"),
        ):
            draw.rounded_rectangle([x0, hud_band_y, x0 + bw_cur, hud_band_y + box_h], radius=16, fill=bg, outline=border, width=3)
            if use_ass_for_indic and _has_indic_script(label):
                ass_entries.append((x0 + bw_cur // 2, hud_band_y + box_h // 2 + 1, label, 26, ass_col, 5))
            else:
                f_opt = _load_hud_font(24, label, bold=True)
                bb = draw.textbbox((0, 0), label, font=f_opt)
                draw.text((x0 + (bw_cur - (bb[2] - bb[0])) // 2, hud_band_y + 11), label, font=f_opt, fill=(255, 255, 255, 255))

    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_png), "PNG")
    _write_hud_ass(
        out_png.with_suffix(".hud.ass"),
        ass_entries,
        width=width,
        height=height,
        font_name=pick_caption_font_for_lang(language),
        duration=duration,
    )
    return out_png


def pick_caption_font_for_lang(lang: str) -> str:
    """Return a system font likely to render Devanagari/Gujarati without tofu boxes."""
    if lang in ("hi", "gu"):
        if os.name == "nt":
            return "Nirmala UI"
        return "Noto Sans Devanagari" if lang == "hi" else "Noto Sans Gujarati"
    return "DejaVu Sans"


def ensure_suspense_bgm(out_dir: Path, duration_sec: int = 24) -> Path:
    """Generate a seamless copyright-free dark cinematic suspense drone via FFmpeg lavfi."""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "suspense_drone.mp3"
    if target.is_file() and target.stat().st_size > 8000:
        return target
    dur = max(12, min(60, int(duration_sec)))
    # Layered sub-bass pulse + dissonant minor-second pad + filtered dark air noise
    filter_expr = (
        f"aevalsrc='0.26*sin(2*PI*55*t)*(0.65+0.35*sin(2*PI*0.35*t))"
        f"+0.14*sin(2*PI*58.27*t)+0.10*sin(2*PI*110*t)*(0.5+0.5*sin(2*PI*0.2*t))':d={dur}:s=44100[drone];"
        f"anoisesrc=c=pink:r=44100:d={dur}:a=0.07,lowpass=f=240,highpass=f=45[air];"
        "[drone][air]amix=inputs=2:normalize=0,lowpass=f=650,afade=t=in:st=0:d=1.8,"
        f"afade=t=out:st={max(1, dur - 2)}:d=2.0,alimiter=limit=0.85[out]"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-filter_complex", filter_expr, "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "128k", str(target)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return target


def ensure_tension_hit(out_dir: Path) -> Path:
    """Generate a low cinematic boom + heartbeat double-thump SFX for dilemma beats."""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tension_hit.mp3"
    if target.is_file() and target.stat().st_size > 2000:
        return target
    filter_expr = (
        "aevalsrc='0.65*sin(2*PI*(62*exp(-2.8*t)+28)*t)*exp(-2.2*t)"
        "+0.35*sin(2*PI*46*(t-0.38))*exp(-6.5*(t-0.38))*gte(t,0.38)':d=2.2:s=44100,"
        "lowpass=f=220,alimiter=limit=0.92[out]"
    )
    subprocess.run(
        ["ffmpeg", "-y", "-filter_complex", filter_expr, "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "128k", str(target)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return target


def _fallback_suspense_story(topic: str, language: str, brand_name: str, style_lock: str) -> dict[str, Any]:
    """Deterministic fallback story if Gemini is temporarily unavailable."""
    clean_topic = (topic or "Stalled Car on a Deserted Highway at 2 AM").strip()
    if language == "hi":
        beats = [
            {
                "chapter": "रात 2 बजे",
                "headline": "हाईवे पर गाड़ी बंद हो गई",
                "stat_badge": "01:52 AM",
                "visual_type": "kinetic",
                "camera_motion": "slow_push_in",
                "dialogue": [
                    {"speaker": "NARRATOR", "text": "रात के दो बजे थे। सुनसान हाईवे पर अचानक इंजन बंद हो गया।"},
                    {"speaker": "MOTHER", "text": "अरे, लाइट्स भी बंद होने लगी हैं! अब क्या करें?"},
                ],
            },
            {
                "chapter": "अजीब आवाज़",
                "headline": "पीछे से तेज़ हेडलाइट्स आईं",
                "stat_badge": "DANGER",
                "visual_type": "dossier",
                "camera_motion": "tension_shake",
                "dialogue": [
                    {"speaker": "FATHER", "text": "सब लोग अंदर रहो, दरवाज़े लॉक रखो।"},
                    {"speaker": "CHILD", "text": "पापा, बाहर कोई गाड़ी के पास आ रहा है!"},
                ],
            },
            {
                "chapter": "आप क्या करोगे?",
                "headline": "उतरोगे या अंदर बैठोगे?",
                "stat_badge": "A vs B",
                "visual_type": "kinetic",
                "camera_motion": "tension_shake",
                "dialogue": [
                    {"speaker": "STRANGER", "text": "भाई साहब, दरवाज़ा खोलिए, मैं मदद कर देता हूँ।"},
                    {"speaker": "NARRATOR", "text": "अब एक गलत फैसला सब कुछ बदल सकता है। ऑप्शन A: बाहर निकलो। ऑप्शन B: लॉक रखो और हेल्पलाइन पर कॉल करो।"},
                ],
            },
            {
                "chapter": "सही नियम",
                "headline": "हाईवे इमरजेंसी सेफ्टी रूल",
                "stat_badge": "CALL 1033",
                "visual_type": "dossier",
                "camera_motion": "wide_pan",
                "dialogue": [
                    {"speaker": "NARRATOR", "text": "सच्चाई यह है कि रात को अनजान लोगों के लिए दरवाज़ा मत खोलो। हैज़र्ड लाइट चालू रखो, सीटबेल्ट लगाओ और तुरंत 1033 या 112 पर कॉल करो।"},
                    {"speaker": "FATHER", "text": "थैंक गॉड हमने लॉक नहीं खोला। हाईवे पेट्रोल पाँच मिनट में आ रहा है।"},
                ],
            },
        ]
        title = f"{clean_topic[:55]} | Hindi Suspense Story"
        hooks = ["Raat 2 Baje Highway Pe Gaadi Band!", "Utroge Ya Andar Baithoge?"]
    elif language == "gu":
        beats = [
            {
                "chapter": "રાતના 2 વાગ્યે",
                "headline": "હાઇવે પર ગાડી બંધ થઈ ગઈ",
                "stat_badge": "01:52 AM",
                "visual_type": "kinetic",
                "camera_motion": "slow_push_in",
                "dialogue": [
                    {"speaker": "NARRATOR", "text": "રાતના બે વાગ્યા હતા. સૂમસામ હાઇવે પર અચાનક ગાડીનું એન્જિન બંધ થઈ ગયું."},
                    {"speaker": "MOTHER", "text": "હવે અહીં નેટવર્ક પણ નથી! આપણે શું કરીએ?"},
                ],
            },
            {
                "chapter": "અજાણ્યો અવાજ",
                "headline": "પાછળથી કોઈ નજીક આવ્યું",
                "stat_badge": "DANGER",
                "visual_type": "dossier",
                "camera_motion": "tension_shake",
                "dialogue": [
                    {"speaker": "FATHER", "text": "બધા અંદર જ રહો અને દરવાજા લોક રાખો."},
                    {"speaker": "CHILD", "text": "પપ્પા, બારીની બહાર કોઈ ઊભું છે!"},
                ],
            },
            {
                "chapter": "તમે શું કરશો?",
                "headline": "બહાર નીકળશો કે અંદર રહેશો?",
                "stat_badge": "A vs B",
                "visual_type": "kinetic",
                "camera_motion": "tension_shake",
                "dialogue": [
                    {"speaker": "STRANGER", "text": "ભાઈ, દરવાજો ખોલો, હું મદદ કરી દઈશ."},
                    {"speaker": "NARRATOR", "text": "એક ખોટો નિર્ણય જીવ જોખમમાં મૂકી શકે. ઓપ્શન A: બહાર નીકળો. ઓપ્શન B: લોક રાખીને ઇમરજન્સી કોલ કરો."},
                ],
            },
            {
                "chapter": "સાચો નિયમ",
                "headline": "હાઇવે સેફ્ટી ઇમરજન્સી રૂલ",
                "stat_badge": "CALL 1033",
                "visual_type": "dossier",
                "camera_motion": "wide_pan",
                "dialogue": [
                    {"speaker": "NARRATOR", "text": "રાત્રે અજાણ્યા વ્યક્તિ માટે દરવાજો ક્યારેય ન ખોલો. હેઝાર્ડ લાઇટ ચાલુ રાખો અને સીધો 1033 અથવા 112 પર કોલ કરો."},
                ],
            },
        ]
        title = f"{clean_topic[:55]} | Gujarati Suspense Story"
        hooks = ["Raat 2 Vagye Highway Par Gaadi Band!", "Bahar Nikalsho Ke Andar?"]
    else:
        beats = [
            {
                "chapter": "01:52 AM",
                "headline": "Engine Dead on an Empty Highway",
                "stat_badge": "01:52 AM",
                "visual_type": "kinetic",
                "camera_motion": "slow_push_in",
                "dialogue": [
                    {"speaker": "NARRATOR", "text": "At 1:52 AM, forty miles from the nearest town, the dashboard went black and the car rolled to a stop."},
                    {"speaker": "MOTHER", "text": "Wait—why did the hazard lights flicker like that? Nobody's out here."},
                ],
            },
            {
                "chapter": "Footsteps",
                "headline": "Someone Pulled Up Behind Them",
                "stat_badge": "DANGER",
                "visual_type": "dossier",
                "camera_motion": "tension_shake",
                "dialogue": [
                    {"speaker": "FATHER", "text": "Keep your seatbelts on and lock the doors. Don't roll the window down."},
                    {"speaker": "CHILD", "text": "Dad, a man without a flashlight is walking straight toward your door."},
                ],
            },
            {
                "chapter": "The Choice",
                "headline": "Step Out or Stay Locked Inside?",
                "stat_badge": "A vs B",
                "visual_type": "kinetic",
                "camera_motion": "tension_shake",
                "dialogue": [
                    {"speaker": "STRANGER", "text": "Hey, pop your hood—I can jump it for you right now."},
                    {"speaker": "NARRATOR", "text": "One mistake decides how this night ends. Option A: step out to accept help. Option B: stay locked inside and call emergency highway patrol."},
                ],
            },
            {
                "chapter": "Survival Rule",
                "headline": "Real Highway Breakdown Protocol",
                "stat_badge": "STAY LOCKED",
                "visual_type": "dossier",
                "camera_motion": "wide_pan",
                "dialogue": [
                    {"speaker": "NARRATOR", "text": "Safety experts agree: on a dark highway, never unlock your doors for an unverified stranger. Keep hazard lights flashing, stay buckled, and call 911 or your national highway helpline immediately."},
                ],
            },
        ]
        title = f"{clean_topic[:55]} | What Would You Do?"
        hooks = ["Car Dies at 2 AM: Step Out or Lock In?", "Never Unlock Your Door on a Highway!"]

    for idx, b in enumerate(beats):
        b["narration"] = " ".join(turn["text"] for turn in b["dialogue"])
        b["evidence_quote"] = b["headline"]
        b["chart_points"] = [
            {"label": "CALM", "val": 20},
            {"label": "STALL", "val": 55},
            {"label": "CHOICE", "val": 95},
            {"label": "SAFE", "val": 35},
        ]
        b["visual_query"] = "car breakdown dark highway night fog"
        b["visual_query_b"] = "car hazard lights rain night road"
        b["ai_image_prompt"] = f"{style_lock}, scene {idx + 1}: {clean_topic}, glowing amber hazard lights on dark foggy highway"
        b["ai_image_prompt_b"] = f"{style_lock}, tense close-up angle inside car looking out at foggy highway headlights"

    return {
        "video_title": title,
        "short_hooks": hooks,
        "hero_entity": "family car night highway",
        "secondary_entity": "dark foggy highway",
        "thumbnail_headline": "LOCK OR STEP OUT?",
        "thumbnail_sub": "2 AM STORY",
        "thumbnail_accent": "red",
        "thumbnail_ai_prompt": f"{style_lock}, dramatic YouTube thumbnail, terrified family inside glowing amber car on dark misty highway, ominous silhouette in headlights, NO text",
        "description": f"{clean_topic} — interactive suspense & real-world safety story by {brand_name}.",
        "tags": ["suspense story", "what would you do", "safety thriller", brand_name.lower()],
        "beats": beats,
        "story_mode": "suspense_story",
        "language": language,
    }


def build_suspense_storyboard(
    gemini_json_fn: Callable[..., dict[str, Any] | None],
    *,
    topic: str,
    target_minutes: int,
    brand_name: str,
    promo_cta: str,
    visual_style: str = "3d_cinema",
    language: str = "en",
) -> dict[str, Any]:
    """Generate a next-level 6-beat suspense/dilemma storyboard with Character Bible & multi-speaker dialogue."""
    style_lock = STYLE_LOCK_PROMPTS.get(visual_style, STYLE_LOCK_PROMPTS["3d_cinema"])
    beat_count = max(5, min(14, 6 if target_minutes <= 4 else int(round(target_minutes * 1.4))))
    lang_instruction = {
        "en": "Write ALL dialogue lines, video_title, short_hooks, chapter, headline, and description in gripping conversational American English.",
        "hi": (
            "Write ALL dialogue lines in natural spoken HINDI (Devanagari script, everyday Hinglish-friendly thriller tone, easy for TTS). "
            "Write video_title, short_hooks, chapter, headline, and description in natural Hindi/Hinglish. "
            "Keep character descriptions, world_bible, visual_query, ai_image_prompt, ai_image_prompt_b, and thumbnail_ai_prompt in ENGLISH."
        ),
        "gu": (
            "Write ALL dialogue lines in natural spoken GUJARATI (Gujarati script, everyday emotional thriller tone, easy for TTS). "
            "Write video_title, short_hooks, chapter, headline, and description in natural Gujarati. "
            "Keep character descriptions, world_bible, visual_query, ai_image_prompt, ai_image_prompt_b, and thumbnail_ai_prompt in ENGLISH."
        ),
    }.get(language, "Write ALL dialogue in gripping conversational English.")

    prompt = (
        f"You are the showrunner for a viral 3D animated suspense channel surpassing Kaagaz Lab ('{brand_name}').\n"
        f"Topic / Scenario: {topic}\n"
        f"Target length: ~{target_minutes} minutes across EXACTLY {beat_count} sequential dramatic beats.\n"
        f"LANGUAGE RULE: {lang_instruction}\n\n"
        "STORY ARC (MUST hit every stage in order):\n"
        "1. COLD-OPEN HOOK: Immediate time/place + sudden danger (ZERO greetings).\n"
        "2. BUILDUP: Sensory tension + family/protagonist trapped in realistic stakes.\n"
        "3. ESCALATION: Creepy interruption or urgent twist.\n"
        "4. MORAL/SURVIVAL DILEMMA: Crisp 'Option A vs Option B' life-altering choice.\n"
        "5. TWIST + REAL SAFETY RULE: Reveal what happens AND weave in 1-2 genuinely accurate real-world safety/emergency protocols.\n"
        "6. COMMENT-BAIT FINALE: Chilling final beat asking viewers Option A or B in comments.\n\n"
        "ALLOWED SPEAKERS (use natural back-and-forth across beats): NARRATOR, FATHER, MOTHER, CHILD, STRANGER.\n"
        "VISUAL CONSISTENCY: First define `world_bible` (setting, lighting, weather) and `characters` (exact clothing/appearance for recurring speakers), "
        "then write concrete cinematic `ai_image_prompt` and `ai_image_prompt_b` in ENGLISH for every beat.\n\n"
        "Return strict JSON:\n"
        "{"
        "\"video_title\":\"<=68 chars high-CTR suspense title\","
        "\"short_hooks\":[\"<=52 char viral Short hook #1\",\"<=52 char viral Short hook #2\"],"
        "\"thumbnail_headline\":\"2-4 SHOCKING WORDS\","
        "\"thumbnail_sub\":\"1-2 WORD BADGE e.g. 2 AM STORY\","
        "\"thumbnail_accent\":\"red|gold|cyan|emerald\","
        "\"world_bible\":\"single sentence describing locked setting, time, weather, color palette\","
        "\"characters\":{\"FATHER\":\"exact age/clothes/hair\",\"MOTHER\":\"...\",\"CHILD\":\"...\",\"STRANGER\":\"...\"},"
        "\"thumbnail_ai_prompt\":\"high-contrast dramatic thumbnail scene, NO text\","
        "\"description\":\"2-sentence gripping summary\","
        "\"tags\":[\"suspense\",\"story\",\"safety\",\"dilemma\"],"
        "\"beats\":[{"
        "\"chapter\":\"2-3 word beat title\","
        "\"headline\":\"4-7 word punchy beat headline\","
        "\"stat_badge\":\"e.g. 11:40 PM or A vs B or SEC 141\","
        "\"option_a\":\"short Option A pill ONLY on dilemma beat (e.g. A: Pull Chain)\","
        "\"option_b\":\"short Option B pill ONLY on dilemma beat (e.g. B: Wait Next Stop)\","
        "\"law_rule\":\"exact verified rule/law badge ONLY on safety reveal beat (e.g. SEC 141 RAILWAY ACT · HELPLINE 139)\","
        "\"visual_type\":\"kinetic|dossier\","
        "\"camera_motion\":\"slow_push_in|tension_shake|wide_pan\","
        "\"visual_query\":\"3-4 concrete photo words in ENGLISH\","
        "\"visual_query_b\":\"3-4 different concrete photo words in ENGLISH\","
        "\"ai_image_prompt\":\"cinematic shot in ENGLISH, NO text\","
        "\"ai_image_prompt_b\":\"distinct second camera angle in ENGLISH, NO text\","
        "\"dialogue\":[{\"speaker\":\"NARRATOR|FATHER|MOTHER|CHILD|STRANGER\",\"text\":\"spoken line\"},...]"
        "}]}"
    )

    data = gemini_json_fn(prompt, temperature=0.72) or {}
    raw_beats = data.get("beats")
    if not isinstance(raw_beats, list) or len(raw_beats) < 3:
        fb = _fallback_suspense_story(topic, language, brand_name, style_lock)
        fb["promo_cta"] = promo_cta
        return fb

    world_bible = str(data.get("world_bible") or "").strip()[:220]
    chars = data.get("characters") if isinstance(data.get("characters"), dict) else {}
    char_summary = "; ".join(f"{k}: {str(v)[:90]}" for k, v in list(chars.items())[:4] if v).strip()
    consistency_suffix = f" [CONSISTENT STYLE: {style_lock}" + (f"; WORLD: {world_bible}" if world_bible else "") + (f"; CAST: {char_summary}" if char_summary else "") + "]"

    norm_beats: list[dict[str, Any]] = []
    valid_speakers = {"NARRATOR", "FATHER", "MOTHER", "CHILD", "STRANGER"}
    for idx, b in enumerate(raw_beats[:16]):
        if not isinstance(b, dict):
            continue
        raw_diag = b.get("dialogue")
        dialogue: list[dict[str, str]] = []
        if isinstance(raw_diag, list):
            for turn in raw_diag:
                if not isinstance(turn, dict):
                    continue
                spk = str(turn.get("speaker") or "NARRATOR").strip().upper()
                if spk not in valid_speakers:
                    spk = "NARRATOR"
                txt = re.sub(r"\s+", " ", str(turn.get("text") or "")).strip()
                if txt:
                    dialogue.append({"speaker": spk, "text": txt})
        if not dialogue:
            fallback_nar = str(b.get("narration") or b.get("headline") or "").strip()
            if not fallback_nar:
                continue
            dialogue = [{"speaker": "NARRATOR", "text": fallback_nar}]
        norm_beats.append({
            "chapter": str(b.get("chapter") or f"Scene {idx + 1}")[:42],
            "headline": str(b.get("headline") or topic)[:68],
            "evidence_quote": str(b.get("headline") or topic)[:110],
            "stat_badge": str(b.get("stat_badge") or f"BEAT {idx + 1}")[:24],
            "option_a": str(b.get("option_a") or "").strip()[:32],
            "option_b": str(b.get("option_b") or "").strip()[:32],
            "law_rule": str(b.get("law_rule") or "").strip()[:90],
            "visual_type": "kinetic" if str(b.get("visual_type") or "").lower() != "dossier" else "dossier",
            "camera_motion": str(b.get("camera_motion") or ("tension_shake" if idx in (2, 3) else "slow_push_in")),
            "chart_points": [
                {"label": "CALM", "val": 20},
                {"label": "RISK", "val": 55},
                {"label": "PEAK", "val": 95},
                {"label": "RULE", "val": 35},
            ],
            "visual_query": str(b.get("visual_query") or "dark night road suspense").strip(),
            "visual_query_b": str(b.get("visual_query_b") or "foggy highway headlights night").strip(),
            "ai_image_prompt": f"{str(b.get('ai_image_prompt') or b.get('headline') or topic).strip()}{consistency_suffix}",
            "ai_image_prompt_b": f"{str(b.get('ai_image_prompt_b') or b.get('headline') or topic).strip()}{consistency_suffix}",
            "dialogue": dialogue,
            "narration": " ".join(t["text"] for t in dialogue),
        })

    if len(norm_beats) < 3:
        fb = _fallback_suspense_story(topic, language, brand_name, style_lock)
        fb["promo_cta"] = promo_cta
        return fb

    accent = str(data.get("thumbnail_accent") or "red").strip().lower()
    if accent not in ("red", "gold", "cyan", "emerald"):
        accent = "red"
    return {
        "video_title": str(data.get("video_title") or topic)[:92],
        "short_hooks": [str(s).strip()[:62] for s in (data.get("short_hooks") or []) if str(s).strip()][:2],
        "hero_entity": str(data.get("hero_entity") or "suspense night thriller")[:48],
        "secondary_entity": "dark foggy highway",
        "thumbnail_headline": str(data.get("thumbnail_headline") or "WHAT NOW?")[:26],
        "thumbnail_sub": str(data.get("thumbnail_sub") or "SUSPENSE")[:22],
        "thumbnail_accent": accent,
        "thumbnail_ai_prompt": f"{str(data.get('thumbnail_ai_prompt') or topic).strip()} {consistency_suffix}",
        "description": str(data.get("description") or f"{topic} — interactive suspense story by {brand_name}.").strip(),
        "tags": [str(t)[:35] for t in (data.get("tags") or ["suspense story", "dilemma", "safety", brand_name.lower()])][:15],
        "world_bible": world_bible,
        "characters": chars,
        "beats": norm_beats,
        "promo_cta": promo_cta,
        "story_mode": "suspense_story",
        "language": language,
    }


def _probe_duration(path: Path) -> float:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return max(0.0, float((res.stdout or "").strip()))
    except Exception:
        return 0.0


def synthesize_dialogue_beat(
    dialogue: list[dict[str, str]],
    out_mp3: Path,
    *,
    language: str = "en",
    elevenlabs_key: str = "",
    elevenlabs_voice: str = "pNInz6obpgDQGcFmaJgB",
    fallback_tts_fn: Callable[..., list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Synthesize multi-character dialogue turns with distinct voices + dramatic pauses."""
    cast = CAST_PROFILES.get(language, CAST_PROFILES["en"])
    turns = [t for t in (dialogue or []) if isinstance(t, dict) and str(t.get("text") or "").strip()]
    if not turns:
        raise ValueError("Empty dialogue beat")

    if len(turns) == 1 and fallback_tts_fn is not None and elevenlabs_key.strip():
        return fallback_tts_fn(
            str(turns[0]["text"]).strip(),
            out_mp3,
            voice_name=cast["NARRATOR"][0],
            elevenlabs_key=elevenlabs_key,
            elevenlabs_voice=elevenlabs_voice,
        )

    import edge_tts

    all_subs: list[dict[str, Any]] = []
    part_files: list[Path] = []
    cursor = 0.0

    with tempfile.TemporaryDirectory(prefix="suspense_tts_") as td:
        tmp_dir = Path(td)
        pause_mp3 = tmp_dir / "pause.mp3"
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                "-t", "0.28", "-c:a", "libmp3lame", "-b:a", "96k", str(pause_mp3),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )

        async def _synth_turn(text: str, voice: str, rate: str, pitch: str, dest: Path) -> list[dict[str, Any]]:
            try:
                comm = edge_tts.Communicate(text, voice=voice, rate=rate, pitch=pitch, boundary="WordBoundary")
            except TypeError:
                comm = edge_tts.Communicate(text, voice=voice, rate=rate)
            subs: list[dict[str, Any]] = []
            with dest.open("wb") as fh:
                async for chunk in comm.stream():
                    ctype = chunk.get("type")
                    if ctype == "audio":
                        fh.write(chunk["data"])
                    elif ctype in ("WordBoundary", "SentenceBoundary"):
                        off = float(chunk.get("offset", 0)) / 10_000_000.0
                        dur = float(chunk.get("duration", 0)) / 10_000_000.0
                        wtxt = str(chunk.get("text") or "").strip()
                        if wtxt:
                            subs.append({
                                "start": off,
                                "end": off + max(0.14 if ctype == "WordBoundary" else 0.25, dur),
                                "text": wtxt,
                                "kind": "word" if ctype == "WordBoundary" else "sentence",
                            })
            return subs

        for idx, turn in enumerate(turns):
            spk = str(turn.get("speaker") or "NARRATOR").strip().upper()
            txt = str(turn.get("text") or "").strip()
            voice, rate, pitch = cast.get(spk, cast["NARRATOR"])
            part_mp3 = tmp_dir / f"turn_{idx:02d}.mp3"
            turn_subs: list[dict[str, Any]] = []
            ok = False
            for cand_voice, cand_rate, cand_pitch in (
                (voice, rate, pitch),
                (cast["NARRATOR"][0], cast["NARRATOR"][1], cast["NARRATOR"][2]),
            ):
                try:
                    turn_subs = asyncio.run(_synth_turn(txt, cand_voice, cand_rate, cand_pitch, part_mp3))
                    if part_mp3.is_file() and part_mp3.stat().st_size > 400:
                        ok = True
                        break
                except Exception as exc:
                    log.warning("Dialogue TTS turn %s (%s) failed: %s", idx, cand_voice, exc)
            if not ok:
                continue
            turn_dur = _probe_duration(part_mp3)
            for s in turn_subs:
                all_subs.append({
                    "start": cursor + float(s["start"]),
                    "end": cursor + float(s["end"]),
                    "text": s["text"],
                    "kind": s["kind"],
                })
            part_files.append(part_mp3)
            cursor += turn_dur
            if idx < len(turns) - 1:
                part_files.append(pause_mp3)
                cursor += 0.28

        if not part_files:
            raise RuntimeError("No dialogue TTS turns succeeded")

        concat_txt = tmp_dir / "concat.txt"
        concat_lines = [f"file '{str(p.resolve()).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in part_files]
        concat_txt.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        out_mp3.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c:a", "libmp3lame", "-ar", "24000", "-ac", "1", "-b:a", "128k", str(out_mp3)],
            check=True,
            capture_output=True,
            timeout=60,
        )

    return all_subs


def build_cast_preview(language: str = "en") -> list[dict[str, str]]:
    """Return human-readable multi-speaker cast summary for the UI."""
    cast = CAST_PROFILES.get(language, CAST_PROFILES["en"])
    return [{"speaker": spk, "voice": cfg[0], "rate": cfg[1], "pitch": cfg[2]} for spk, cfg in cast.items()]
