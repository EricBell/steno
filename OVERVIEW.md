# Steno — Overview

> A self-hosted web app that transcribes video and audio files using OpenAI Whisper, with optional AI summarization via a local Ollama LLM.

## Purpose

Steno lets users upload a video or audio file through a browser UI and receive a full text transcript, with optional timestamps and an AI-generated summary. It runs entirely locally (no cloud API keys required) via Docker. Primary audience appears to be personal/internal use where privacy or cost matters.

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Language | Python 3.11 |
| Web framework | FastAPI (uvicorn) |
| Transcription | faster-whisper (CTranslate2-optimized Whisper) |
| Audio extraction | ffmpeg / ffprobe (shelled out via subprocess) |
| Summarization | Ollama (local LLM, default: llama3.1:8b) |
| Frontend | Vanilla JS + HTML/CSS (no framework, no build step) |
| HTTP client | httpx (async, for Ollama) |
| Data models | Pydantic v2 |
| Package manager | uv |
| Container | Docker / Docker Compose |

## Directory Structure

```
steno/
├── pyproject.toml          # Project metadata & dependencies (version: 0.7.0)
├── uv.lock                 # Locked dependency tree
├── main.py                 # Thin entry point (delegates to whisper/app.py)
├── docker-compose.yml      # Local dev (port 8000, no restart policy)
├── docker-compose.dokploy.yml  # Production (port 3000, restart policy, named volumes)
├── up.sh / down.sh         # Wrappers for `docker compose up -d` / `down`
├── CLAUDE.md               # Dev guidance for Claude Code
└── whisper/
    ├── app.py              # FastAPI app — routes, lifespan, request handling
    ├── transcription.py    # TranscriptionEngine wrapping faster-whisper
    ├── video_processing.py # VideoProcessor using ffmpeg/ffprobe
    ├── ollama_client.py    # OllamaClient — health check + summarization
    ├── models.py           # Pydantic request/response models
    ├── Dockerfile          # Ubuntu 22.04 base, installs Python 3.11 + ffmpeg + uv
    └── static/
        ├── index.html      # Single-page UI (version tag: v0.7.0)
        ├── app.js          # All frontend logic (~600 lines, vanilla JS)
        └── styles.css      # Styling
```

## Architecture

**Single-process, single-service design.** FastAPI serves both the REST API and static frontend from the same process. No reverse proxy; the app binds directly on the configured port.

**Request lifecycle for a transcription (background jobs):**
1. Browser POSTs multipart form data to `POST /api/transcribe` via XHR (real upload byte progress)
2. `app.py` validates size against `MAX_FILE_SIZE_MB`, streams the upload in 1MB chunks to a temp file, registers a job in the in-memory `JOBS` dict and returns `202 {job_id}`
3. `_run_job` runs in the background (blocking work via `asyncio.to_thread`): `validate_file()` / `get_duration()` (ffprobe) → `extract_audio()` (ffmpeg, 16kHz mono WAV) → `transcribe_audio()` (faster-whisper, `beam_size=1`, VAD filter) which reports real progress (`segment.end / duration`) and logs every 5%
4. If `summarize=true`, `OllamaClient.summarize_transcript()` POSTs to Ollama's `/api/generate`; transcript truncated at 8,000 chars
5. Temp files are cleaned up in a `finally` block; the result is stored on the job
6. Browser polls `GET /api/jobs/{id}` every 1.5s for `stage` (queued/analyzing/extracting/transcribing/summarizing), `progress` (0–1) and the final `result`/`error`. Jobs are in memory only (last 20 finished kept; lost on restart).

**Frontend dry-run estimate (no upload needed):** On file selection, `app.js` uses `createObjectURL` + a `<video>`/`<audio>` element to read duration client-side. It then estimates processing time using hardcoded model speed factors and checks whether the transcript would fit in Ollama's 128k context window. Transcription only starts when the user clicks "Transcribe." The source filename is shown on every screen (estimate panel, progress, results).

**Share system:** The results header has a Share button (replacing the old "Save to Disk") that opens a dialog of destination cards rendered from the `SHARE_DESTINATIONS[]` array in `app.js`. Each connector is `{ id, label, icon, async run(text, baseName) }` and owns its own config prompt (via `showConfigDialog`) and action. Current connectors: **File** (File System Access API `showSaveFilePicker` starting in Videos, with download-link fallback) and **Email** (`mailto:` link with transcript as body; default address is hardcoded in `app.js`). Add a destination by appending an object to the array.

**Large files & split recordings:** Max upload is 5 GB (`MAX_FILE_SIZE_MB=5120`); chunked upload plus single-pass transcription means files don't need splitting. For users who still split a recording, the optional `offset_seconds` parameter (UI: "Start timestamps at", shown when timestamps are ticked) shifts all timestamps, and the response's `end_offset` (offset + part duration) powers a "Continue from previous part" button. The timestamp format is `HH:MM:SS` for the whole transcript when it reaches 1 hour, else `MM:SS`. Uploads and extracted audio both live in `/app/temp`.

**Cancellation:** The frontend aborts the upload XHR / stops polling. A job already started on the server still runs to completion.

**Model loading:** The `WhisperModel` is loaded once at startup in the FastAPI lifespan hook and held as a global instance. There is no request queuing — concurrent uploads would share the same model instance.

## Integrations

| Service | Purpose | Where |
|---------|---------|-------|
| faster-whisper | Speech-to-text transcription (CTranslate2 optimized Whisper) | `whisper/transcription.py` |
| ffmpeg | Audio extraction from video, conversion to 16kHz mono WAV | `whisper/video_processing.py` |
| ffprobe | Duration detection | `whisper/video_processing.py` |
| Ollama | Local LLM summarization; app degrades gracefully if unavailable | `whisper/ollama_client.py` |

Ollama is contacted at `http://ollama:11434` (Docker service name). It must have the model pulled manually — it is not downloaded automatically (`docker exec ollama ollama pull llama3.1:8b`).

## Database & Data Layer

No database. All state is in-memory or transient temp files. Whisper model weights are cached to disk at `/root/.cache/huggingface` (persisted via named volume in the Dokploy compose file).

## Connectivity & Configuration

All configuration is via environment variables:

| Variable | Default | Purpose |
|----------|---------|---------|
| `WHISPER_MODEL_SIZE` | `base` | Whisper model: tiny/base/small/medium/large |
| `WHISPER_DEVICE` | `cpu` | `cpu` or `cuda` |
| `WHISPER_COMPUTE_TYPE` | `int8` | Precision: int8/float16/etc |
| `OLLAMA_MODEL` | `llama3.1:8b` | LLM for summarization |
| `OLLAMA_TIMEOUT` | `600` | Seconds before Ollama request times out |
| `MAX_FILE_SIZE_MB` | `5120` | Upload size limit; exposed via `GET /api/models` so frontend reads it dynamically |
| `PORT` | `8000` | Listening port (3000 in Dokploy) |

**API endpoints:**
- `GET /` — serves `static/index.html`
- `GET /api/health` — Whisper model + Ollama availability status
- `GET /api/models` — current model, available models, device, max file size
- `POST /api/transcribe` — starts a transcription job (multipart form); returns `{job_id}`
- `GET /api/jobs/{id}` — job status, stage, real progress, result
- `GET /docs` — Swagger UI (FastAPI auto-generated)

## Key Entry Points

1. `whisper/app.py` — start here; covers startup, all routes, and request/error handling
2. `whisper/transcription.py` — Whisper model initialization and audio transcription logic
3. `whisper/video_processing.py` — ffmpeg/ffprobe integration
4. `whisper/static/app.js` — all frontend behavior: file selection, estimate panel, upload, progress, results

## Notes & Gotchas

- **Rebuild required for Python changes in Docker.** `whisper/*.py` is copied at build time (`COPY` in Dockerfile) and needs `docker-compose up -d --build`. In local dev (`docker-compose.yml`), `./whisper/static` is volume-mounted to `/app/static`, so static changes are live — just bump the `?v=` string. The Dokploy compose does not mount it.
- **Version must be updated in three places:** `pyproject.toml`, `index.html` version text, and both `?v=` cache-busting query strings on the `<link>` and `<script>` tags.
- **Two compose files with different ports:** dev uses port 8000; production (`docker-compose.dokploy.yml`) uses port 3000 and adds `restart: unless-stopped` plus named volumes for model persistence.
- **No request queue.** The global `TranscriptionEngine` instance is shared across concurrent requests. Under load, concurrent transcriptions would run simultaneously on the same CPU, degrading performance.
- **Ollama context truncation.** Transcripts longer than 8,000 characters are silently truncated before being sent to Ollama. The frontend warns when the estimated token count may exceed Ollama's 128k context window.
- **CORS is wide open** (`allow_origins=["*"]`) — fine for self-hosted, not for a public-facing deployment.
- **No automated tests** exist in this project (noted in CLAUDE.md).
