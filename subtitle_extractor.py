"""
Subtitle Extractor Module
Extracts embedded subtitles from video files (MKV, MP4, etc.)
and names them so Bazarr can recognize the language.

Requires: ffprobe + ffmpeg (already installed in Docker image)
"""

import json
import logging
import subprocess
from pathlib import Path
from typing import Optional

from language_refactored import normalize_language_codes, _LANG_CODE_LOOKUP


def get_embedded_subtitles(video_path: Path, logger: logging.Logger) -> list[dict]:
    """
    Get embedded subtitle streams from a video file via ffprobe.

    Returns list of dicts: [{"index": 3, "language": "eng", "codec": "subrip", "forced": 1, ...}, ...]
    """
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-show_entries", "stream=index,codec_name:stream_tags=language:disposition=forced,default,hearing_impaired",
                "-select_streams", "s",
                "-v", "error",
                "-of", "json=c=1",
                str(video_path)
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30
        )

        data = json.loads(result.stdout)
        streams = []

        for stream in data.get("streams", []):
            lang = stream.get("tags", {}).get("language", "und").lower()
            disp = stream.get("disposition", {})
            streams.append({
                "index": stream.get("index"),
                "language": lang,
                "codec": stream.get("codec_name", ""),
                "forced": disp.get("forced", 0),
                "default": disp.get("default", 0),
                "hearing_impaired": disp.get("hearing_impaired", 0),
            })

        return streams

    except subprocess.CalledProcessError as e:
        logger.debug(f"ffprobe error for {video_path}: {e}")
        return []
    except FileNotFoundError:
        logger.error("[ERROR] ffprobe not found. Install: apt-get install ffmpeg")
        return []
    except json.JSONDecodeError as e:
        logger.warning(f"ffprobe JSON parse error for {video_path}: {e}")
        return []
    except subprocess.TimeoutExpired:
        logger.warning(f"ffprobe timeout for {video_path}")
        return []


def find_lang_subtitle_files(directory: Path,
                             video_stem: str,
                             language_codes: set[str],
                             extensions: list[str]) -> list[str]:
    """
    Find subtitle files matching `video_stem.<code>*<ext>` variants
    (e.g. video.cs.srt, video.cs.hi.srt, video.ces.srt).

    Uses plain filename matching instead of glob, so special characters
    like `[`/`]` in file names cannot corrupt the pattern.

    Returns sorted list of matched file names.
    """
    prefix = f"{video_stem}."
    found = []
    try:
        children = list(directory.iterdir())
    except OSError:
        return []
    for f in children:
        if not f.is_file():
            continue
        name = f.name
        if not name.startswith(prefix):
            continue
        rest = name[len(prefix):]
        for code in language_codes:
            if not rest.startswith(code):
                continue
            for ext in extensions:
                if rest.endswith(ext) and len(rest) >= len(code) + len(ext):
                    found.append(name)
                    break
            break
    return sorted(set(found))


def find_subtitle_files(directory: Path,
                        video_stem: str,
                        language_codes: set[str],
                        extensions: list[str]) -> bool:
    """
    Check if subtitle files exist for any of the given language codes.
    Matches variants like: video.cs.srt, video.cs.hi.srt, video.ces.srt, etc.

    Returns True if at least one matching subtitle file already exists.
    """
    return bool(find_lang_subtitle_files(directory, video_stem, language_codes, extensions))


_TEXT_CODECS = {"subrip", "ass", "ssa", "webvtt", "mov_text", "srt", "sami", "microdvd", "jacosub", "realtext", "stl", "subviewer"}


def extract_subtitle(video_path: Path,
                     stream_index: int,
                     codec: str,
                     output_path: Path,
                     logger: logging.Logger) -> bool:
    """
    Extract a single subtitle stream.
    Text codecs → converted to SRT via ffmpeg.
    Bitmap codecs (PGS/VobSub) → copied as bitmap .sup (cannot auto-convert without OCR).
    """
    is_text = codec.lower() in _TEXT_CODECS

    try:
        if is_text:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(video_path), "-map", f"0:s:{stream_index}",
                 "-c:s", "srt", "-nostdin", "-loglevel", "error", str(output_path)],
                capture_output=True, text=True, check=True, timeout=300
            )
            return output_path.is_file() and output_path.stat().st_size > 0
        else:
            sup_path = output_path.with_suffix(".sup")
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(video_path), "-map", f"0:s:{stream_index}",
                 "-c:s", "copy", "-nostdin", "-loglevel", "error", str(sup_path)],
                capture_output=True, text=True, check=True, timeout=60
            )
            if sup_path.is_file() and sup_path.stat().st_size > 0:
                logger.info(f"Bitmap subtitle ({codec}) extracted to {sup_path.name} (use SubtitleEdit/OCR to convert to SRT)")
                return True
            return False

    except subprocess.CalledProcessError as e:
        logger.warning(f"ffmpeg extract failed for {video_path} stream {stream_index}: {e.stderr.strip()[:200]}")
        for p in [output_path, output_path.with_suffix(".sup")]:
            if p.exists() and p.stat().st_size == 0:
                p.unlink()
        return False
    except FileNotFoundError:
        logger.error("[ERROR] ffmpeg not found")
        return False
    except subprocess.TimeoutExpired:
        logger.warning(f"ffmpeg timeout for {video_path}")
        return False


def resolve_source_stream(subtitle_streams: list[dict],
                          source_language: str,
                          logger: logging.Logger) -> Optional[int]:
    """
    Find the best subtitle stream index matching source_language.
    Priority: non-forced + default > non-forced > any matching.
    Skips hearing-impaired streams unless they are the only match.

    Returns stream map index (0-based position among subtitle streams), or None.
    """
    if not subtitle_streams:
        return None

    source_norm = normalize_language_codes([source_language])
    matches = []

    for i, stream in enumerate(subtitle_streams):
        stream_lang = stream["language"]
        if stream_lang == source_language or stream_lang in source_norm or (
            stream_lang in _LANG_CODE_LOOKUP and (_LANG_CODE_LOOKUP[stream_lang] & source_norm)
        ):
            matches.append((i, stream))

    if not matches:
        logger.debug(f"No matching subtitle for '{source_language}', using first stream")
        return 0

    def _score(s):
        _, stream = s
        score = 0
        if not stream.get("forced"):
            score += 100
        if stream.get("default"):
            score += 50
        if not stream.get("hearing_impaired"):
            score += 25
        return score

    matches.sort(key=_score, reverse=True)
    best_idx, best_stream = matches[0]

    if len(matches) > 1:
        names = [f"{s['language']}(f={s.get('forced')},d={s.get('default')},hi={s.get('hearing_impaired')})" for _, s in matches]
        logger.debug(f"Multiple source subs ({', '.join(names)}), picked index {best_idx}")

    return best_idx


def process_video_for_subtitles(video_path: Path,
                                config: dict,
                                logger: logging.Logger,
                                result_info: Optional[dict] = None) -> Optional[str]:
    """
    Check a single video file and extract subtitles if needed.

    Args:
        result_info: optional dict that gets filled with {"output": str, "source_lang": str}
                     before extraction for progress/status reporting.

    Returns:
        "already_exists" — target language subtitle file already present
        "extracted" — successfully extracted
        "no_embedded" — no embedded subtitles in source language
        "failed" — extraction failed
        None — skipped (no match)
    """
    sub_config = config.get("subtitles", {})
    if not sub_config.get("enabled", True):
        return None

    source_language = sub_config.get("source_language", "eng")
    target_languages = sub_config.get("target_languages", ["cs", "ces"])
    subtitle_extensions = sub_config.get("subtitle_extensions", [".srt", ".ass", ".ssa", ".sub"])

    directory = video_path.parent
    video_stem = video_path.stem

    target_norm = normalize_language_codes(target_languages)
    if find_subtitle_files(directory, video_stem, target_norm, subtitle_extensions):
        logger.debug(f"Target subtitle already exists for {video_path.name}")
        return "already_exists"

    subtitle_streams = get_embedded_subtitles(video_path, logger)
    if not subtitle_streams:
        logger.debug(f"No embedded subtitles in {video_path.name}")
        return "no_embedded"

    has_target_embedded = any(
        s["language"] in target_norm or
        (s["language"] in _LANG_CODE_LOOKUP and (_LANG_CODE_LOOKUP[s["language"]] & target_norm))
        for s in subtitle_streams
    )
    if has_target_embedded:
        logger.debug(f"Target language already embedded in {video_path.name}")
        return "already_exists"

    stream_map_idx = resolve_source_stream(subtitle_streams, source_language, logger)
    if stream_map_idx is None:
        return "no_embedded"

    source_stream = subtitle_streams[stream_map_idx]
    source_lang = source_stream["language"]
    source_codec = source_stream.get("codec", "")

    is_text = source_codec.lower() in _TEXT_CODECS
    output_ext = ".srt" if is_text else ".sup"
    output_filename = f"{video_stem}.{source_lang}{output_ext}"
    output_path = directory / output_filename

    if output_path.exists() and output_path.stat().st_size > 0:
        logger.debug(f"Output already exists: {output_path.name}")
        return "already_exists"

    if result_info is not None:
        result_info["output"] = str(output_path)
        result_info["source_lang"] = source_lang
        result_info["codec"] = source_codec or ""

    logger.info(f"Extracting {source_lang} subtitle ({source_codec or 'unknown'}) from {video_path.name} → {output_filename}")
    success = extract_subtitle(video_path, stream_map_idx, source_codec, output_path, logger)
    return "extracted" if success else "failed"


def scan_directory_for_subtitles(directory: Path,
                                 config: dict,
                                 logger: logging.Logger) -> list[dict]:
    """
    Full scan of a directory for subtitle extraction candidates.

    Returns list of dicts with detailed status for each video file.
    """
    sub_config = config.get("subtitles", {})
    source_language = sub_config.get("source_language", "eng")
    target_languages = sub_config.get("target_languages", ["cs", "ces"])
    subtitle_extensions = sub_config.get("subtitle_extensions", [".srt", ".ass", ".ssa", ".sub"])

    file_config = config.get("files", {})
    video_extensions = file_config.get("video_extensions", [".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".vob", ".webm", ".mpg"])
    max_depth = file_config.get("max_depth", 3) + 1

    if not directory.is_dir():
        return []

    ext_set = {e.lower() for e in video_extensions}
    target_norm = normalize_language_codes(target_languages)
    source_norm = normalize_language_codes([source_language])

    results = []

    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in ext_set:
            continue
        depth = len(path.relative_to(directory).parts)
        if depth > max_depth:
            continue

        video_stem = path.stem
        dir_path = path.parent

        already_has = find_subtitle_files(dir_path, video_stem, target_norm, subtitle_extensions)
        has_source_file = bool(find_lang_subtitle_files(dir_path, video_stem, source_norm, subtitle_extensions))

        entry = {
            "path": str(path),
            "name": str(path.relative_to(directory)),
            "video_name": path.name,
            "has_embedded_subs": False,
            "subtitle_languages": [],
            "embedded_source": False,
            "target_missing": not already_has,
            "already_has_extracted": already_has,
            "has_source_file": has_source_file,
        }

        subtitle_streams = get_embedded_subtitles(path, logger)
        if subtitle_streams:
            entry["has_embedded_subs"] = True
            entry["subtitle_languages"] = [s["language"] for s in subtitle_streams]

            for s in subtitle_streams:
                stream_lang = s["language"]
                if stream_lang in source_norm:
                    entry["embedded_source"] = True
                    break
                if stream_lang in _LANG_CODE_LOOKUP:
                    if _LANG_CODE_LOOKUP[stream_lang] & source_norm:
                        entry["embedded_source"] = True
                        break

        entry["actionable"] = (entry["has_embedded_subs"]
                               and entry["embedded_source"]
                               and not already_has
                               and not has_source_file)

        results.append(entry)

    return results
