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
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.datastructures import UploadFile

from .job_manager import JobManager, ServiceJobError
from .png_compressor import SharpPngCompressor, default_compressor
from .postprocessing_jobs import API_PREFIX as POSTPROCESSING_PREFIX, PostprocessingJobManager
from .source_fetch import SafeFetcher, UrlPolicy, parse_allowed_hosts


class PreprocessingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["both", "background_removal", "upscale", "none"]
    upscaleFactor: Literal[2, 4]
    trim: bool
    rotate: Literal[0, 90, 180, 270]
    resizeToHeight: int | None = Field(default=None, gt=0)


class JobManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Metadata for downstream editing, not an eligibility rule: any product
    # type (Necklace, a new category, or none at all) is preprocessed. It is
    # kept verbatim and echoed back; it only selects a UBG plugin when it
    # names one (see job_manager.ubg_object_type).
    productType: str | None = Field(default=None, min_length=1, max_length=64)
    batchId: str | None = None

    @field_validator("productType")
    @classmethod
    def _product_type_is_printable(cls, value: str | None) -> str | None:
        if value is not None and any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("productType must not contain control characters")
        return value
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


# Submission endpoints whose request bodies are size-limited while streaming.
LIMITED_UPLOAD_PATHS = {"/api/v1/jobs", "/api/v1/postprocessing/jobs"}


class RequestBodyLimit:
    """Reject oversized bodies while streaming them to Starlette's parser."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") not in LIMITED_UPLOAD_PATHS or scope.get("method") != "POST":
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


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def build_postprocessing_manager_from_env() -> PostprocessingJobManager:
    """Post-processing has its own data directory, CPU worker pool, queue bound
    and bearer token (WPA_POSTPROCESSING_API_TOKEN); it shares only the HTTP
    host with preprocessing."""
    max_file_bytes = int(os.environ.get("WPA_POSTPROCESSING_MAX_FILE_BYTES", str(100 * 1024 * 1024)))
    policy = UrlPolicy(
        allowed_hosts=parse_allowed_hosts(os.environ.get("WPA_POSTPROCESSING_ALLOWED_HOSTS")),
        allow_http=_env_flag("WPA_POSTPROCESSING_ALLOW_HTTP"),
    )
    fetcher = SafeFetcher(
        policy,
        max_bytes=max_file_bytes,
        timeout=float(os.environ.get("WPA_POSTPROCESSING_FETCH_TIMEOUT_SECONDS", "30")),
        allow_private=_env_flag("WPA_POSTPROCESSING_ALLOW_PRIVATE_NETWORKS"),
    )
    return PostprocessingJobManager(
        data_dir=_env_path("WPA_POSTPROCESSING_DATA_DIR", Path.home() / ".local" / "state" / "wpa-postprocessing" / "jobs"),
        url_policy=policy,
        fetcher=fetcher.fetch,
        workers=int(os.environ.get("WPA_POSTPROCESSING_WORKERS", "4")),
        max_pending_jobs=int(os.environ.get("WPA_POSTPROCESSING_MAX_PENDING_JOBS", "32")),
        max_images=int(os.environ.get("WPA_POSTPROCESSING_MAX_IMAGES", "200")),
        max_file_bytes=max_file_bytes,
        retention_seconds=int(os.environ.get("WPA_POSTPROCESSING_RETENTION_SECONDS", str(24 * 60 * 60))),
    )


def create_app(
    manager: JobManager | None = None,
    *,
    api_token: str | None = None,
    max_request_bytes: int | None = None,
    postprocessing_manager: PostprocessingJobManager | None = None,
    postprocessing_api_token: str | None = None,
    png_compressor: SharpPngCompressor | None = None,
) -> FastAPI:
    active_manager = manager or build_manager_from_env()
    post_manager = postprocessing_manager or build_postprocessing_manager_from_env()
    token = api_token if api_token is not None else os.environ.get("WPA_PREPROCESSING_API_TOKEN", "")
    # Separate credential so either API can rotate independently. There is no
    # fallback to the preprocessing token: each token opens only its own routes.
    post_token = postprocessing_api_token if postprocessing_api_token is not None else os.environ.get("WPA_POSTPROCESSING_API_TOKEN", "")
    compressor = png_compressor or default_compressor()
    request_limit = max_request_bytes or int(os.environ.get("WPA_PREPROCESSING_MAX_REQUEST_BYTES", str(5 * 1024 * 1024 * 1024)))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        active_manager.close()
        post_manager.close()

    app = FastAPI(title="WPA Preprocessing Service", version="1.0.0", lifespan=lifespan)
    app.state.job_manager = active_manager
    app.state.postprocessing_manager = post_manager
    app.add_middleware(RequestBodyLimit, max_bytes=request_limit)

    def _check_bearer(authorization: str | None, expected: str, not_configured: str) -> None:
        if not expected:
            raise HTTPException(status_code=503, detail={"code": "AUTH_NOT_CONFIGURED", "message": not_configured})
        supplied = authorization.removeprefix("Bearer ") if authorization and authorization.startswith("Bearer ") else ""
        if not supplied or not secrets.compare_digest(supplied, expected):
            raise HTTPException(status_code=401, detail={"code": "UNAUTHORIZED", "message": "A valid bearer token is required."}, headers={"WWW-Authenticate": "Bearer"})

    async def authenticate(authorization: str | None = Header(default=None)) -> None:
        _check_bearer(authorization, token, "The service API token is not configured.")

    async def authenticate_postprocessing(authorization: str | None = Header(default=None)) -> None:
        _check_bearer(authorization, post_token, "The post-processing API token (WPA_POSTPROCESSING_API_TOKEN) is not configured.")

    @app.exception_handler(ServiceJobError)
    async def service_job_error(_request: Request, exc: ServiceJobError):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": str(exc)}})

    @app.get("/health")
    async def health():
        with active_manager._lock:
            states = [job.state for job in active_manager._jobs.values()]
        return {
            "status": "ok",
            "apiVersion": "v1",
            "worker": {"active": states.count("processing"), "queued": states.count("queued")},
            # Availability only: /health is unauthenticated, so library versions
            # and diagnostics are not exposed here (see README to check them).
            "postprocessing": {**post_manager.stats(), "pngCompressorAvailable": bool((await asyncio.to_thread(compressor.probe)).get("available"))},
        }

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


    # ---- post-processing (CPU queue, independent of the GPU queue above) ----

    def _post_job_or_404(job_id: str):
        job = post_manager.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"code": "JOB_NOT_FOUND", "message": "No job exists with this identifier."})
        return job

    @app.post("/api/v1/postprocessing/jobs", status_code=202)
    async def submit_postprocessing_job(request: Request, _auth: None = Depends(authenticate_postprocessing)):
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        form = None
        try:
            if content_type == "application/json":
                try:
                    body = json.loads(await request.body())
                except (ValueError, UnicodeDecodeError) as exc:
                    raise ServiceJobError("INVALID_REQUEST", "The request body is not valid JSON.") from exc
                job, created = await asyncio.to_thread(post_manager.submit, body)
            elif content_type == "multipart/form-data":
                # Documented fallback: `manifest` field (same JSON minus url)
                # plus repeated `files`, exactly like preprocessing.
                form = await request.form(max_files=post_manager.max_images, max_fields=2)
                manifest_raw = form.get("manifest")
                if not isinstance(manifest_raw, str):
                    raise ServiceJobError("MANIFEST_REQUIRED", "A JSON manifest form field is required.")
                try:
                    body = json.loads(manifest_raw)
                except ValueError as exc:
                    raise ServiceJobError("INVALID_REQUEST", "The manifest field is not valid JSON.") from exc
                uploads = []
                for field in form.getlist("files"):
                    if not isinstance(field, UploadFile):
                        raise ServiceJobError("INVALID_UPLOAD", "Each files field must contain an uploaded image.")
                    await field.seek(0)
                    uploads.append((field.filename or "", field.file))
                job, created = await asyncio.to_thread(post_manager.submit, body, uploads)
            else:
                raise ServiceJobError("UNSUPPORTED_MEDIA_TYPE", "Submit application/json, or multipart/form-data with a manifest and files.", status_code=415)
        except ServiceJobError:
            raise
        except Exception as exc:
            raise ServiceJobError("UPLOAD_FAILED", "The request could not be accepted. Verify the request format.", status_code=400) from exc
        finally:
            if form is not None:
                await form.close()
        payload = {
            "jobId": job.id,
            # A new job is admitted as queued (workers may already have picked
            # it up by now); an idempotent replay reports its current state.
            "status": "queued" if created else job.state,
            "statusUrl": f"{POSTPROCESSING_PREFIX}/{job.id}",
            "resultsUrl": f"{POSTPROCESSING_PREFIX}/{job.id}/results",
        }
        # An existing clientJobKey returns the original job with 200.
        return payload if created else JSONResponse(status_code=200, content=payload)

    @app.get("/api/v1/postprocessing/jobs/{job_id}")
    async def get_postprocessing_job(job_id: str, _auth: None = Depends(authenticate_postprocessing)):
        return _post_job_or_404(job_id).public()

    @app.post("/api/v1/postprocessing/jobs/{job_id}/cancel")
    async def cancel_postprocessing_job(job_id: str, _auth: None = Depends(authenticate_postprocessing)):
        _post_job_or_404(job_id)
        job = post_manager.cancel(job_id)
        return {"jobId": job.id, "status": job.state, "cancelRequested": job.cancel_requested}

    @app.get("/api/v1/postprocessing/jobs/{job_id}/results")
    async def get_postprocessing_results(job_id: str, _auth: None = Depends(authenticate_postprocessing)):
        return post_manager.results_manifest(_post_job_or_404(job_id))

    @app.get("/api/v1/postprocessing/jobs/{job_id}/results/{artifact_id}")
    async def get_postprocessing_artifact(job_id: str, artifact_id: str, _auth: None = Depends(authenticate_postprocessing)):
        not_found = HTTPException(status_code=404, detail={"code": "ARTIFACT_NOT_FOUND", "message": "No output artifact exists with this identifier."})
        if not re.fullmatch(r"[a-f0-9]{32}", artifact_id):
            raise not_found
        job = post_manager.get(job_id)
        found = post_manager.artifact_path(job, artifact_id) if job else None
        if found is None:
            raise not_found
        path, meta = found
        return FileResponse(
            path,
            media_type=meta["contentType"],
            filename=meta["outputName"],
            background=BackgroundTask(post_manager.mark_artifact_retrieved, job, artifact_id),
        )

    return app


app = create_app()
