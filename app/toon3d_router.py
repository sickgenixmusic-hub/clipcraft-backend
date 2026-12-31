"""FastAPI Router for 1-Click ₹0 Toon3D Horror Studio (Admin-Protected)."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOON_DIR = ROOT / "toon3d"
DEMOS_DIR = ROOT / "demos"
ALLOWED_SETS = {"home_night", "railway_platform", "highway_night"}
ALLOWED_LANGS = {"hi", "gu", "en"}
ALLOWED_ASPECTS = {"16:9", "9:16"}
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.(mp4|png)$")

_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}


class Toon3DGenerateRequest(BaseModel):
    topic: str = Field(
        default="Raat 3:17 baje bandh kamre ki khidki par dastak aur laal aankhon wala saya",
        min_length=4,
        max_length=240,
    )
    lang: str = "hi"
    set_type: str = "home_night"
    aspect: str = "16:9"
    shots: int = Field(default=5, ge=3, le=8)


def _run_toon3d_job(job_id: str, req: Toon3DGenerateRequest) -> None:
    slug = f"Toon3D_{req.lang.upper()}_{req.set_type.split('_')[0].upper()}_{job_id[:6]}"
    story_json = TOON_DIR / f"_job_{job_id[:8]}.json"
    out_mp4 = DEMOS_DIR / f"{slug}.mp4"
    out_png = DEMOS_DIR / f"{slug}_THUMB.png"
    py = sys.executable

    def _set(status: str, **kw: Any) -> None:
        with _JOBS_LOCK:
            if job_id in _JOBS:
                _JOBS[job_id].update({"status": status, "updated_at": time.time(), **kw})

    try:
        DEMOS_DIR.mkdir(parents=True, exist_ok=True)
        _set("generating_story")
        subprocess.run(
            [
                py, str(TOON_DIR / "generate_horror_story.py"),
                "--topic", req.topic,
                "--lang", req.lang,
                "--set", req.set_type,
                "--aspect", req.aspect,
                "--shots", str(req.shots),
                "--out", str(story_json),
            ],
            check=True, capture_output=True, text=True, timeout=180,
        )
        _set("rendering_3d")
        subprocess.run(
            [py, str(TOON_DIR / "build_toon_episode.py"), str(story_json), str(out_mp4)],
            check=True, capture_output=True, text=True, timeout=900,
        )
        _set("making_thumbnail")
        top_txt = {"hi": "RAAT 3:17 BAJE", "gu": "RAAT 3:17 VAAGE", "en": "3:17 AM HORROR"}[req.lang]
        bot_txt = {"hi": "KAUN THA WAHAN?!", "gu": "KON HATU TYA?!", "en": "DON'T LOOK!"}[req.lang]
        subprocess.run(
            [
                py, str(TOON_DIR / "make_horror_thumb.py"),
                str(out_mp4), str(out_png),
                "--ts", "1.0",
                "--badge", " ",
                "--top", top_txt,
                "--bottom", bot_txt,
            ],
            check=True, capture_output=True, text=True, timeout=60,
        )
        _set("ready", video_file=out_mp4.name, thumb_file=out_png.name, size_mb=round(out_mp4.stat().st_size / (1024 * 1024), 2))
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or exc.stdout or str(exc))[-400:]
        _set("failed", error=err)
    except Exception as exc:
        _set("failed", error=str(exc)[:400])
    finally:
        story_json.unlink(missing_ok=True)


def create_toon3d_router(admin_dep: Any) -> APIRouter:
    router = APIRouter(prefix="/api/admin/toon3d", tags=["toon3d"])

    @router.get("/list")
    def list_toon3d_assets(_: dict = Depends(admin_dep)) -> dict[str, Any]:
        DEMOS_DIR.mkdir(parents=True, exist_ok=True)
        files = []
        for p in sorted(DEMOS_DIR.glob("Toon3D_*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True):
            thumb = DEMOS_DIR / f"{p.stem}_THUMB.png"
            files.append({
                "name": p.name,
                "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                "updated_at": p.stat().st_mtime,
                "thumb": thumb.name if thumb.is_file() else None,
            })
        with _JOBS_LOCK:
            jobs = sorted(_JOBS.values(), key=lambda j: j["created_at"], reverse=True)[:12]
        return {"files": files, "jobs": jobs}

    @router.post("/generate")
    def start_toon3d_generate(body: Toon3DGenerateRequest, _: dict = Depends(admin_dep)) -> dict[str, Any]:
        if body.lang not in ALLOWED_LANGS:
            raise HTTPException(400, f"lang must be one of {sorted(ALLOWED_LANGS)}")
        if body.set_type not in ALLOWED_SETS:
            raise HTTPException(400, f"set_type must be one of {sorted(ALLOWED_SETS)}")
        if body.aspect not in ALLOWED_ASPECTS:
            raise HTTPException(400, f"aspect must be one of {sorted(ALLOWED_ASPECTS)}")
        job_id = uuid.uuid4().hex
        now = time.time()
        with _JOBS_LOCK:
            _JOBS[job_id] = {
                "id": job_id,
                "status": "queued",
                "topic": body.topic,
                "lang": body.lang,
                "set_type": body.set_type,
                "aspect": body.aspect,
                "shots": body.shots,
                "created_at": now,
                "updated_at": now,
            }
        t = threading.Thread(target=_run_toon3d_job, args=(job_id, body), daemon=True)
        t.start()
        return {"status": "queued", "job_id": job_id}

    @router.get("/file/{filename}")
    def get_toon3d_file(filename: str, _: dict = Depends(admin_dep)) -> FileResponse:
        if not SAFE_NAME_RE.match(filename) or not filename.startswith("Toon3D_"):
            raise HTTPException(400, "Invalid filename")
        target = (DEMOS_DIR / filename).resolve()
        if target.parent != DEMOS_DIR.resolve() or not target.is_file():
            raise HTTPException(404, "File not found")
        media = "video/mp4" if target.suffix.lower() == ".mp4" else "image/png"
        return FileResponse(target, media_type=media, filename=target.name)

    return router
