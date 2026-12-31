"""
Production-grade Scalable Job Queue, Concurrency Limiter, Error Logger, and Metrics
Engine for AI_Clipper (Ubuntu 24.04 VPS & Production Environments).
"""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:
    import psutil
except ImportError:
    psutil = None

logger = logging.getLogger("ai_clipper.queue")
logger.setLevel(logging.INFO)

BASE_DIR = Path(__file__).resolve().parent.parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
JOBS_DIR = DOWNLOADS_DIR / "jobs"
DB_PATH = BASE_DIR / "clipcraft_plans.sqlite3"

# Ensure directories exist
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)


# -----------------------------------------------------------------------------
# Database Setup for Jobs & Errors
# -----------------------------------------------------------------------------
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=20.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_queue_tables() -> None:
    with get_db() as db:
        # Structured Error Logging table
        db.execute("""
            CREATE TABLE IF NOT EXISTS system_errors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                job_id TEXT,
                category TEXT NOT NULL,
                source_info TEXT,
                message TEXT NOT NULL,
                traceback TEXT,
                resolved INTEGER NOT NULL DEFAULT 0
            )
        """)
        # Detailed Job Ledger table
        db.execute("""
            CREATE TABLE IF NOT EXISTS render_jobs (
                job_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                status TEXT NOT NULL,
                stage TEXT NOT NULL,
                source_type TEXT NOT NULL,
                source_info TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT,
                duration_seconds REAL,
                clip_count INTEGER NOT NULL DEFAULT 0,
                error_message TEXT,
                options_json TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_errors_resolved ON system_errors(resolved)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON render_jobs(status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_created ON render_jobs(created_at)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS site_visits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day_ist TEXT NOT NULL,
                path TEXT NOT NULL,
                referrer_host TEXT NOT NULL DEFAULT 'direct',
                visitor_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_visits_day ON site_visits(day_ist)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_visits_path ON site_visits(path)")


init_queue_tables()


# -----------------------------------------------------------------------------
# Concurrency Limiter & Worker State
# -----------------------------------------------------------------------------
class QueueManager:
    def __init__(self, default_workers: int = 3):
        self._lock = threading.RLock()
        self.max_workers = default_workers
        self.maintenance_mode = False
        
        # Thread pool with upper capacity of 8 worker threads
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="render-worker")
        self._semaphore = threading.Semaphore(self.max_workers)
        self._wake_event = threading.Event()
        
        # Live queue: list of job dicts
        self._queue: collections.deque[Dict[str, Any]] = collections.deque()
        self._queued_ids: List[str] = []
        
        # In-memory tracking for instant status lookups
        self._active_jobs: Dict[str, Dict[str, Any]] = {}
        self._running_jobs: Dict[str, threading.Thread] = {}
        self._abort_events: Dict[str, threading.Event] = {}

        # Traffic & render counters
        self._total_visits = 0
        self._renders_today = 0
        self._last_day = datetime.now(timezone.utc).date()

        # Start background queue dispatcher
        self._dispatcher_thread = threading.Thread(target=self._dispatcher_loop, daemon=True, name="queue-dispatcher")
        self._dispatcher_thread.start()

        # Start background auto-cleanup task
        self._cleanup_thread = threading.Thread(target=self._cleanup_loop, daemon=True, name="storage-cleanup")
        self._cleanup_thread.start()

    def set_max_concurrency(self, workers: int) -> int:
        workers = max(1, min(8, int(workers)))
        with self._lock:
            diff = workers - self.max_workers
            self.max_workers = workers
            if diff > 0:
                for _ in range(diff):
                    self._semaphore.release()
            elif diff < 0:
                # Decrement without blocking
                for _ in range(abs(diff)):
                    self._semaphore.acquire(blocking=False)
        logger.info("Max concurrent render workers updated to %d", workers)
        return self.max_workers

    def set_maintenance_mode(self, enabled: bool) -> bool:
        with self._lock:
            self.maintenance_mode = bool(enabled)
        logger.info("Maintenance mode set to %s", self.maintenance_mode)
        return self.maintenance_mode

    def record_visit(self) -> None:
        with self._lock:
            self._total_visits += 1

    def record_pageview(
        self,
        path: str,
        referrer: str = "",
        client_ip: str = "",
        user_agent: str = "",
    ) -> None:
        clean_path = (path or "/").split("?")[0].strip()[:180] or "/"
        if clean_path.startswith("/admin"):
            return
        now_utc = datetime.now(timezone.utc)
        day_ist = (now_utc + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
        fp_src = f"{day_ist}|{client_ip.strip()}|{(user_agent or '').strip()[:120]}"
        visitor_hash = hashlib.sha256(fp_src.encode("utf-8", errors="ignore")).hexdigest()[:24]
        ref_host = "direct"
        if referrer and referrer.strip():
            try:
                h = (urlparse(referrer.strip()).hostname or "").lower()
                if h.startswith("www."):
                    h = h[4:]
                if h in ("clipcraft-ai-studio.pages.dev", "localhost", "127.0.0.1"):
                    ref_host = "internal"
                elif h:
                    ref_host = h[:80]
            except Exception:
                ref_host = "direct"
        try:
            with get_db() as db:
                db.execute(
                    """INSERT INTO site_visits (day_ist, path, referrer_host, visitor_hash, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (day_ist, clean_path, ref_host, visitor_hash, now_utc.isoformat()),
                )
        except Exception as exc:
            logger.debug("Pageview insert skipped: %s", exc)

    def enqueue_job(
        self,
        job_id: str,
        user_id: str,
        source_type: str,
        source_info: str,
        options: Dict[str, Any],
        worker_func: Callable[[str, Dict[str, Any], threading.Event], Any],
    ) -> Dict[str, Any]:
        """Enqueue a new video processing task gracefully without throwing errors."""
        now = datetime.now(timezone.utc).isoformat()
        job_data = {
            "job_id": job_id,
            "user_id": user_id,
            "status": "queued",
            "stage": "Waiting in cloud render queue",
            "source_type": source_type,
            "source_info": source_info,
            "created_at": now,
            "options": options,
            "worker_func": worker_func,
        }

        abort_event = threading.Event()

        with self._lock:
            self._abort_events[job_id] = abort_event
            self._queue.append(job_data)
            self._queued_ids.append(job_id)
            position = len(self._queued_ids)
            eta = position * 45  # Estimated ~45s per job on VPS

            state = {
                "status": "queued",
                "stage": f"Queued at position #{position}",
                "queue_position": position,
                "eta_seconds": eta,
                "job_id": job_id,
                "created_at": now,
                "source_info": source_info,
            }
            self._active_jobs[job_id] = state

            # Persist initial record in SQLite
            try:
                with get_db() as db:
                    db.execute("""
                        INSERT INTO render_jobs (
                            job_id, user_id, status, stage, source_type, source_info,
                            created_at, options_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        job_id, user_id, "queued", f"Queued #{position}",
                        source_type, source_info, now, json.dumps(options)
                    ))
            except Exception as e:
                logger.error("Failed to insert render_jobs record for %s: %s", job_id, e)

        self._wake_event.set()
        return state

    def update_job_stage(self, job_id: str, stage: str, progress: int = 0) -> None:
        with self._lock:
            if job_id in self._active_jobs:
                self._active_jobs[job_id]["stage"] = stage
                self._active_jobs[job_id]["status"] = "running"
                if progress > 0:
                    self._active_jobs[job_id]["progress"] = progress
        try:
            with get_db() as db:
                db.execute("UPDATE render_jobs SET stage = ?, status = 'running' WHERE job_id = ?", (stage, job_id))
        except Exception:
            pass

    def get_job_status(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if job_id in self._active_jobs:
                job = self._active_jobs[job_id].copy()
                if job["status"] == "queued" and job_id in self._queued_ids:
                    pos = self._queued_ids.index(job_id) + 1
                    job["queue_position"] = pos
                    job["eta_seconds"] = pos * 45
                    job["stage"] = f"Position #{pos} in queue (est. {pos * 45}s)"
                return job

        # Check completed result file on disk
        res_file = JOBS_DIR / job_id / "result.json"
        if res_file.is_file():
            try:
                data = json.loads(res_file.read_text(encoding="utf-8"))
                return data
            except Exception:
                pass

        # Check error report on disk
        err_file = JOBS_DIR / job_id / "error.txt"
        if err_file.is_file():
            try:
                err_text = err_file.read_text(encoding="utf-8")
                return {"status": "failed", "job_id": job_id, "message": err_text}
            except Exception:
                pass

        return None

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            if job_id in self._abort_events:
                self._abort_events[job_id].set()
            
            # If still in queue, remove directly
            if job_id in self._queued_ids:
                self._queued_ids.remove(job_id)
                self._queue = collections.deque([j for j in self._queue if j["job_id"] != job_id])
                if job_id in self._active_jobs:
                    self._active_jobs[job_id]["status"] = "cancelled"
                    self._active_jobs[job_id]["stage"] = "Cancelled by user"

            try:
                with get_db() as db:
                    db.execute("UPDATE render_jobs SET status = 'cancelled', stage = 'Cancelled' WHERE job_id = ?", (job_id,))
            except Exception:
                pass
            return True

    def _dispatcher_loop(self) -> None:
        """Continuously pulls from the queue within concurrency limits."""
        while True:
            try:
                if not self._queue:
                    self._wake_event.wait(timeout=0.5)
                    self._wake_event.clear()
                if self.maintenance_mode:
                    time.sleep(0.25)
                    continue

                if not self._queue:
                    continue

                # Wait for an available worker slot
                acquired = self._semaphore.acquire(timeout=1.0)
                if not acquired:
                    continue

                with self._lock:
                    if not self._queue:
                        self._semaphore.release()
                        continue
                    job_data = self._queue.popleft()
                    job_id = job_data["job_id"]
                    if job_id in self._queued_ids:
                        self._queued_ids.remove(job_id)

                    self._active_jobs[job_id]["status"] = "running"
                    self._active_jobs[job_id]["stage"] = "Starting render pipeline"

                # Execute in thread pool
                self._executor.submit(self._run_job_wrapper, job_data)

            except Exception as e:
                logger.error("Queue dispatcher loop error: %s", e)

    def _run_job_wrapper(self, job_data: Dict[str, Any]) -> None:
        job_id = job_data["job_id"]
        abort_event = self._abort_events.get(job_id, threading.Event())
        started_at = datetime.now(timezone.utc)
        
        try:
            with self._lock:
                self._running_jobs[job_id] = threading.current_thread()

            with get_db() as db:
                db.execute(
                    "UPDATE render_jobs SET status = 'running', started_at = ? WHERE job_id = ?",
                    (started_at.isoformat(), job_id),
                )

            # Execute the core video processing worker
            worker_func = job_data["worker_func"]
            result = worker_func(job_id, job_data, abort_event)

            completed_at = datetime.now(timezone.utc)
            duration = (completed_at - started_at).total_seconds()

            clip_count = len(result.get("clips", [])) if isinstance(result, dict) else 1

            with self._lock:
                self._active_jobs[job_id] = result
                self._renders_today += 1

            with get_db() as db:
                db.execute("""
                    UPDATE render_jobs 
                    SET status = 'success', stage = 'Completed', completed_at = ?,
                        duration_seconds = ?, clip_count = ?
                    WHERE job_id = ?
                """, (completed_at.isoformat(), duration, clip_count, job_id))

        except Exception as exc:
            completed_at = datetime.now(timezone.utc)
            duration = (completed_at - started_at).total_seconds()
            raw_detail = getattr(exc, "detail", None)
            http_status = getattr(exc, "status_code", 500)
            err_code = None
            if isinstance(raw_detail, dict):
                err_msg = str(raw_detail.get("message") or raw_detail.get("detail") or exc)
                err_code = raw_detail.get("code")
            elif isinstance(raw_detail, str) and raw_detail.strip():
                err_msg = raw_detail.strip()
            else:
                err_msg = str(exc)

            tb = traceback.format_exc()
            err_file = JOBS_DIR / job_id / "error.txt"
            disk_err_msg = None
            if err_file.is_file():
                try:
                    disk_err_msg = err_file.read_text(encoding="utf-8").strip()
                except Exception:
                    pass

            db_err_msg = disk_err_msg or err_msg
            logger.error("Job %s execution failed: %s", job_id, db_err_msg)

            # Categorize error
            low_err = db_err_msg.lower()
            category = "runtime_error"
            if "twitch" in low_err:
                category = "twitch_download"
            elif "youtube" in low_err or "yt_dlp" in low_err:
                category = "youtube_download"
            elif "ffmpeg" in low_err:
                category = "ffmpeg_process"
            elif "whisper" in low_err or "transcribe" in low_err:
                category = "whisper_transcribe"

            if not disk_err_msg:
                log_system_error(
                    category=category,
                    message=db_err_msg,
                    job_id=job_id,
                    source_info=job_data.get("source_info", ""),
                    tb=tb,
                )

            with self._lock:
                failed_state = {
                    "status": "failed",
                    "job_id": job_id,
                    "stage": "Processing failed",
                    "message": err_msg,
                    "http_status": http_status,
                }
                if err_code:
                    failed_state["code"] = err_code
                self._active_jobs[job_id] = failed_state

            with get_db() as db:
                db.execute("""
                    UPDATE render_jobs 
                    SET status = 'failed', stage = 'Failed', completed_at = ?,
                        duration_seconds = ?, error_message = ?
                    WHERE job_id = ?
                """, (completed_at.isoformat(), duration, db_err_msg[:2000], job_id))

        finally:
            self._semaphore.release()
            with self._lock:
                self._running_jobs.pop(job_id, None)
                self._abort_events.pop(job_id, None)

    def _cleanup_loop(self) -> None:
        """Runs periodic cleanup every 30 minutes to purge temporary files > 2 hours old."""
        while True:
            time.sleep(1800)
            try:
                self.purge_temp_storage(hours=2)
            except Exception as e:
                logger.error("Auto cleanup loop error: %s", e)

    def purge_temp_storage(self, hours: int = 2) -> Dict[str, Any]:
        """Deletes orphaned temp source videos and cache fragments older than `hours`."""
        deleted_bytes = 0
        deleted_count = 0
        cutoff = time.time() - (hours * 3600)

        # 1. Clean downloads root temporary files
        if DOWNLOADS_DIR.is_dir():
            for f in DOWNLOADS_DIR.iterdir():
                if f.is_file() and (f.suffix in [".part", ".ytdl"] or f.name.startswith("clipcraft_")):
                    try:
                        if f.stat().st_mtime < cutoff:
                            sz = f.stat().st_size
                            f.unlink(missing_ok=True)
                            deleted_bytes += sz
                            deleted_count += 1
                    except OSError:
                        pass

        # 2. Clean temporary directories in jobs
        if JOBS_DIR.is_dir():
            for d in JOBS_DIR.iterdir():
                if d.is_dir() and d.name.startswith("upload_"):
                    try:
                        if d.stat().st_mtime < cutoff:
                            shutil.rmtree(d, ignore_errors=True)
                            deleted_count += 1
                    except OSError:
                        pass

        logger.info("Storage cleanup: removed %d temp files (%.2f MB freed)", deleted_count, deleted_bytes / (1024 * 1024))
        return {"deleted_files": deleted_count, "freed_mb": round(deleted_bytes / (1024 * 1024), 2)}


# -----------------------------------------------------------------------------
# Error Logger Helper
# -----------------------------------------------------------------------------
def log_system_error(
    category: str,
    message: str,
    job_id: Optional[str] = None,
    source_info: Optional[str] = None,
    tb: Optional[str] = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    try:
        with get_db() as db:
            db.execute("""
                INSERT INTO system_errors (
                    timestamp, job_id, category, source_info, message, traceback, resolved
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
            """, (now, job_id, category, source_info, message[:2000], tb))
    except Exception as e:
        logger.error("Failed to log system error to database: %s", e)


# -----------------------------------------------------------------------------
# System Metrics & Live Diagnostics
# -----------------------------------------------------------------------------
def get_system_metrics(queue_mgr: QueueManager) -> Dict[str, Any]:
    # 1. CPU & Memory Metrics
    cpu_percent = 0.0
    mem_used_gb = 0.0
    mem_total_gb = 8.0
    mem_percent = 0.0

    if psutil:
        try:
            cpu_percent = psutil.cpu_percent(interval=None)
            vm = psutil.virtual_memory()
            mem_used_gb = round(vm.used / (1024 ** 3), 2)
            mem_total_gb = round(vm.total / (1024 ** 3), 2)
            mem_percent = round(vm.percent, 1)
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        # Linux /proc/meminfo fallback
        try:
            meminfo = Path("/proc/meminfo").read_text()
            total_kb = int([line.split()[1] for line in meminfo.splitlines() if "MemTotal:" in line][0])
            avail_kb = int([line.split()[1] for line in meminfo.splitlines() if "MemAvailable:" in line][0])
            mem_total_gb = round(total_kb / (1024 * 1024), 2)
            mem_used_gb = round((total_kb - avail_kb) / (1024 * 1024), 2)
            mem_percent = round((mem_used_gb / mem_total_gb) * 100, 1) if mem_total_gb else 0.0
        except Exception:
            pass

    # 2. Disk Space Metrics
    disk_total_gb = 80.0
    disk_used_gb = 0.0
    disk_percent = 0.0
    try:
        usage = shutil.disk_usage(str(BASE_DIR))
        disk_total_gb = round(usage.total / (1024 ** 3), 2)
        disk_used_gb = round(usage.used / (1024 ** 3), 2)
        disk_percent = round((usage.used / usage.total) * 100, 1)
    except Exception:
        pass

    # 3. Worker & Queue Metrics
    active_workers = len(queue_mgr._running_jobs)
    queued_jobs = len(queue_mgr._queued_ids)

    # 4. Job Stats from Database
    total_renders = 0
    successful_renders = 0
    avg_duration = 0.0
    try:
        with get_db() as db:
            row = db.execute("""
                SELECT 
                    COUNT(*) as total,
                    SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) as successful,
                    AVG(duration_seconds) as avg_time
                FROM render_jobs
            """).fetchone()
            if row:
                total_renders = row["total"] or 0
                successful_renders = row["successful"] or 0
                avg_duration = round(row["avg_time"] or 0.0, 1)
    except Exception:
        pass

    success_rate = round((successful_renders / total_renders * 100), 1) if total_renders else 100.0

    today_ist = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
    today_pageviews = 0
    today_unique = 0
    total_pageviews = 0
    total_unique = 0
    top_pages: List[Dict[str, Any]] = []
    top_referrers: List[Dict[str, Any]] = []
    daily_visits: List[Dict[str, Any]] = []
    try:
        with get_db() as db:
            r_tot = db.execute(
                "SELECT COUNT(*) AS pv, COUNT(DISTINCT visitor_hash) AS uv FROM site_visits"
            ).fetchone()
            if r_tot:
                total_pageviews = int(r_tot["pv"] or 0)
                total_unique = int(r_tot["uv"] or 0)
            r_day = db.execute(
                "SELECT COUNT(*) AS pv, COUNT(DISTINCT visitor_hash) AS uv FROM site_visits WHERE day_ist = ?",
                (today_ist,),
            ).fetchone()
            if r_day:
                today_pageviews = int(r_day["pv"] or 0)
                today_unique = int(r_day["uv"] or 0)
            top_pages = [
                {"path": r["path"], "views": int(r["views"]), "visitors": int(r["visitors"])}
                for r in db.execute(
                    """SELECT path, COUNT(*) AS views, COUNT(DISTINCT visitor_hash) AS visitors
                       FROM site_visits
                       GROUP BY path
                       ORDER BY views DESC
                       LIMIT 6"""
                ).fetchall()
            ]
            top_referrers = [
                {"source": r["referrer_host"], "views": int(r["views"]), "visitors": int(r["visitors"])}
                for r in db.execute(
                    """SELECT referrer_host, COUNT(*) AS views, COUNT(DISTINCT visitor_hash) AS visitors
                       FROM site_visits
                       WHERE referrer_host != 'internal'
                       GROUP BY referrer_host
                       ORDER BY views DESC
                       LIMIT 6"""
                ).fetchall()
            ]
            daily_visits = [
                {"day": r["day_ist"], "views": int(r["views"]), "visitors": int(r["visitors"])}
                for r in db.execute(
                    """SELECT day_ist, COUNT(*) AS views, COUNT(DISTINCT visitor_hash) AS visitors
                       FROM site_visits
                       GROUP BY day_ist
                       ORDER BY day_ist DESC
                       LIMIT 7"""
                ).fetchall()
            ]
    except Exception:
        pass

    return {
        "cpu_percent": cpu_percent,
        "memory": {
            "used_gb": mem_used_gb,
            "total_gb": mem_total_gb,
            "percent": mem_percent,
        },
        "disk": {
            "used_gb": disk_used_gb,
            "total_gb": disk_total_gb,
            "percent": disk_percent,
        },
        "workers": {
            "active": active_workers,
            "max_concurrency": queue_mgr.max_workers,
            "queued": queued_jobs,
            "estimated_wait_seconds": queued_jobs * 45,
            "maintenance_mode": queue_mgr.maintenance_mode,
        },
        "traffic": {
            "total_visits": total_pageviews or queue_mgr._total_visits,
            "total_pageviews": total_pageviews,
            "total_unique_visitors": total_unique,
            "today_pageviews": today_pageviews,
            "today_unique_visitors": today_unique,
            "top_pages": top_pages,
            "top_referrers": top_referrers,
            "daily_visits": daily_visits,
            "renders_today": queue_mgr._renders_today,
            "total_renders": total_renders,
            "success_rate_percent": success_rate,
            "avg_render_duration_sec": avg_duration,
        },
    }


# Global singleton instance
job_queue = QueueManager(default_workers=2)
