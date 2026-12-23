# AI Agent Core Instructions

Welcome, Assistant. You are working on the `Language Tagger V3` application. This is a Flask-based backend connected to a JavaScript/HTML frontend, natively hosted via Docker to apply language flags to Jellyfin/Emby posters.

When working on this repository, you must **strictly adhere** to the following structural and workflow rules:

1. **Semantic Versioning & Changelogs**
   - After you make ANY meaningful change to the codebase (features, bug fixes, refactoring), you **MUST** open the `CHANGELOG.md` file and document your changes.
   - Use standard [Keep a Changelog](https://keepachangelog.com/) formatting (e.g. `### Added`, `### Fixed`, `### Changed`).
   - If introducing a new feature or making breaking changes, decide if the version number needs to be bumped, and update the top header in `CHANGELOG.md` accordingly (following SemVer mechanics).

2. **Frontend Constraints**
   - The primary Frontend is entirely contained within `templates/index.html`. It uses Glassmorphism UI patterns.
   - We do not use external modern JS Frameworks (like React or Vue) or bundlers (Webpack/Vite). Do not try to `npm install` anything. Keep everything purely vanilla JavaScript, contained within `<script>` tags or external `.js` files if abstracted.
   - Keep styling strictly wrapped in native CSS (`<style>` tags or generic imported `.css`).

3. **Backend Architecture**
   - The router is `web_app.py` running via standard Flask threads. Do NOT rewrite the server engine to Async/FastAPI unless explicitly permitted by the user.
   - The heavy image modification logic is stored in `language_refactored.py`. This is where `ffprobe` detection, `Pillow` image overlaying, and `exiftool` metadata marking occurs.
   - All parameters must be pulled dynamically from `config.yaml`. Do not hardcode magic numbers (margins, sizes, thread counts) directly into the Python functions.

4. **Localization**
   - The frontend uses `data-i18n` attributes on tags. If you add new UI blocks, make sure you configure both English and Czech strings inside the JavaScript translation dictionary at the bottom of the HTML file.

5. **Operational Caution**
   - Never write an agent command performing `rm -rf` on user data mapped to `/home/torrent/downloads`, those are live media directories belonging to the user. Treat them as read-only whenever possible visually. Modifying the `folder.jpg` is expected but do not delete whole media folders.

Follow these rules directly on every interaction to keep the project clean and versioned correctly.
