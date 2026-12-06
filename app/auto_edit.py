"""ClipCraft AI Studio — fast, robust face-aware framing suggestions and auto face detection.

Detects speaker faces using OpenCV Haar Cascades (frontal and profile)
to provide precise face centering for 9:16 vertical video renders.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from statistics import median
try:
    import cv2
except Exception:
    cv2 = None


MAX_SAMPLES = 12
DETECTION_WIDTH = 720


def _clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _detect_faces_gray(gray, frontal, alt, profile, min_face: tuple[int, int]):
    """Run frontal, alt, and left/right profile Haar cascades on a grayscale ROI."""
    faces = frontal.detectMultiScale(
        gray, scaleFactor=1.1, minNeighbors=4, minSize=min_face,
    )
    if len(faces) == 0 and alt is not None and not alt.empty():
        faces = alt.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=4, minSize=min_face,
        )
    if len(faces) == 0 and profile is not None and not profile.empty():
        faces = profile.detectMultiScale(
            gray, scaleFactor=1.12, minNeighbors=4, minSize=min_face,
        )
        if len(faces) == 0 and cv2 is not None:
            sh_g, sw_g = gray.shape[:2]
            flipped = cv2.flip(gray, 1)
            flipped_faces = profile.detectMultiScale(
                flipped, scaleFactor=1.12, minNeighbors=4, minSize=min_face,
            )
            if len(flipped_faces) > 0:
                faces = [
                    (sw_g - int(fx) - int(fw), int(fy), int(fw), int(fh))
                    for (fx, fy, fw, fh) in flipped_faces
                ]
    return faces


def _scan_corner_zones_for_face(gray, frontal, alt, profile) -> tuple[float, float] | None:
    """Zoom 2x into typical streamer webcam corners/edges with CLAHE contrast enhancement."""
    if cv2 is None or gray is None:
        return None
    sh, sw = gray.shape[:2]
    if sh < 120 or sw < 160:
        return None
    zones = [
        (0.00, 0.00, 0.34, 0.40),   # top-left
        (0.66, 0.00, 1.00, 0.40),   # top-right
        (0.00, 0.56, 0.34, 1.00),   # bottom-left
        (0.66, 0.56, 1.00, 1.00),   # bottom-right
        (0.00, 0.16, 0.32, 0.54),   # mid-left
        (0.68, 0.16, 1.00, 0.54),   # mid-right
    ]
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(6, 6))
    best = None
    for zx1, zy1, zx2, zy2 in zones:
        px1, py1 = int(sw * zx1), int(sh * zy1)
        px2, py2 = int(sw * zx2), int(sh * zy2)
        roi = gray[py1:py2, px1:px2]
        if roi.size == 0:
            continue
        rh, rw = roi.shape[:2]
        up = cv2.resize(roi, (rw * 2, rh * 2), interpolation=cv2.INTER_CUBIC)
        eq = clahe.apply(up)
        min_face = (max(26, rw // 6), max(26, rh // 6))
        faces = _detect_faces_gray(eq, frontal, alt, profile, min_face)
        if len(faces) > 0:
            fx, fy, fw, fh = max(faces, key=lambda f: int(f[2]) * int(f[3]))
            area = int(fw) * int(fh)
            cx = (px1 + (float(fx) + float(fw) / 2.0) / 2.0) / sw
            cy = (py1 + (float(fy) + float(fh) / 2.0) / 2.0) / sh
            if best is None or area > best[0]:
                best = (area, cx, cy)
    return (best[1], best[2]) if best is not None else None


@lru_cache(maxsize=1)
def _get_cascades():
    """Load OpenCV frontal and profile face classifiers once and cache them."""
    if cv2 is None or not hasattr(cv2, "CascadeClassifier") or not hasattr(cv2, "data") or not hasattr(cv2.data, "haarcascades"):
        return None, None, None
    try:
        frontal = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        profile = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
        alt = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
        if frontal.empty():
            return None, None, None
        return frontal, profile, alt
    except Exception:
        return None, None, None


def detect_clip_face_center(
    video_path: str,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    samples: int = 2,
) -> tuple[float, float, bool]:
    """Detect normalized horizontal (cx) and vertical (cy) face center (0.0 to 1.0).

    Returns (cx, cy, face_detected). Defaults to (0.5, 0.5, False) if no face is found.
    """
    cap = None
    try:
        if cv2 is None or not hasattr(cv2, "VideoCapture"):
            return 0.5, 0.5, False
        path = Path(video_path)
        if not path.is_file():
            return 0.5, 0.5, False

        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return 0.5, 0.5, False

        frontal, profile, alt = _get_cascades()
        if frontal is None or frontal.empty():
            return 0.5, 0.5, False

        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = max(1, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
        total_sec = total_frames / fps

        s_sec = max(0.0, float(start_sec))
        e_sec = min(total_sec, float(end_sec)) if (end_sec is not None and end_sec > s_sec) else total_sec
        if e_sec <= s_sec:
            e_sec = min(total_sec, s_sec + 10.0)

        dur_sec = max(0.2, e_sec - s_sec)
        count = max(1, min(samples, int(dur_sec * fps)))

        centers_x: list[float] = []
        centers_y: list[float] = []

        for i in range(count):
            target_sec = s_sec + ((i + 0.5) * dur_sec / count)
            cap.set(cv2.CAP_PROP_POS_MSEC, target_sec * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            height, width = frame.shape[:2]
            if height <= 0 or width <= 0:
                continue

            target_w = min(DETECTION_WIDTH, width)
            if width > target_w:
                target_h = max(1, round(height * target_w / width))
                small = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
            else:
                small = frame

            sh, sw = small.shape[:2]
            gray_raw = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
            gray = clahe.apply(gray_raw)

            # 1. Scan zoomed streamer webcam corners first if full frame fails, or full frame first
            min_face = (max(18, sw // 26), max(18, sh // 26))
            faces = _detect_faces_gray(gray, frontal, alt, profile, min_face)

            if len(faces) > 0:
                fx, fy, fw, fh = max(faces, key=lambda f: int(f[2]) * int(f[3]))
                centers_x.append((float(fx) + float(fw) / 2.0) / sw)
                centers_y.append((float(fy) + float(fh) / 2.0) / sh)
            else:
                corner_hit = _scan_corner_zones_for_face(gray_raw, frontal, alt, profile)
                if corner_hit is not None:
                    centers_x.append(corner_hit[0])
                    centers_y.append(corner_hit[1])

            if len(centers_x) >= 1 and samples <= 2:
                break
            if len(centers_x) >= 2:
                break

        if centers_x:
            cx = float(median(centers_x))
            cy = float(median(centers_y))
            return round(cx, 4), round(cy, 4), True

        return 0.5, 0.5, False

    finally:
        if cap is not None:
            cap.release()


def _detect_webcam_box_from_edges(
    gx_bin,
    gy_bin,
    sw: int,
    sh: int,
    *,
    edge_thresh: float = 0.42,
) -> tuple[float, float, float, float, float] | None:
    """Find the strongest rectangular corner/side webcam box in binary Sobel edge maps."""
    import numpy as np

    aspect_frame = sw / max(1.0, float(sh))
    best = None
    step_x = max(2, sw // 200)

    for side in ("left", "right"):
        span = slice(int(sw * 0.02), int(sw * 0.16)) if side == "left" else slice(int(sw * 0.84), int(sw * 0.98))
        row_strength = gy_bin[:, span].mean(axis=1)
        row_s = np.maximum(row_strength, np.maximum(np.roll(row_strength, 1), np.roll(row_strength, -1)))

        top_y1_cands = [0] + [int(y) for y in range(int(sh * 0.01), int(sh * 0.28)) if row_s[y] > edge_thresh]
        top_y2_cands = [int(y) for y in range(int(sh * 0.16), int(sh * 0.52)) if row_s[y] > edge_thresh]
        bot_y1_cands = [int(y) for y in range(int(sh * 0.46), int(sh * 0.82)) if row_s[y] > edge_thresh]
        bot_y2_cands = [sh - 1] + [int(y) for y in range(int(sh * 0.68), int(sh * 0.99)) if row_s[y] > edge_thresh]

        outer_x_cands = (
            [0] + [int(x) for x in range(1, max(2, int(sw * 0.06)), step_x)]
            if side == "left"
            else [sw - 1] + [int(x) for x in range(int(sw * 0.94), sw - 1, step_x)]
        )
        inner_x_cands = (
            range(int(sw * 0.14), int(sw * 0.36), step_x)
            if side == "left"
            else range(int(sw * 0.64), int(sw * 0.86), step_x)
        )

        # Pick strongest outer x border (or flush edge 0 / sw-1)
        for y1_list, y2_list, flush_top, flush_bot in (
            (top_y1_cands, top_y2_cands, True, False),
            (bot_y1_cands, bot_y2_cands, False, True),
        ):
            for y1 in y1_list:
                for y2 in y2_list:
                    bh = (y2 - y1) / sh
                    if not (0.16 <= bh <= 0.40):
                        continue
                    ht = 0.85 if (flush_top and y1 == 0) else float(row_s[y1])
                    hb = 0.85 if (flush_bot and y2 == sh - 1) else float(row_s[y2])
                    if ht < edge_thresh or hb < edge_thresh:
                        continue
                    best_ox = 0 if side == "left" else sw - 1
                    best_ov = 0.72
                    for ox in outer_x_cands:
                        if (side == "left" and ox == 0) or (side == "right" and ox == sw - 1):
                            continue
                        ov = float(gx_bin[y1:y2, max(0, ox - 1):min(sw, ox + 2)].max(axis=1).mean())
                        if ov > best_ov:
                            best_ov = ov
                            best_ox = ox
                    for x_edge in inner_x_cands:
                        bw = abs(x_edge - best_ox) / sw
                        box_aspect = (bw * aspect_frame) / bh
                        if not (1.10 <= box_aspect <= 2.15):
                            continue
                        vx = float(gx_bin[y1:y2, max(0, x_edge - 1):min(sw, x_edge + 2)].max(axis=1).mean())
                        if vx <= edge_thresh:
                            continue
                        score = vx + ht + hb + (0.15 if best_ov > 0.72 else 0.0)
                        nx1 = (best_ox / sw) if side == "left" else (x_edge / sw)
                        nx2 = (x_edge / sw) if side == "left" else (best_ox / sw)
                        if best is None or score > best[0]:
                            best = (score, nx1, y1 / sh, nx2, y2 / sh)
    return best


def _detect_webcam_box_in_frame(frame) -> tuple[float, float, float, float, float] | None:
    """Locate a rectangular corner/side streamer webcam overlay in a single BGR frame."""
    if cv2 is None or frame is None:
        return None
    import numpy as np

    h, w = frame.shape[:2]
    if h < 60 or w < 80:
        return None
    target_w = min(480, w)
    if w > target_w:
        target_h = max(1, round(h * target_w / w))
        small = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
    else:
        small = frame
    sh, sw = small.shape[:2]
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    gx_bin = (gx > 35).astype(np.float32)
    gy_bin = (gy > 35).astype(np.float32)
    return _detect_webcam_box_from_edges(gx_bin, gy_bin, sw, sh, edge_thresh=0.45)


def detect_webcam_box(
    video_path: str,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    samples: int = 4,
) -> tuple[float, float, float, float] | None:
    """Detect normalized (x1, y1, x2, y2) of a corner/side webcam box across sampled frames."""
    cap = None
    try:
        if cv2 is None or not hasattr(cv2, "VideoCapture"):
            return None
        import numpy as np
        path = Path(video_path)
        if not path.is_file():
            return None
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return None
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = max(1, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
        total_sec = total_frames / fps
        s_sec = max(0.0, float(start_sec))
        e_sec = min(total_sec, float(end_sec)) if (end_sec is not None and end_sec > s_sec) else total_sec
        if e_sec <= s_sec:
            e_sec = min(total_sec, s_sec + 10.0)
        dur_sec = max(0.2, e_sec - s_sec)
        count = max(1, min(samples, int(dur_sec * fps)))

        boxes: list[tuple[float, float, float, float]] = []
        gx_stack = []
        gy_stack = []
        sw, sh = 0, 0
        for i in range(count):
            target_sec = s_sec + ((i + 0.5) * dur_sec / count)
            cap.set(cv2.CAP_PROP_POS_MSEC, target_sec * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            h, w = frame.shape[:2]
            if h < 60 or w < 80:
                continue
            target_w = min(480, w)
            small = cv2.resize(frame, (target_w, max(1, round(h * target_w / w))), interpolation=cv2.INTER_AREA) if w > target_w else frame
            sh, sw = small.shape[:2]
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
            gx_stack.append(np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)))
            gy_stack.append(np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)))
            hit = _detect_webcam_box_in_frame(small)
            if hit is not None and hit[0] >= 1.95:
                _, x1, y1, x2, y2 = hit
                boxes.append((x1, y1, x2, y2))

        # Temporal persistent-edge pass: moving gameplay vanishes while stationary webcam border stays sharp
        if not boxes and len(gx_stack) >= 2 and sw > 0 and sh > 0:
            persist_gx = (np.min(np.stack(gx_stack, axis=0), axis=0) > 20).astype(np.float32)
            persist_gy = (np.min(np.stack(gy_stack, axis=0), axis=0) > 20).astype(np.float32)
            hit = _detect_webcam_box_from_edges(persist_gx, persist_gy, sw, sh, edge_thresh=0.36)
            if hit is not None and hit[0] >= 1.55:
                _, x1, y1, x2, y2 = hit
                boxes.append((x1, y1, x2, y2))

        if not boxes:
            return None
        x1 = float(median([b[0] for b in boxes]))
        y1 = float(median([b[1] for b in boxes]))
        x2 = float(median([b[2] for b in boxes]))
        y2 = float(median([b[3] for b in boxes]))
        bw = x2 - x1
        bh = y2 - y1
        if bw < 0.12 or bh < 0.14:
            return None
        pad_x = min(0.008, bw * 0.03)
        pad_y = min(0.008, bh * 0.03)
        return (
            round(max(0.0, x1 + (pad_x if x1 > 0.0 else 0.0)), 4),
            round(max(0.0, y1 + (pad_y if y1 > 0.0 else 0.0)), 4),
            round(min(1.0, x2 - (pad_x if x2 < 1.0 else 0.0)), 4),
            round(min(1.0, y2 - (pad_y if y2 < 1.0 else 0.0)), 4),
        )
    except Exception:
        return None
    finally:
        if cap is not None:
            cap.release()


def detect_face_timeline(
    video_path: str,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    interval_sec: float = 1.6,
    max_keyframes: int = 16,
) -> tuple[list[tuple[float, float]], float, float, bool]:
    """Track the active speaker's horizontal face center over time for smart 9:16 panning.

    Returns ([(t_rel, cx), ...], median_cx, median_cy, face_detected).
    """
    cap = None
    try:
        if cv2 is None or not hasattr(cv2, "VideoCapture"):
            return [], 0.5, 0.5, False
        path = Path(video_path)
        if not path.is_file():
            return [], 0.5, 0.5, False

        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return [], 0.5, 0.5, False

        frontal, profile, alt = _get_cascades()
        if frontal is None or frontal.empty():
            return [], 0.5, 0.5, False

        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = max(1, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
        total_sec = total_frames / fps

        s_sec = max(0.0, float(start_sec))
        e_sec = min(total_sec, float(end_sec)) if (end_sec is not None and end_sec > s_sec) else total_sec
        dur_sec = max(0.4, e_sec - s_sec)
        count = max(2, min(max_keyframes, int(round(dur_sec / max(0.8, interval_sec))) + 1))

        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        raw_hits: list[tuple[float, float, float]] = []
        for i in range(count):
            t_rel = (i / max(1, count - 1)) * dur_sec
            abs_sec = min(total_sec - 0.05, s_sec + t_rel)
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, abs_sec) * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            height, width = frame.shape[:2]
            if height <= 0 or width <= 0:
                continue
            target_w = min(480, width)
            if width > target_w:
                target_h = max(1, round(height * target_w / width))
                small = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
            else:
                small = frame
            sh, sw = small.shape[:2]
            gray_raw = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            gray = clahe.apply(gray_raw)
            min_face = (max(16, sw // 26), max(16, sh // 26))
            faces = _detect_faces_gray(gray, frontal, alt, profile, min_face)
            if len(faces) > 0:
                fx, fy, fw, fh = max(faces, key=lambda f: int(f[2]) * int(f[3]))
                cx = round(_clamp((float(fx) + float(fw) / 2.0) / sw, 0.08, 0.92), 4)
                cy = round(_clamp((float(fy) + float(fh) / 2.0) / sh, 0.10, 0.90), 4)
                raw_hits.append((round(t_rel, 2), cx, cy))
            else:
                corner_hit = _scan_corner_zones_for_face(gray_raw, frontal, alt, profile)
                if corner_hit is not None:
                    raw_hits.append((round(t_rel, 2), round(_clamp(corner_hit[0], 0.08, 0.92), 4), round(_clamp(corner_hit[1], 0.10, 0.90), 4)))

        if not raw_hits:
            return [], 0.5, 0.5, False

        med_cx = float(median(h[1] for h in raw_hits))
        med_cy = float(median(h[2] for h in raw_hits))

        # Temporal smoothing + deadzone compression to prevent micro-jitter
        smoothed: list[tuple[float, float]] = []
        ema_cx = raw_hits[0][1]
        for t_rel, cx, _ in raw_hits:
            if abs(cx - ema_cx) > 0.24:
                ema_cx = cx  # instant jump across hard camera cut
            elif abs(cx - ema_cx) >= 0.03:
                ema_cx = 0.55 * cx + 0.45 * ema_cx
            val = round(ema_cx, 4)
            if not smoothed or abs(val - smoothed[-1][1]) >= 0.035:
                smoothed.append((t_rel, val))
        if smoothed[-1][0] < dur_sec:
            smoothed.append((round(dur_sec, 2), smoothed[-1][1]))
        return smoothed[:max_keyframes], round(med_cx, 4), round(med_cy, 4), True
    except Exception:
        return [], 0.5, 0.5, False
    finally:
        if cap is not None:
            cap.release()


def build_smart_face_crop_expr(
    timeline: list[tuple[float, float]],
    fallback_cx: float = 0.5,
) -> str:
    """Build a safe piecewise-linear FFmpeg normalized cx(t) expression for crop x='min(max(0,iw*EXPR-ow/2),iw-ow)'."""
    if not timeline:
        return f"{fallback_cx:.4f}"
    if len(timeline) == 1:
        return f"{timeline[0][1]:.4f}"

    expr = f"{timeline[-1][1]:.4f}"
    for i in range(len(timeline) - 2, -1, -1):
        t0, x0 = timeline[i]
        t1, x1 = timeline[i + 1]
        dt = max(0.05, t1 - t0)
        if abs(x1 - x0) > 0.24:
            seg_expr = f"{x0:.4f}"  # hold before hard camera cut
        else:
            slope = (x1 - x0) / dt
            seg_expr = f"({x0:.4f}+({slope:.5f})*(t-{t0:.2f}))"
        expr = f"if(lt(t,{t1:.2f}),{seg_expr},{expr})"
    return expr


def auto_frame(video_path: str) -> dict:
    """Suggest stable framing from sparsely sampled frames, without rendering."""
    cx, cy, has_face = detect_clip_face_center(video_path, samples=MAX_SAMPLES)
    if not has_face:
        return {
            "zoom": 1.0,
            "offset_x": 0.0,
            "offset_y": 0.0,
            "aspect": "9:16",
            "face_detected": False,
        }

    # Center horizontally and gently clamp to keep face framed naturally
    offset_x = _clamp((cx - 0.5) * 1.5, -0.65, 0.65)
    offset_y = _clamp((cy - 0.5) * 1.2, -0.4, 0.4)
    zoom = 1.08

    return {
        "zoom": zoom,
        "offset_x": round(offset_x, 3),
        "offset_y": round(offset_y, 3),
        "aspect": "9:16",
        "face_detected": True,
        "face_cx": round(cx, 3),
        "face_cy": round(cy, 3),
    }
