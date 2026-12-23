# Language Tagger v3 (Web GUI Edition)

Automatic addition of language flags to movie and TV show poster images in Jellyfin/Emby based on detected audio tracks. **Completely rewritten into a modern Web GUI running in Docker** — with embedded subtitle extraction, Radarr/Sonarr webhooks, TMDB poster download, and a full-screen film browser.

## Overview

This tool analyzes media files, detects available language audio tracks, and automatically applies corresponding language flags to poster images. It is ideal for Jellyfin/Emby libraries where you want to visually display available languages to users without having to open the movie details.

In the modern v3 release, the tool is packaged into a Docker container and provides a clear web interface for administration, dry-run previews, real-time log monitoring, subtitle management, and webhook-driven automation.

> **Note on the version label**: the web UI header and repository folder still say "V2" for legacy reasons — the project is versioned as v3.x (see `CHANGELOG.md`).

## Features

✅ **Interactive Dashboard** — complete management via web browser (tabs: Settings, Subtitles, Webhooks, Check & Run, Logs)
✅ **Dry Run (Scan & Cache)** — non-destructive analysis of directories with a persistent cache (`scan_cache.json`) and "Re-read Changed" mode that only rescans modified folders
✅ **Visual Previews** — view a poster with applied flags *on the fly* before actually editing image files
✅ **Interactive Visual Flag Placement** — drag and drop flags on a preview poster to find the perfect corner space and orientation
✅ **Override File Management** — manually override languages directly from the GUI without creating files in the terminal
✅ **Embedded Subtitle Extraction** — detect subtitle streams via ffprobe and extract them with ffmpeg into Bazarr-compatible `.srt`/`.sup` files, manually or on a schedule
✅ **Radarr/Sonarr Webhooks** — new media is processed automatically the moment it is downloaded (token-authenticated POST webhooks)
✅ **TMDB Poster Download** — search and download posters straight from TMDB into any scanned folder
✅ **Automatic Poster Recovery** — folders missing a poster get one downloaded from TMDB (in the configured language) right before the flags are applied, on every run — manual, scheduled, or webhook-triggered
✅ **Full-Screen Film Browser** (`/films`) — paginated poster grid with search, sorting, and status filters
✅ **Live Logging** — monitor processing in real-time right in the web interface (SSE)
✅ **Run History** — every finished run (manual / scheduled / webhook / subtitles) is recorded with duration and OK/skipped/failed counts; filterable by mode, status and date, exportable as CSV or JSON
✅ **Poster Lightbox** — click a poster on `/films` to inspect it full-screen at real resolution (flags included) with zoom, pan and fit controls
✅ **Table Sorting** — interactive sorting of scan results by name, status, or detected languages
✅ **GUI Localization** — switch between English and Czech interfaces
✅ **Process Reset** — quickly remove the protective EXIF marker from specific items to allow re-processing
✅ **Docker Compose** — instant deployment without polluting the host system (all dependencies like ffmpeg/exiftool are inside the container)

## Supported Flag Languages

By default, the system comes with circular PNG flags (256×256 px) for major languages.

The tool supports bidirectional mapping of ISO 639-1 (short) and ISO 639-2 (long) codes (e.g., automatically pairs `en` from `ffprobe` with `eng.png` or an override file using `language.eng`).

Natively prepared circular flags in the `./overlay` folder:
- 🇨🇿 Czech (`cs` / `ces` / `cz` / `cze`)
- 🇬🇧 English (`en` / `eng`)
- 🇩🇪 German (`de` / `ger` / `deu`)
- 🇫🇷 French (`fr` / `fre`)
- 🇮🇹 Italian (`it` / `ita`)
- 🇰🇷 Korean (`ko` / `kor`)
- 🇯🇵 Japanese (`ja` / `jpn`)

*Note: To add more, simply place a transparent circular PNG named with the respective ISO language abbreviation into the `overlay` folder. Any ISO 639-1/639-2 alias works as a filename (e.g. `ger.png` covers `de`/`ger`/`deu`).*

## Installation and Execution

The system runs as an isolated Docker container, eliminating Python library conflicts and requiring no third-party tools (ffmpeg, exiftool) installed on your host OS.

### 1. Clone the repository
```bash
git clone git@github.com:JackOneil/language_tagger.git language_tagger_v2
cd language_tagger_v2
```

### 2. Create the local configuration (secrets never enter git)
`config.yaml` is the live configuration file — the Web GUI writes to it and the app reads it on every request. It is **gitignored**, together with `.env`, runtime caches (`scan_cache.json`, `subtitle_cache.json`, `run_history.json`) and Python/test artifacts. The repository ships a secret-free template instead:

```bash
cp config.example.yaml config.yaml
```

Then edit `config.yaml` for your deployment:
- `directories:` — base folders to scan (container paths; defaults `- /downloads/disk2/movies`, `- /downloads/disk3/movies`, ...);
- `logging.file:` — log file path inside the container (template uses `language.log`);
- `tmdb_api_key:` — optional, can also be set in the Settings tab; required for TMDB poster search and automatic poster recovery;
- `webhook_token:` — optional; left empty, it is generated automatically on first webhook/GUI use and saved to the local `config.yaml`.

**Never commit `config.yaml` or real secrets.** If a deployment is already running at `/opt/git/language_tagger_v2`, keep its existing `config.yaml` in place: it is untracked/ignored and holds the live media paths and secrets. Updating code (`git pull`) will not overwrite it; just restart the container afterwards. `git status` must never list `config.yaml` — if it does, do not stage it.

### 3. Configure the compose file
`docker-compose.yml` mounts the project live at `/app` and your media library at `/downloads`. Adjust the media mapping so it points to your real library on the host disk:

```yaml
volumes:
  - .:/app                                # Project code (mounted live)
  - /home/torrent/downloads:/downloads:rw # YOUR MEDIA LIBRARY (change as needed)
```

### 4. Start the application
```bash
docker compose up -d --build
# legacy Compose v1: docker-compose up -d --build
```

The container exposes the Flask app on port `5000` internally. The compose file ships with Traefik labels routing `https://languagetagger.nbit.cz` to it — **no host port is mapped**. If you don't use Traefik, run a local smoke test instead:

```bash
docker run --rm -p 5000:5000 -v "$PWD:/app" \
  -v /home/torrent/downloads:/downloads:rw language-tagger-web
# → http://localhost:5000
```

The compose setup requires the external Docker network `traefik_proxy` (create it with `docker network create traefik_proxy` if your Traefik stack doesn't provide it). After code edits, just restart the container — the repo is mounted live, so no rebuild is needed (`docker compose restart web-gui`). Rebuild only when `Dockerfile` or `requirements_web.txt` changes.

### Updating an existing running deployment
```bash
cd /opt/git/language_tagger_v2
git pull
docker compose restart web-gui   # or: docker compose up -d --build (if Dockerfile/requirements changed)
```
Because `config.yaml` is gitignored, `git pull` leaves the live configuration and secrets intact. Back up `config.yaml` before any manual maintenance.

## Application Architecture

The tool is divided into two main layers:

1. **Backend (`language_refactored.py`, `web_app.py`, `subtitle_extractor.py`)**
   - `language_refactored.py` — core engine: multi-threaded scanning, ffprobe language detection, Pillow flag compositing, exiftool EXIF marker writes, CLI `main()`
   - `web_app.py` — thin Flask controller: API endpoints, SSE log streaming, APScheduler cron jobs, webhooks, TMDB integration, scan/subtitle caches
   - `subtitle_extractor.py` — embedded-subtitle detection and extraction to Bazarr-compatible `.srt`/`.sup` files

2. **Frontend (`templates/index.html`, `templates/films.html`)**
   - Modern Glassmorphism design, vanilla HTML/CSS/JS — no frameworks, no build step
   - Real-time data handling using dynamic JavaScript and Server-Sent Events (SSE) for log streaming

## How It Works Under the Hood

### Language Detection
Process of determining the audio track and associating a flag:
1. **Override File** (e.g. `language.cs.en` in the movie folder) — if it exists, it always has the highest priority and the video content is not scanned.
2. **Video Analysis (ffprobe)** — if no override exists, the tool scans the first suitable video container (MKV, MP4) and fetches all audio tracks and their language metadata tags.
3. **ISO Mapping** — detected codes are unified (transitive alias expansion, e.g. `cz` → `cz`/`cze`/`ces`/`cs`) and mapped to files in the `/app/overlay` directory.

### Flag Placement
The application modifies the original image by painting over it (it replaces the original poster file). Flags are transparent PNG images placed by default into the bottom-left canvas area and scaled by percentage according to the total width of the original resolution. Position, size, spacing, and orientation (`horizontal`/`vertical`) are configurable in `config.yaml` (`visualization:` section) or via the GUI.

### EXIF Protection (Preventing Infinite Loops)
To prevent flags from being added to the image over and over again upon repeated application runs, the system uses EXIF metadata. Once a poster is modified, a value of `993` is written to the `-creatortool` EXIF key. In subsequent scans, posters with this tag are entirely bypassed (shown in the GUI as **Already Done (Skip)**).

If you acquire new language tracks and want to regenerate the image, you can either click the blue 🔄 **Reset Metadata** button in the Web GUI, or manually replace `folder.jpg/png` with a clean original image without the EXIF tag.

## Subtitle Extraction

The Subtitles tab scans configured source folders for videos, detects embedded subtitle streams (`ffprobe`), and extracts them with `ffmpeg`:

- **Text codecs** (subrip/ASS/SSA/VobSub-text, etc.) are converted to `.srt`.
- **Bitmap codecs** (PGS/VobSub) are copied to `.sup` (convert to SRT with SubtitleEdit/OCR later).
- Output files are named `video.<source_lang>.srt` (e.g. `Movie.2020.eng.srt`) so **Bazarr** picks them up and translates them.
- **Workflow**: Scan sources → Analyze shows (ffprobe, cached by mtime in `subtitle_cache.json`) → Extract selected/all videos.
- **Auto-extraction**: add shows to the auto list and configure a schedule (`subtitles.cron` in `config.yaml`) — new episodes get extracted automatically.

Configuration lives under `subtitles:` in `config.yaml` (enabled, `source_language`, `target_languages`, `subtitle_extensions`, `source_dirs`, `auto_shows`, cron).

## Radarr / Sonarr Webhooks

The app exposes two POST endpoints for automation:

- `POST /webhook/radarr` — triggered on Download/Grab/Rename/Delete/Test events for movies
- `POST /webhook/sonarr` — same for TV series

Setup in Radarr/Sonarr: **Settings → Connect → Webhook**. Method: `POST`, URL `https://<your-host>/webhook/radarr` (or `/webhook/sonarr`), header `X-Api-Key: <token>`. The token is generated automatically and stored as `webhook_token` in `config.yaml` — you can view/regenerate it in the Webhooks tab (or via `GET /api/webhook/token` / `POST /api/webhook/token/regenerate`).

When a download event arrives, the app waits for the poster file to appear (polls for up to 10 minutes) and then processes that single directory — no need for a full library scan.

## Scan Cache & "Check & Run"

The Check & Run tab performs a non-destructive scan of all configured directories and caches the results in `scan_cache.json`:

- **Force Re-read** — full rescan of everything.
- **Re-read Changed** — only directories whose mtime changed since the last scan are re-analyzed; everything else is served from the cache.
- The table is sortable/filterable and shows per-folder status (Pending / Already Done / Missing Poster / Missing Audio), detected languages, and override markers.
- Results persist across restarts and also power the `/films` browser and the dashboard stats.

## Film Browser (`/films`)

The full-screen poster browser shows every scanned folder as a poster card (from `/api/thumbnail`), with:

- search by title, sorting by title/year/status/languages, ascending/descending
- status filter pills (Total / Pending / Done / No Poster / No Audio)
- pagination (60 per page) and a rich detail modal: poster, detected languages, detection source (override / video analysis), skip reason, override editing, live flag preview, TMDB poster picker, and EXIF reset
- clicking the poster in the detail modal opens a lightbox with the untouched file at real resolution (flags included) — zoom via buttons/wheel/`+`/`-`, drag to pan, double-click to toggle fit/100%, Escape closes

It is read-only and uses the same scan cache as the dashboard.

## TMDB Poster Download

When a folder is missing a poster (or you want a different one):

1. Click the poster action in the Check & Run table (or the modal on `/films`).
2. Search by title — results come from TMDB (`/api/poster/search`), year-matching hits first.
3. Click a result to download it as `folder.jpg` into the folder (`/api/poster/download`).

Requires a `tmdb_api_key` (set it in the Settings tab; get one free at https://www.themoviedb.org/settings/api). The download endpoint is guarded against SSRF (TMDB CDN only) and path traversal (target must be inside a configured scan root).

### Automatic poster recovery

Folders that have **no poster at all** are no longer skipped during processing: before the flags are applied, the app searches TMDB itself and saves the best match as `folder.jpg` in the same run. This applies to manual runs, the cron schedule, and webhook-triggered processing alike. Only folders that contain a video file or a `language.*` override are considered — empty folders without anything to tag are left untouched. Download failures (no TMDB match, network/permission errors) are logged and never abort the run.

- The search language is set by `poster_language` in `config.yaml` (default `cs-CZ`) or via **Settings → Poster Language**. If the configured language returns no results, `en-US` is tried as a fallback.
- Folder names are cleaned before searching (e.g. `Avatar (2009) [BluRay] [tmdbid-19995]` → *Avatar*, 2009), and movie/TV library roots help pick the correct result type when TMDB returns both.
- The same language setting is preselected in the manual poster picker (`Select / Download Poster`).

## Troubleshooting and FAQ

**The Web GUI is not accessible even though the container is running.**
The app listens on port `5000` inside the container. With the shipped compose file there is **no host port mapping** — access goes through Traefik (`https://languagetagger.nbit.cz`) or you must map the port yourself for local testing (see the smoke-test command above).

**The Scan table shows a Permission Denied error.**
The Docker container needs write permissions for the mapped movie paths. Verify that the folders on the host do not belong to a restrictive root user without `rw-` permissions enabled for the container user (or adjust `permissions.owner` in the YAML config).

**I see "Missing Poster (Skip)" in some libraries.**
Even though the folder contains a video and the container finds it, it didn't find any file named `folder.jpg` or `folder.png`. If you use a different naming convention (e.g. `poster.jpg`), add it to the `poster_names` array in `config.yaml`. Since v3.3.0 such folders also get a poster downloaded automatically from TMDB during processing (see *Automatic poster recovery*) — make sure `tmdb_api_key` is set and that the folder name can be matched to a TMDB title.

**How do I fetch background logs from Docker?**
```bash
docker logs language-tagger-web -f
```

## License and Maintenance

This tool was created as an open-source auxiliary utility for community home-server administrators (Jellyfin, Emby, Plex communities).
GUI edits, translations, and styling can be found primarily in `/templates/index.html` and `/templates/films.html`. The core image modification functionality makes up the `/language_refactored.py` module; subtitle logic lives in `/subtitle_extractor.py`. The project follows Semantic Versioning — see `CHANGELOG.md` for the full history. Working guidelines for contributors/AI agents: `AGENTS.md`.
