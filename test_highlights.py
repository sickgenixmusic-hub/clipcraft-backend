
import json
from pathlib import Path

from app.workers.highlight_detector import detect_highlights

BASE_DIR = Path(__file__).resolve().parent
TRANSCRIPT_PATH = BASE_DIR / "downloads" / "transcript.json"
HIGHLIGHTS_PATH = BASE_DIR / "downloads" / "highlights.json"


def main():
    if not TRANSCRIPT_PATH.is_file():
        print("ERROR: transcript.json not found!")
        return

    with open(TRANSCRIPT_PATH, "r", encoding="utf-8") as f:
        transcript = json.load(f)

    print("Transcript Language:", transcript.get("language"))

    highlights = detect_highlights(
        transcript,
        max_highlights=5
    )

    if not highlights:
        print("ERROR: No highlights detected!")
        return

    with open(HIGHLIGHTS_PATH, "w", encoding="utf-8") as f:
        json.dump(highlights, f, ensure_ascii=False, indent=2)

    print("\nHIGHLIGHT DETECTION SUCCESS!")
    print("Total Highlights:", len(highlights))

    for i, clip in enumerate(highlights, 1):
        print("\nClip:", i)
        print("Start:", clip["start"])
        print("End:", clip["end"])
        print("Text:", clip["text"])

    print("\nSaved:", HIGHLIGHTS_PATH)


if __name__ == "__main__":
    main()
