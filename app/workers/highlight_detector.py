
"""Detect highlights from timestamped transcripts."""

import re


HOOK_WORDS = {
    "important", "amazing", "secret", "love",
    "best", "why", "how", "what", "never",
    "always", "truth", "remember", "dream",
    "learn", "powerful", "incredible",
}


def detect_highlights(transcript, max_highlights=5):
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

    candidates = []

    for i in range(len(segments)):
        start = segments[i]["start"]
        end = start
        texts = []

        for segment in segments[i:]:
            if texts and segment["start"] - end > 5:
                break

            proposed_end = max(end, segment["end"])

            if proposed_end - start > 45:
                break

            end = proposed_end
            texts.append(segment["text"])

            duration = end - start

            if duration < 10:
                continue

            text = " ".join(texts)
            words = set(re.findall(r"[a-zA-Z]+", text.lower()))

            score = min(len(text) / 100, 3)

            if "?" in text or "!" in text:
                score += 1

            score += sum(
                1 for word in HOOK_WORDS if word in words
            )

            if 15 <= duration <= 35:
                score += 1

            title = text[:40].strip()

            if len(text) > 40:
                title += "..."

            candidates.append({
                "start": round(start, 2),
                "end": round(end, 2),
                "text": text,
                "score": round(score, 2),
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
