"""Detect high-retention viral hooks from transcripts, Gemini AI, audio peaks, and replay heatmaps."""

import json
import logging
import os
import re
from urllib.error import HTTPError
from urllib.request import Request as UrlRequest, urlopen

logger = logging.getLogger(__name__)
_REJECTED_GEMINI_KEYS: set[str] = set()

# Multi-language viral hook words (English, Hinglish, Hindi Devanagari, Gujarati)
OPENING_HOOK_WORDS = {
    # Curiosity / attention / secrets
    "secret", "truth", "never", "always", "mistake", "why", "how", "what",
    "nobody", "everyone", "wait", "watch", "listen", "stop", "remember",
    "actually", "reality", "exposed", "scam", "proof", "warning", "reason",
    "biggest", "best", "worst", "first", "finally", "imagine",
    # Shock / hype / gaming / viral reaction
    "insane", "crazy", "unbelievable", "impossible", "incredible", "amazing",
    "important", "powerful", "clutch", "police", "cops", "chase", "wasted",
    "crash", "heist", "escape", "drift", "headshot", "wtf", "omg", "hacker",
    "banned", "killed", "million", "billion", "crore", "lakh", "money",
    "supercar", "gta", "mission", "dead", "caught", "destroyed", "shocking",
    # Hinglish
    "bhai", "bro", "yaar", "arey", "sach", "raaz", "galti", "suno", "ruko",
    "dekho", "bhago", "maro", "khatam", "pagal", "op", "gg", "kaise", "kyun",
    "bawal", "khatarnak", "dhamaka", "asli", "dhokha",
    # Hindi (Devanagari)
    "सच", "राज़", "गलती", "सुनो", "रुको", "देखो", "क्यों", "कैसे", "क्या",
    "पागल", "खत्म", "ख़तम", "भागो", "मारो", "अरे", "भाई", "यार", "असली",
    "धोखा", "बवाल", "खतरनाक", "जरूरी", "ज़रूरी", "सपना", "जिंदगी", "ज़िंदगी",
    "पता", "कभी", "हमेशा", "सबसे", "आखिर", "अचानक",
    # Gujarati
    "સાંભળો", "રહસ્ય", "ભૂલ", "કેમ", "શું", "કેવી", "અરે", "ભાઈ", "સાચું",
    "ખતરનાક", "અચાનક", "ધમાકો", "પાગલ",
}

HOOK_PHRASES = (
    "no way", "wait for", "watch this", "listen to", "truth is", "nobody tells",
    "don't ever", "never do", "how to", "why you", "what happened", "you won't believe",
    "one mistake", "biggest mistake", "plot twist", "turns out", "caught in",
    "kya hua", "mat karo", "sabse bada", "ek minute", "bhai sahab",
    "क्या हुआ", "मत करो", "सबसे बड़ा", "एक मिनट", "पता है", "यह देखो",
)

TWIST_WORDS = {
    "but", "however", "until", "suddenly", "instead", "except", "actually",
    "lekin", "magar", "phir", "achanak", "लेकिन", "मगर", "पर", "अचानक",
    "પણ", "પછી", "અચાનક",
}

WEAK_START_WORDS = {
    "and", "so", "then", "but", "because", "however", "uh", "um", "uhh", "umm", "like", "well", "okay", "ok",
    "anyway", "anyways", "alright", "haan", "acha", "achha",
    "aur", "toh", "phir", "matlab", "lekin", "magar", "kyunki",
    "और", "तो", "फिर", "मतलब", "लेकिन", "मगर", "क्योंकि", "इसलिए", "इसके",
    "અને", "તો", "પછી", "પણ", "કારણ",
}

DIRECT_ADDRESS_WORDS = {
    "you", "your", "you're", "tum", "tumhe", "tumhara", "aap", "apko", "apka",
    "तुम", "तुम्हें", "आप", "आपको", "तमे", "તમે", "તમારું",
}

GAMING_HASHTAGS = ["#Shorts", "#Viral", "#Reels", "#Trending", "#Clips"]


SENTENCE_END_CHARS = ".?!।॥؟…"

NON_SPEECH_RE = re.compile(r"^\s*(?:\[[^\]]+\]|\([^)]+\)|♪+|🎵+)\s*$")

INCOMPLETE_END_WORDS = {
    # English connectors / articles / prepositions / auxiliaries
    "a", "an", "the", "and", "or", "but", "so", "because", "if", "when", "while",
    "that", "which", "who", "whom", "whose", "where", "to", "of", "in", "on", "at",
    "for", "from", "with", "by", "about", "into", "is", "are", "was", "were", "be",
    "been", "have", "has", "had", "will", "would", "can", "could", "should", "my", "your",
    # Hinglish / Hindi
    "ki", "ke", "ka", "ko", "se", "me", "mein", "par", "aur", "ya", "lekin", "magar",
    "toh", "kyunki", "jab", "tab", "jo", "wo", "woh", "ye", "yeh", "ek", "hai", "tha",
    "कि", "के", "का", "को", "से", "में", "पर", "और", "या", "लेकिन", "मगर", "तो", "क्योंकि",
    "जब", "तब", "जो", "वो", "वह", "ये", "यह", "एक", "था", "थी", "थे", "लिया", "दिया", "किया",
    # Gujarati
    "કે", "અને", "પણ", "તો", "જે", "તે", "એ", "આ", "માટે", "સાથે", "માં", "થી", "ને",
}


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[^\W\d_]+", (text or "").lower(), flags=re.UNICODE)


def _strip_stage_tags(text: str) -> str:
    cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", str(text or ""))
    return " ".join(cleaned.split()).strip()


def _ends_sentence(text: str) -> bool:
    t = (text or "").strip().rstrip('"\'”’)')
    return bool(t) and t[-1] in SENTENCE_END_CHARS


def _ends_incomplete_clause(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    if _ends_sentence(t):
        return False
    if t[-1] in ",;:–—-":
        return True
    toks = _tokenize(t)
    return bool(toks and toks[-1] in INCOMPLETE_END_WORDS)


def _starts_continuation(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if "a" <= t[0] <= "z":
        return True
    toks = _tokenize(t)
    return bool(toks and toks[0] in {"and", "but", "or", "so", "because", "aur", "lekin", "magar", "par", "कि", "और", "लेकिन", "पर", "અને", "પણ"})


def _normalize_segments(raw_segments: list) -> list[dict]:
    """Filter non-speech tags and fix overlapping rolling-VTT end times."""
    segs: list[dict] = []
    for seg in raw_segments or []:
        if not isinstance(seg, dict):
            continue
        raw_text = " ".join(str(seg.get("text") or "").split())
        if not raw_text or NON_SPEECH_RE.match(raw_text):
            continue
        text = _strip_stage_tags(raw_text)
        if not text:
            continue
        try:
            s = float(seg["start"])
            e = float(seg["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (0 <= s < e):
            continue
        words = []
        for w in seg.get("words") or []:
            try:
                ws, we = float(w["start"]), float(w["end"])
                wt = str(w.get("word") or "").strip()
            except (KeyError, TypeError, ValueError):
                continue
            if wt and 0 <= ws < we:
                words.append({"start": ws, "end": we, "word": wt})
        segs.append({"start": s, "end": e, "text": text, "words": words})

    segs.sort(key=lambda x: x["start"])
    for idx in range(len(segs) - 1):
        nxt_start = segs[idx + 1]["start"]
        if segs[idx]["end"] > nxt_start and nxt_start > segs[idx]["start"] + 0.15:
            segs[idx]["end"] = round(nxt_start, 3)
    return segs


def _split_multi_sentence_segments(segs: list[dict], all_words: list[dict] | None = None) -> list[dict]:
    """Split segments containing internal sentence punctuation without ever mixing overlapping cue words."""
    if not segs:
        return []

    out: list[dict] = []
    for seg in segs:
        seg_words = seg.get("words") or []
        if len(seg_words) >= 4:
            chunks: list[list[dict]] = []
            cur: list[dict] = []
            for wi, wd in enumerate(seg_words):
                cur.append(wd)
                rem = len(seg_words) - (wi + 1)
                if _ends_sentence(wd["word"]) and len(cur) >= 2 and rem >= 2:
                    chunks.append(cur)
                    cur = []
            if cur:
                if chunks and len(cur) < 2:
                    chunks[-1].extend(cur)
                else:
                    chunks.append(cur)

            if len(chunks) > 1:
                for ci, chunk in enumerate(chunks):
                    c_start = seg["start"] if ci == 0 else chunk[0]["start"]
                    c_end = seg["end"] if ci == len(chunks) - 1 else chunk[-1]["end"]
                    c_text = " ".join(w["word"] for w in chunk).strip()
                    if c_text and c_end > c_start:
                        out.append({"start": round(c_start, 3), "end": round(c_end, 3), "text": c_text})
                continue

        # No per-segment words: split text cleanly on sentence punctuation using character-proportional timing
        parts = [p.strip() for p in re.split(r"(?<=[.?!।॥؟…])\s+", seg["text"]) if p.strip()]
        if len(parts) <= 1 or (seg["end"] - seg["start"]) < 2.0:
            out.append({"start": seg["start"], "end": seg["end"], "text": seg["text"]})
            continue

        total_chars = max(1, sum(len(p) for p in parts))
        dur = seg["end"] - seg["start"]
        cursor = seg["start"]
        for pi, part in enumerate(parts):
            p_end = seg["end"] if pi == len(parts) - 1 else round(cursor + dur * (len(part) / total_chars), 3)
            if p_end > cursor + 0.1:
                out.append({"start": round(cursor, 3), "end": p_end, "text": part})
                cursor = p_end
    return out


def _build_dialogue_units(raw_segments: list, raw_words: list | None = None, max_unit_sec: float = 16.0) -> list[dict]:
    """Merge fragmented/incomplete clauses into complete sentence/dialogue units."""
    segs = _split_multi_sentence_segments(_normalize_segments(raw_segments), raw_words)
    if not segs:
        return []

    units: list[dict] = []
    for seg in segs:
        if not units:
            units.append({
                "start": seg["start"],
                "end": seg["end"],
                "text": seg["text"],
                "clean_start": True,
                "clean_end": _ends_sentence(seg["text"]),
            })
            continue

        prev = units[-1]
        gap = max(0.0, seg["start"] - prev["end"])
        prev_ended = _ends_sentence(prev["text"])
        merged_dur = seg["end"] - prev["start"]

        # Merge if previous clause isn't finished and pause isn't a long scene break,
        # but NEVER glue a tiny filler phrase ("so anyway yeah") onto a capitalized hook sentence!
        prev_toks = _tokenize(prev["text"])
        prev_is_pure_filler = bool(
            prev_toks
            and len(prev_toks) <= 4
            and all(t in (WEAK_START_WORDS | {"yeah", "yes", "guys", "hey", "hi", "right", "literally", "basically", "honestly", "seriously"}) for t in prev_toks)
            and seg["text"][0:1].isupper()
        )
        should_merge = False
        if not prev_ended and not prev_is_pure_filler and merged_dur <= max_unit_sec:
            if _ends_incomplete_clause(prev["text"]) or _starts_continuation(seg["text"]):
                should_merge = gap < 2.2
            else:
                should_merge = gap < 1.35

        if should_merge:
            prev["end"] = max(prev["end"], seg["end"])
            prev["text"] = f"{prev['text']} {seg['text']}".strip()
            prev["clean_end"] = _ends_sentence(prev["text"])
        else:
            clean_start = prev_ended or prev_is_pure_filler or gap >= 1.35
            units.append({
                "start": seg["start"],
                "end": seg["end"],
                "text": seg["text"],
                "clean_start": clean_start,
                "clean_end": _ends_sentence(seg["text"]),
            })

    # Mark clean_end for units followed by a noticeable pause
    for idx, unit in enumerate(units):
        if not unit["clean_end"]:
            next_gap = (units[idx + 1]["start"] - unit["end"]) if idx + 1 < len(units) else 2.0
            if next_gap >= 1.35:
                unit["clean_end"] = True
    return units


def _pad_dialogue_bounds(
    start: float,
    end: float,
    units: list[dict],
    total_dur: float,
    pad_before: float = 0.16,
    pad_after: float = 0.24,
) -> tuple[float, float]:
    """Add gentle pre/post speech padding without encroaching on neighboring dialogue."""
    s = max(0.0, float(start))
    e = float(end)
    if units:
        prev_ends = [u["end"] for u in units if u["end"] <= s + 0.05]
        if prev_ends:
            prev_e = max(prev_ends)
            avail_before = max(0.0, (s - prev_e) * 0.45)
            s = max(0.0, s - min(pad_before, avail_before))
        else:
            s = max(0.0, s - min(pad_before, s))

        next_starts = [u["start"] for u in units if u["start"] >= e - 0.05]
        if next_starts:
            next_s = min(next_starts)
            avail_after = max(0.0, (next_s - e) * 0.45)
            e = e + min(pad_after, avail_after)
        else:
            e = e + pad_after

    if total_dur > 0:
        e = min(total_dur, e)
    return round(max(0.0, s), 2), round(max(s + 0.5, e), 2)


def _overlap_ratio(start: float, end: float, ranges: list[tuple[float, float]] | None) -> float:
    """Return max fraction of [start, end] overlapped by any interval in ranges."""
    if not ranges:
        return 0.0
    dur = max(0.01, end - start)
    best = 0.0
    for r_start, r_end in ranges:
        inter = min(end, r_end) - max(start, r_start)
        if inter > 0:
            best = max(best, inter / dur)
    return best


def _build_seo(title: str, text: str) -> dict:
    clean_words = [
        w for w in _tokenize(text)
        if len(w) >= 3 and w not in {"this", "that", "with", "from", "have", "what", "when", "your", "they", "them", "will", "just"}
    ]
    top_tags = list(dict.fromkeys(clean_words[:8]))
    base_tags = ["viral shorts", "youtube shorts", "instagram reels", "trending clips", "highlights"]
    merged_tags = list(dict.fromkeys(top_tags + base_tags))[:12]
    return {
        "title": f"{title} #Shorts"[:100],
        "tags": merged_tags,
        "hashtags": " ".join(GAMING_HASHTAGS),
    }


def _snap_to_segment_bounds(
    target_start: float,
    target_end: float,
    segments: list[dict],
    total_dur: float,
    min_len: float = 12.0,
    max_len: float = 0.0,
    units: list[dict] | None = None,
) -> tuple[float, float]:
    """Snap [target_start, target_end] to complete sentence/dialogue boundaries."""
    dialogues = units if units is not None else _build_dialogue_units(segments)
    if not dialogues:
        if not segments:
            return round(target_start, 2), round(target_end, 2)
        dialogues = [
            {
                "start": float(seg["start"]),
                "end": float(seg["end"]),
                "text": str(seg.get("text") or ""),
                "clean_start": True,
                "clean_end": True,
            }
            for seg in segments
        ]

    # Prefer snapping start to a clean sentence/turn start within 10s (avoid weak filler starts!)
    best_start = None
    best_start_score = float("inf")
    for u in dialogues:
        s = float(u["start"])
        dist = abs(s - target_start)
        if dist > 10.0:
            continue
        toks = _tokenize(u.get("text") or "")
        starts_weak = bool(toks and toks[0] in WEAK_START_WORDS)
        penalty = (0.0 if u.get("clean_start") else 6.0) + (2.5 if starts_weak else 0.0)
        # Slightly prefer moving earlier to include the full opening sentence over cutting into it
        bias = 0.0 if s <= target_start + 0.5 else 0.8
        score = dist + penalty + bias
        if score < best_start_score:
            best_start_score = score
            best_start = s

    if best_start is None:
        best_start = target_start

    # Snap end strictly to a clean completed sentence end; never stop mid-clause!
    soft_max = (max_len + 10.0) if max_len and max_len >= 10.0 else 0.0
    best_end = None
    best_end_score = float("inf")
    for u in dialogues:
        e = float(u["end"])
        if e - best_start < max(6.0, min_len * 0.72):
            continue
        if soft_max and (e - best_start) > soft_max:
            continue
        dist = abs(e - target_end)
        if dist > 14.0:
            continue
        incomplete = _ends_incomplete_clause(u.get("text") or "")
        penalty = (0.0 if (u.get("clean_end") and not incomplete) else (9.5 if incomplete else 4.5))
        # Prefer extending slightly to finish the sentence rather than stopping early
        bias = 0.0 if e >= target_end - 0.4 else 0.9
        if e - best_start < min_len:
            penalty += 2.5
        if soft_max and (e - best_start) > (max_len + 2.0):
            penalty += 1.5
        score = dist + penalty + bias
        if score < best_end_score:
            best_end_score = score
            best_end = e

    if best_end is None:
        # Fallback: pick the latest clean completed sentence end around target_end before accepting raw unit end
        clean_cov = [
            u for u in dialogues
            if u["end"] > best_start + 6.0
            and (not soft_max or (u["end"] - best_start) <= soft_max)
            and u["start"] <= target_end + 8.0
            and u.get("clean_end")
            and not _ends_incomplete_clause(u.get("text") or "")
        ]
        if clean_cov:
            best_end = float(clean_cov[-1]["end"])
        else:
            covering = [u for u in dialogues if u["end"] > best_start + 6.0 and u["start"] <= target_end + 4.0]
            best_end = float(covering[-1]["end"]) if covering else target_end

    if best_end <= best_start + 5.0:
        return round(target_start, 2), round(target_end, 2)
    return _pad_dialogue_bounds(best_start, best_end, dialogues, total_dur)


def _peak_boost_in_range(
    start: float,
    end: float,
    peaks: list[tuple[float, float]] | None,
) -> float:
    """Return max intensity (0..1) of peaks falling inside [start, end], favoring early peaks."""
    if not peaks:
        return 0.0
    best = 0.0
    for t, val in peaks:
        if start - 1.0 <= t <= end + 1.0:
            # Extra weight if peak hits inside first 6 seconds (hook!) or final 8s (payoff!)
            weight = 1.2 if (t - start <= 6.0 or end - t <= 8.0) else 0.9
            best = max(best, float(val) * weight)
    return min(1.3, best)


def _resolve_duration_bounds(
    target_duration: int = 0,
    min_duration: int = 0,
    max_duration: int = 0,
) -> tuple[int, float, float]:
    """Compute (clip_len, min_len, max_len) softly around user-requested durations."""
    tgt = int(target_duration or 0)
    mn = int(min_duration or 0)
    mx = int(max_duration or 0)

    if tgt and 10 <= tgt <= 150:
        clip_len = tgt
    elif mn >= 10 and mx >= mn:
        clip_len = (mn + mx) // 2
    else:
        clip_len = 35

    if mn >= 8:
        min_len = float(mn)
    elif clip_len <= 25:
        min_len = max(10.0, clip_len * 0.65)
    elif clip_len <= 35:
        min_len = 16.0
    else:
        min_len = max(20.0, clip_len * 0.65)

    if mx >= 12:
        max_len = float(max(mx, int(min_len) + 6))
    else:
        max_len = float(max(45, clip_len + 12))

    return clip_len, min_len, max_len


def _curate_with_gemini(
    units: list[dict],
    max_highlights: int,
    target_duration: int,
    heatmap: list | None,
    duration: float,
    exclude_ranges: list[tuple[float, float]] | None,
    audio_peaks: list[tuple[float, float]] | None,
    min_duration: int = 0,
    max_duration: int = 0,
) -> list[dict]:
    """Use Gemini Flash to select genuine viral hooks with complete dialogue boundaries."""
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key or api_key in _REJECTED_GEMINI_KEYS or len(units) < 2:
        return []

    # Format complete dialogue units without dropping intermediate lines inside any window.
    char_budget = 26000
    all_lines = [f"[{u['start']:.1f}-{u['end']:.1f}] {u['text']}" for u in units]
    total_chars = sum(len(x) + 1 for x in all_lines)
    if total_chars <= char_budget:
        lines = all_lines
    else:
        # Sample contiguous multi-minute blocks across the video so sentences stay intact.
        lines = []
        used_chars = 0
        num_blocks = min(6, max(2, len(units) // 25))
        block_size = max(12, len(units) // (num_blocks * 2))
        stride = max(1, len(units) // num_blocks)
        for b in range(num_blocks):
            start_idx = min(max(0, len(units) - block_size), b * stride)
            if b > 0 and lines:
                lines.append("...")
            for u in units[start_idx : start_idx + block_size]:
                ln = f"[{u['start']:.1f}-{u['end']:.1f}] {u['text']}"
                if used_chars + len(ln) + 1 > char_budget:
                    break
                lines.append(ln)
                used_chars += len(ln) + 1

    if len(lines) < 2:
        return []

    clip_len, min_clip_len, max_clip_len = _resolve_duration_bounds(
        target_duration, min_duration, max_duration,
    )
    excl_note = ""
    if exclude_ranges:
        excl_str = ", ".join(f"{s:.1f}-{e:.1f}s" for s, e in exclude_ranges[-12:])
        excl_note = f"IMPORTANT: Do NOT pick timestamps overlapping these already-generated ranges: [{excl_str}]. Pick completely NEW moments.\n"

    peak_note = ""
    if heatmap:
        top_hm = sorted(
            [p for p in heatmap if isinstance(p, dict) and "start_time" in p and "value" in p],
            key=lambda x: float(x.get("value", 0)),
            reverse=True,
        )[:6]
        if top_hm:
            peak_note += "YouTube Most-Replayed peaks: " + ", ".join(f"{float(p['start_time']):.0f}s" for p in top_hm) + ".\n"
    if audio_peaks:
        top_ap = sorted(audio_peaks, key=lambda x: x[1], reverse=True)[:6]
        peak_note += "Loud audio reaction peaks: " + ", ".join(f"{t:.0f}s" for t, _ in top_ap) + ".\n"

    prompt = (
        f"You are an elite YouTube Shorts & Instagram Reels viral video editor.\n"
        f"Select the TOP {max_highlights} most viral, high-retention moments ({int(min_clip_len)}s to {int(max_clip_len)}s each, target ~{clip_len}s) from this transcript (total duration {duration:.1f}s).\n"
        f"STRICT DIALOGUE & VIRAL RULES:\n"
        f"1. NEVER CUT DIALOGUE IN HALF: Each clip's `start` MUST match the exact start timestamp of a complete sentence/thought, and `end` MUST match the exact end timestamp AFTER the full sentence/reply finishes. Never start or stop mid-sentence!\n"
        f"2. SCROLL-STOPPING HOOK (0-3s): Start each clip RIGHT ON a bold claim, shocking revelation, curiosity question, funny/intense reaction, or conflict — NEVER on filler ('and', 'so guys', 'toh').\n"
        f"3. COMPLETE STORY / PAYOFF: Every clip MUST be at least {int(min_clip_len)}s long and end cleanly AFTER the punchline, twist, or payoff.\n"
        f"4. VIRAL HOOK TITLE: Write a clean, curiosity-driven 3-7 word viral hook headline (avoid raw profanity in the title) in the video's language/Hinglish/English.\n"
        f"{excl_note}{peak_note}"
        f"Return ONLY valid JSON array of objects with keys: start (number), end (number), hook_title (string), hook_reason (string), virality_score (int 82-99).\n\n"
        f"Transcript:\n" + "\n".join(lines)
    )

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.35},
    }
    env_model = (os.environ.get("GEMINI_MODEL") or "").strip()
    model_candidates = [
        m for m in [env_model, "gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3-flash-preview", "gemini-2.5-flash", "gemini-2.5-flash-lite"] if m
    ]
    picks = None
    for gemini_model in model_candidates:
        req = UrlRequest(
            f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent?key={api_key}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=30) as resp:
                payload = json.load(resp)
            raw = payload["candidates"][0]["content"]["parts"][0]["text"].strip()
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
            parsed = json.loads(cleaned)
            if isinstance(parsed, list) and parsed:
                picks = parsed
                break
        except HTTPError as exc:
            if exc.code in (401, 403):
                _REJECTED_GEMINI_KEYS.add(api_key)
                logger.warning("Gemini hook curation disabled for rejected key (HTTP %s)", exc.code)
                return []
            logger.info("Gemini model %s skipped (HTTP %s)", gemini_model, exc.code)
            continue
        except Exception as exc:
            logger.info("Gemini model %s skipped (%s)", gemini_model, type(exc).__name__)
            continue
    if not picks:
        return []

    selected: list[dict] = []
    for item in picks:
        if not isinstance(item, dict):
            continue
        try:
            s = max(0.0, float(item["start"]))
            e = min(duration if duration > 0 else float(item["end"]), float(item["end"]))
        except (KeyError, TypeError, ValueError):
            continue
        if e - s < 8.0:
            continue
        s, e = _snap_to_segment_bounds(
            s, e, units, duration, min_len=min_clip_len, max_len=max_clip_len, units=units,
        )
        if e - s < 8.0:
            continue
        if exclude_ranges and _overlap_ratio(s, e, exclude_ranges) >= 0.4:
            continue
        if any(s < it["end"] and e > it["start"] for it in selected):
            continue

        matched_text = " ".join(
            u["text"] for u in units if u["end"] > s + 0.05 and u["start"] < e - 0.05
        ).strip()
        hook_title = " ".join(str(item.get("hook_title") or "").split())[:60]
        if not hook_title:
            hook_title = (matched_text[:45].strip() + ("..." if len(matched_text) > 45 else "")) or f"Viral Hook #{len(selected) + 1}"
        try:
            virality = min(99, max(80, int(item.get("virality_score", 92))))
        except (TypeError, ValueError):
            virality = 92

        selected.append({
            "start": round(s, 2),
            "end": round(e, 2),
            "text": matched_text or hook_title,
            "score": round(12.0 + (virality - 80) * 0.25, 2),
            "virality_score": virality,
            "hook_title": hook_title,
            "hook_reason": str(item.get("hook_reason") or "").strip(),
            "seo": _build_seo(hook_title, matched_text or hook_title),
        })
        if len(selected) >= max_highlights:
            break

    return sorted(selected, key=lambda x: x["start"])


def _detect_from_heatmap(
    heatmap,
    transcript,
    max_highlights=5,
    target_duration=0,
    duration=0.0,
    exclude_ranges=None,
    audio_peaks=None,
    min_duration=0,
    max_duration=0,
    units: list[dict] | None = None,
):
    """Select top non-overlapping peaks from YouTube Most-Replayed heatmap, snapped to clean speech."""
    if not isinstance(heatmap, list) or not heatmap:
        return []

    clip_len, min_len, max_len = _resolve_duration_bounds(target_duration, min_duration, max_duration)
    total_dur = float(duration or 0.0)
    points = []
    for item in heatmap:
        if not isinstance(item, dict):
            continue
        try:
            s = float(item["start_time"])
            e = float(item["end_time"])
            val = float(item["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if e > s >= 0:
            points.append((val, s, e))
            total_dur = max(total_dur, e)

    if not points:
        return []

    points.sort(key=lambda p: p[0], reverse=True)
    raw_segments = transcript.get("segments", []) if isinstance(transcript, dict) else []
    raw_words = transcript.get("words", []) if isinstance(transcript, dict) else []
    dialogues = units if units is not None else _build_dialogue_units(raw_segments, raw_words)

    def _build_entry(val: float, c_start: float, c_end: float, idx: int) -> dict:
        c_start, c_end = _snap_to_segment_bounds(
            c_start, c_end, dialogues, total_dur,
            min_len=max(min_len, clip_len * 0.72),
            max_len=max_len,
            units=dialogues,
        )
        matched_text = " ".join(
            u["text"]
            for u in dialogues
            if u["end"] > c_start + 0.05 and u["start"] < c_end - 0.05
        ).strip()

        title_src = matched_text if matched_text else f"Most Replayed Peak #{idx}"
        title = title_src[:45].strip()
        if len(title_src) > 45:
            title += "..."

        ap_boost = _peak_boost_in_range(c_start, c_end, audio_peaks)
        virality = min(99, max(82, int(82 + val * 14 + ap_boost * 3)))
        return {
            "start": round(c_start, 2),
            "end": round(c_end, 2),
            "text": matched_text or f"Peak Viral Moment #{idx}",
            "score": round(8.5 + val * 4.0 + ap_boost * 1.5, 2),
            "virality_score": virality,
            "heatmap_intensity": round(val, 3),
            "hook_title": title,
            "seo": _build_seo(title, matched_text or "viral replay highlight"),
        }

    selected = []
    deferred = []
    for val, s, e in points:
        mid = (s + e) / 2.0
        half = clip_len / 2.0
        # Start slightly before peak so viewer gets the immediate hook + setup + reaction
        c_start = max(0.0, mid - half * 0.75)
        c_end = c_start + clip_len
        if total_dur > 0 and c_end > total_dur:
            c_end = total_dur
            c_start = max(0.0, c_end - clip_len)
        if c_end - c_start < 6.0:
            continue

        if exclude_ranges and _overlap_ratio(c_start, c_end, exclude_ranges) >= 0.35:
            deferred.append((val, c_start, c_end))
            continue

        overlap = any(
            c_start < (item["end"] + 4.0) and c_end > (item["start"] - 4.0)
            for item in selected
        )
        if overlap:
            continue

        selected.append(_build_entry(val, c_start, c_end, len(selected) + 1))
        if len(selected) >= max_highlights:
            break

    if len(selected) < max_highlights and deferred:
        deferred.sort(key=lambda p: (_overlap_ratio(p[1], p[2], exclude_ranges), -p[0]))
        for val, c_start, c_end in deferred:
            overlap = any(
                c_start < (item["end"] + 4.0) and c_end > (item["start"] - 4.0)
                for item in selected
            )
            if overlap:
                continue
            selected.append(_build_entry(val, c_start, c_end, len(selected) + 1))
            if len(selected) >= max_highlights:
                break

    return sorted(selected, key=lambda x: x["start"])


def detect_highlights(
    transcript,
    max_highlights=5,
    target_duration=0,
    heatmap=None,
    duration=0.0,
    exclude_ranges=None,
    audio_peaks=None,
    min_duration=0,
    max_duration=0,
):
    if not isinstance(transcript, dict):
        raise ValueError("Transcript must be a dictionary")

    if not isinstance(max_highlights, int) or max_highlights < 1:
        raise ValueError("max_highlights must be positive")

    raw_segments = transcript.get("segments", [])
    if not isinstance(raw_segments, list):
        raise ValueError("Segments must be a list")

    raw_words = transcript.get("words", [])
    units = _build_dialogue_units(raw_segments, raw_words)

    # 1. Prefer Gemini AI Viral Hook Curator FIRST (using heatmap Most-Replayed peaks + audio spikes as hook signals!)
    if len(units) >= 2 and os.environ.get("CLIPCRAFT_DISABLE_LLM_HOOKS", "") != "1":
        llm_picks = _curate_with_gemini(
            units,
            max_highlights=max_highlights,
            target_duration=target_duration,
            heatmap=heatmap,
            duration=duration,
            exclude_ranges=exclude_ranges,
            audio_peaks=audio_peaks,
            min_duration=min_duration,
            max_duration=max_duration,
        )
        if llm_picks:
            return llm_picks

    # 2. Fallback to YouTube Most-Replayed heatmap (snapped strictly to clean sentence boundaries)
    has_strong_heatmap = bool(
        isinstance(heatmap, list)
        and heatmap
        and max(float(p.get("value", 0) or 0) for p in heatmap if isinstance(p, dict)) >= 0.45
    )
    if has_strong_heatmap:
        heatmap_picks = _detect_from_heatmap(
            heatmap,
            transcript,
            max_highlights=max_highlights,
            target_duration=target_duration,
            duration=duration,
            exclude_ranges=exclude_ranges,
            audio_peaks=audio_peaks,
            min_duration=min_duration,
            max_duration=max_duration,
            units=units,
        )
        if heatmap_picks:
            return heatmap_picks

    # 3. Fallback to weaker YouTube heatmap if available
    if heatmap:
        heatmap_picks = _detect_from_heatmap(
            heatmap,
            transcript,
            max_highlights=max_highlights,
            target_duration=target_duration,
            duration=duration,
            exclude_ranges=exclude_ranges,
            audio_peaks=audio_peaks,
            min_duration=min_duration,
            max_duration=max_duration,
            units=units,
        )
        if heatmap_picks:
            return heatmap_picks

    # 3. Dialogue-complete Multi-Language Viral Hook Scorer
    clip_len, min_window, max_window = _resolve_duration_bounds(
        target_duration, min_duration, max_duration,
    )
    if not units:
        return []

    has_clean_starts = any(u["clean_start"] for u in units)
    candidates = []
    stride = 1 if len(units) <= 600 else max(1, len(units) // 500)

    for i in range(0, len(units), stride):
        start_unit = units[i]
        if has_clean_starts and not start_unit["clean_start"]:
            continue

        start = start_unit["start"]
        prev_unit = units[i - 1] if i > 0 else None
        prev_gap = (start - prev_unit["end"]) if prev_unit else 1.5
        prev_ended_clean = start_unit["clean_start"]

        first_tokens = _tokenize(start_unit["text"])
        starts_with_filler = bool(first_tokens and first_tokens[0] in WEAK_START_WORDS)

        end = start
        texts = []
        opening_texts = []

        for j in range(i, len(units)):
            unit = units[j]
            if texts and unit["start"] - end > 8.5:
                break

            proposed_end = max(end, unit["end"])
            # Allow slight overflow (+6s) if needed so the very first valid window doesn't cut mid-dialogue
            soft_cap = max_window + (6.0 if not texts or (end - start) < min_window else 2.5)
            if proposed_end - start > soft_cap and (end - start) >= min_window * 0.75:
                break

            end = proposed_end
            texts.append(unit["text"])
            if end - start <= 6.5:
                opening_texts.append(unit["text"])

            duration_win = end - start
            if duration_win < min_window:
                continue

            next_unit = units[j + 1] if (j + 1) < len(units) else None
            next_gap = (next_unit["start"] - end) if next_unit else 1.5
            clean_end = bool(unit["clean_end"] or next_gap >= 0.75)

            text = " ".join(texts)
            lower_text = text.lower()
            words = _tokenize(text)
            if len(words) < 6:
                continue
            word_set = set(words)

            opening_text = " ".join(opening_texts or texts[:1])
            opening_lower = opening_text.lower()
            opening_tokens = set(_tokenize(opening_text))

            # --- A. Opening Hook Score (first 0-6 seconds MUST grab attention & start on a clean break!) ---
            opening_score = 0.0
            if i == 0 or prev_gap >= 1.2:
                opening_score += 3.5
            elif prev_gap >= 0.45:
                opening_score += 2.2
            elif prev_ended_clean:
                opening_score += 0.6
            if prev_gap < 0.15 and i > 0:
                opening_score -= 1.8
            if starts_with_filler:
                opening_score -= 4.5

            open_hook_hits = sum(1 for w in OPENING_HOOK_WORDS if w in opening_tokens)
            opening_score += min(6.0, open_hook_hits * 2.2)
            if any(p in opening_lower for p in HOOK_PHRASES):
                opening_score += 2.5
            if "?" in opening_text or "!" in opening_text or "؟" in opening_text:
                opening_score += 1.8
            if any(w in opening_tokens for w in DIRECT_ADDRESS_WORDS):
                opening_score += 1.2
            if re.search(r"\b\d+\b", opening_text):
                opening_score += 1.0

            # --- B. Body Retention / Story Arc / Payoff Score ---
            body_hooks = sum(1 for w in OPENING_HOOK_WORDS if w in word_set)
            twist_hits = sum(1 for w in TWIST_WORDS if w in word_set)
            phrase_hits = sum(1 for p in HOOK_PHRASES if p in lower_text)
            punct_energy = min(2.5, (text.count("?") + text.count("!")) * 0.7)

            wps = len(words) / max(1.0, duration_win)
            pace_score = 1.6 if 2.0 <= wps <= 4.8 else (0.7 if 1.4 <= wps < 2.0 else 0.0)

            ending_score = 2.5 if clean_end else -3.0
            if next_unit is None or next_gap >= 1.5:
                ending_score += 2.5
            elif next_gap >= 0.5:
                ending_score += 1.2
            elif next_gap < 0.15:
                ending_score -= 1.2
            len_diff = abs(duration_win - clip_len)
            ideal_len_bonus = max(0.0, 2.2 - (len_diff / max(10.0, clip_len)) * 2.0)
            audio_bonus = _peak_boost_in_range(start, end, audio_peaks) * 3.5

            total_score = (
                opening_score
                + min(4.0, body_hooks * 0.9)
                + min(2.5, twist_hits * 1.1)
                + min(3.0, phrase_hits * 1.5)
                + punct_energy
                + pace_score
                + ending_score
                + ideal_len_bonus
                + audio_bonus
            )

            hook_src = opening_text if len(opening_text) >= 12 else text
            title = hook_src[:50].strip()
            if len(hook_src) > 50:
                title = (title.rsplit(" ", 1)[0] or title) + "..."

            virality_score = min(98, max(68, int(68 + total_score * 1.6)))
            pad_s, pad_e = _pad_dialogue_bounds(start, end, units, duration)

            candidates.append({
                "start": pad_s,
                "end": pad_e,
                "text": text,
                "score": round(total_score, 2),
                "virality_score": virality_score,
                "hook_title": title,
                "seo": _build_seo(title, text),
            })

    candidates.sort(key=lambda x: x["score"], reverse=True)

    selected = []
    deferred = []

    for candidate in candidates:
        if exclude_ranges and _overlap_ratio(candidate["start"], candidate["end"], exclude_ranges) >= 0.35:
            deferred.append(candidate)
            continue

        overlap = any(
            candidate["start"] < item["end"]
            and candidate["end"] > item["start"]
            for item in selected
        )
        if overlap:
            continue

        selected.append(candidate)
        if len(selected) >= max_highlights:
            break

    if len(selected) < max_highlights and deferred:
        deferred.sort(
            key=lambda c: (
                _overlap_ratio(c["start"], c["end"], exclude_ranges),
                -c["score"],
            )
        )
        for candidate in deferred:
            overlap = any(
                candidate["start"] < item["end"]
                and candidate["end"] > item["start"]
                for item in selected
            )
            if overlap:
                continue
            selected.append(candidate)
            if len(selected) >= max_highlights:
                break

    return sorted(selected, key=lambda x: x["start"])
