import os
import io
import re
import csv
import json
import yaml
import time
import uuid
import queue
import base64
import logging
import threading
import secrets
import requests as http_requests
from collections import deque
from flask import Flask, render_template, request, jsonify, Response
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from apscheduler.schedulers.background import BackgroundScheduler
import datetime
from typing import Optional

# Import the real processing logic and utilities
try:
    from language_refactored import (
        process_directory, find_poster, get_creatortool, set_creatortool, MARKER_PROCESSING_COMPLETE,
        get_languages_from_override, find_first_video, get_languages_from_video,
        normalize_language_codes, render_flags_on_image, collect_directories,
        _LANG_CODE_LOOKUP
    )
    from subtitle_extractor import (
        scan_directory_for_subtitles, process_video_for_subtitles,
        find_lang_subtitle_files, get_embedded_subtitles
    )
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True  # tolerate corrupt/truncated JPEGs
except ImportError:
    pass

app = Flask(__name__)

CONFIG_FILE = Path(__file__).parent / "config.yaml"
CACHE_FILE = Path(__file__).parent / "scan_cache.json"

# Global state
log_queue = queue.Queue()
_stop_event = threading.Event()  # Thread-safe stop signal
_MAX_LOG_ENTRIES = 2000
last_run_logs: deque = deque(maxlen=_MAX_LOG_ENTRIES)  # Ring buffer — won't grow unbounded
last_scan_results = []  # Persists last scan results across page reloads
last_scan_at: Optional[datetime.datetime] = None  # Wall-clock time of the last completed scan
last_process_at: Optional[datetime.datetime] = None  # Wall-clock time of the last completed processing
last_process_duration_s: Optional[float] = None  # Duration of the last processing run
_dashboard_lock = threading.Lock()  # Guards writes to the timestamps above


def load_scan_cache() -> list:
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f) or []
        except Exception:
            return []
    return []


def save_scan_cache(results: list) -> None:
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False)
    except Exception as e:
        print(f"Failed to save scan cache: {e}")


# ---------------------------------------------------------------------------
# Run history — one record per finished processing / subtitle-extraction run
# ---------------------------------------------------------------------------

RUN_HISTORY_FILE = Path(__file__).parent / "run_history.json"
_RUN_HISTORY_MAX = 200
_run_history_lock = threading.Lock()


def load_run_history() -> list:
    if RUN_HISTORY_FILE.exists():
        try:
            with open(RUN_HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f) or []
        except Exception:
            return []
    return []


def _save_run_history(entries: list) -> None:
    try:
        with open(RUN_HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False)
    except Exception as e:
        print(f"Failed to save run history: {e}")


def _append_run_history(record: dict) -> None:
    with _run_history_lock:
        entries = load_run_history()
        entries.insert(0, record)
        _save_run_history(entries[:_RUN_HISTORY_MAX])


def _finish_run(mode: str, started_at: datetime.datetime, outcome: str,
                counts: dict, note: str = "", total: int = None) -> None:
    """Persist a single run summary (time, mode, OK/skipped/failed counts)."""
    finished = datetime.datetime.now()
    record = {
        "id": uuid.uuid4().hex[:8],
        "mode": mode,
        "status": outcome,
        "started_at": started_at.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "duration_s": round((finished - started_at).total_seconds(), 1),
        "total": int(total if total is not None else sum(counts.values())),
        "ok": int(counts.get("ok", 0)),
        "skipped": int(counts.get("skipped", 0)),
        "failed": int(counts.get("failed", 0)),
        "note": note or "",
    }
    _append_run_history(record)


def _count_directory_statuses(statuses: list) -> dict:
    """Map process_directory() statuses to ok/skipped/failed counters."""
    ok = sum(1 for s in statuses if s == "ok")
    failed = sum(1 for s in statuses if s in ("failed", "marker_failed"))
    return {"ok": ok, "skipped": len(statuses) - ok - failed, "failed": failed}


def _filter_run_history(entries: list, mode: str = "", status: str = "",
                        date_from: str = "", date_to: str = "") -> list:
    out = entries
    if mode:
        out = [e for e in out if e.get("mode") == mode]
    if status:
        out = [e for e in out if e.get("status") == status]
    if date_from:
        out = [e for e in out if e.get("started_at", "") >= date_from]
    if date_to:
        out = [e for e in out if e.get("started_at", "") <= date_to + "T23:59:59"]
    return out


def _run_history_filters_from_request() -> dict:
    return {
        "mode": request.args.get("mode", "").strip(),
        "status": request.args.get("status", "").strip(),
        "date_from": request.args.get("from", "").strip(),
        "date_to": request.args.get("to", "").strip(),
    }


# Load last scan results from cache on startup
last_scan_results = load_scan_cache()

# Scheduler Setup
scheduler = BackgroundScheduler()
scheduler.start()

class QueueHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            entry = {"ts": ts, "msg": msg}
            log_queue.put(json.dumps(entry) + "\n")
            last_run_logs.append(entry)
        except Exception:
            self.handleError(record)

_config_cache: dict = {}
_config_cache_mtime: float = 0.0

def get_config():
    global _config_cache, _config_cache_mtime
    try:
        mtime = CONFIG_FILE.stat().st_mtime if CONFIG_FILE.exists() else 0.0
    except OSError:
        mtime = 0.0
    if mtime != _config_cache_mtime:
        if CONFIG_FILE.exists():
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                _config_cache = yaml.safe_load(f) or {}
        else:
            _config_cache = {}
        _config_cache_mtime = mtime
    return _config_cache

def save_config(config_data):
    global _config_cache, _config_cache_mtime
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        yaml.dump(config_data, f, allow_unicode=True)
    _config_cache = config_data
    try:
        _config_cache_mtime = CONFIG_FILE.stat().st_mtime
    except OSError:
        _config_cache_mtime = 0.0

def real_processing_task(config, mode="manual"):
    global last_run_logs, last_process_at, last_process_duration_s
    last_run_logs = deque(maxlen=_MAX_LOG_ENTRIES)
    process_started_at = datetime.datetime.now()

    logger = logging.getLogger("LanguageOverlayWeb")
    logger.setLevel(logging.DEBUG)

    if logger.hasHandlers():
        logger.handlers.clear()

    queue_handler = QueueHandler()
    formatter = logging.Formatter("[%(levelname)s] %(message)s")
    queue_handler.setFormatter(formatter)
    logger.addHandler(queue_handler)

    statuses: list = []
    outcome = "success"
    run_note = ""
    total_dirs = 0

    try:
        ts_start = datetime.datetime.now().strftime("%H:%M:%S")
        start_entry = json.dumps({"ts": ts_start, "msg": "> Starting processing..."}) + "\n"
        log_queue.put(start_entry)
        last_run_logs.append({"ts": ts_start, "msg": "> Starting processing..."})

        directories_to_process = collect_directories(config, logger)

        if not directories_to_process:
            logger.warning("No subdirectories found to process! Check folder settings.")
            outcome = "error"
            run_note = "no directories configured or found"
            _stop_event.set()
            return

        logger.info(f"Found {len(directories_to_process)} directories to process")

        max_workers = config.get("processing", {}).get("max_workers", 8)
        total_dirs = len(directories_to_process)
        done_count = [0]
        progress_lock = threading.Lock()

        def wrapped_process(directory):
            if _stop_event.is_set():
                return None
            _ensure_poster_before_processing(directory, config, logger)
            status = process_directory(directory, config, logger)
            with progress_lock:
                done_count[0] += 1
                current = done_count[0]
            ts_p = datetime.datetime.now().strftime("%H:%M:%S")
            prog_entry = {"ts": ts_p, "type": "progress", "done": current, "total": total_dirs}
            log_queue.put(json.dumps(prog_entry) + "\n")
            last_run_logs.append(prog_entry)
            return status

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = []
            for directory in directories_to_process:
                if _stop_event.is_set():
                    break
                futures.append(executor.submit(wrapped_process, directory))

            for future in futures:
                if _stop_event.is_set():
                    break
                status = future.result()
                if status:
                    statuses.append(status)

        if not _stop_event.is_set():
             ts = datetime.datetime.now().strftime("%H:%M:%S")
             msg = "[✓] Processing completed successfully!"
             log_queue.put(json.dumps({"ts": ts, "msg": msg}) + "\n")
             last_run_logs.append({"ts": ts, "msg": msg})
        else:
             outcome = "stopped"
             run_note = "stopped by user"
             ts = datetime.datetime.now().strftime("%H:%M:%S")
             msg = "[!] Processing was stopped early!"
             log_queue.put(json.dumps({"ts": ts, "msg": msg}) + "\n")
             last_run_logs.append({"ts": ts, "msg": msg})
    except Exception as e:
        outcome = "error"
        run_note = f"{type(e).__name__}: {e}"[:300]
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        msg = f"[ERROR] Error during processing: {e}"
        log_queue.put(json.dumps({"ts": ts, "msg": msg}) + "\n")
        last_run_logs.append({"ts": ts, "msg": msg})
    finally:
        with _dashboard_lock:
            last_process_at = datetime.datetime.now()
            last_process_duration_s = (last_process_at - process_started_at).total_seconds()
        _stop_event.set()
        try:
            _finish_run(mode, process_started_at, outcome,
                        _count_directory_statuses(statuses),
                        note=run_note, total=total_dirs or len(statuses))
        except Exception as e:
            print(f"Failed to record run history: {e}")

@app.route("/")
def index():
    config = get_config()
    return render_template("index.html", config=config)


@app.route("/films")
def films_page():
    """Standalone full-page film browser. No dashboard chrome, all screen
    real estate goes to the poster grid."""
    return render_template("films.html")


@app.route("/api/films")
def api_films():
    """
    Paginated, sortable, filterable list of scanned folders enriched with
    title/year parsed from the directory name. Used by the /films page.
    """
    results = last_scan_results or load_scan_cache()

    # --- Filter ---
    status_filter = request.args.get("status", "").strip()
    if status_filter:
        results = [r for r in results if r.get("status") == status_filter]

    search = request.args.get("q", "").strip().lower()
    if search:
        results = [r for r in results if search in Path(r["path"]).name.lower()]

    # --- Sort ---
    sort = request.args.get("sort", "title").strip()
    direction = request.args.get("dir", "asc").lower()
    reverse = (direction == "desc")

    def sort_key(r):
        name = Path(r["path"]).name
        title, year = parse_title_year(name)
        if sort == "year":
            # Use (year, title) as tie-breaker so missing years go last
            return (year is None, -(year or 0), title.lower())
        if sort == "status":
            return (r.get("status", ""), title.lower())
        if sort == "languages":
            return (len(r.get("languages", [])), title.lower())
        # default: title
        return (title.lower(), year is None, -(year or 0))

    results = sorted(results, key=sort_key, reverse=reverse)

    # --- Paginate ---
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = max(1, min(200, int(request.args.get("per_page", 60))))
    except (TypeError, ValueError):
        per_page = 60

    total = len(results)
    start = (page - 1) * per_page
    end = start + per_page
    page_items = results[start:end]

    items = []
    for r in page_items:
        name = Path(r["path"]).name
        title, year = parse_title_year(name)
        items.append({
            "path": r["path"],
            "name": name,
            "title": title,
            "year": year,
            "status": r.get("status"),
            "languages": r.get("languages", []) or [],
            "override": r.get("override", False),
            "has_poster": r.get("status") != "no_poster",
        })

    return jsonify({
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page if per_page else 1,
    })


@app.route("/api/films/detail")
def film_detail():
    config = get_config()
    raw_path = request.args.get("directory", "")
    if not raw_path:
        return jsonify({"error": "No directory provided"}), 400
    directory = Path(raw_path).resolve()
    roots = [Path(p).resolve() for p in config.get("directories", [])]
    if not any(_is_within(directory, root) for root in roots):
        return jsonify({"error": "Directory is outside configured roots"}), 403
    if not directory.is_dir():
        return jsonify({"error": "Directory not found"}), 404
    logger = logging.getLogger("FilmDetail")
    poster = find_poster(directory, config)
    languages = get_languages_from_override(directory, logger)
    has_override = bool(languages)
    source = "override" if has_override else "none"
    video = None
    if not has_override:
        files = config.get("files", {})
        video = find_first_video(directory, files.get("video_extensions", [".mkv", ".mp4"]),
                                 files.get("max_depth", 3), logger)
        if video:
            languages = get_languages_from_video(video, logger)
            source = "video"
    marked = False
    if poster:
        try:
            marked = get_creatortool(poster, logger) == MARKER_PROCESSING_COMPLETE
        except Exception as e:
            logger.warning(f"Cannot read EXIF marker for {poster}: {e}")
    status = "no_poster" if not poster else "skipped_done" if marked else "pending" if languages else "no_languages"
    reason = "marked" if marked else "missing_poster" if not poster else "ready" if languages else "missing_tags" if video else "missing_video"
    return jsonify({
        "path": str(directory), "languages": languages or [], "override": has_override,
        "source": source, "video_source": str(video) if video else None,
        "status": status, "reason": reason, "has_poster": bool(poster),
        "poster_language": config.get("poster_language", "cs-CZ"),
        "tmdb_available": bool(config.get("tmdb_api_key")),
    })


@app.route("/api/config", methods=["POST"])
def update_config():
    data = request.json

    # --- Validation ---
    flag_size = data.get("flag_size", 20)
    workers = data.get("workers", 8)
    left_margin = data.get("left_margin", 2)
    bottom_margin = data.get("bottom_margin", 2)
    spacing = data.get("spacing", 10)
    errors = []
    try:
        if not (1 <= float(flag_size) <= 100):
            errors.append("flag_size must be 1–100")
        if not (1 <= int(workers) <= 64):
            errors.append("workers must be 1–64")
        if not (0 <= float(left_margin) <= 95):
            errors.append("left_margin must be 0–95")
        if not (0 <= float(bottom_margin) <= 95):
            errors.append("bottom_margin must be 0–95")
        if not (0 <= float(spacing) <= 100):
            errors.append("spacing must be 0–100")
    except (TypeError, ValueError) as e:
        errors.append(f"Invalid numeric value: {e}")
    if errors:
        return jsonify({"status": "error", "errors": errors}), 400
    # --- End validation ---

    config = get_config()
    
    config["directories"] = data.get("directories", [])
    config["overlay_dir"] = data.get("overlay_dir", "./overlay")
    
    if "visualization" not in config:
        config["visualization"] = {}
    config["visualization"]["flag_width_percent"] = data.get("flag_size", 20)
    
    if "left_margin" in data:
        config["visualization"]["left_margin_percent"] = data["left_margin"]
    if "bottom_margin" in data:
        config["visualization"]["bottom_margin_percent"] = data["bottom_margin"]
    if "spacing" in data:
        config["visualization"]["spacing_percent"] = data["spacing"]
    if "layout" in data:
        config["visualization"]["layout"] = data["layout"]
    
    if "processing" not in config:
        config["processing"] = {}
    config["processing"]["max_workers"] = data.get("workers", 8)
    
    if "files" not in config:
         config["files"] = {
              "poster_names": ["folder.jpg", "folder.png", "poster.jpg", "poster.png"],
              "video_extensions": [
                  ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".vob", ".webm", ".mpg"
              ],
              "max_depth": 3
         }

    if "cron" not in config:
        config["cron"] = {}
    config["cron"]["enabled"] = data.get("cron_enabled", False)
    config["cron"]["mode"] = data.get("cron_mode", "daily")
    config["cron"]["time"] = data.get("cron_time", "02:00")
    config["cron"]["times"] = data.get("cron_times", [])
    config["cron"]["interval_hours"] = data.get("cron_interval_hours", 6)
    config["cron"]["days"] = data.get("cron_days", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])

    tmdb_key = data.get("tmdb_api_key", "").strip()
    if tmdb_key:
        config["tmdb_api_key"] = tmdb_key
    elif "tmdb_api_key" not in config:
        config["tmdb_api_key"] = ""

    poster_lang = str(data.get("poster_language", "")).strip()
    if POSTER_LANGUAGE_RE.match(poster_lang):
        config["poster_language"] = poster_lang
    elif "poster_language" not in config:
        config["poster_language"] = POSTER_LANGUAGE_DEFAULT

    if "subtitles" not in config:
        config["subtitles"] = {}
    config["subtitles"]["enabled"] = data.get("sub_enabled", True)
    config["subtitles"]["source_language"] = data.get("sub_source_lang", "eng")
    config["subtitles"]["target_languages"] = data.get("sub_target_langs", ["cs", "ces"])
    config["subtitles"]["subtitle_extensions"] = data.get("sub_extensions", [".srt", ".ass", ".ssa", ".sub"])
    config["subtitles"]["auto_shows"] = data.get("sub_auto_shows", [])
    if data.get("sub_source_dir"):
        config["subtitles"]["source_dir"] = data["sub_source_dir"]
    config["subtitles"]["source_dirs"] = data.get("sub_source_dirs", [])

    if "cron" not in config["subtitles"]:
        config["subtitles"]["cron"] = {}
    config["subtitles"]["cron"]["enabled"] = data.get("sub_cron_enabled", False)
    config["subtitles"]["cron"]["mode"] = data.get("sub_cron_mode", "daily")
    config["subtitles"]["cron"]["time"] = data.get("sub_cron_time", "03:00")
    config["subtitles"]["cron"]["times"] = data.get("sub_cron_times", [])
    config["subtitles"]["cron"]["interval_hours"] = data.get("sub_cron_interval_hours", 12)
    config["subtitles"]["cron"]["days"] = data.get("sub_cron_days", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])

    save_config(config)
    setup_cron_job(config)
    setup_subtitle_cron(config)
    return jsonify({"status": "success"})


# ---------------------------------------------------------------------------
# Directory browser  –  GET /api/browse?path=...
# ---------------------------------------------------------------------------
# Returns a list of subdirectories at the given path so the Settings UI
# can offer an interactive folder picker.  The response also carries the
# resolved absolute path and a list of "breadcrumb" segments for the modal.
# Security: all paths are resolved and must stay under the configured scan
# roots OR be a parent thereof (the user needs to *reach* the roots).
_LEGACY_BROWSE_ROOTS: set[Path] = set()


def _get_browse_safe_roots(config: dict) -> list[Path]:
    """Return all allowed root directories (real existing dirs only).
    If none of the configured paths exist (e.g. inside Docker, where
    /downloads/… is a mount that doesn't exist on the host), try to
    find a host-equivalent by looking under /home/torrent/downloads/."""
    raw = config.get("directories", [])
    roots: list[Path] = []
    # First pass: try the paths as-is
    for d in raw:
        p = Path(d).resolve()
        if p.is_dir():
            roots.append(p)
    if roots:
        return roots
    # Second pass: if in Docker, /downloads on the container maps to
    # /home/torrent/downloads on the host.  Rebase the path.
    for d in raw:
        p = Path(d)
        # Strip a leading container mount prefix and prepend the host path
        if str(p).startswith("/downloads/"):
            host_path = Path("/home/torrent/downloads") / p.relative_to("/downloads")
            if host_path.is_dir():
                roots.append(host_path.resolve())
        elif str(p).startswith("/"):
            host_path = Path("/home/torrent") / p.relative_to("/")
            if host_path.is_dir():
                roots.append(host_path.resolve())
    return roots


@app.route("/api/browse")
def browse_directory():
    """List subdirectories at `path`, with breadcrumbs for the UI picker."""
    config = get_config()
    roots = _get_browse_safe_roots(config)
    # Always allow browsing from the filesystem root
    raw_path = request.args.get("path", "/")
    try:
        target = Path(raw_path).resolve()
    except (OSError, RuntimeError):
        return jsonify({"error": "Invalid path"}), 400

    if not target.is_dir():
        return jsonify({"error": "Not a directory"}), 404

    # Build breadcrumbs: [("/", "/"), ("home", "/home"), ("torrent", "/home/torrent"), ...]
    breadcrumbs: list[dict] = []
    parts = target.parts  # ('/', 'home', 'torrent', ...)
    for i in range(len(parts)):
        part_path = str(Path(*parts[: i + 1])) or "/"
        breadcrumbs.append({"name": parts[i] or "/", "path": part_path})

    # List subdirectories (skip hidden)
    try:
        children = sorted(
            [
                {
                    "name": e.name,
                    "path": str(e.resolve()),
                }
                for e in target.iterdir()
                if e.is_dir() and not e.name.startswith(".")
            ],
            key=lambda x: x["name"].lower(),
        )
    except PermissionError:
        children = []

    # Determine which roots are reachable from this path (for indicator).
    # Also check by suffix — config paths may be Docker-internal (/downloads/…)
    # while the container's filesystem shows real host paths (/home/torrent/…).
    def _path_matches_or_is_parent(a: Path, b: Path) -> bool:
        """True if a == b or a is a subdirectory of b, OR the suffix matches
        (handles Docker-host path differences, e.g. /home/…/downloads/disk2/movies
        vs /downloads/disk2/movies)."""
        a_str = str(a).rstrip("/")
        b_str = str(b).rstrip("/")
        if a_str.startswith(b_str + "/") or a_str == b_str:
            return True
        # Fallback: compare trailing path components (skip root /)
        a_parts = [p for p in a.parts if p != "/"]
        b_parts = [p for p in b.parts if p != "/"]
        # b_parts must appear as a contiguous subarray ending at or near the end
        # of a_parts.  Search from the end backward.
        for start in range(len(a_parts) - len(b_parts), -1, -1):
            if a_parts[start:start + len(b_parts)] == b_parts:
                return True
        return False

    reachable_roots = [str(r) for r in roots if _path_matches_or_is_parent(target, r)]

    return jsonify({
        "current": str(target),
        "breadcrumbs": breadcrumbs,
        "children": children,
        "reachable_roots": reachable_roots,
        "can_select": str(target) != "/",  # any real directory except root
    })


@app.route("/api/start", methods=["POST"])
def start_processing():
    if not _stop_event.is_set() and any(t.name == "processing_thread" and t.is_alive() for t in threading.enumerate()):
        return jsonify({"status": "already_running"}), 400

    config = get_config()
    _stop_event.clear()

    thread = threading.Thread(target=real_processing_task, args=(config, "manual"), name="processing_thread", daemon=True)
    thread.start()
    return jsonify({"status": "started"})

def scheduled_processing_task():
    if any(t.name == "processing_thread" and t.is_alive() for t in threading.enumerate()):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        log_queue.put(json.dumps({"ts": ts, "msg": "[INFO] Cron task skipped: Processing already running."}) + "\n")
        return

    ts = datetime.datetime.now().strftime("%H:%M:%S")
    log_queue.put(json.dumps({"ts": ts, "msg": f"[INFO] Starting automatic cron task at {ts}..."}) + "\n")
    config = get_config()
    _stop_event.clear()
    thread = threading.Thread(target=real_processing_task, args=(config, "cron"), name="processing_thread", daemon=True)
    thread.start()

def setup_cron_job(config=None):
    if config is None:
        config = get_config()

    # Remove all previously registered cron jobs
    for job in scheduler.get_jobs():
        if job.id.startswith('cron_'):
            scheduler.remove_job(job.id)

    cron_config = config.get("cron", {})
    if not cron_config.get("enabled", False):
        return

    mode = cron_config.get("mode", "daily")
    days_list = cron_config.get("days", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
    day_of_week = ",".join(days_list) if days_list else "mon-sun"

    def _add_cron_job(job_id, hour, minute):
        scheduler.add_job(
            func=scheduled_processing_task,
            trigger='cron',
            hour=hour,
            minute=minute,
            day_of_week=day_of_week,
            id=job_id,
            replace_existing=True
        )

    try:
        if mode == "daily":
            time_str = cron_config.get("time", "02:00")
            hour, minute = map(int, time_str.split(':'))
            _add_cron_job('cron_0', hour, minute)
            print(f"Cron: daily at {time_str} on {day_of_week}")
        elif mode == "times":
            times = cron_config.get("times", [])
            for i, time_str in enumerate(times):
                hour, minute = map(int, time_str.split(':'))
                _add_cron_job(f'cron_{i}', hour, minute)
            print(f"Cron: multiple times {times} on {day_of_week}")
        elif mode == "interval":
            hours = max(1, int(cron_config.get("interval_hours", 6)))
            scheduler.add_job(
                func=scheduled_processing_task,
                trigger='interval',
                hours=hours,
                id='cron_0',
                replace_existing=True
            )
            print(f"Cron: interval every {hours}h")
    except Exception as e:
        print(f"Error setting up cron job: {e}")

# Initialize cron on app startup
setup_cron_job()

def scheduled_subtitle_task():
    """Cron job for automatic subtitle extraction."""
    config = get_config()
    sub_config = config.get("subtitles", {})
    if not sub_config.get("enabled", True):
        return

    auto_dirs = sub_config.get("auto_shows", [])
    if not auto_dirs:
        return

    logger = logging.getLogger("SubtitleCron")
    logger.setLevel(logging.DEBUG)
    if logger.hasHandlers():
        logger.handlers.clear()
    queue_handler = QueueHandler()
    queue_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    logger.addHandler(queue_handler)

    ts = datetime.datetime.now().strftime("%H:%M:%S")
    log_queue.put(json.dumps({"ts": ts, "msg": "> [Subtitles] Cron: starting auto-extraction..."}) + "\n")

    total_extracted = 0
    for show_dir_str in auto_dirs:
        show_dir = Path(show_dir_str)
        if not show_dir.is_dir():
            logger.warning(f"Auto directory not found: {show_dir_str}")
            continue

        logger.info(f"Processing: {show_dir.name}")
        video_files = scan_directory_for_subtitles(show_dir, config, logger)
        extractable = [v for v in video_files if v.get("actionable")]
        logger.info(f"  Found {len(extractable)} files needing extraction in {show_dir.name}")

        for vf in extractable:
            video_path = Path(vf["path"])
            result = process_video_for_subtitles(video_path, config, logger)
            if result == "extracted":
                total_extracted += 1

    ts = datetime.datetime.now().strftime("%H:%M:%S")
    log_queue.put(json.dumps({"ts": ts, "msg": f"[Subtitles] Cron: done — extracted {total_extracted} subtitle(s)"}) + "\n")


def setup_subtitle_cron(config=None):
    if config is None:
        config = get_config()

    for job in scheduler.get_jobs():
        if job.id.startswith('subtitle_cron_'):
            scheduler.remove_job(job.id)

    sub_config = config.get("subtitles", {})
    sub_cron = sub_config.get("cron", {})
    if not sub_cron.get("enabled", False):
        return

    mode = sub_cron.get("mode", "daily")
    days_list = sub_cron.get("days", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
    day_of_week = ",".join(days_list) if days_list else "mon-sun"

    def _add_job(job_id, hour, minute):
        scheduler.add_job(
            func=scheduled_subtitle_task,
            trigger='cron',
            hour=hour,
            minute=minute,
            day_of_week=day_of_week,
            id=job_id,
            replace_existing=True
        )

    try:
        if mode == "daily":
            time_str = sub_cron.get("time", "03:00")
            hour, minute = map(int, time_str.split(':'))
            _add_job('subtitle_cron_0', hour, minute)
        elif mode == "times":
            times = sub_cron.get("times", [])
            for i, time_str in enumerate(times):
                hour, minute = map(int, time_str.split(':'))
                _add_job(f'subtitle_cron_{i}', hour, minute)
        elif mode == "interval":
            hours = max(1, int(sub_cron.get("interval_hours", 12)))
            scheduler.add_job(
                func=scheduled_subtitle_task,
                trigger='interval',
                hours=hours,
                id='subtitle_cron_0',
                replace_existing=True
            )
    except Exception as e:
        print(f"Error setting up subtitle cron: {e}")

setup_subtitle_cron()

@app.route("/api/stop", methods=["POST"])
def stop_processing():
    _stop_event.set()
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    log_queue.put(json.dumps({"ts": ts, "msg": "[!] Stop request received, waiting for current operations to finish..."}) + "\n")
    return jsonify({"status": "stopped"})

def _get_dir_mtime(directory: Path) -> float:
    try:
        return directory.stat().st_mtime
    except Exception:
        return 0.0


@app.route("/api/scan/stream")
def scan_stream():
    global last_scan_results
    # mode: "full" = re-scan everything; "changed" = skip dirs whose mtime matches cache
    scan_mode = request.args.get("mode", "full")
    config = get_config()
    logger_scan = logging.getLogger("ScanStream")
    logger_scan.setLevel(logging.CRITICAL)

    file_config = config.get("files", {})
    video_extensions = file_config.get("video_extensions", [".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".vob", ".webm", ".mpg"])
    poster_names = file_config.get("poster_names", ["folder.jpg", "folder.png", "poster.jpg", "poster.png"])
    max_depth = file_config.get("max_depth", 3)

    directories_to_process = collect_directories(config)
    total = len(directories_to_process)

    # Build cache lookup for changed-mode
    cached_by_path: dict = {}
    if scan_mode == "changed":
        for item in load_scan_cache():
            cached_by_path[item.get("path", "")] = item

    def scan_single_dir(directory: Path) -> dict:
        dir_mtime = _get_dir_mtime(directory)

        # Return cached result if directory hasn't changed
        if scan_mode == "changed":
            cached = cached_by_path.get(str(directory))
            if cached and abs(cached.get("dir_mtime", 0) - dir_mtime) < 1.0:
                result = dict(cached)
                result["from_cache"] = True
                return result

        poster_path = find_poster(directory, config)
        if not poster_path:
            return {
                "path": str(directory), "status": "no_poster",
                "languages": [], "override": False,
                "detail": f"Searched: {', '.join(poster_names)}",
                "dir_mtime": dir_mtime, "from_cache": False
            }

        languages = get_languages_from_override(directory, logger_scan)
        has_override = bool(languages)

        creatortool = get_creatortool(poster_path, logger_scan)
        if creatortool == MARKER_PROCESSING_COMPLETE:
            return {"path": str(directory), "status": "skipped_done",
                    "languages": languages or [], "override": has_override, "detail": None,
                    "dir_mtime": dir_mtime, "from_cache": False}

        if has_override:
            return {"path": str(directory), "status": "pending",
                    "languages": languages, "override": True, "detail": None,
                    "dir_mtime": dir_mtime, "from_cache": False}

        video_file = find_first_video(directory, video_extensions, max_depth, logger_scan)
        if not video_file:
            return {
                "path": str(directory), "status": "no_languages",
                "languages": [], "override": False,
                "detail": f"No video ({', '.join(video_extensions)}) up to depth {max_depth}",
                "dir_mtime": dir_mtime, "from_cache": False
            }

        detected = get_languages_from_video(video_file, logger_scan)
        if not detected:
            return {
                "path": str(directory), "status": "no_languages",
                "languages": [], "override": False,
                "detail": f"{video_file.name} — no language tags in audio tracks",
                "dir_mtime": dir_mtime, "from_cache": False
            }

        return {"path": str(directory), "status": "pending",
                "languages": detected, "override": False, "detail": None,
                "dir_mtime": dir_mtime, "from_cache": False}

    def generate():
        global last_scan_results
        last_scan_results = []
        yield f"data: {json.dumps({'type': 'total', 'total': total})}\n\n"

        all_results = []
        done = [0]
        lock = threading.Lock()

        with ThreadPoolExecutor(max_workers=16) as executor:
            futures = [executor.submit(scan_single_dir, d) for d in directories_to_process]
            for future in as_completed(futures):
                try:
                    result = future.result()
                except Exception as e:
                    result = {"path": "unknown", "status": "no_poster", "languages": [],
                              "override": False, "detail": str(e), "dir_mtime": 0, "from_cache": False}
                with lock:
                    all_results.append(result)
                    done[0] += 1
                    current = done[0]
                yield f"data: {json.dumps({'type': 'progress', 'done': current, 'total': total, 'result': result})}\n\n"

        all_results.sort(key=lambda x: x["path"])
        last_scan_results = all_results
        save_scan_cache(all_results)
        with _dashboard_lock:
            global last_scan_at
            last_scan_at = datetime.datetime.now()
        stats = {
            "total": total,
            "pending": sum(1 for r in all_results if r["status"] == "pending"),
            "skipped_done": sum(1 for r in all_results if r["status"] == "skipped_done"),
            "no_poster": sum(1 for r in all_results if r["status"] == "no_poster"),
            "no_languages": sum(1 for r in all_results if r["status"] == "no_languages"),
            "from_cache": sum(1 for r in all_results if r.get("from_cache", False)),
        }
        yield f"data: {json.dumps({'type': 'done', 'stats': stats})}\n\n"

    return Response(generate(), mimetype="text/event-stream",
                    headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})


@app.route("/api/last-scan-results")
def get_last_scan_results():
    return jsonify({"results": load_scan_cache()})

@app.route("/api/cron/status")
def cron_status():
    jobs = [j for j in scheduler.get_jobs() if j.id.startswith('cron_')]
    next_runs = sorted([
        j.next_run_time.strftime("%Y-%m-%d %H:%M") for j in jobs if j.next_run_time
    ])
    return jsonify({"jobs": len(jobs), "next_runs": next_runs})


@app.route("/api/dashboard")
def dashboard():
    """
    Aggregate stats for the always-visible dashboard cards.
    Sources: in-memory last_scan_results (or scan_cache.json if memory is empty),
    the persistent webhooks token, scheduler jobs, and last-run timestamps.
    """
    # ----- Scan stats -----
    with _dashboard_lock:
        scan_at = last_scan_at
        process_at = last_process_at
        process_dur = last_process_duration_s
    # Prefer the in-memory copy — it's the freshest result of the last scan.
    # Fall back to the on-disk cache when the server has just been restarted.
    results = last_scan_results or load_scan_cache()

    total = len(results)
    pending = sum(1 for r in results if r.get("status") == "pending")
    done = sum(1 for r in results if r.get("status") == "skipped_done")
    no_poster = sum(1 for r in results if r.get("status") == "no_poster")
    no_languages = sum(1 for r in results if r.get("status") == "no_languages")
    # Tally the most common detected languages across all "pending" items —
    # gives the user a quick "what's in my library" view.
    lang_counter: dict = {}
    for r in results:
        for l in r.get("languages", []) or []:
            if l:
                lang_counter[l] = lang_counter.get(l, 0) + 1
    top_languages = sorted(lang_counter.items(), key=lambda kv: kv[1], reverse=True)[:6]

    # ----- Cron stats -----
    jobs = [j for j in scheduler.get_jobs() if j.id.startswith('cron_')]
    next_runs = sorted([
        j.next_run_time.strftime("%Y-%m-%d %H:%M") for j in jobs if j.next_run_time
    ])

    # ----- Overlay flag count (small disk stat, cached on overlay mtime) -----
    config = get_config()
    overlay_dir = Path(config.get("overlay_dir", "./overlay"))
    flag_count = 0
    try:
        if overlay_dir.is_dir():
            flag_count = len(list(overlay_dir.glob("*.[pP][nN][gG]")))
    except OSError:
        pass

    # ----- Live state -----
    is_processing = any(
        t.name == "processing_thread" and t.is_alive() for t in threading.enumerate()
    )

    return jsonify({
        "scan": {
            "total": total,
            "pending": pending,
            "done": done,
            "no_poster": no_poster,
            "no_languages": no_languages,
            "top_languages": [{"code": c, "count": n} for c, n in top_languages],
        },
        "process": {
            "is_running": is_processing,
            "last_at": process_at.isoformat() if process_at else None,
            "last_duration_s": process_dur,
        },
        "cron": {
            "enabled": bool(jobs),
            "next_runs": next_runs,
        },
        "scan_at": scan_at.isoformat() if scan_at else None,
        "flag_count": flag_count,
        "directories": len(config.get("directories", [])),
    })

@app.route("/api/thumbnail")
def get_thumbnail():
    directory_str = request.args.get("path")
    if not directory_str:
        return "", 400
    # `size` lets callers request a larger image (used by the /films modal
    # which shows a hero-sized poster). The 64px default is the card thumbnail.
    # `size=original` returns the untouched poster file — used by the /films
    # lightbox to show the real resolution including applied flags.
    size_arg = request.args.get("size", "64")
    original_requested = size_arg == "original"
    if original_requested:
        target_w = 4096
    else:
        try:
            target_w = max(32, min(1024, int(size_arg)))
        except (TypeError, ValueError):
            target_w = 64

    directory = Path(directory_str)
    config = get_config()
    poster_path = find_poster(directory, config)
    if not poster_path or not poster_path.exists():
        return "", 404

    if original_requested:
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp"}.get(poster_path.suffix.lower())
        if mime:
            try:
                return Response(
                    poster_path.read_bytes(),
                    mimetype=mime,
                    headers={"Cache-Control": "max-age=300, private"}
                )
            except OSError:
                return "", 404
    try:
        with Image.open(poster_path) as img:
            # Certain corrupt / zero-size images throw on conversion
            if img.width == 0 or img.height == 0:
                return "", 500
            img = img.convert("RGB")
            if not original_requested:
                if img.width > target_w * 2:
                    ratio = (target_w * 2) / img.width
                    img = img.resize((int(img.width * ratio), int(img.height * ratio)),
                                     Image.Resampling.LANCZOS)
                ratio = target_w / img.width
                new_h = int(img.height * ratio)
                img = img.resize((target_w, new_h), Image.Resampling.LANCZOS)
            buffered = io.BytesIO()
            quality = 92 if original_requested else (85 if target_w > 200 else 72)
            img.save(buffered, format="JPEG", quality=quality)
            return Response(
                buffered.getvalue(),
                mimetype="image/jpeg",
                headers={"Cache-Control": "max-age=3600, private"}
            )
    except OSError:
        return "", 404
    except Exception as e:
        # Log the real error to stderr so the operator can debug
        import sys
        print(f"[thumbnail] {type(e).__name__}: {e}  — file: {poster_path}", file=sys.stderr)
        return "", 500

@app.route("/api/preview", methods=["POST"])
def preview_poster():
    data = request.json
    directory_str = data.get("directory")
    config = get_config()
    logger = logging.getLogger("PreviewLogger")

    if not directory_str:
        return jsonify({"error": "No directory provided"}), 400

    directory = Path(directory_str)

    poster_path = find_poster(directory, config)
    if not poster_path:
        poster_names = config.get("files", {}).get("poster_names", ["folder.jpg", "folder.png", "poster.jpg", "poster.png"])
        for name in poster_names:
            found = list(directory.rglob(name))
            if found:
                poster_path = found[0]
                break

    if not poster_path:
        return jsonify({"error": f"No poster found in directory ({directory.name})"}), 404

    use_video_audio = data.get("use_video_audio", False)

    if use_video_audio:
        file_config = config.get("files", {})
        video_extensions = file_config.get("video_extensions", [".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".vob", ".webm", ".mpg"])
        max_depth = file_config.get("max_depth", 3)
        video_file = find_first_video(directory, video_extensions, max_depth, logger)
        if not video_file:
            return jsonify({"error": f"No video file ({', '.join(video_extensions)}) found in: {directory.name}"}), 404
        languages = get_languages_from_video(video_file, logger)
        if not languages:
            return jsonify({"error": f"Video has no language tags on its audio tracks: {video_file.name}"}), 404
        video_source = video_file.name
    else:
        languages = data.get("languages", [])
        if not languages:
            languages = get_languages_from_override(directory, logger)
            if not languages:
                languages = ["en", "cz"]
        video_source = None

    overlay_dir = Path(config.get("overlay_dir", "./overlay"))
    try:
        with Image.open(poster_path) as img:
            img = img.convert("RGBA")

            if overlay_dir.is_dir():
                render_flags_on_image(img, languages, overlay_dir, config, logger)

            img = img.convert("RGB")
            buffered = io.BytesIO()
            img.save(buffered, format="JPEG", quality=85)
            img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")

            result = {"image": f"data:image/jpeg;base64,{img_str}", "languages": languages}
            if video_source:
                result["video_source"] = video_source
            return jsonify(result)
    except Exception as e:
        logger.error(f"Preview generation failed: {e}")
        return jsonify({"error": str(e)}), 500

@app.route("/api/placement_data", methods=["GET"])
def get_placement_data():
    config = get_config()
    logger = logging.getLogger("DummyScanner")
    
    poster_b64 = None
    poster_w, poster_h = 0, 0
    directories = config.get("directories", [])
    if directories:
        directory = Path(directories[0])
        poster_path = find_poster(directory, config)
        if not poster_path:
            poster_names = config.get("files", {}).get("poster_names", ["folder.jpg", "folder.png", "poster.jpg", "poster.png"])
            for name in poster_names:
                found = list(directory.rglob(name))
                if found:
                    poster_path = found[0]
                    break
                    
        if poster_path and poster_path.exists():
            try:
                with Image.open(poster_path) as img:
                    img = img.convert("RGB")
                    poster_w, poster_h = img.size
                    if poster_w > 600:
                        ratio = 600.0 / poster_w
                        img = img.resize((600, int(poster_h * ratio)), Image.Resampling.LANCZOS)
                        poster_w, poster_h = img.size
                    buffered = io.BytesIO()
                    img.save(buffered, format="JPEG", quality=85)
                    poster_b64 = base64.b64encode(buffered.getvalue()).decode("utf-8")
            except Exception:
                pass

    flag_b64s = []
    overlay_dir = Path(config.get("overlay_dir", "./overlay"))
    if overlay_dir.is_dir():
        flags = list(overlay_dir.glob("*.[pP][nN][gG]"))
        for flag_path in flags[:3]: # Zobrazíme až 3 vlajky pro náhled mezer
            try:
                with Image.open(flag_path) as fimg:
                    fimg = fimg.convert("RGBA")
                    buffered = io.BytesIO()
                    fimg.save(buffered, format="PNG")
                    b64 = base64.b64encode(buffered.getvalue()).decode("utf-8")
                    flag_b64s.append(f"data:image/png;base64,{b64}")
            except Exception as e:
                logging.getLogger("PlacementData").debug(f"Cannot load flag {flag_path}: {e}")
                
    viz_config = config.get("visualization", {})
    return jsonify({
        "poster_b64": f"data:image/jpeg;base64,{poster_b64}" if poster_b64 else None,
        "poster_width": poster_w,
        "poster_height": poster_h,
        "flag_b64s": flag_b64s,
        "viz_config": {
            "flag_width_percent": viz_config.get("flag_width_percent", 20),
            "bottom_margin_percent": viz_config.get("bottom_margin_percent", 2),
            "left_margin_percent": viz_config.get("left_margin_percent", 2),
            "spacing_percent": viz_config.get("spacing_percent", 10),
            "layout": viz_config.get("layout", "horizontal")
        }
    })

@app.route("/api/override", methods=["POST"])
def set_override():
    data = request.json
    directory_str = data.get("directory")
    languages_str = data.get("languages", "").strip()
    
    if not directory_str:
        return jsonify({"error": "Invalid directory"}), 400
        
    directory = Path(directory_str)
    if not directory.is_dir():
        return jsonify({"error": "Directory not found"}), 404
        
    # Remove existing override files
    for override_file in directory.glob("language.*"):
        try:
            override_file.unlink()
        except Exception as e:
            logging.getLogger("Override").warning(f"Cannot delete override file {override_file}: {e}")

    # Create new override
    if languages_str:
        langs_formatted = ".".join([l.strip().lower() for l in languages_str.split(",") if l.strip()])
        if langs_formatted:
            new_override = directory / f"language.{langs_formatted}"
            try:
                new_override.touch()
            except Exception as e:
                return jsonify({"error": f"Cannot create file: {e}"}), 500
                
    return jsonify({"status": "success"})

@app.route("/api/reset", methods=["POST"])
def reset_poster():
    data = request.json
    directory_str = data.get("directory")
    config = get_config()
    logger = logging.getLogger("DummyScanner")
    
    if not directory_str:
        return jsonify({"error": "Invalid directory"}), 400
        
    directory = Path(directory_str)
    if not directory.is_dir():
        return jsonify({"error": "Directory not found"}), 404
        
    poster_path = find_poster(directory, config)
    if not poster_path:
        return jsonify({"error": "No poster found in directory"}), 404
        
    success = set_creatortool(poster_path, "", logger)
    if success:
        return jsonify({"status": "success"})
    else:
        return jsonify({"error": "Failed to reset metadata"}), 500

@app.route("/api/last-run-logs")
def get_last_run_logs_route():
    return jsonify({"logs": list(last_run_logs)})


@app.route("/api/run-history")
def get_run_history():
    """Filterable run history (newest first). Filters: mode, status, from, to."""
    entries = _filter_run_history(load_run_history(), **_run_history_filters_from_request())
    return jsonify({"entries": entries, "total": len(entries)})


@app.route("/api/run-history/export")
def export_run_history():
    """Export the (filtered) run history as CSV or JSON."""
    entries = _filter_run_history(load_run_history(), **_run_history_filters_from_request())
    fmt = request.args.get("format", "csv").strip().lower()
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M")

    if fmt == "json":
        payload = json.dumps(
            {"exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
             "total": len(entries), "entries": entries},
            ensure_ascii=False, indent=2,
        )
        return Response(
            payload,
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="run_history_{stamp}.json"'},
        )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["id", "started_at", "finished_at", "duration_s", "mode",
                     "status", "total", "ok", "skipped", "failed", "note"])
    for e in entries:
        writer.writerow([e.get("id", ""), e.get("started_at", ""), e.get("finished_at", ""),
                         e.get("duration_s", ""), e.get("mode", ""), e.get("status", ""),
                         e.get("total", ""), e.get("ok", ""), e.get("skipped", ""),
                         e.get("failed", ""), e.get("note", "")])
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="run_history_{stamp}.csv"'},
    )


# ---------------------------------------------------------------------------
# Webhook helpers
# ---------------------------------------------------------------------------

def _get_or_create_webhook_token() -> str:
    """Return the webhook token from config, creating one if absent."""
    config = get_config()
    token = config.get("webhook_token", "").strip()
    if not token:
        token = secrets.token_urlsafe(32)
        config["webhook_token"] = token
        save_config(config)
    return token


def _check_webhook_auth() -> bool:
    """Return True if the request carries the correct X-Api-Key header."""
    expected = _get_or_create_webhook_token()
    return request.headers.get("X-Api-Key", "") == expected


def _webhook_retry_task(config: dict, directory: Path, source: str,
                         interval: int = 10, max_attempts: int = 60) -> None:
    """
    Called in a background thread by a webhook.
    Polls every `interval` seconds until a poster exists in `directory`,
    then processes it.  Gives up after `max_attempts` (default = 10 min).
    """
    global last_run_logs

    logger = logging.getLogger("LanguageOverlayWebhook")
    logger.setLevel(logging.DEBUG)
    if logger.hasHandlers():
        logger.handlers.clear()
    queue_handler = QueueHandler()
    queue_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    logger.addHandler(queue_handler)

    def _log(msg: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        entry = {"ts": ts, "msg": msg}
        log_queue.put(json.dumps(entry) + "\n")
        last_run_logs.append(entry)

    webhook_started_at = datetime.datetime.now()

    _log(f"> Webhook ({source}): waiting for poster in {directory} "
         f"(max {max_attempts} × {interval}s = {max_attempts * interval // 60} min)")

    auto_download_tried = False

    for attempt in range(1, max_attempts + 1):
        if _stop_event.is_set():
            _log(f"[WARN] Webhook ({source}): cancelled (stop event)")
            _finish_run("webhook", webhook_started_at, "stopped", {"skipped": 1},
                        note=f"{source}: cancelled before processing {directory.name}", total=1)
            return

        # Wait for the directory itself to appear
        if not directory.is_dir():
            _log(f"[INFO] Webhook ({source}): attempt {attempt}/{max_attempts} "
                 f"— directory not found yet, retrying in {interval}s…")
            time.sleep(interval)
            continue

        # Check for poster — on the first miss, try an automatic TMDB download
        # so the directory is not skipped just because Radarr/Sonarr never
        # dropped a poster file into it.
        poster_path = find_poster(directory, config)
        if not poster_path:
            if not auto_download_tried:
                auto_download_tried = True
                _log(f"[INFO] Webhook ({source}): no poster in {directory.name} "
                     f"— trying automatic TMDB download")
                try:
                    poster_path = _download_poster_auto(directory, config, logger)
                except Exception as exc:
                    _log(f"[WARN] Webhook ({source}): automatic poster download failed: {exc}")
                    poster_path = None
                if poster_path:
                    _log(f"[INFO] Webhook ({source}): poster auto-downloaded "
                         f"({poster_path.name}) into {directory.name}")
            if not poster_path:
                _log(f"[INFO] Webhook ({source}): attempt {attempt}/{max_attempts} "
                     f"— no poster yet in {directory.name}, retrying in {interval}s…")
                time.sleep(interval)
                continue

        # Poster found — process
        _log(f"[INFO] Webhook ({source}): poster found on attempt {attempt} "
             f"— processing {directory.name}")
        try:
            _stop_event.clear()
            status = process_directory(directory, config, logger)
            _finish_run("webhook", webhook_started_at, "success",
                        _count_directory_statuses([status]),
                        note=f"{source}: {directory.name}", total=1)
            _log(f"[✓] Webhook ({source}): finished processing {directory.name}")
        except Exception as exc:
            _finish_run("webhook", webhook_started_at, "error", {"failed": 1},
                        note=f"{source}: {directory.name} — {exc}", total=1)
            _log(f"[ERROR] Webhook ({source}): {exc}")
        finally:
            _stop_event.set()
        return

    _finish_run("webhook", webhook_started_at, "error", {"failed": 0},
                note=f"{source}: no poster after {max_attempts * interval // 60} min in {directory.name}",
                total=1)
    _log(f"[WARN] Webhook ({source}): gave up after {max_attempts} attempts "
         f"({max_attempts * interval // 60} min) — no poster appeared in {directory.name}")


def _trigger_process_for_path(folder_path: str, source: str) -> None:
    """
    Dispatch processing for the path received from a webhook.
    Uses _webhook_retry_task for a known path, falls back to a full run
    when the path is empty/unknown.
    Silently skips if a processing thread is already active.
    """
    config = get_config()

    if any(t.name == "processing_thread" and t.is_alive() for t in threading.enumerate()):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        msg = (f"[INFO] Webhook ({source}): processing already running, "
               f"skipped for: {folder_path or '(no path)'}")
        log_queue.put(json.dumps({"ts": ts, "msg": msg}) + "\n")
        last_run_logs.append({"ts": ts, "msg": msg})
        return

    target = Path(folder_path).resolve() if folder_path else None

    if target and (target.is_dir() or folder_path):
        # ── targeted retry run ────────────────────────────────────────────
        thread = threading.Thread(
            target=_webhook_retry_task,
            args=(config, target, source),
            name="processing_thread",
            daemon=True,
        )
        thread.start()
    else:
        # ── fallback: full run ────────────────────────────────────────────
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        msg = (f"[WARN] Webhook ({source}): empty path, falling back to full run")
        log_queue.put(json.dumps({"ts": ts, "msg": msg}) + "\n")
        last_run_logs.append({"ts": ts, "msg": msg})

        _stop_event.clear()
        thread = threading.Thread(
            target=real_processing_task,
            args=(config, "webhook"),
            name="processing_thread",
            daemon=True,
        )
        thread.start()


# ---------------------------------------------------------------------------
# Radarr webhook  –  POST /webhook/radarr
# ---------------------------------------------------------------------------
RADARR_TRIGGER_EVENTS = {
    "Download", "MovieFileDelete", "MovieDelete",
    "Grab", "Rename", "Test"
}


@app.route("/webhook/radarr", methods=["POST"])
def webhook_radarr():
    if not _check_webhook_auth():
        return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    event_type = payload.get("eventType", "")

    if event_type == "Test":
        return jsonify({"status": "ok", "message": "Radarr webhook test received"})

    if event_type not in RADARR_TRIGGER_EVENTS:
        return jsonify({"status": "ignored", "eventType": event_type})

    # Extract movie folder path from payload
    movie = payload.get("movie", {})
    folder_path = movie.get("folderPath") or movie.get("movieFile", {}).get("relativePath", "")

    _trigger_process_for_path(folder_path, source="radarr")
    return jsonify({"status": "triggered", "eventType": event_type, "path": folder_path})


# ---------------------------------------------------------------------------
# Sonarr webhook  –  POST /webhook/sonarr
# ---------------------------------------------------------------------------
SONARR_TRIGGER_EVENTS = {
    "Download", "EpisodeFileDelete", "SeriesDelete",
    "Grab", "Rename", "Test"
}


@app.route("/webhook/sonarr", methods=["POST"])
def webhook_sonarr():
    if not _check_webhook_auth():
        return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    event_type = payload.get("eventType", "")

    if event_type == "Test":
        return jsonify({"status": "ok", "message": "Sonarr webhook test received"})

    if event_type not in SONARR_TRIGGER_EVENTS:
        return jsonify({"status": "ignored", "eventType": event_type})

    # Extract series folder path from payload
    series = payload.get("series", {})
    folder_path = series.get("path", "")

    _trigger_process_for_path(folder_path, source="sonarr")
    return jsonify({"status": "triggered", "eventType": event_type, "path": folder_path})


# ---------------------------------------------------------------------------
# API: get/regenerate webhook token
# ---------------------------------------------------------------------------

@app.route("/api/webhook/token", methods=["GET"])
def get_webhook_token():
    return jsonify({"token": _get_or_create_webhook_token()})


@app.route("/api/webhook/token/regenerate", methods=["POST"])
def regenerate_webhook_token():
    config = get_config()
    new_token = secrets.token_urlsafe(32)
    config["webhook_token"] = new_token
    save_config(config)
    return jsonify({"token": new_token})


def parse_title_year(dir_name: str):
    """Extract movie/show title and year from a directory name."""
    # Pattern: "Title (YYYY)"
    m = re.match(r'^(.+?)\s*\((\d{4})\)\s*$', dir_name)
    if m:
        return m.group(1).strip(), int(m.group(2))
    # Pattern: "Title.YYYY" or "Title YYYY" at end
    m = re.match(r'^(.+?)[\s.](\d{4})[\s.]?$', dir_name)
    if m and 1900 <= int(m.group(2)) <= 2099:
        title = m.group(1).replace('.', ' ').strip()
        return title, int(m.group(2))
    # Fallback: replace dots
    return dir_name.replace('.', ' ').strip(), None


TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/"
TMDB_API_BASE = "https://api.themoviedb.org/3"
POSTER_LANGUAGE_DEFAULT = "cs-CZ"
POSTER_LANGUAGE_RE = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")


def _normalize_poster_language(lang, default: str = POSTER_LANGUAGE_DEFAULT) -> str:
    """Validate a TMDB language tag (xx or xx-XX); fall back to `default`."""
    if not lang:
        return default
    lang = str(lang).strip()
    return lang if POSTER_LANGUAGE_RE.match(lang) else default


class PosterDownloadError(Exception):
    """Poster download failure carrying the HTTP status the API should return."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _poster_save_path(directory: Path, config: dict) -> Optional[Path]:
    """Resolve the configured poster filename inside `directory`.
    Returns None when the configured name is unsafe."""
    poster_names = config.get("files", {}).get("poster_names", ["folder.jpg"])
    save_name = poster_names[0] if poster_names else "folder.jpg"
    if "/" in save_name or "\\" in save_name or save_name.startswith("."):
        return None
    return directory / save_name


def _search_tmdb_posters(query: str, year, language: str, tmdb_api_key: str,
                         media_type_hint: str = "") -> list[dict]:
    """
    Query TMDB /search/multi and return poster candidates, best first.
    Year matches (and media-type matches, when a 'tv'/'movie' hint is given)
    float to the top; otherwise TMDB relevance order is preserved.
    """
    params = {
        "api_key": tmdb_api_key,
        "query": query,
        "language": language,
        "include_adult": "false",
    }
    resp = http_requests.get(f"{TMDB_API_BASE}/search/multi", params=params, timeout=10)
    resp.raise_for_status()
    results = resp.json().get("results", [])

    posters = []
    for r in results:
        poster_path = r.get("poster_path")
        if not poster_path:
            continue
        title = r.get("title") or r.get("name") or ""
        year_val = (r.get("release_date") or r.get("first_air_date") or "")[:4]
        media_type = r.get("media_type", "")
        posters.append({
            "thumbnail": f"{TMDB_IMAGE_BASE}w342{poster_path}",
            "full_url": f"{TMDB_IMAGE_BASE}original{poster_path}",
            "title": title,
            "year": year_val,
            "media_type": media_type,
            "tmdb_id": r.get("id"),
            "_year_match": (year is not None and year_val == str(year)),
            "_type_match": bool(media_type_hint and media_type == media_type_hint),
        })

    posters.sort(key=lambda p: (0 if p["_year_match"] else 1,
                                0 if p["_type_match"] else 1))
    for p in posters:
        del p["_year_match"]
        del p["_type_match"]
    return posters


def _download_poster_image(poster_url: str, save_path: Path) -> None:
    """Download a TMDB-CDN poster into save_path (size + image validated)."""
    resp = http_requests.get(poster_url, timeout=30, stream=True, allow_redirects=False)
    resp.raise_for_status()

    # Limit download size to 20 MB to avoid OOM
    max_bytes = 20 * 1024 * 1024
    raw = io.BytesIO()
    for chunk in resp.iter_content(8192):
        if raw.tell() + len(chunk) > max_bytes:
            raise PosterDownloadError("Poster too large (max 20 MB)", status=413)
        raw.write(chunk)
    raw.seek(0)

    # Verify the downloaded content is actually an image
    try:
        with Image.open(raw) as img:
            img.verify()
    except Exception:
        raise PosterDownloadError("Downloaded file is not a valid image")
    raw.seek(0)
    img = Image.open(raw)

    ext = save_path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.save(save_path, "JPEG", quality=95)
    elif ext == ".png":
        img.save(save_path, "PNG")
    else:
        img.save(save_path)


# Release-tag noise stripped from directory names before TMDB search
# (e.g. "[BluRay]", "{tmdbid-603}", "1080p", "CZ" suffix).
_QUALITY_TAG_RE = re.compile(
    r"\b(?:1080p|720p|480p|2160p|4k|uhd|bluray|bdremux|remux|web-?dl|webrip|"
    r"hdtv|hdr|dv|imax|multisub|czech|czsub|proper|repack|x264|x265|hevc|"
    r"h\.?265|avc|extended)\b|\b(?:cz|sk|cs)\b",
    re.IGNORECASE,
)


def _title_query_from_dir(dir_name: str) -> tuple[Optional[str], Optional[int]]:
    """
    Best-effort 'Title (Year)' extraction for automatic TMDB lookups.
    Strips bracketed release tags / resolution tokens that would otherwise
    pollute the search query (e.g. 'Fargo (2014) [BluRay] [tmdbid-75219]'
    → 'Fargo', 2014; 'Dune.Part.Two.2024.1080p' → 'Dune Part Two', 2024).
    """
    title, year = parse_title_year(dir_name)
    if year is not None:
        return title, year

    # 1) Drop [square] / {curly} tags — they never carry the year.
    cleaned = re.sub(r"[\[\{][^\]\}]*[\]\}]\s*", " ", dir_name)
    title, year = parse_title_year(re.sub(r"\s+", " ", cleaned).strip())
    if year is not None:
        return title, year

    # 2) Drop release/quality tokens (1080p, BluRay, CZ suffix, …).
    cleaned = _QUALITY_TAG_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    title, year = parse_title_year(cleaned)
    if year is not None:
        return title, year

    # 3) Peel trailing non-year parenthetical groups ("Director's Cut", …).
    for _ in range(4):
        m = re.search(r"\s*\(([^()]*)\)\s*$", cleaned)
        if not m or re.fullmatch(r"\d{4}", m.group(1).strip()):
            break
        cleaned = cleaned[:m.start()].rstrip().strip(" .")
        title, year = parse_title_year(cleaned)
        if year is not None:
            return title, year

    return (title, year) if title else (None, None)


def _guess_media_type(directory: Path, config: dict) -> str:
    """
    Guess whether a scan folder holds a movie or a TV series from the name of
    the configured root it lives under. Only used as a tie-breaker when TMDB
    returns both movie and TV matches for the same query.
    """
    try:
        dir_str = str(directory.resolve())
    except OSError:
        dir_str = str(directory)
    base_s = dir_str.rstrip("/")
    for base in config.get("directories", []):
        b = str(base).rstrip("/")
        if base_s == b or base_s.startswith(b + "/"):
            b_lower = b.lower()
            if any(k in b_lower for k in ("tv", "show", "serial")):
                return "tv"
            if any(k in b_lower for k in ("movie", "film")):
                return "movie"
            break
    parent = directory.parent.name.lower()
    if any(k in parent for k in ("tv", "show", "serial")):
        return "tv"
    if any(k in parent for k in ("movie", "film")):
        return "movie"
    return ""


def _download_poster_auto(directory: Path, config: dict,
                          logger: Optional[logging.Logger] = None) -> Optional[Path]:
    """
    Find a matching TMDB poster for `directory` and save it as folder.jpg.
    Returns the saved poster path, or None when nothing could be fetched.

    Search language comes from `poster_language` in config (default cs-CZ);
    if that language yields no results, en-US is tried as a fallback.
    """
    if logger is None:
        logger = logging.getLogger("NullLogger")
        logger.addHandler(logging.NullHandler())

    existing = find_poster(directory, config)
    if existing:
        return existing

    tmdb_api_key = config.get("tmdb_api_key", "").strip()
    if not tmdb_api_key:
        logger.warning(f"[Poster] TMDB API key not configured — cannot auto-download poster for {directory.name}")
        return None

    language = _normalize_poster_language(config.get("poster_language"))
    query, year = _title_query_from_dir(directory.name)
    if not query:
        logger.warning(f"[Poster] Could not parse a searchable title from '{directory.name}'")
        return None

    hint = _guess_media_type(directory, config)
    langs = [language] if language.lower() == "en-us" else [language, "en-US"]

    for lang in langs:
        try:
            results = _search_tmdb_posters(query, year, lang, tmdb_api_key,
                                           media_type_hint=hint)
        except Exception as e:
            logger.warning(f"[Poster] TMDB search failed ({directory.name}, {lang}): {e}")
            results = []
        if not results:
            continue
        if lang != language:
            logger.info(f"[Poster] No '{language}' results for '{query}' — retrying with en-US")

        best = results[0]
        url = best["full_url"]
        if not url.startswith(TMDB_IMAGE_BASE) or not url.startswith("https://"):
            logger.warning("[Poster] TMDB returned a non-CDN poster URL, skipping")
            return None

        save_path = _poster_save_path(directory, config)
        if save_path is None:
            logger.error(f"[Poster] Invalid poster name configured: "
                         f"{config.get('files', {}).get('poster_names')}")
            return None

        logger.info(f"[Poster] Downloading '{best['title']}' "
                    f"({best['year'] or 'n/a'}, {best['media_type']}) → {directory.name}")
        try:
            _download_poster_image(url, save_path)
        except PosterDownloadError as e:
            logger.warning(f"[Poster] Download failed for {directory.name}: {e}")
            return None
        except Exception as e:
            logger.warning(f"[Poster] Download failed for {directory.name}: {type(e).__name__}: {e}")
            return None
        return save_path

    logger.warning(f"[Poster] No TMDB results for '{query}' ({directory.name})")
    return None


def _ensure_poster_before_processing(directory: Path, config: dict,
                                     logger: logging.Logger) -> None:
    """
    Automatic poster recovery — called right before flag processing.
    When the directory has no poster image, one is downloaded from TMDB
    (in the configured poster language) so flags can be applied in the
    same run. Best-effort: never raises, so a poster problem cannot abort
    the surrounding processing run.
    """
    try:
        if find_poster(directory, config):
            return

        # Fetch only for folders that can actually receive flags: a language
        # override or a video file must exist. This keeps empty/non-media
        # folders from getting random posters during scheduled runs.
        file_config = config.get("files", {})
        video_extensions = file_config.get("video_extensions", [".mkv", ".mp4"])
        max_depth = file_config.get("max_depth", 3)
        has_override = bool(get_languages_from_override(directory, logger))
        if not has_override and not find_first_video(directory, video_extensions, max_depth, logger):
            logger.debug(f"[Poster] Skipping auto-download for {directory.name}: no video/override")
            return

        language = _normalize_poster_language(config.get("poster_language"))
        logger.info(f"[Poster] No poster in {directory.name} — downloading from TMDB ({language})...")
        poster = _download_poster_auto(directory, config, logger)
        if poster:
            logger.info(f"[Poster] Poster saved as {poster.name} in {directory.name}")
    except Exception as e:
        logger.warning(f"[Poster] Auto-download failed for {directory.name}: {type(e).__name__}: {e}")


@app.route("/api/poster/search", methods=["POST"])
def poster_search():
    data = request.get_json() or {}
    directory = data.get("directory", "")
    raw_query = data.get("query", "").strip()

    config = get_config()
    tmdb_api_key = config.get("tmdb_api_key", "").strip()
    if not tmdb_api_key:
        return jsonify({"error": "TMDB API key is not configured"}), 400

    # Always parse clean title + year from the input (handles "Title (2014)" etc.)
    if raw_query:
        query, year = parse_title_year(raw_query)
    else:
        dir_name = Path(directory).name if directory else ""
        query, year = parse_title_year(dir_name)

    language = _normalize_poster_language(data.get("language", "en-US"),
                                          default="en-US")

    try:
        posters = _search_tmdb_posters(query, year, language, tmdb_api_key)
        return jsonify({"results": posters, "query": query})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/poster/download", methods=["POST"])
def poster_download():
    data = request.get_json() or {}
    directory = data.get("directory", "")
    poster_url = data.get("poster_url", "")

    if not directory or not poster_url:
        return jsonify({"error": "Missing 'directory' or 'poster_url'"}), 400

    # --- SSRF guard: only allow TMDB image CDN, exact prefix + https, no redirects ---
    if not poster_url.startswith(TMDB_IMAGE_BASE):
        return jsonify({"error": "Poster URL must come from the TMDB image CDN"}), 400
    if not poster_url.startswith("https://"):
        return jsonify({"error": "Poster URL must use HTTPS"}), 400

    config = get_config()
    tmdb_api_key = config.get("tmdb_api_key", "").strip()
    if not tmdb_api_key:
        return jsonify({"error": "TMDB API key is not configured"}), 400

    # --- Path-traversal guard: directory must be under one of the configured roots ---
    dir_path = Path(directory).resolve()
    if not dir_path.is_dir():
        return jsonify({"error": "Directory does not exist"}), 404

    allowed_roots = [Path(p).resolve() for p in config.get("directories", []) if Path(p).is_dir()]
    if not allowed_roots:
        return jsonify({"error": "No allowed directories configured"}), 403
    if not any(_is_within(dir_path, root) for root in allowed_roots):
        return jsonify({"error": "Directory is not inside any configured scan root"}), 403

    save_path = _poster_save_path(dir_path, config)
    if save_path is None:
        return jsonify({"error": "Invalid configured poster name"}), 500

    try:
        _download_poster_image(poster_url, save_path)
        return jsonify({"success": True, "saved_as": save_path.name})
    except PosterDownloadError as e:
        return jsonify({"error": str(e)}), e.status
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _is_within(child: Path, parent: Path) -> bool:
    """True if child path is parent or strictly inside parent."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False

# ---------------------------------------------------------------------------
# Subtitle extraction API
# ---------------------------------------------------------------------------

SUBTITLE_CACHE_FILE = Path(__file__).parent / "subtitle_cache.json"

_subtitle_state_lock = threading.Lock()
subtitle_extract_state = {
    "running": False, "total": 0, "done": 0,
    "extracted": 0, "failed": 0, "skipped": 0,
    "current": "", "results": {}, "shows": {}, "started_at": None,
}


def load_subtitle_cache() -> dict:
    if SUBTITLE_CACHE_FILE.exists():
        try:
            with open(SUBTITLE_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            return {}
    return {}


def save_subtitle_cache(cache: dict) -> None:
    try:
        with open(SUBTITLE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception as e:
        print(f"Failed to save subtitle cache: {e}")


def _subtitle_config_fingerprint(config: dict) -> str:
    sub = config.get("subtitles", {})
    files = config.get("files", {})
    return "|".join([
        "v2",
        str(sub.get("source_language", "eng")),
        ",".join(sorted(sub.get("target_languages", ["cs", "ces"]))),
        ",".join(sorted(sub.get("subtitle_extensions", [".srt", ".ass", ".ssa", ".sub"]))),
        ",".join(sorted(files.get("video_extensions", []))),
        str(files.get("max_depth", 3)),
    ])


def _dir_mtime(d: Path) -> float:
    m = d.stat().st_mtime
    try:
        for p in d.rglob("*"):
            if p.is_file():
                m = max(m, p.stat().st_mtime)
    except OSError:
        pass
    return round(m, 3)


def _analyze_show(d: Path, config: dict, logger: logging.Logger) -> dict:
    """Full ffprobe analysis of one show dir → aggregate + per-file details."""
    sub_config = config.get("subtitles", {})
    file_config = config.get("files", {})
    video_extensions = file_config.get("video_extensions", [".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".vob", ".webm", ".mpg"])
    max_depth = file_config.get("max_depth", 3) + 1
    subtitle_extensions = sub_config.get("subtitle_extensions", [".srt", ".ass", ".ssa", ".sub"])
    source_language = sub_config.get("source_language", "eng")
    target_languages = sub_config.get("target_languages", ["cs", "ces"])
    target_norm = normalize_language_codes(target_languages)
    source_norm = normalize_language_codes([source_language])
    ext_set = {e.lower() for e in video_extensions}

    show = {
        "show_dir": str(d),
        "show_name": d.name,
        "type": "tv",
        "total_videos": 0,
        "already_has_target": 0,
        "already_has_source": 0,
        "with_embedded_subs": 0,
        "with_source_subs": 0,
        "has_target_embedded": 0,
        "actionable_videos": 0,
        "actionable": False,
        "analyzed": True,
        "video_files": [],
    }

    for path in sorted(d.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in ext_set:
            continue
        if len(path.relative_to(d).parts) > max_depth:
            continue

        show["total_videos"] += 1
        video_stem = path.stem
        dir_path = path.parent

        existing_subs = find_lang_subtitle_files(dir_path, video_stem, target_norm, subtitle_extensions)

        entry = {
            "path": str(path),
            "rel": str(path.relative_to(d)),
            "languages": [],
            "status": "no_embedded",
            "existing_subs": existing_subs,
            "existing_source_subs": [],
        }

        if existing_subs:
            show["already_has_target"] += 1
            entry["status"] = "has_target"
            show["video_files"].append(entry)
            continue

        source_subs = find_lang_subtitle_files(dir_path, video_stem, source_norm, subtitle_extensions)
        entry["existing_source_subs"] = source_subs

        if source_subs:
            show["already_has_source"] += 1
            entry["status"] = "has_source_file"
            show["video_files"].append(entry)
            continue

        subtitle_streams = get_embedded_subtitles(path, logger)
        if not subtitle_streams:
            show["video_files"].append(entry)
            continue

        show["with_embedded_subs"] += 1
        entry["languages"] = [s["language"] for s in subtitle_streams]

        has_target = any(
            s["language"] in target_norm or
            (s["language"] in _LANG_CODE_LOOKUP and (_LANG_CODE_LOOKUP[s["language"]] & target_norm))
            for s in subtitle_streams
        )
        has_source = any(
            s["language"] in source_norm or
            (s["language"] in _LANG_CODE_LOOKUP and (_LANG_CODE_LOOKUP[s["language"]] & source_norm))
            for s in subtitle_streams
        )

        if has_target:
            show["has_target_embedded"] += 1
            entry["status"] = "has_target_embedded"
        elif has_source:
            show["with_source_subs"] += 1
            show["actionable_videos"] += 1
            entry["status"] = "extractable"
        else:
            entry["status"] = "no_source"

        show["video_files"].append(entry)

    show["actionable"] = show["actionable_videos"] > 0
    return show


@app.route("/api/subtitles/scan/stream")
def subtitle_scan_stream():
    """Quick scan: list shows with video counts only, no ffprobe analysis.
    Accepts source_dirs as comma-separated list or falls back to config."""
    config = get_config()
    sub_config = config.get("subtitles", {})
    file_config = config.get("files", {})
    video_extensions = file_config.get("video_extensions", [".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".vob", ".webm", ".mpg"])
    max_depth = file_config.get("max_depth", 3) + 1
    subtitle_extensions = sub_config.get("subtitle_extensions", [".srt", ".ass", ".ssa", ".sub"])
    target_languages = sub_config.get("target_languages", ["cs", "ces"])
    target_norm = normalize_language_codes(target_languages)

    source_dir_param = request.args.get("source_dirs", "").strip()
    if source_dir_param:
        source_dirs = [d.strip() for d in source_dir_param.split(",") if d.strip()]
    else:
        source_dirs = sub_config.get("source_dirs", []) or [sub_config.get("source_dir", "")]

    scan_dirs = []
    for root_str in source_dirs:
        root = Path(root_str)
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if d.is_dir() and not d.name.startswith("."):
                    scan_dirs.append((d, root_str))

    ext_set = {e.lower() for e in video_extensions}

    cache = load_subtitle_cache()
    cfg_fp = _subtitle_config_fingerprint(config)
    shows_cache = cache.get("shows", {}) if cache.get("fingerprint") == cfg_fp else {}

    def _detect_type(d: Path, source: str) -> str:
        for child in d.iterdir():
            if child.is_dir():
                cname = child.name.lower()
                if cname.startswith("season ") or cname.startswith("s0") or cname.startswith("s1") or cname == "specials" or cname == "extras":
                    return "tv"
        src_lower = source.lower()
        if "tv" in src_lower or "show" in src_lower:
            return "tv"
        if "movie" in src_lower or "film" in src_lower:
            return "movie"
        return "tv"

    def generate():
        all_results = []
        for d, source in scan_dirs:
            total_videos = 0
            already_has_target = 0

            for path in d.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in ext_set:
                    continue
                if len(path.relative_to(d).parts) > max_depth:
                    continue
                total_videos += 1

                video_stem = path.stem
                dir_path = path.parent
                if find_lang_subtitle_files(dir_path, video_stem, target_norm, subtitle_extensions):
                    already_has_target += 1

            all_results.append({
                "show_dir": str(d),
                "show_name": d.name,
                "source_dir": source,
                "type": _detect_type(d, source),
                "total_videos": total_videos,
                "already_has_target": already_has_target,
                "analyzed": False,
                "with_embedded_subs": 0,
                "with_source_subs": 0,
                "actionable_videos": 0,
                "actionable": False,
            })

            entry = shows_cache.get(str(d))
            if entry and entry.get("mtime") == _dir_mtime(d):
                cached = entry["result"]
                all_results[-1].update({
                    "analyzed": True,
                    "with_embedded_subs": cached.get("with_embedded_subs", 0),
                    "with_source_subs": cached.get("with_source_subs", 0),
                    "has_target_embedded": cached.get("has_target_embedded", 0),
                    "actionable_videos": cached.get("actionable_videos", 0),
                    "actionable": cached.get("actionable", False),
                    "video_files": cached.get("video_files", []),
                    "from_cache": True,
                })

        total_shows = len(all_results)
        total_videos = sum(r["total_videos"] for r in all_results)
        actionable_shows = sum(1 for r in all_results if r["actionable"])
        actionable_videos = sum(r["actionable_videos"] for r in all_results)
        yield f"data: {json.dumps({'type': 'done', 'stats': {'total_shows': total_shows, 'actionable_shows': actionable_shows, 'total_videos': total_videos, 'actionable_videos': actionable_videos}, 'results': all_results})}\n\n"

    return Response(generate(), mimetype="text/event-stream",
                    headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})


@app.route("/api/subtitles/analyze", methods=["POST"])
def subtitle_analyze():
    """Run ffprobe analysis on selected show directories (cached by mtime)."""
    data = request.get_json() or {}
    show_dirs = data.get("show_dirs", [])
    if not show_dirs:
        return jsonify({"status": "error", "error": "No show directories provided"}), 400

    config = get_config()
    force = bool(data.get("force", False))
    logger_s = logging.getLogger("SubAnalyze")
    logger_s.setLevel(logging.CRITICAL)

    cache = load_subtitle_cache()
    cfg_fp = _subtitle_config_fingerprint(config)
    shows_cache = cache.get("shows", {}) if cache.get("fingerprint") == cfg_fp else {}

    results = []
    for show_dir_str in show_dirs:
        d = Path(show_dir_str)
        if not d.is_dir():
            results.append({"show_dir": show_dir_str, "show_name": show_dir_str, "type": "tv", "error": "Not a directory"})
            continue

        mtime = _dir_mtime(d)
        entry = shows_cache.get(str(d))
        if not force and entry and entry.get("mtime") == mtime:
            r = entry["result"]
            r["from_cache"] = True
            results.append(r)
            continue

        r = _analyze_show(d, config, logger_s)
        r["from_cache"] = False
        shows_cache[str(d)] = {"mtime": mtime, "result": r}
        results.append(r)

    cache["fingerprint"] = cfg_fp
    cache["shows"] = shows_cache
    save_subtitle_cache(cache)

    return jsonify({"status": "done", "results": results})


@app.route("/api/subtitles/extract", methods=["POST"])
def subtitle_extract():
    data = request.get_json() or {}
    video_paths = data.get("paths", [])
    show_dirs = data.get("show_dirs", [])

    config = get_config()

    if show_dirs:
        sub_config = config.get("subtitles", {})
        file_config = config.get("files", {})
        video_extensions = file_config.get("video_extensions", [".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".vob", ".webm", ".mpg"])
        max_depth = file_config.get("max_depth", 3) + 1
        subtitle_extensions = sub_config.get("subtitle_extensions", [".srt", ".ass", ".ssa", ".sub"])
        source_language = sub_config.get("source_language", "eng")
        target_languages = sub_config.get("target_languages", ["cs", "ces"])
        target_norm = normalize_language_codes(target_languages)
        source_norm = normalize_language_codes([source_language])
        logger_s = logging.getLogger("SubExtract")
        logger_s.setLevel(logging.CRITICAL)

        ext_set = {e.lower() for e in video_extensions}
        for show_dir_str in show_dirs:
            show_dir = Path(show_dir_str)
            if not show_dir.is_dir():
                continue
            for path in sorted(show_dir.rglob("*")):
                if not path.is_file():
                    continue
                if path.suffix.lower() not in ext_set:
                    continue
                depth = len(path.relative_to(show_dir).parts)
                if depth > max_depth:
                    continue

                video_stem = path.stem
                dir_p = path.parent
                already_has = bool(find_lang_subtitle_files(dir_p, video_stem, target_norm, subtitle_extensions))
                if not already_has:
                    if find_lang_subtitle_files(dir_p, video_stem, source_norm, subtitle_extensions):
                        continue
                    subtitle_streams = get_embedded_subtitles(path, logger_s)
                    if not subtitle_streams:
                        continue
                    has_target = any(
                        s["language"] in target_norm or
                        (s["language"] in _LANG_CODE_LOOKUP and (_LANG_CODE_LOOKUP[s["language"]] & target_norm))
                        for s in subtitle_streams
                    )
                    if has_target:
                        continue
                    has_source = any(
                        s["language"] in source_norm or
                        (s["language"] in _LANG_CODE_LOOKUP and (_LANG_CODE_LOOKUP[s["language"]] & source_norm))
                        for s in subtitle_streams
                    )
                    if subtitle_streams and has_source:
                        video_paths.append(str(path))

    if not video_paths:
        return jsonify({"status": "done", "total": 0, "extracted": 0, "failed": 0, "skipped": 0})

    video_paths = list(dict.fromkeys(video_paths))
    total_files = len(video_paths)

    with _subtitle_state_lock:
        subtitle_extract_state.update({
            "running": True, "total": total_files, "done": 0,
            "extracted": 0, "failed": 0, "skipped": 0,
            "current": "", "results": {}, "shows": {},
            "started_at": datetime.datetime.now().isoformat(),
        })

    def _extract_bg(vpaths, cfg, show_dirs_for_refresh):
        sub_run_started = datetime.datetime.now()
        logger = logging.getLogger("SubExtractWeb")
        logger.setLevel(logging.DEBUG)
        if logger.hasHandlers():
            logger.handlers.clear()
        queue_handler = QueueHandler()
        queue_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
        logger.addHandler(queue_handler)

        ts = datetime.datetime.now().strftime("%H:%M:%S")
        log_queue.put(json.dumps({"ts": ts, "msg": f"> [Subtitles] Extracting {len(vpaths)} subtitle(s)..."}) + "\n")

        for vp in vpaths:
            if _stop_event.is_set():
                break
            info = {}
            result = process_video_for_subtitles(Path(vp), cfg, logger, result_info=info)
            with _subtitle_state_lock:
                st = subtitle_extract_state
                st["done"] += 1
                st["current"] = Path(vp).name
                st["results"][vp] = {
                    "result": result,
                    "output": info.get("output"),
                    "source_lang": info.get("source_lang"),
                }
                if result == "extracted":
                    st["extracted"] += 1
                elif result == "failed":
                    st["failed"] += 1
                else:
                    st["skipped"] += 1

        # Re-analyze affected shows so the UI shows the post-extraction state
        if show_dirs_for_refresh:
            lrefresh = logging.getLogger("SubRefresh")
            lrefresh.setLevel(logging.CRITICAL)
            cache = load_subtitle_cache()
            shows_cache = cache.get("shows", {})
            fresh = {}
            for sd in show_dirs_for_refresh:
                d = Path(sd)
                if d.is_dir():
                    try:
                        r = _analyze_show(d, cfg, lrefresh)
                        shows_cache[str(d)] = {"mtime": _dir_mtime(d), "result": r}
                        fresh[str(d)] = r
                    except Exception as e:
                        print(f"Re-analyze failed for {sd}: {e}")
            cache["fingerprint"] = _subtitle_config_fingerprint(cfg)
            cache["shows"] = shows_cache
            save_subtitle_cache(cache)
            with _subtitle_state_lock:
                subtitle_extract_state["shows"] = fresh

        with _subtitle_state_lock:
            st = subtitle_extract_state
            st["running"] = False
            st["current"] = ""
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        with _subtitle_state_lock:
            st = subtitle_extract_state
            log_queue.put(json.dumps({"ts": ts, "msg": f"[Subtitles] Done: {st['extracted']} extracted, {st['failed']} failed, {st['skipped']} skipped"}) + "\n")
            sub_counts = {"ok": st["extracted"], "skipped": st["skipped"], "failed": st["failed"]}
        try:
            _finish_run("subtitles", sub_run_started,
                        "stopped" if _stop_event.is_set() else "success",
                        sub_counts, note=f"{total_files} file(s)", total=total_files)
        except Exception as e:
            print(f"Failed to record run history: {e}")

    thread = threading.Thread(target=_extract_bg, args=(video_paths, config, show_dirs), daemon=True)
    thread.start()

    return jsonify({
        "status": "started",
        "total": total_files,
    })


@app.route("/api/subtitles/auto/list")
def subtitle_auto_list():
    config = get_config()
    sub_config = config.get("subtitles", {})
    auto_shows = sub_config.get("auto_shows", [])
    return jsonify({"auto_shows": auto_shows})


@app.route("/api/subtitles/auto/add", methods=["POST"])
def subtitle_auto_add():
    data = request.get_json() or {}
    directory = data.get("directory", "").strip()
    if not directory:
        return jsonify({"status": "error", "error": "No directory provided"}), 400

    config = get_config()
    if "subtitles" not in config:
        config["subtitles"] = {}
    auto_shows = config["subtitles"].get("auto_shows", [])
    if directory not in auto_shows:
        auto_shows.append(directory)
    config["subtitles"]["auto_shows"] = auto_shows
    save_config(config)
    setup_subtitle_cron(config)
    return jsonify({"status": "ok", "auto_shows": auto_shows})


@app.route("/api/subtitles/auto/remove", methods=["POST"])
def subtitle_auto_remove():
    data = request.get_json() or {}
    directory = data.get("directory", "").strip()
    if not directory:
        return jsonify({"status": "error", "error": "No directory provided"}), 400

    config = get_config()
    auto_shows = config.get("subtitles", {}).get("auto_shows", [])
    if directory in auto_shows:
        auto_shows.remove(directory)
    config["subtitles"]["auto_shows"] = auto_shows
    save_config(config)
    setup_subtitle_cron(config)
    return jsonify({"status": "ok", "auto_shows": auto_shows})


@app.route("/api/subtitles/status")
def subtitle_status():
    config = get_config()
    sub_config = config.get("subtitles", {})
    jobs = [j for j in scheduler.get_jobs() if j.id.startswith('subtitle_cron_')]
    next_runs = sorted([
        j.next_run_time.strftime("%Y-%m-%d %H:%M") for j in jobs if j.next_run_time
    ])
    with _subtitle_state_lock:
        st = dict(subtitle_extract_state)
    return jsonify({
        "enabled": sub_config.get("enabled", True),
        "source_language": sub_config.get("source_language", "eng"),
        "target_languages": sub_config.get("target_languages", ["cs", "ces"]),
        "auto_shows": sub_config.get("auto_shows", []),
        "cron_enabled": bool(jobs),
        "cron_next_runs": next_runs,
        "extract_running": st["running"],
        "extract_total": st["total"],
        "extract_done": st["done"],
        "extract_extracted": st["extracted"],
        "extract_failed": st["failed"],
        "extract_skipped": st["skipped"],
        "extract_current": st["current"],
        "extract_results": st["results"],
        "extract_shows": st["shows"],
    })


@app.route("/api/logs")
def stream_logs():
    def generate():
        while True:
            try:
                msg = log_queue.get(timeout=1)
                yield f"data: {msg}\n\n"
            except queue.Empty:
                yield ":ping\n\n"

    return Response(generate(), mimetype="text/event-stream")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
