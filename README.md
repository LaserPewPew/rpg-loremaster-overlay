# RPG Loremaster Overlay

A lightweight, cross-game Windows desktop AI overlay and **Scene Artifact** chronicler for narrative-heavy RPGs (such as *Morrowind*, *Kingdom Come: Deliverance II*, and *Banquet for Fools*). Works over Borderless Fullscreen games with **zero DLL injection and zero process memory reading**.

## Architecture

Instead of blocking gameplay with high-latency live LLM calls, the overlay separates fast in-game lookup from rich deferred VLM analysis:

1. **Instant Hold-to-View Overlay (`Mouse 4` / `F13` / `F9`):**
   * Captures the subtitle crop, extracts the speaker name via native **Windows WinRT OCR** (<30 ms CPU), and immediately renders an NPC dossier card in the top-right corner from local **SQLite + FTS5** memory.
   * Default click-through mode (`WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE` or Tauri `set_ignore_cursor_events(true)`) never steals focus from the game.
2. **Scene Artifact Generator (`F8` / `F14` manual, `F5` silent passive with pHash deduplication):**
   * Crops 3 game-specific Regions of Interest (`character`, `dialogue`, `environment`) based on active window profiles in [config.yaml](config.yaml).
   * Composites a token-efficient labeled collage (`collage.jpg`), runs WinRT OCR + FTS5 lookup, and writes `artifact.md`, `manifest.json`, and updates `artifacts/LATEST.md`.
   * On manual capture (`F8`/`F14`), copies a ready-to-paste prompt with artifact paths to the Windows clipboard and shows a brief non-intrusive toast.
3. **Dossier Feedback Loop (`POST /api/dossiers/import`):**
   * An external AI assistant (e.g., Antigravity, a cloud VLM, or a background batch worker) inspects `collage.jpg` + `artifact.md` without spoilers and imports updated character dossiers back into SQLite FTS5, marking source artifacts as `processed`.

## Repository Structure

```text
rpg-loremaster-overlay/
├── config.yaml                  # Crop profiles (Morrowind, KCD2, Banquet for Fools), hotkeys, optional model_router
├── run_stage1_overlay.ps1       # Quick launcher for Core Daemon + Native Click-Through Overlay
├── core-daemon/                 # Python 3.11+ Sidecar (FastAPI + WebSockets + WinRT OCR + SQLite FTS5)
│   ├── app/
│   │   ├── config.py            # CropProfile, ArtifactsConfig, ModelRouterConfig (api_key_env & reasoning_effort)
│   │   ├── schemas.py           # QueryPayload, SceneArtifactRecord, DossierImportRequest, OverlayMessage
│   │   ├── db.py                # SQLite + FTS5 (entities_dossier, events_log, scene_artifacts, session_summaries)
│   │   ├── artifacts.py         # 3-ROI labeled collage, Win32 clipboard, artifact.md, manifest.json, LATEST.md
│   │   ├── calibrator.py        # Interactive freeze-frame ROI profile calibrator UI (Ctrl+~)
│   │   ├── capture.py           # DXGI (bettercam) + mss fallback + pHash + GetForegroundWindow
│   │   ├── ocr.py               # Native Windows WinRT OCR (COM MTA) + RPG subtitle speaker parser
│   │   ├── router.py            # Optional OpenAI-compatible ModelRouter + deterministic FTS5 fallback
│   │   ├── dispatcher.py        # Unified EventDispatcher bus
│   │   ├── hotkeys.py           # Non-blocking Win32 GetAsyncKeyState poller (Hold-to-View + F8/F14 + F5 + Ctrl+~)
│   │   ├── main.py              # FastAPI (/api/health, /api/query, /api/artifacts, /api/dossiers/import, /api/profiles, /ws)
│   │   └── native_overlay.py    # Native Win32 click-through overlay (NPC card + artifact toast)
│   └── tests/
│       ├── test_stage1_pipeline.py
│       ├── test_artifacts_pipeline.py
│       └── test_calibrator_and_profiles.py
└── overlay-ui/                  # Tauri v2 (Rust + TypeScript/HTML/CSS) transparent click-through shell
```

## Quick Start (Windows)

### Option 1: Native Click-Through Overlay (Python only)

```powershell
.\run_stage1_overlay.ps1
```

### Option 2: Tauri v2 Shell (requires Rust + Node.js)

1. Start the Python Core Daemon:
   ```powershell
   cd core-daemon
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   .\.venv\Scripts\python.exe -m app.main
   ```
2. In a second terminal, launch the Tauri v2 overlay:
   ```powershell
   cd overlay-ui
   npm install
   npm run tauri dev
   ```

## In-Game Hotkeys

* **`F8` / `F14` (press):** Capture a 3-zone scene collage (`[CHARACTER / NPC]`, `[ENVIRONMENT / SCENE]`, `[DIALOGUE / UI]`), generate `artifact.md` + `manifest.json`, copy the analysis prompt to clipboard, and display a confirmation toast.
* **`F5` (QuickSave / silent capture):** Passively capture a scene artifact with `pHash` deduplication (no toast, no clipboard overwrite).
* **`Mouse 4` / `F13` / `F9` (hold):** Instantly display the matching NPC dossier card from local SQLite FTS5 ("Who is this?").
* **`Ctrl + ~` (press):** Launch the interactive freeze-frame ROI profile calibrator to adjust `character`, `dialogue`, and `environment` regions for the active game window and hot-reload them into `config.yaml`.

## HTTP & WebSocket API

* `WS /ws` — Real-time overlay event stream (`card_show`, `card_hide`, `toast`, `status`).
* `GET /api/health` — Daemon status, active capture backend, and paths.
* `POST /api/query` — Unified `QueryPayload` entrypoint for hotkeys, voice adapters, or external triggers.
* `GET /api/artifacts?status=pending` — List pending or processed Scene Artifacts.
* `POST /api/artifacts/capture` — Programmatically trigger a Scene Artifact capture.
* `POST /api/dossiers/import` — Import synthesized NPC dossiers into SQLite FTS5 and mark source artifacts `processed`.
* `GET /api/profiles` — List configured ROI crop profiles and active `subtitle_crop_ratio`.
* `POST /api/profiles` — Create or update a game ROI crop profile, persist to `config.yaml`, and hot-reload without restarting the daemon.

## Running Tests

```powershell
cd core-daemon
.\.venv\Scripts\pytest.exe -v
```

## License

[MIT](LICENSE)
