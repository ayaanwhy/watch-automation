from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import UploadFile

from .job_manager import JobManager, ServiceJobError


class PreprocessingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["both", "background_removal", "upscale", "none"]
    upscaleFactor: Literal[2, 4]
    trim: bool
    rotate: Literal[0, 90, 180, 270]
    resizeToHeight: int | None = Field(default=None, gt=0)


class JobManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    productType: Literal["watch", "ring", "bracelet", "earring", "gemstone"]
    batchId: str | None = None
    config: PreprocessingConfig
    runnerOptions: "RunnerOptions"


class RunnerOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analysisLongestSide: int = Field(gt=0)
    refineForeground: bool
    maskBlur: int = Field(ge=0)
    maskOffset: int
    maskThreshold: float | None = Field(default=None, ge=0, le=1)
    maskContrast: float = Field(ge=0)
    maskAntialiasScale: int = Field(ge=1)
    edgeMode: Literal["none", "sharpen", "crisp", "soften"]
    edgeStrength: float = Field(ge=0)
    alphaSharpen: float = Field(ge=0)
    samMaxImageSize: int = Field(gt=0)
    samPointsPerSide: int = Field(gt=0)
    samPointsPerBatch: int = Field(gt=0)
    samPredIouThresh: float = Field(ge=0, le=1)
    samStabilityScoreThresh: float = Field(ge=0, le=1)
    samMaxMasks: int = Field(gt=0)
    samMultimaskOutput: bool


JobManifest.model_rebuild()


class RequestBodyLimit:
    """Reject oversized bodies while streaming them to Starlette's parser."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") != "/api/v1/jobs" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        content_length = next((v.decode("latin1") for k, v in scope.get("headers", []) if k.lower() == b"content-length"), None)
        if content_length:
            try:
                if int(content_length) > self.max_bytes:
                    await self._too_large(send)
                    return
            except ValueError:
                await self._too_large(send)
                return
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise ServiceJobError("REQUEST_TOO_LARGE", "The upload exceeds the configured request-size limit.", status_code=413)
            return message

        try:
            await self.app(scope, limited_receive, send)
        except ServiceJobError as exc:
            await self._too_large(send, detail=str(exc))

    @staticmethod
    async def _too_large(send, detail: str = "Request body exceeds the configured limit."):
        body = json.dumps({"error": {"code": "REQUEST_TOO_LARGE", "message": detail}}).encode()
        await send({"type": "http.response.start", "status": 413, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


def build_manager_from_env() -> JobManager:
    service_dir = Path(__file__).resolve().parent
    project_root = service_dir.parents[1]
    ubg_dir = _env_path("WPA_UBG_DIR", project_root / "preprocessing" / "UBG")
    return JobManager(
        data_dir=_env_path("WPA_PREPROCESSING_DATA_DIR", Path.home() / ".local" / "state" / "wpa-preprocessing" / "jobs"),
        ubg_dir=ubg_dir,
        birefnet_model_root=_env_path("WPA_BIREFNET_MODEL_ROOT", ubg_dir / "stage0" / "BiRefNet"),
        sam_checkpoint=_env_path("WPA_SAM_CHECKPOINT", ubg_dir / "models" / "sam2" / "sam2.1_hiera_tiny.pt"),
        realesrgan_model_dir=_env_path("WPA_REALESRGAN_MODEL_DIR", ubg_dir / "models"),
        python_executable=os.environ.get("WPA_PYTHON_EXECUTABLE", os.sys.executable),
        max_pending_jobs=int(os.environ.get("WPA_PREPROCESSING_MAX_PENDING_JOBS", "8")),
        max_images=int(os.environ.get("WPA_PREPROCESSING_MAX_IMAGES", "200")),
        max_file_bytes=int(os.environ.get("WPA_PREPROCESSING_MAX_FILE_BYTES", str(100 * 1024 * 1024))),
        retention_seconds=int(os.environ.get("WPA_PREPROCESSING_RETENTION_SECONDS", str(24 * 60 * 60))),
    )


def create_app(manager: JobManager | None = None, *, api_token: str | None = None, max_request_bytes: int | None = None) -> FastAPI:
    active_manager = manager or build_manager_from_env()
    token = api_token if api_token is not None else os.environ.get("WPA_PREPROCESSING_API_TOKEN", "")
    request_limit = max_request_bytes or int(os.environ.get("WPA_PREPROCESSING_MAX_REQUEST_BYTES", str(5 * 1024 * 1024 * 1024)))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        active_manager.close()

    app = FastAPI(title="WPA Preprocessing Service", version="1.0.0", lifespan=lifespan)
    app.state.job_manager = active_manager
    app.add_middleware(RequestBodyLimit, max_bytes=request_limit)

    async def authenticate(authorization: str | None = Header(default=None)) -> None:
        if not token:
            raise HTTPException(status_code=503, detail={"code": "AUTH_NOT_CONFIGURED", "message": "The service API token is not configured."})
        supplied = authorization.removeprefix("Bearer ") if authorization and authorization.startswith("Bearer ") else ""
        if not supplied or not secrets.compare_digest(supplied, token):
            raise HTTPException(status_code=401, detail={"code": "UNAUTHORIZED", "message": "A valid bearer token is required."}, headers={"WWW-Authenticate": "Bearer"})

    @app.exception_handler(ServiceJobError)
    async def service_job_error(_request: Request, exc: ServiceJobError):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": str(exc)}})

    @app.get("/health")
    async def health():
        with active_manager._lock:
            states = [job.state for job in active_manager._jobs.values()]
        return {"status": "ok", "apiVersion": "v1", "worker": {"active": states.count("processing"), "queued": states.count("queued")}}

    @app.post("/api/v1/jobs", status_code=202)
    async def submit_job(request: Request, _auth: None = Depends(authenticate)):
        try:
            form = await request.form(max_files=active_manager.max_images, max_fields=2)
            manifest_raw = form.get("manifest")
            if not isinstance(manifest_raw, str):
                raise ServiceJobError("MANIFEST_REQUIRED", "A JSON manifest form field is required.")
            try:
                manifest = JobManifest.model_validate_json(manifest_raw)
            except (ValidationError, ValueError) as exc:
                raise ServiceJobError("INVALID_CONFIGURATION", "The request manifest does not match the supported Sandbox preprocessing configuration.") from exc
            file_fields = form.getlist("files")
            uploads = []
            for field in file_fields:
                if not isinstance(field, UploadFile):
                    raise ServiceJobError("INVALID_UPLOAD", "Each files field must contain an uploaded image.")
                await field.seek(0)
                uploads.append((field.filename or "", field.file))
            job = await asyncio.to_thread(active_manager.admit, manifest.model_dump(mode="json"), uploads)
            return {"jobId": job.id, "status": job.state, "statusUrl": f"/api/v1/jobs/{job.id}", "resultsUrl": f"/api/v1/jobs/{job.id}/results"}
        except ServiceJobError:
            raise
        except Exception as exc:
            # Do not expose temporary upload paths or framework internals.
            raise ServiceJobError("UPLOAD_FAILED", "The upload could not be accepted. Verify the image files and request format.", status_code=400) from exc
        finally:
            if "form" in locals():
                await form.close()

    @app.get("/api/v1/jobs/{job_id}")
    async def get_job(job_id: str, _auth: None = Depends(authenticate)):
        job = active_manager.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": "No job exists with this identifier."})
        return job.public()

    @app.post("/api/v1/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, _auth: None = Depends(authenticate)):
        job = active_manager.cancel(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": "No job exists with this identifier."})
        return {"jobId": job.id, "status": job.state, "cancelRequested": job.cancel_requested}

    @app.get("/api/v1/jobs/{job_id}/results")
    async def get_results(job_id: str, _auth: None = Depends(authenticate)):
        job = active_manager.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": "No job exists with this identifier."})
        return active_manager.results_manifest(job)

    @app.get("/api/v1/jobs/{job_id}/results/{artifact_id}")
    async def get_artifact(job_id: str, artifact_id: str, _auth: None = Depends(authenticate)):
        if not re.fullmatch(r"[a-f0-9]{32}", artifact_id):
            raise HTTPException(status_code=404, detail={"code": "ARTIFACT_NOT_FOUND", "message": "No output artifact exists with this identifier."})
        job = active_manager.get(job_id)
        found = active_manager.artifact_path(job, artifact_id) if job else None
        if found is None:
            raise HTTPException(status_code=404, detail={"code": "ARTIFACT_NOT_FOUND", "message": "No output artifact exists with this identifier."})
        path, meta = found
        return FileResponse(
            path,
            media_type="image/png",
            filename=meta["outputName"],
            background=BackgroundTask(active_manager.mark_artifact_retrieved, job, artifact_id),
        )

    return app


app = create_app()
