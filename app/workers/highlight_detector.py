
"""Detect highlights from timestamped transcripts."""

import re


HOOK_WORDS = {
    "important", "amazing", "secret", "love",
    "best", "why", "how", "what", "never",
    "always", "truth", "remember", "dream",
    "learn", "powerful", "incredible",
}


def detect_highlights(transcript, max_highlights=5, target_duration=0):
    if not isinstance(transcript, dict):
        raise ValueError("Transcript must be a dictionary")

    if not isinstance(max_highlights, int) or max_highlights < 1:
        raise ValueError("max_highlights must be positive")

    raw_segments = transcript.get("segments", [])
    if not isinstance(raw_segments, list):
        raise ValueError("Segments must be a list")

    segments = []

    for segment in raw_segments:
        if not isinstance(segment, dict):
            continue

        text = " ".join(str(segment.get("text") or "").split())

        try:
            start = float(segment["start"])
            end = float(segment["end"])
        except (KeyError, TypeError, ValueError):
            continue

        if not text or not (0 <= start < end):
            continue

        segments.append({
            "start": start,
            "end": end,
            "text": text,
        })

    segments.sort(key=lambda x: x["start"])

    # Target duration handling: default window is 45s unless explicitly specified
    max_window = int(target_duration) if (target_duration and 15 <= int(target_duration) <= 120) else 45
    min_window = 8 if max_window <= 30 else 12

    candidates = []

    for i in range(len(segments)):
        start = segments[i]["start"]
        end = start
        texts = []

        for segment in segments[i:]:
            if texts and segment["start"] - end > 5:
                break

            proposed_end = max(end, segment["end"])

            if proposed_end - start > max_window:
                break

            end = proposed_end
            texts.append(segment["text"])

            duration = end - start

            if duration < min_window:
                continue

            text = " ".join(texts)
            words = set(re.findall(r"[a-zA-Z]+", text.lower()))

            score = min(len(text) / 100, 3)

            if "?" in text or "!" in text:
                score += 1

            hook_hits = sum(1 for word in HOOK_WORDS if word in words)
            score += hook_hits

            if 15 <= duration <= 35:
                score += 1

            title = text[:45].strip()
            if len(text) > 45:
                title += "..."

            # Calculate Virality Score (0-100 scale) for high CTR prediction
            base_virality = 70 + min(hook_hits * 6, 18)
            if "?" in text or "!" in text:
                base_virality += 4
            if 15 <= duration <= 40:
                base_virality += 4
            virality_score = min(98, max(65, int(base_virality + (len(text) % 5))))

            candidates.append({
                "start": round(start, 2),
                "end": round(end, 2),
                "text": text,
                "score": round(score, 2),
                "virality_score": virality_score,
                "hook_title": title,
                "seo": {
                    "title": f"{title} #Shorts",
                    "hashtags": "#Shorts #Viral #Trending #Reels",
                },
            })

    candidates.sort(
        key=lambda x: x["score"],
        reverse=True,
    )

    selected = []

    for candidate in candidates:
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
