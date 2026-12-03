import asyncio
import os
import shutil
import tempfile
import time
import uuid
from typing import Any, Dict, Optional
from pathlib import Path
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, File, UploadFile, Form, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from models import (
    TranscriptionResponse,
    TranscriptionSegment,
    HealthResponse,
    ModelInfo
)
from transcription import TranscriptionEngine
from video_processing import VideoProcessor
from ollama_client import OllamaClient

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Global instances
transcription_engine = None
video_processor = None
ollama_client = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize services on startup."""
    global transcription_engine, video_processor, ollama_client

    # Get configuration from environment
    model_size = os.getenv("WHISPER_MODEL_SIZE", "base")
    device = os.getenv("WHISPER_DEVICE", "cpu")
    compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "int8")

    # Initialize services
    logger.info("Initializing transcription engine...")
    transcription_engine = TranscriptionEngine(
        model_size=model_size,
        device=device,
        compute_type=compute_type
    )

    logger.info("Initializing video processor...")
    temp_dir = "/app/temp"
    Path(temp_dir).mkdir(parents=True, exist_ok=True)
    video_processor = VideoProcessor(temp_dir=temp_dir)

    logger.info("Initializing Ollama client...")
    ollama_model = os.getenv("OLLAMA_MODEL", "llama3.1:8b")
    ollama_client = OllamaClient(model=ollama_model)

    logger.info("All services initialized successfully")

    yield

    # Cleanup on shutdown
    logger.info("Shutting down services...")


# Create FastAPI app
app = FastAPI(
    title="Video Transcription API",
    description="Web-based video transcription using OpenAI Whisper",
    version="0.1.0",
    lifespan=lifespan
)

# Add CORS middleware for development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static files
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def read_root():
    """Serve the main web UI."""
    return FileResponse("static/index.html")


@app.get("/api/health", response_model=HealthResponse)
async def health_check():
    """
    Health check endpoint.

    Returns service status and availability of components.
    """
    ollama_available = await ollama_client.health_check()

    model_info = transcription_engine.get_model_info()

    return HealthResponse(
        status="healthy",
        model=model_info["model"],
        ollama_available=ollama_available
    )


@app.get("/api/models", response_model=ModelInfo)
async def get_models():
    """
    Get information about available Whisper models.

    Returns current model and list of available models.
    """
    model_info = transcription_engine.get_model_info()
    available_models = transcription_engine.get_available_models()

    return ModelInfo(
        current_model=model_info["model"],
        available_models=available_models,
        device=model_info["device"],
        compute_type=model_info["compute_type"],
        max_file_size_mb=int(os.getenv("MAX_FILE_SIZE_MB", 5120))
    )


JOBS: Dict[str, Dict[str, Any]] = {}
MAX_JOBS_KEPT = 20
BACKGROUND_TASKS: set = set()


def _prune_jobs():
    done = [k for k, v in JOBS.items() if v["status"] in ("done", "error")]
    for k in done[:-MAX_JOBS_KEPT]:
        JOBS.pop(k, None)


async def _run_job(job_id: str, uploaded_file_path: str, include_timestamps: bool,
                   summarize: bool, language: Optional[str], offset_seconds: float = 0.0):
    """Process an uploaded file in the background, updating JOBS[job_id]."""
    job = JOBS[job_id]
    audio_file_path = None
    try:
        job.update(stage="analyzing", progress=0.0)
        if not video_processor.validate_file(uploaded_file_path):
            raise ValueError(f"Unsupported file format: {Path(job['filename']).suffix}")

        duration = await asyncio.to_thread(video_processor.get_duration, uploaded_file_path)
        logger.info(f"[{job_id}] Video duration: {duration:.2f}s")

        job.update(stage="extracting")
        audio_file_path = await asyncio.to_thread(video_processor.extract_audio, uploaded_file_path)

        job.update(stage="transcribing", progress=0.0)
        loop_progress = lambda f: job.update(progress=f)
        transcript, segments, metadata = await asyncio.to_thread(
            transcription_engine.transcribe_audio,
            audio_file_path, language, include_timestamps, loop_progress, offset_seconds
        )

        segment_models = None
        if segments:
            segment_models = [TranscriptionSegment(start=s["start"], end=s["end"], text=s["text"])
                              for s in segments]

        summary = None
        if summarize:
            job.update(stage="summarizing")
            if await ollama_client.health_check():
                summary = await ollama_client.summarize_transcript(transcript)
            else:
                logger.warning("Ollama service not available, skipping summarization")

        part_duration = duration if duration > 0 else metadata["duration"]
        response = TranscriptionResponse(
            text=transcript,
            language=metadata["language"],
            duration=part_duration,
            end_offset=offset_seconds + part_duration,
            model=transcription_engine.model_size,
            segments=segment_models,
            summary=summary
        )
        job.update(status="done", stage="done", progress=1.0, result=response.model_dump())
        logger.info(f"[{job_id}] Complete. Text length: {len(transcript)} characters")
    except Exception as e:
        logger.error(f"[{job_id}] Transcription error: {e}", exc_info=True)
        job.update(status="error", error=str(e))
    finally:
        video_processor.cleanup(uploaded_file_path)
        if audio_file_path:
            video_processor.cleanup(audio_file_path)


@app.post("/api/transcribe", status_code=202)
async def transcribe_video(
    file: UploadFile = File(..., description="Video or audio file to transcribe"),
    include_timestamps: bool = Form(default=False, description="Include timestamp information"),
    summarize: bool = Form(default=False, description="Generate AI summary using Ollama"),
    language: str = Form(default=None, description="Language code (e.g., 'en', 'es'). Auto-detect if not provided."),
    offset_seconds: float = Form(default=0.0, ge=0, description="Added to all timestamps (continue a split recording)")
):
    """
    Accept an upload and start a background transcription job.

    Returns {"job_id": ...}; poll GET /api/jobs/{job_id} for stage, progress and result.
    """
    max_file_size_mb = int(os.getenv("MAX_FILE_SIZE_MB", 5120))
    max_size = max_file_size_mb * 1024 * 1024
    file.file.seek(0, 2)
    file_size = file.file.tell()
    file.file.seek(0)

    if file_size > max_size:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum size is {max_file_size_mb}MB. Your file: {file_size / (1024*1024):.1f}MB"
        )

    logger.info(f"Received file: {file.filename} ({file_size / (1024*1024):.2f}MB)")

    # Stream to disk in chunks (never hold the whole upload in memory)
    with tempfile.NamedTemporaryFile(delete=False, dir=video_processor.temp_dir, suffix=Path(file.filename or "").suffix) as tmp:
        uploaded_file_path = tmp.name
        await asyncio.to_thread(shutil.copyfileobj, file.file, tmp, 1024 * 1024)

    job_id = _start_job(uploaded_file_path, file.filename, include_timestamps, summarize, language, offset_seconds)
    return {"job_id": job_id}


def _start_job(path: str, filename: str, include_timestamps: bool, summarize: bool,
               language: Optional[str], offset_seconds: float = 0.0) -> str:
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"status": "running", "stage": "queued", "progress": 0.0,
                    "filename": filename, "result": None, "error": None}
    _prune_jobs()
    task = asyncio.create_task(_run_job(job_id, path, include_timestamps, summarize, language, offset_seconds))
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)
    return job_id


# --- Chunked uploads (large files) ---
CHUNK_SIZE = 8 * 1024 * 1024
UPLOAD_TTL_SECS = 6 * 3600
UPLOADS: Dict[str, Dict[str, Any]] = {}


def _drop_upload(upload_id: str):
    up = UPLOADS.pop(upload_id, None)
    if up:
        video_processor.cleanup(up["path"])


def _prune_uploads():
    now = time.time()
    for k in [k for k, v in UPLOADS.items() if now - v["touched"] > UPLOAD_TTL_SECS]:
        _drop_upload(k)


@app.post("/api/uploads")
async def init_upload(body: Dict[str, Any]):
    """Start a chunked upload. Body: {filename, size}. Returns {upload_id, chunk_size}."""
    filename = str(body.get("filename") or "")
    size = int(body.get("size") or 0)
    max_mb = int(os.getenv("MAX_FILE_SIZE_MB", 5120))
    if size <= 0:
        raise HTTPException(status_code=400, detail="Missing file size")
    if size > max_mb * 1024 * 1024:
        raise HTTPException(status_code=413,
                            detail=f"File too large. Maximum size is {max_mb}MB. Your file: {size / (1024*1024):.1f}MB")
    _prune_uploads()
    with tempfile.NamedTemporaryFile(delete=False, dir=video_processor.temp_dir, suffix=Path(filename).suffix) as tmp:
        path = tmp.name
    upload_id = uuid.uuid4().hex[:12]
    UPLOADS[upload_id] = {"path": path, "filename": filename, "size": size,
                          "chunks": {}, "touched": time.time()}
    logger.info(f"[upload {upload_id}] started: {filename} ({size / (1024*1024):.1f}MB)")
    return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE}


@app.put("/api/uploads/{upload_id}/chunk")
async def upload_chunk(upload_id: str, offset: int, request: Request):
    """Write one chunk at the given byte offset (idempotent, so retries are safe)."""
    up = UPLOADS.get(upload_id)
    if up is None:
        raise HTTPException(status_code=404, detail="Unknown upload")
    data = await request.body()
    if offset < 0 or offset + len(data) > up["size"]:
        raise HTTPException(status_code=400, detail="Chunk out of range")

    def write():
        with open(up["path"], "r+b") as f:
            f.seek(offset)
            f.write(data)
    await asyncio.to_thread(write)
    up["chunks"][offset] = len(data)
    up["touched"] = time.time()
    return {"received": sum(up["chunks"].values())}


@app.post("/api/uploads/{upload_id}/complete", status_code=202)
async def complete_upload(
    upload_id: str,
    include_timestamps: bool = Form(default=False),
    summarize: bool = Form(default=False),
    language: str = Form(default=None),
    offset_seconds: float = Form(default=0.0, ge=0),
):
    """Verify all bytes arrived and start the transcription job."""
    up = UPLOADS.get(upload_id)
    if up is None:
        raise HTTPException(status_code=404, detail="Unknown upload")
    received = sum(up["chunks"].values())
    if received != up["size"]:
        raise HTTPException(status_code=409,
                            detail=f"Incomplete upload: {received} of {up['size']} bytes")
    UPLOADS.pop(upload_id)
    logger.info(f"[upload {upload_id}] complete")
    job_id = _start_job(up["path"], up["filename"], include_timestamps, summarize, language, offset_seconds)
    return {"job_id": job_id}


@app.delete("/api/uploads/{upload_id}")
async def cancel_upload(upload_id: str):
    _drop_upload(upload_id)
    return {"ok": True}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    """Report the status, stage, real progress (0-1) and, when done, the result of a job."""
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job (the server may have restarted)")
    return {"job_id": job_id, **job}


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """Global exception handler for unexpected errors."""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected error occurred. Please try again."}
    )


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
