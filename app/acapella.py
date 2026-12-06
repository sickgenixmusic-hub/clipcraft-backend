"""AI Acapella & Stem Separator powered by Meta Demucs (with VPS CPU semaphore & quota tracking)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

log = logging.getLogger("creator_studio.acapella")

# Monthly stem-separation allowances by plan (Music Pro is the dedicated Acapella plan)
STEM_LIMITS = {
    "free": 1,       # 1 free 30s preview demo
    "mini": 2,       # 2 x 30s previews
    "music_pro": 40, # Dedicated ₹499 / $6 Acapella Studio plan (Full tracks + 4-stem + WAV)
    "starter": 3,
    "pro": 15,
    "scale": 80,
}
FULL_TRACK_PLANS = {"music_pro", "pro", "scale"}


def _demucs_available() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("demucs") is not None
    except Exception:
        return False


class AcapellaEngine:
    """Manages Demucs stem separation jobs, 1-worker VPS semaphore, and monthly stem quotas."""

    def __init__(
        self,
        db_path: Path,
        jobs_dir: Path,
        plan_connection_fn: Callable[[], sqlite3.Connection],
        is_owner_fn: Callable[[str, str], bool],
        active_plan_fn: Callable[[tuple | None], str],
    ):
        self.db_path = db_path
        self.stems_dir = jobs_dir.parent / "acapella_jobs"
        self.stems_dir.mkdir(parents=True, exist_ok=True)
        self.plan_connection = plan_connection_fn
        self.is_owner = is_owner_fn
        self.active_plan = active_plan_fn
        # Protect 4 vCPU / 8 GB VPS from simultaneous Demucs runs
        self._demucs_sem = threading.Semaphore(1)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.plan_connection() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS stem_usage (
                    job_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    month TEXT NOT NULL,
                    stems INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)

    def get_quota(self, user: dict) -> dict[str, Any]:
        uid = user["sub"]
        email = str(user.get("email", ""))
        if self.is_owner(uid, email):
            return {
                "plan": "scale",
                "full_access": True,
                "demucs_installed": _demucs_available(),
                "limit": 9999,
                "used": 0,
                "remaining": 9999,
                "preview_seconds": 0,
            }
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with self.plan_connection() as db:
            self._ensure_tables()
            row = db.execute("SELECT plan, pro_until FROM accounts WHERE user_id = ?", (uid,)).fetchone()
            used = db.execute(
                "SELECT COALESCE(SUM(stems), 0) FROM stem_usage WHERE user_id = ? AND month = ? AND state IN ('reserved', 'completed')",
                (uid, month),
            ).fetchone()[0]
        plan = self.active_plan(row) if row else "free"
        limit = STEM_LIMITS.get(plan, 1)
        full_access = plan in FULL_TRACK_PLANS
        return {
            "plan": plan,
            "full_access": full_access,
            "demucs_installed": _demucs_available(),
            "limit": limit,
            "used": int(used or 0),
            "remaining": max(0, limit - int(used or 0)),
            "preview_seconds": 0 if full_access else 30,
        }

    def _reserve_stem(self, job_id: str, user: dict) -> dict[str, Any]:
        quota = self.get_quota(user)
        if not quota["full_access"] and quota["remaining"] <= 0:
            raise HTTPException(
                403,
                "Free preview quota reached. Upgrade to Music Pro (₹499/mo) for 40 Full-Track Demucs Acapella splits.",
            )
        if quota["remaining"] <= 0:
            raise HTTPException(
                403,
                f"Monthly Acapella limit ({quota['limit']}) reached. Upgrade plan for more stems.",
            )
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with self.plan_connection() as db:
            db.execute(
                "INSERT INTO stem_usage (job_id, user_id, month, stems, state, created_at) VALUES (?, ?, ?, 1, 'reserved', ?)",
                (job_id, user["sub"], month, datetime.now(timezone.utc).isoformat()),
            )
        return quota

    def _finish_stem(self, job_id: str, ok: bool) -> None:
        try:
            with self.plan_connection() as db:
                db.execute(
                    "UPDATE stem_usage SET state = ? WHERE job_id = ?",
                    ("completed" if ok else "failed", job_id),
                )
        except Exception as exc:
            log.warning("stem_usage finish update failed for %s: %s", job_id, exc)

    def _set_state(self, job_id: str, **patch: Any) -> None:
        with self._lock:
            cur = self._jobs.setdefault(job_id, {"job_id": job_id})
            cur.update(patch)
        state_file = self.stems_dir / job_id / "result.json"
        if state_file.parent.is_dir():
            try:
                with self._lock:
                    snapshot = dict(self._jobs[job_id])
                state_file.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass

    def get_status(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            if job_id in self._jobs:
                return dict(self._jobs[job_id])
        res_file = self.stems_dir / job_id / "result.json"
        if res_file.is_file():
            try:
                return json.loads(res_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return None

    def _download_yt_audio(self, url: str, out_wav: Path, preview_seconds: int = 0) -> str:
        from app.main import _yt_dlp_platform_args
        raw_audio = out_wav.with_name("yt_raw.m4a")
        cmd = [
            sys.executable, "-m", "yt_dlp",
            *_yt_dlp_platform_args(url),
            "--no-playlist", "--no-progress", "--socket-timeout", "12",
            "-f", "ba[ext=m4a]/ba/b",
            "-o", str(raw_audio),
            "--", url,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        if res.returncode != 0 or not raw_audio.is_file():
            raise RuntimeError(f"YouTube audio download failed: {(res.stderr or '')[-300:]}")
        ff_cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(raw_audio)]
        if preview_seconds > 0:
            ff_cmd.extend(["-t", str(preview_seconds)])
        ff_cmd.extend(["-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(out_wav)])
        subprocess.run(ff_cmd, check=True, capture_output=True, timeout=120)
        raw_audio.unlink(missing_ok=True)
        return url

    def _encode_stem(self, src_wav: Path, dst_path: Path, fmt: Literal["mp3", "wav"]) -> None:
        args = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(src_wav)]
        if fmt == "mp3":
            args.extend(["-c:a", "libmp3lame", "-b:a", "320k", str(dst_path)])
        else:
            args.extend(["-c:a", "pcm_s16le", str(dst_path)])
        subprocess.run(args, check=True, capture_output=True, timeout=120)

    def _separate_with_demucs(
        self,
        wav_in: Path,
        out_dir: Path,
        stems_mode: Literal["2stems", "4stems"],
        job_id: str | None = None,
    ) -> dict[str, Path]:
        demucs_out = out_dir / "demucs_raw"
        demucs_out.mkdir(parents=True, exist_ok=True)
        # Single-process PyTorch OpenMP (--overlap 0.12 --segment 7) avoids multi-process RAM bloat & CPU thrashing on 4 vCPU
        cmd = [
            sys.executable, "-m", "demucs",
            "-n", "htdemucs",
            "--overlap", "0.12",
            "--segment", "7",
            "-o", str(demucs_out),
        ]
        if stems_mode == "2stems":
            cmd.extend(["--two-stems", "vocals"])
        cmd.append(str(wav_in))

        env = os.environ.copy()
        threads = str(max(2, min(4, os.cpu_count() or 4)))
        env["OMP_NUM_THREADS"] = threads
        env["MKL_NUM_THREADS"] = threads
        env["TORCH_NUM_THREADS"] = threads

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env,
        )
        tail_chunks: list[str] = []

        def _drain_stderr() -> None:
            if not proc.stderr:
                return
            last_pct = -1
            buf = ""
            while True:
                chunk = proc.stderr.read(256)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="ignore")
                tail_chunks.append(text)
                if len(tail_chunks) > 40:
                    del tail_chunks[:20]
                buf = (buf + text)[-256:]
                matches = re.findall(r"(\d{1,3})%\|", buf)
                if matches and job_id:
                    pct = max(0, min(100, int(matches[-1])))
                    if pct >= last_pct + 3 or (pct == 100 and last_pct < 100):
                        last_pct = pct
                        ui_pct = 50 + int(pct * 0.30)
                        self._set_state(
                            job_id,
                            status="running",
                            stage=f"Running Meta Demucs (htdemucs) AI separation ({pct}%)...",
                            progress=ui_pct,
                        )

        reader = threading.Thread(target=_drain_stderr, daemon=True)
        reader.start()
        try:
            rc = proc.wait(timeout=1500)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
            raise RuntimeError("AI Stem separation timed out on a very long track (>25 min). Try splitting into a shorter audio clip.")
        finally:
            reader.join(timeout=3)

        if rc != 0:
            err_tail = "".join(tail_chunks).strip()[-300:]
            raise RuntimeError(f"Demucs failed (code {rc}): {err_tail or 'unknown error'}")

        track_dir = demucs_out / "htdemucs" / wav_in.stem
        if not track_dir.is_dir():
            # Find any subdir under htdemucs
            ht_root = demucs_out / "htdemucs"
            subdirs = [p for p in ht_root.iterdir() if p.is_dir()] if ht_root.is_dir() else []
            if not subdirs:
                raise RuntimeError("Demucs finished without stem files.")
            track_dir = subdirs[0]

        mapping: dict[str, Path] = {}
        for stem_file in track_dir.glob("*.wav"):
            mapping[stem_file.stem.lower()] = stem_file
        if not mapping:
            raise RuntimeError("No Demucs stem WAV outputs were produced.")
        return mapping

    def _separate_ffmpeg_fallback(self, wav_in: Path, out_dir: Path) -> dict[str, Path]:
        """Lightweight mid-side FFmpeg vocal/instrumental split if Demucs is not yet installed."""
        fb_dir = out_dir / "ffmpeg_fb"
        fb_dir.mkdir(parents=True, exist_ok=True)
        vocals = fb_dir / "vocals.wav"
        no_vocals = fb_dir / "no_vocals.wav"
        # Isolate center vocals cleanly + band-focus voice frequencies
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(wav_in),
                "-af", "pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1,highpass=f=170,lowpass=f=7200,acompressor=threshold=0.15:ratio=2:makeup=1.4",
                str(vocals),
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
        # Subtract center channel for instrumental/karaoke bed
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(wav_in),
                "-af", "stereotools=mlev=0.05",
                str(no_vocals),
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
        return {"vocals": vocals, "no_vocals": no_vocals}

    def run_job(
        self,
        job_id: str,
        *,
        source_url: str = "",
        uploaded_wav: Path | None = None,
        stems_mode: Literal["2stems", "4stems"] = "2stems",
        out_format: Literal["mp3", "wav"] = "mp3",
        preview_seconds: int = 0,
        source_label: str = "Track",
    ) -> None:
        job_dir = self.stems_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        try:
            input_wav = job_dir / "input.wav"
            if source_url:
                self._set_state(job_id, status="running", stage="Downloading audio from YouTube...", progress=18)
                self._download_yt_audio(source_url, input_wav, preview_seconds=preview_seconds)
            elif uploaded_wav and uploaded_wav.is_file():
                self._set_state(job_id, status="running", stage="Preparing uploaded audio...", progress=18)
                ff_cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-i", str(uploaded_wav)]
                if preview_seconds > 0:
                    ff_cmd.extend(["-t", str(preview_seconds)])
                ff_cmd.extend(["-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(input_wav)])
                subprocess.run(ff_cmd, check=True, capture_output=True, timeout=120)
                uploaded_wav.unlink(missing_ok=True)
            else:
                raise RuntimeError("Missing audio input.")

            self._set_state(job_id, status="running", stage="Waiting for AI Stem engine slot...", progress=32)
            with self._demucs_sem:
                if _demucs_available():
                    self._set_state(
                        job_id,
                        status="running",
                        stage="Running Meta Demucs (htdemucs) AI separation...",
                        progress=50,
                    )
                    engine = "demucs-htdemucs"
                    raw_stems = self._separate_with_demucs(input_wav, job_dir, stems_mode, job_id=job_id)
                else:
                    self._set_state(
                        job_id,
                        status="running",
                        stage="Running fast studio vocal/beat separator...",
                        progress=50,
                    )
                    engine = "studio-midside"
                    raw_stems = self._separate_ffmpeg_fallback(input_wav, job_dir)

            self._set_state(job_id, status="running", stage="Exporting clean stem files...", progress=82)
            final_dir = job_dir / "stems"
            final_dir.mkdir(parents=True, exist_ok=True)

            label_map = {
                "vocals": "Vocals (Acapella)",
                "no_vocals": "Instrumental (No Vocals)",
                "drums": "Drums",
                "bass": "Bass",
                "other": "Melody / Synths",
            }
            out_stems: list[dict[str, str]] = []
            for key, src_p in raw_stems.items():
                ext = "wav" if out_format == "wav" else "mp3"
                dst_p = final_dir / f"{key}.{ext}"
                self._encode_stem(src_p, dst_p, out_format)
                out_stems.append({
                    "key": key,
                    "label": label_map.get(key, key.title()),
                    "filename": dst_p.name,
                    "download_url": f"/api/acapella/jobs/{job_id}/stems/{key}",
                })

            # Clean heavy intermediate files to protect 80 GB VPS SSD
            input_wav.unlink(missing_ok=True)
            shutil.rmtree(job_dir / "demucs_raw", ignore_errors=True)
            shutil.rmtree(job_dir / "ffmpeg_fb", ignore_errors=True)

            self._finish_stem(job_id, True)
            self._set_state(
                job_id,
                status="completed",
                stage="Stems ready!",
                progress=100,
                engine=engine,
                stems_mode=stems_mode,
                format=out_format,
                preview_limited=preview_seconds > 0,
                source_label=source_label,
                stems=out_stems,
            )
        except Exception as exc:
            log.exception("Acapella job %s failed", job_id)
            input_wav = job_dir / "input.wav"
            input_wav.unlink(missing_ok=True)
            shutil.rmtree(job_dir / "demucs_raw", ignore_errors=True)
            shutil.rmtree(job_dir / "ffmpeg_fb", ignore_errors=True)
            self._finish_stem(job_id, False)
            self._set_state(job_id, status="failed", stage="Failed", error=str(exc)[:300])


def create_acapella_router(
    engine: AcapellaEngine,
    current_user_dep: Any,
    valid_video_url_fn: Callable[[str], bool],
) -> APIRouter:
    router = APIRouter(prefix="/api/acapella", tags=["acapella"])

    @router.get("/quota")
    def acapella_quota(user: dict = Depends(current_user_dep)):
        return engine.get_quota(user)

    @router.post("/separate")
    async def acapella_separate(
        youtube_url: str = Form(""),
        stems_mode: Literal["2stems", "4stems"] = Form("2stems"),
        out_format: Literal["mp3", "wav"] = Form("mp3"),
        file: UploadFile | None = File(None),
        user: dict = Depends(current_user_dep),
    ):
        clean_url = (youtube_url or "").strip()
        if not clean_url and file is None:
            raise HTTPException(400, "Provide a YouTube URL or upload an MP3 / WAV / MP4 file.")
        if clean_url and not valid_video_url_fn(clean_url):
            raise HTTPException(400, "Enter a valid YouTube URL.")

        job_id = uuid.uuid4().hex
        quota = engine._reserve_stem(job_id, user)
        if not quota["full_access"]:
            stems_mode = "2stems"
            out_format = "mp3"

        job_dir = engine.stems_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        uploaded_path: Path | None = None
        source_label = clean_url
        if file is not None:
            ext = Path(file.filename or "audio.mp3").suffix or ".mp3"
            uploaded_path = job_dir / f"upload{ext}"
            with uploaded_path.open("wb") as buf:
                shutil.copyfileobj(file.file, buf, length=1024 * 1024)
            source_label = file.filename or "Uploaded Track"

        engine._set_state(job_id, status="queued", stage="Queued for AI Acapella split...", progress=5)
        threading.Thread(
            target=engine.run_job,
            kwargs={
                "job_id": job_id,
                "source_url": "" if uploaded_path else clean_url,
                "uploaded_wav": uploaded_path,
                "stems_mode": stems_mode,
                "out_format": out_format,
                "preview_seconds": int(quota["preview_seconds"]),
                "source_label": source_label,
            },
            name=f"acapella-{job_id[:8]}",
            daemon=True,
        ).start()
        return {"job_id": job_id, "status": "queued", "quota": quota}

    @router.get("/jobs/{job_id}")
    def acapella_status(job_id: str, _: dict = Depends(current_user_dep)):
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise HTTPException(400, "Invalid job ID")
        data = engine.get_status(job_id)
        if not data:
            raise HTTPException(404, "Acapella job not found")
        return data

    @router.get("/jobs/{job_id}/stems/{stem_key}")
    def acapella_download_stem(job_id: str, stem_key: str):
        if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not re.fullmatch(r"[a-z_]{2,20}", stem_key):
            raise HTTPException(400, "Invalid request")
        stems_dir = engine.stems_dir / job_id / "stems"
        for ext in ("mp3", "wav"):
            cand = stems_dir / f"{stem_key}.{ext}"
            if cand.is_file():
                mime = "audio/mpeg" if ext == "mp3" else "audio/wav"
                return FileResponse(cand, media_type=mime, filename=f"clipraag_{stem_key}.{ext}", content_disposition_type="inline")
        raise HTTPException(404, "Stem file not found")

    return router
