"""ClipCraft AI Studio — fast, conservative face-aware framing suggestions.

Returns the existing /auto-edit API settings contract. This module analyzes
frames only; effects and video rendering are handled by the export pipeline.
"""

from __future__ import annotations

from pathlib import Path
from statistics import median
import cv2


MAX_SAMPLES = 10
DETECTION_WIDTH = 480


def _clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def auto_frame(video_path: str) -> dict:
    """Suggest stable framing from sparsely sampled frames, without rendering."""
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video not found: {path}")

    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError("Cannot open video")

    cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    )
    if cascade.empty():
        cap.release()
        raise RuntimeError("OpenCV face detector is unavailable")

    centers_x: list[float] = []
    centers_y: list[float] = []
    face_sizes: list[float] = []
    frame_count = max(0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
    checked = 0

    try:
        # Evenly distributed samples keep analysis fast for long videos.
        count = min(MAX_SAMPLES, frame_count) if frame_count else MAX_SAMPLES
        for i in range(count):
            if frame_count:
                frame_index = min(frame_count - 1, int(frame_count * (i + 0.5) / count))
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            height, width = frame.shape[:2]
            if height <= 0 or width <= 0:
                continue
            checked += 1
            target_width = min(DETECTION_WIDTH, width)
            if width > target_width:
                scaled_height = max(1, round(height * target_width / width))
                small = cv2.resize(frame, (target_width, scaled_height), interpolation=cv2.INTER_AREA)
            else:
                small = frame
            sh, sw = small.shape[:2]
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            gray = cv2.equalizeHist(gray)
            faces = cascade.detectMultiScale(
                gray, scaleFactor=1.12, minNeighbors=5,
                minSize=(max(20, sw // 24), max(20, sh // 24)),
            )
            if len(faces) == 0:
                continue
            # Prefer the most prominent face; median suppresses transient outliers.
            x, y, w, h = max(faces, key=lambda f: int(f[2]) * int(f[3]))
            centers_x.append((float(x) + float(w) / 2) / sw)
            centers_y.append((float(y) + float(h) / 2) / sh)
            face_sizes.append(float(w) / sw)
    finally:
        cap.release()

    if not centers_x:
        return {
            "zoom": 1.0,
            "offset_x": 0.0,
            "offset_y": 0.0,
            "aspect": "9:16",
            "face_detected": False,
        }

    # Small changes are less distracting than aggressive automatic cropping.
    cx = float(median(centers_x))
    cy = float(median(centers_y))
    prominence = float(median(face_sizes))
    zoom = 1.08 if prominence >= 0.22 else 1.12
    # Avoid pushing a face to the extreme edge of the frame.
    offset_x = _clamp((cx - 0.5) * 1.5, -0.55, 0.55)
    offset_y = _clamp((cy - 0.5) * 1.2, -0.4, 0.4)
    return {
        "zoom": zoom,
        "offset_x": round(offset_x, 3),
        "offset_y": round(offset_y, 3),
        "aspect": "9:16",
        "face_detected": True,
    }
