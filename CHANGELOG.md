# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]
### Added
- Secret-free `config.example.yaml` template for fresh deployments.
- `.gitignore` excluding local `config.yaml`, `.env*`, runtime caches/history, Python/test artifacts and logs.

### Changed
- `README.md` and `AGENTS.md` document initializing/updating a running deployment from a clean clone while keeping live `config.yaml` and secrets out of git.
- `INDEX.md` and `todo.md` updated for the new repository hygiene files.

## [3.5.0] - 2026-09-17
### Added
- **Run history** (Logs tab): every finished run — manual, scheduled (cron), Radarr/Sonarr webhook (including its retry loop) and subtitle extraction — is recorded to `run_history.json` (capped at 200 entries) with start/finish time, duration, mode, outcome and OK/skipped/failed counters.
- **History API + export**: `GET /api/run-history` with `mode`, `status`, `from`, `to` filters, and `GET /api/run-history/export?format=csv|json` returning the filtered history as a download.
- **Poster lightbox** (`/films`): clicking a poster in the detail modal opens a full-screen viewer that loads the untouched poster file (`/api/thumbnail?size=original`) — real resolution including applied flags — with fit/zoom (buttons, mouse wheel, `+`/`-` keys), drag-to-pan, double-click toggle and Escape/backdrop close.

### Changed
- `process_directory()` now returns a status string (`ok`, `no_poster`, `already_done`, `no_video`, `no_languages`, `failed`) used for run statistics; the CLI ignores the return value as before.
- `/api/thumbnail` accepts `size=original` and returns the original bytes with the correct MIME type (JPEG/PNG/WebP).

## [3.4.0] - 2026-09-17
### Added
- **Richer film detail modal** (`/films`): the detail view now shows detected languages, the detection source (override file / video analysis / not detected, including the analyzed file name), and a human-readable skip reason next to the poster — backed by the new `GET /api/films/detail` endpoint (restricted to configured scan roots).
- **Language override editing from the detail modal**: save or remove `language.*` overrides directly (`/api/override`) with an instant grid refresh.
- **Flag preview in the detail modal**: renders the poster with the entered or detected languages via `/api/preview` without writing anything to disk.
- **Poster picker in the detail modal**: TMDB search and download (`/api/poster/search`, `/api/poster/download`) without leaving the `/films` page.
- Keyboard support: poster cards are focusable (Enter/Space opens the detail, Escape closes it) and the modal is marked as an accessible dialog with localized labels for all new UI strings (EN + CS).

### Fixed
- `GET /api/films/detail` no longer fails with a 500 when the exiftool marker cannot be read (e.g. exiftool missing) — it logs a warning and treats the poster as unmarked.

## [3.3.0] - 2026-09-16
### Added
- **Automatic missing-poster recovery**: before flags are applied, every directory without a poster (folder.jpg/png) that contains a video file or a `language.*` override now gets one searched and downloaded from TMDB automatically — in regular runs, cron runs, and webhook-triggered processing (no more silent skips of `no_poster` folders).
- **Poster language setting**: new `poster_language` config key (default `cs-CZ`, editable in the Settings tab) controls the language used for automatic poster downloads and preselects the language in the manual poster picker. Falls back to `en-US` when the configured language returns no TMDB results.
- Smart title parsing for automatic lookups: release tags such as `[BluRay]`, `[tmdbid-…]`, `1080p`, `CZ` are stripped from folder names before the TMDB search, and movie/TV roots are used as a tie-breaker between identical movie/series hits.
- Refactored `/api/poster/search` and `/api/poster/download` onto shared TMDB helpers (`_search_tmdb_posters`, `_download_poster_image`, `_download_poster_auto`) used by both the web UI and the automatic pipeline.
- Best-effort and safe: empty folders without a video/override are skipped, and any poster download failure (TMDB error, no results, permissions) is logged without aborting the processing run.

## [3.2.0] - 2026-08-04
### Added
- **Embedded subtitle extraction**: new `subtitle_extractor.py` module (ffprobe stream detection, ffmpeg extraction to Bazarr-compatible `.srt`/`.sup`) plus a full Subtitles tab with scan/analyze/extract workflow (`/api/subtitles/*`) and per-show caching in `subtitle_cache.json`.
- **Automatic subtitle extraction**: configurable schedule (`subtitles.cron`) that processes shows added to `subtitles.auto_shows` without manual intervention.
- **Radarr/Sonarr webhooks**: `/webhook/radarr` and `/webhook/sonarr` endpoints authenticated via the `X-Api-Key` header (`webhook_token` in config), with a poster-wait retry loop (up to 10 minutes) and targeted single-directory processing.
- **Webhook token management**: `GET/POST /api/webhook/token` and `/api/webhook/token/regenerate` plus a Webhooks tab in the GUI.
- **Full-screen film browser** at `/films` — paginated, sortable, filterable poster grid backed by `/api/films` and `/api/thumbnail`.
- **Persistent scan cache**: results are saved to `scan_cache.json` and survive restarts; new "Re-read Changed" scan mode (`/api/scan/stream?mode=changed`) skips directories whose mtime is unchanged.
- **TMDB poster download**: `/api/poster/search` and `/api/poster/download` (SSRF + path-traversal guarded) with a poster picker in the GUI; new `tmdb_api_key` config key.
- **Dashboard stats API** (`/api/dashboard`) with scan/process/cron cards and an interactive directory browser picker (`/api/browse`) for the Settings tab.
- **Last-run logs endpoint** (`/api/last-run-logs`) so log history survives page reloads.

## [3.1.0] - 2026-03-08
### Fixed
- **Multi-hop language alias resolution**: `normalize_language_codes()` now transitively expands ALL known aliases (e.g. `"cz"` → `{"cz", "cze", "ces", "cs"}`). Previously only one hop was expanded, causing match failures for languages with 3+ ISO variants (Czech, German, Romanian, etc.).
- **Thread safety**: Replaced bare `is_running` boolean global with `threading.Event` to eliminate data races between web request handlers and background processing threads.
- **Config bug**: `spacing_percent` was stored as a YAML string `'10'` instead of integer `10`, requiring fragile float() casts everywhere.
- **SSE log stream**: Replaced CPU-wasting `time.sleep(0.5)` busy-wait with efficient `queue.get(timeout=1)` blocking call.
- **ToolNotFoundError**: Added proper `__init__` constructor with `tool_name` and `install_hint` so error messages format correctly.
- **Silent exception swallowing**: 4 bare `except: pass` blocks in `web_app.py` now log the exception instead of silently ignoring it.
- **Docker Compose warning**: Removed deprecated `version: '3.8'` key.

### Changed
- **DRY refactor**: Extracted `render_flags_on_image()` shared utility — flag compositing logic was duplicated 3× across `language_refactored.py` and `web_app.py`.
- **DRY refactor**: Extracted `collect_directories()` shared helper — directory enumeration was duplicated 3× across both files.
- **Performance**: `find_first_video()` now uses a single `rglob("*")` pass instead of one `rglob()` per extension.
- **Language alias data structure**: Replaced flat `LANG_CODE_MAP` dict with `_LANG_ALIAS_GROUPS` (sets of equivalent codes) + `_LANG_CODE_LOOKUP` (fast reverse index). Legacy `LANG_CODE_MAP` is auto-generated for backward compatibility.
- All Czech comments, docstrings, and log messages translated to English across the main Python source files (`language_refactored.py`, `web_app.py`). Known legacy exception: `test_language.py` remains in Czech.

### Removed
- Unused `from abc import ABC` import in `language_refactored.py`.
- Legacy `requirements.txt` (contained CLI-era dev dependencies: black, pylint, sphinx, etc.).
- Legacy `.pre-commit-config.yaml` and `.bandit.yaml` config files from the CLI development era.

## [3.0.0] - 2026-03-08
### Added
- **Dockerized Web GUI**: Complete architectural transition from a Python CLI daemon to an isolated Docker container servicing a Flask Web Dashboard (`web_app.py`).
- **Interactive Visual Preview**: Users can now visualize flag placements inside a CSS modal by uploading posters dynamically out of the active library. Features dynamic spacing, resizing, and dragging with edge-collision bounds.
- **Layout Orientations**: Flags can now be rendered either side-by-side (`horizontal`) or stacked top-to-bottom (`vertical`) based on config preferences.
- **Dry-Run & Memory Caching (Scan feature)**: Added the ability to perform a non-destructive read of directories to catalog libraries and find missing folders without applying heavy image manipulations.
- **SSE Real-time Logging**: Backend output streams correctly into a dedicated, stylized `<textarea>` block directly on the UI using Server-Sent Events.
- **Bi-directional Language Mapping**: System engine now merges `iso-639-1` and `iso-639-2` variants (`en/eng`, `cs/ces/cze`) implicitly allowing wider matching flexibility for flags without duplicating `overlay` icons.
- **Automated Localization**: Implemented Data-ID18n for native CSS/JS swapping between English and Czech languages on the fly.
- **EXIF Metadata Purge (Reset)**: Added UI elements and an endpoint capable of wiping the `993` `creatortool` marker off already processed movie images so they can be rescanned.

### Changed
- Refactored `language_refactored.py` configuration parameters to load fully from `config.yaml` avoiding hard-coded pixel coordinates inside the source scripts.
- The `config.yaml` math variables have been forcefully cast to `float()` wrappers to prevent String/Integer division TypeError exceptions caused by unescaped YAML quotes.

### Removed
- Legacy native `crontab` instructions and scripts were fully retired in favor of internal APScheduler loops running directly via `web_app.py`.
- Obsolete `gui_app.py` (Tkinter GUI) and `MIGRATION.md` documentation.
