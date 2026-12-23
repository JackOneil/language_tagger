"""
Language Overlay Tool
Dynamic application of language flags to Jellyfin poster images based on audio tracks.

This script automatically detects language audio tracks in media files and overlays
corresponding language flags onto the movie/series poster images. It uses YAML
configuration for all customizable parameters and structured logging for better
observability.

Requires:
- PIL (Pillow)
- PyYAML
- exiftool (libimage-exiftool-perl)
- ffprobe (part of ffmpeg)
"""

import atexit
import os
import json
import logging
import logging.handlers
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

try:
    import yaml
    from PIL import Image
except ImportError as e:
    print(f"Error: Missing module - {e}. Install: pip install PyYAML Pillow")
    sys.exit(1)


# ============================================================================
# CONSTANTS AND CONFIGURATION
# ============================================================================

CONFIG_FILE = Path(__file__).parent / "config.yaml"
MARKER_PROCESSING_COMPLETE = "993"  # EXIF metadata marker indicating processing is done

# ISO 639-1 (short) ↔ ISO 639-2 (long) language code mapping.
# ffprobe returns both short and long codes; override files may use either format.
# Each entry maps to a GROUP of equivalent codes for transitive alias expansion.
_LANG_ALIAS_GROUPS = [
    {"en", "eng"},
    {"cs", "ces", "cz", "cze"},
    {"fr", "fre"},
    {"de", "ger", "deu"},
    {"es", "spa"},
    {"it", "ita"},
    {"ja", "jpn"},
    {"ko", "kor"},
    {"ru", "rus"},
    {"pl", "pol"},
    {"pt", "por"},
    {"zh", "chi", "zho"},
    {"sk", "slo", "slk"},
    {"hu", "hun"},
    {"nl", "dut", "nld"},
    {"sv", "swe"},
    {"da", "dan"},
    {"no", "nor"},
    {"fi", "fin"},
    {"tr", "tur"},
    {"ar", "ara"},
    {"hi", "hin"},
    {"th", "tha"},
    {"uk", "ukr"},
    {"ro", "rum", "ron"},
    {"el", "gre", "ell"},
    {"he", "heb"},
]

# Build a fast lookup: code → full alias set
_LANG_CODE_LOOKUP: dict[str, set[str]] = {}
for _group in _LANG_ALIAS_GROUPS:
    for _code in _group:
        _LANG_CODE_LOOKUP[_code] = _group

# Legacy compatibility export (flat map, one-hop only)
LANG_CODE_MAP = {code: next(iter(group - {code})) for group in _LANG_ALIAS_GROUPS for code in group if len(group) > 1}


def normalize_language_codes(languages: list[str]) -> set[str]:
    """
    Expand language codes with ALL known aliases (ISO 639-1 and 639-2).
    Example: ["en"] → {"en", "eng"}, ["cz"] → {"cz", "cze", "ces", "cs"}
    """
    expanded = set()
    for lang in languages:
        lang = lang.lower().strip()
        expanded.add(lang)
        if lang in _LANG_CODE_LOOKUP:
            expanded.update(_LANG_CODE_LOOKUP[lang])
    return expanded

class ConfigurationError(Exception):
    """Error during configuration loading or validation."""
    pass


class ToolNotFoundError(Exception):
    """Error when a required external tool is not found."""
    def __init__(self, tool_name: str, install_hint: str = ""):
        self.tool_name = tool_name
        self.install_hint = install_hint
        msg = f"Required tool '{tool_name}' not found."
        if install_hint:
            msg += f" Install with: {install_hint}"
        super().__init__(msg)


# ============================================================================
# CONFIGURATION LOADING AND VALIDATION
# ============================================================================

def load_config(config_path: Path) -> dict:
    """
    Load YAML configuration file.

    Args:
        config_path: Path to the configuration file

    Returns:
        Configuration dictionary

    Raises:
        ConfigurationError: If the file doesn't exist or is invalid
    """
    if not config_path.is_file():
        raise ConfigurationError(f"Configuration file does not exist: {config_path}")

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)

        required_keys = ["directories", "overlay_dir", "visualization", "processing"]
        for key in required_keys:
            if key not in config:
                raise ConfigurationError(f"Required key '{key}' missing in configuration")

        return config
    except yaml.YAMLError as e:
        raise ConfigurationError(f"YAML parse error: {e}") from e
    except IOError as e:
        raise ConfigurationError(f"File read error: {e}") from e


def setup_logging(config: dict) -> logging.Logger:
    """
    Set up logging based on configuration.

    Args:
        config: Configuration dictionary

    Returns:
        Logger instance
    """
    log_config = config.get("logging", {})
    log_level = getattr(logging, log_config.get("level", "INFO"))
    log_format = log_config.get("format", "%(levelname)-8s: %(message)s")
    date_format = log_config.get("date_format", "%Y-%m-%d %H:%M:%S")

    logger = logging.getLogger("LanguageOverlay")
    logger.setLevel(log_level)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(log_level)
    formatter = logging.Formatter(log_format, datefmt=date_format)
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    # File handler (if configured)
    log_file = log_config.get("file")
    if log_file:
        try:
            file_handler = logging.handlers.RotatingFileHandler(
                log_file, maxBytes=10*1024*1024, backupCount=5
            )
            file_handler.setLevel(log_level)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except (IOError, OSError) as e:
            logger.warning(f"Cannot write to log file {log_file}: {e}")

    return logger


# ============================================================================
# PERSISTENT EXIFTOOL PROCESS  (-stay_open batch mode)
# ============================================================================

class _ExiftoolProcess:
    """
    Keeps a persistent exiftool process alive using -stay_open True.
    Commands are sent over stdin one-per-line, terminated by -execute.
    Responses are read from stdout until the '{ready}' sentinel line.

    Intended to be used as a thread-local instance (one per worker thread)
    so that all threads can run exiftool calls in parallel without contention.
    Auto-restarts on pipe errors.

    NOTE: select.select() must NOT be used here. Python's BufferedReader reads
    ahead from the OS pipe into an internal buffer, so select() sees the OS FD
    as empty even though data is already in Python's buffer — causing false
    15-second timeouts on every call. Plain readline() reads from the buffer
    first and is correct.
    """
    _READY = "{ready}"

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------

    def _start(self) -> None:
        """(Re)start the exiftool process. Caller must hold self._lock."""
        self._proc = subprocess.Popen(
            ["exiftool", "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _ensure(self) -> None:
        """Start if not alive. Raises FileNotFoundError if exiftool missing."""
        if not self._alive():
            self._start()

    # ------------------------------------------------------------------

    def execute(self, *args: str) -> str:
        """
        Run *args as one exiftool command and return the stdout text.
        Raises ToolNotFoundError when exiftool binary is absent.
        Returns '' on broken pipe or EOF (non-fatal).
        """
        with self._lock:
            try:
                self._ensure()
            except FileNotFoundError:
                raise ToolNotFoundError(
                    "exiftool", "apt-get install libimage-exiftool-perl"
                )

            payload = ("\n".join(args) + "\n-execute\n").encode()
            try:
                self._proc.stdin.write(payload)  # type: ignore[union-attr]
                self._proc.stdin.flush()          # type: ignore[union-attr]
            except (BrokenPipeError, OSError):
                self._proc = None
                return ""

            lines: list[str] = []
            # Plain readline() — reads from Python's BufferedReader cache
            # first, then from the OS pipe. select.select() must NOT be used
            # here: it checks the raw OS FD and falsely blocks when all data
            # is already in Python's buffer (after the first readline()).
            while True:
                raw = self._proc.stdout.readline()  # type: ignore[union-attr]
                if not raw:  # EOF — process died
                    self._proc = None
                    return ""
                line = raw.decode("utf-8", errors="replace").rstrip("\n")
                if line == self._READY:
                    break
                lines.append(line)

            return "\n".join(lines).strip()

    def close(self) -> None:
        with self._lock:
            if self._alive():
                try:
                    self._proc.stdin.write(b"-stay_open\nFalse\n-execute\n")  # type: ignore
                    self._proc.stdin.flush()                                    # type: ignore
                    self._proc.wait(timeout=3)
                except Exception:
                    self._proc.kill()   # type: ignore[union-attr]
            self._proc = None

    def __del__(self) -> None:
        self.close()


# One persistent exiftool process per thread — no lock contention across workers.
_tl_exiftool = threading.local()


def _get_exiftool_proc() -> _ExiftoolProcess:
    """Return the calling thread's exiftool process, creating it on first access."""
    if not hasattr(_tl_exiftool, "proc"):
        _tl_exiftool.proc = _ExiftoolProcess()
    return _tl_exiftool.proc


# ============================================================================
# METADATA OPERATIONS
# ============================================================================

def get_creatortool(image_path: Path, logger: logging.Logger) -> str:
    """
    Get the 'creatortool' EXIF value via the persistent exiftool process.
    Returns '' when the tag is absent or on error.
    """
    try:
        # -f prints '-' when the tag is missing instead of suppressing output
        result = _get_exiftool_proc().execute("-f", "-s3", "-creatortool", str(image_path))
    except ToolNotFoundError:
        raise
    except Exception as e:
        logger.debug(f"exiftool error for {image_path}: {e}")
        return ""
    # exiftool -f returns '-' when the tag doesn't exist
    return "" if result == "-" else result


def set_creatortool(image_path: Path, value: str, logger: logging.Logger) -> bool:
    """Write the 'creatortool' EXIF value via the persistent exiftool process."""
    try:
        result = _get_exiftool_proc().execute(
            f"-creatortool={value}", "-overwrite_original", str(image_path)
        )
    except ToolNotFoundError:
        logger.error("[EXIF ERROR] 'exiftool' not found. Install: apt-get install libimage-exiftool-perl")
        return False
    except Exception as e:
        logger.error(f"[EXIF ERROR] Unexpected error for {image_path}: {type(e).__name__}: {e}")
        return False

    # exiftool summary line: '1 image files updated' or '1 image files unchanged'
    if "0 image files" in result or (result == "" ):
        logger.error(f"[EXIF ERROR] Cannot set creatortool for {image_path}: {result!r}")
        return False

    logger.debug(f"EXIF creatortool='{value}' written for {image_path.name} ({result})")
    return True


# ============================================================================
# LANGUAGE DETECTION
# ============================================================================

def get_languages_from_video(video_path: Path, logger: logging.Logger) -> list[str]:
    """
    Get audio track languages from a video file via ffprobe.

    Args:
        video_path: Path to the video file
        logger: Logger instance

    Returns:
        List of language codes (e.g. ["en", "cs", "de"])
    """
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-show_entries", "stream=index:stream_tags=language",
                "-select_streams", "a",
                "-v", "0",
                "-of", "json=c=1",
                str(video_path)
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30
        )

        data = json.loads(result.stdout)
        langs = []

        for stream in data.get("streams", []):
            lang = stream.get("tags", {}).get("language", "").lower()
            if lang:
                langs.append(lang)

        return langs

    except subprocess.CalledProcessError as e:
        logger.debug(f"ffprobe error for {video_path}: {e}")
        return []
    except FileNotFoundError as e:
        raise ToolNotFoundError("ffprobe", "apt-get install ffmpeg") from e
    except json.JSONDecodeError as e:
        logger.warning(f"ffprobe JSON parse error for {video_path}: {e}")
        return []
    except subprocess.TimeoutExpired:
        logger.warning(f"ffprobe timeout for {video_path}")
        return []


def get_languages_from_override(directory: Path, logger: logging.Logger) -> Optional[list[str]]:
    """
    Search for an override file in a directory (e.g. language.cze.eng).
    Override files allow manually setting languages without video analysis.

    Args:
        directory: Movie/series directory
        logger: Logger instance

    Returns:
        List of languages from override file, or None if not found
    """
    override_files = list(directory.glob("language.*"))

    if override_files:
        override_file = override_files[0]
        langs_str = override_file.name.replace("language.", "")
        langs = [l.lower() for l in langs_str.split(".")]
        logger.debug(f"Override file: {override_file.name} → languages: {langs}")
        return langs

    return None


def find_first_video(directory: Path,
                     extensions: list[str],
                     max_depth: int,
                     logger: logging.Logger) -> Optional[Path]:
    """
    Find the first video file in a directory (up to a given depth).
    Uses a single rglob pass for efficiency.

    Args:
        directory: Root directory to search
        extensions: Allowed file extensions (e.g. [".mkv", ".mp4"])
        max_depth: Maximum directory nesting depth
        logger: Logger instance

    Returns:
        Path to the first found video, or None
    """
    ext_set = {e.lower() for e in extensions}
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in ext_set:
            continue
        depth = len(path.relative_to(directory).parts)
        if depth <= max_depth:
            return path

    return None


# ============================================================================
# IMAGE PROCESSING
# ============================================================================

def render_flags_on_image(img: Image.Image,
                          languages: list[str],
                          overlay_dir: Path,
                          config: dict,
                          logger: Optional[logging.Logger] = None) -> bool:
    """
    Render language flag overlays onto an already-opened PIL Image (in-place).
    Shared utility used by both the real processing pipeline and the web preview.

    Args:
        img: A PIL Image in RGBA mode.
        languages: List of language codes to render.
        overlay_dir: Path to the overlay PNG directory.
        config: Configuration dictionary.
        logger: Optional logger (silent if None).

    Returns:
        True if at least one flag was rendered.
    """
    if logger is None:
        logger = logging.getLogger("NullLogger")
        logger.addHandler(logging.NullHandler())

    width, height = img.size

    viz_config = config.get("visualization", {})
    flag_width_pct = float(viz_config.get("flag_width_percent", 20))
    bottom_margin_pct = float(viz_config.get("bottom_margin_percent", 2))
    left_margin_pct = float(viz_config.get("left_margin_percent", 2))
    spacing_pct = float(viz_config.get("spacing_percent", 10))
    layout_orientation = viz_config.get("layout", "horizontal")

    flag_size = max(16, int((width * flag_width_pct) / 100))
    bottom_margin = int((height * bottom_margin_pct) / 100)
    left_margin = int((width * left_margin_pct) / 100)
    spacing = max(5, int(flag_size * spacing_pct / 100))

    current_offset_x = 0
    current_offset_y = 0
    flags_applied = False

    normalized_langs = normalize_language_codes(languages)
    logger.debug(f"Normalized languages for matching: {normalized_langs} (input: {languages})")

    # Use cached flag images — avoids re-opening PNGs for every directory
    cached_flags = _load_flags_cached(overlay_dir)

    _rendered_groups: set[frozenset] = set()

    for code, flag_img_orig in sorted(cached_flags.items()):
        if code not in normalized_langs:
            continue

        # Prevent rendering two flags from the same alias group
        # (e.g. ces.png + cze.png both map to Czech).
        alias_group = _LANG_CODE_LOOKUP.get(code, {code})
        group_frozen = frozenset(alias_group)
        if group_frozen in _rendered_groups:
            logger.debug(f"Flag {code} skipped (alias group already rendered)")
            continue
        _rendered_groups.add(group_frozen)

        try:
            # Resize a copy — original in cache stays untouched
            flag_img = flag_img_orig.resize((flag_size, flag_size), Image.Resampling.LANCZOS)

            x = left_margin + current_offset_x
            y = height - bottom_margin - flag_size - current_offset_y

            img.alpha_composite(flag_img, (x, y))

            if layout_orientation == "horizontal":
                current_offset_x += flag_size + spacing
            else:
                current_offset_y += flag_size + spacing

            flags_applied = True
            logger.debug(f"Flag {code} applied")
        except (IOError, OSError) as e:
            logger.error(f"Error applying flag {code}: {e}")
            continue

    return flags_applied


def apply_language_flags(image_path: Path,
                        languages: list[str],
                        overlay_dir: Path,
                        config: dict,
                        logger: logging.Logger) -> bool:
    """Apply language flags to a poster image and save it."""
    logger.debug(f"Applying flags to {image_path}. Overlay dir: {overlay_dir}")

    if not overlay_dir.is_dir():
        logger.error(f"Overlay directory does not exist: {overlay_dir}")
        return False

    try:
        with Image.open(image_path) as img:
            img = img.convert("RGBA")

            flags_applied = render_flags_on_image(img, languages, overlay_dir, config, logger)

            if not flags_applied:
                found_overlays = list(overlay_dir.glob("*.[pP][nN][gG]"))
                logger.warning(f"No matching flag found for languages {languages} in {overlay_dir}. (available: {[p.stem.lower() for p in found_overlays]})")
                return False

            # Save image back to disk
            try:
                if image_path.suffix.lower() in (".jpg", ".jpeg"):
                    img = img.convert("RGB")

                logger.debug(f"Saving modified image to {image_path}")
                img.save(image_path, quality=95)

                _set_file_permissions(image_path, config, logger)

                logger.info(f"[OK] Processed: {image_path.name}")
                return True

            except PermissionError as e:
                logger.error(f"Permission denied writing {image_path}. (Try chown/chmod): {e}")
                return False
            except (IOError, OSError) as e:
                logger.error(f"Cannot save image to {image_path.parent}: {e}")
                return False

    except Exception as e:
        logger.error(f"Unexpected error processing {image_path}: {type(e).__name__}: {e}")
        return False


def _set_file_permissions(file_path: Path, config: dict, logger: logging.Logger) -> None:
    """Set file permissions and ownership (Linux)."""
    perm_config = config.get("permissions", {})
    mode = perm_config.get("mode", 0o644)
    owner = perm_config.get("owner", "nobody")

    # YAML parses '0o644' as string, not int — needs conversion
    if isinstance(mode, str):
        try:
            mode = int(mode, 8) if mode.startswith("0") else int(mode)
        except (ValueError, TypeError):
            logger.warning(f"Invalid permissions.mode in config: '{mode}', using default 0o644")
            mode = 0o644

    try:
        os.chmod(file_path, mode)
        shutil.chown(file_path, user=owner)
    except (OSError, PermissionError, TypeError, ValueError) as e:
        logger.warning(f"Cannot set permissions for {file_path}: {e}")


def find_poster(directory: Path, config: dict) -> Optional[Path]:
    """Find a poster image in the given directory."""
    poster_names = config.get("files", {}).get("poster_names", ["folder.jpg", "folder.png"])

    for name in poster_names:
        poster_path = directory / name
        if poster_path.is_file():
            return poster_path

    return None


# ---------------------------------------------------------------------------
# Flag image cache — loaded once per overlay directory, keyed by (dir, mtime)
# ---------------------------------------------------------------------------
_flag_cache: dict[tuple, dict[str, Image.Image]] = {}
_flag_cache_lock = threading.Lock()


def _load_flags_cached(overlay_dir: Path) -> dict[str, Image.Image]:
    """
    Return a dict mapping language code → resized-to-original-size RGBA Image.
    The dict is rebuilt only when the overlay directory mtime changes.
    """
    try:
        dir_mtime = overlay_dir.stat().st_mtime
    except OSError:
        return {}

    cache_key = (str(overlay_dir), dir_mtime)

    with _flag_cache_lock:
        if cache_key in _flag_cache:
            return _flag_cache[cache_key]

        flags: dict[str, Image.Image] = {}
        for p in sorted(overlay_dir.glob("*.[pP][nN][gG]")):
            try:
                img = Image.open(p).convert("RGBA")
                img.load()  # force decode now, not lazily
                flags[p.stem.lower()] = img
            except (IOError, OSError):
                pass

        # Evict stale entries (different mtime of same dir)
        stale = [k for k in _flag_cache if k[0] == str(overlay_dir) and k != cache_key]
        for k in stale:
            del _flag_cache[k]

        _flag_cache[cache_key] = flags
        return flags


def collect_directories(config: dict, logger: Optional[logging.Logger] = None) -> list[Path]:
    """
    Collect all immediate subdirectories from base directories in config.
    Shared helper used by the CLI main() and the web app's processing/scan endpoints.

    Args:
        config: Configuration dictionary
        logger: Optional logger

    Returns:
        Sorted list of unique directory paths to process
    """
    seen: set[Path] = set()
    directories: list[Path] = []
    for base_dir in config.get("directories", []):
        base_path = Path(base_dir)
        if not base_path.is_dir():
            if logger:
                logger.warning(f"Directory does not exist: {base_dir}")
            continue
        for dirpath in base_path.iterdir():
            if dirpath.is_dir() and dirpath not in seen:
                seen.add(dirpath)
                directories.append(dirpath)
    directories.sort()
    return directories


# ============================================================================
# MAIN LOGIC
# ============================================================================

def process_directory(directory: Path,
                     config: dict,
                     logger: logging.Logger) -> str:
    """
    Process a single movie/series directory.

    Procedure:
    1. Find a poster image
    2. Check if already processed (EXIF marker)
    3. Detect languages (override file or video analysis)
    4. Apply flag overlays to the poster
    5. Update EXIF metadata

    Returns:
        A status string: "ok", "no_poster", "already_done", "no_video",
        "no_languages" or "failed". Callers (CLI, web app) use it for
        run statistics; the return value is informational only.
    """
    poster_path = find_poster(directory, config)
    if not poster_path:
        logger.debug(f"No poster in {directory.name}")
        return "no_poster"

    creatortool = get_creatortool(poster_path, logger)
    if creatortool == MARKER_PROCESSING_COMPLETE:
        logger.debug(f"Already processed: {directory.name}")
        return "already_done"

    logger.info(f"Processing: {directory.name}")

    languages = get_languages_from_override(directory, logger)

    if not languages:
        file_config = config.get("files", {})
        video_extensions = file_config.get("video_extensions", [".mkv", ".mp4"])
        max_depth = file_config.get("max_depth", 3)

        video_file = find_first_video(directory, video_extensions, max_depth, logger)
        if not video_file:
            logger.warning(f"No video and no override: {directory.name}")
            return "no_video"

        languages = get_languages_from_video(video_file, logger)

    if not languages:
        logger.warning(f"No languages found: {directory.name}")
        return "no_languages"

    logger.debug(f"Detected languages: {languages}")

    overlay_dir = Path(config.get("overlay_dir", "./overlay"))
    success = apply_language_flags(poster_path, languages, overlay_dir, config, logger)

    if success:
        logger.debug(f"Flags applied, writing EXIF marker for {directory.name}...")
        try:
            marker_ok = set_creatortool(poster_path, MARKER_PROCESSING_COMPLETE, logger)
            if marker_ok:
                logger.info(f"[OK] Flag applied to: {poster_path}")
                return "ok"
            logger.error(f"[!] Flags added but EXIF marker NOT written for {directory.name}! Will reprocess on next run.")
            return "failed"
        except Exception as e:
            logger.error(f"[!] Exception writing EXIF marker for {directory.name}: {type(e).__name__}: {e}")
            return "failed"

    logger.warning(f"Flags not applied for {directory.name} (apply_language_flags returned False).")
    return "failed"


def main() -> int:
    """
    Main entry point.

    Returns:
        0 on success, 1 on error
    """
    try:
        config = load_config(CONFIG_FILE)
        logger = setup_logging(config)

        logger.info("=" * 70)
        logger.info("Language Overlay Tool started")
        logger.info(f"Configuration: {CONFIG_FILE}")
        logger.info("=" * 70)

        directories_to_process = collect_directories(config, logger)

        if not directories_to_process:
            logger.warning("No directories found to process")
            return 1

        logger.info(f"Found {len(directories_to_process)} directories to process")

        max_workers = config.get("processing", {}).get("max_workers", 8)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for directory in directories_to_process:
                executor.submit(process_directory, directory, config, logger)

        logger.info("=" * 70)
        logger.info("Processing complete")
        logger.info("=" * 70)
        return 0

    except ConfigurationError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 1
    except ToolNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted by user", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"Unexpected error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
