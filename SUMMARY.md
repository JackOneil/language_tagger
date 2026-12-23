# Legacy and Feature Log - Language Overlay Tool

Summary of functionalities and integrations built across the iterations of this Jellyfin tool.

## 🚀 Version 3: Transition to Web GUI and Docker 

Abandonment of a pure console distribution. The tool has gained its own isolated Docker container, giving the user a fully-fledged Web Server providing a Dashboard on a specified port.

### 🌟 Feature Release: Interactivity
1. **API and Asynchrony:** 
  We introduced a robust server via *Flask*, handling asynchronous *Fetch API* background endpoints, meaning the frontend doesn't require a single page reload during operations. It obscures the backend Python code. 

2. **Live Log Stream (SSE):** 
  Logging output to the user stopped being a `.log` text document mirroring stdout on the server. Now, after processing starts, logs incrementally stream via Server-Sent Events (SSE) directly into a black-and-green window in the web UI. Once the job completes, the application automatically reactivates the buttons.

3. **Dry Run (Checks Without Overriding):** 
  Enabled constant interaction without fear of interfering with a live media library. The Scan function performs a complete in-memory traversal of the disks, determines what is missing and how it was processed, and draws colored tags for every movie directory into the memory of the Web GUI table.

4. **Client-side Data Sorting:** 
  Adjusted *JavaScript event listeners* so the user can interactively sort Scanned messages in the table using ascending/descending parameters for folders, statuses, and flags, granting perfect visual clarity over 1000+ item-large media libraries.

5. **Visual Flag Preview:** 
  To prevent the user from blindly waiting and tweaking `config.yaml` proportion percentages, the Preview was created. A fast Base64 compression engine displays a test image in a Modal and simulates `language_refactored` exactly with the user's provided (or fallback default) flags for inspection.

6. **Metadata Marker Reset:** 
  The Web GUI added the ability to revert items via a quick *API cleanse of the EXIF header `993` in the `-creatortool` field*. Items no longer need to be wiped in a Bash console.

7. **System Translations:** 
  Integrated a simple Data-ID18N parameter for toggling the UI translation via a single `LocalStorage` toggle switch that natively transforms Czech/English regardless of ongoing background operations. 

8. **Fix Language Matching**: Implemented `LANG_CODE_MAP` (Mapping *ISO 639-1* ↔ *ISO 639-2*), making the system resilient against audio metadata anomalies like `jpn/ja`, `eng/en`, and `cze/ces/cs`. Also changes the mapping logic from simple string substring match limits with flags.

## 💻 Version 2: Code Review Refactor (CLI Version Archive)
Historical migration from the old imperative approach, creating the backbone of the current Web App's Python background:
- Introduced full *Type Hints*.
- Parametrization externalized to `config.yaml`.
- Processing parallelized via massive *ThreadPoolExecutors* in isolated worker logic blocks.
- Smart `find_poster` fallbacks.
- Exception handling targeting `Subprocess.TimeoutExpired` rather than bare Exception Crashes for third-party tools (exiftool).
- Safer insertion and deletion of overlay markers applied strictly to the file's metadata (Image EXIF headers).
