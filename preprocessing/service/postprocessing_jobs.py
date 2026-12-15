"""Post-processing job manager: its own CPU worker pool, independent of the
preprocessing GPU queue.

Shape and conventions follow preprocessing/service/job_manager.py (UUID
workspaces, durable job.json, restart recovery, retention on admission,
results only once terminal). Three deliberate differences, from the handover's
must-haves:

1. Its own ThreadPoolExecutor of N workers (WPA_POSTPROCESSING_WORKERS). Each
   *image* is one task, so several images run in parallel and a
   post-processing job never waits behind a preprocessing (GPU) job.
2. One bad image fails only that image: fetch/decode/param/processing errors
   are recorded per image and the rest of the job continues.
3. clientJobKey idempotency: a repeated submit of the same request returns
   the existing job (200); the same key with a different request is a 409.

Pillow and NumPy release the GIL in their C code, and `compress` runs sharp in
a child process, so threads give real parallelism without a process pool.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable

from PIL import Image

from .job_manager import ServiceJobError
from .postprocessing_ops import (
    OPERATIONS,
    ImageFailure,
    ParamsError,
    run_operation,
    validate_image_params,
    validate_job_params,
)
from .source_fetch import InvalidSourceUrl, SourceFetchError, SourceHostNotAllowed, UrlPolicy

ACCEPTED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
TERMINAL_JOB_STATES = {"completed", "partially_failed", "failed", "cancelled"}
ACTIVE_IMAGE_STATES = {"queued", "processing"}
STAGES = ("fetch", "process", "save")
TOP_LEVEL_KEYS = {"operation", "batchId", "clientJobKey", "params", "images"}
API_PREFIX = "/api/v1/postprocessing/jobs"

Fetcher = Callable[[str], bytes]


@dataclass
class PostprocessingJob:
    id: str
    workspace: Path
    manifest: dict[str, Any]
    state: str = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    cancel_requested: bool = False
    current_image: str | None = None
    current_stage: str | None = None
    images: dict[str, dict[str, Any]] = field(default_factory=dict)
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    error: dict[str, str] | None = None
    futures: dict[str, Future[None]] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def total(self) -> int:
        return len(self.images)

    def counts(self) -> dict[str, int]:
        values = [x["status"] for x in self.images.values()]
        return {s: values.count(s) for s in ("queued", "processing", "completed", "failed", "skipped", "cancelled")}

    def public(self) -> dict[str, Any]:
        with self.lock:
            counts = self.counts()
            return {
                "jobId": self.id,
                "status": self.state,
                "operation": self.manifest["operation"],
                "batchId": self.manifest.get("batchId"),
                "clientJobKey": self.manifest.get("clientJobKey"),
                "createdAt": self.created_at,
                "startedAt": self.started_at,
                "finishedAt": self.finished_at,
                "cancelRequested": self.cancel_requested,
                "progress": {
                    "total": self.total,
                    "completed": counts["completed"],
                    "failed": counts["failed"],
                    "skipped": counts["skipped"],
                    "terminal": counts["completed"] + counts["failed"] + counts["skipped"] + counts["cancelled"],
                    "currentImage": self.current_image,
                    "currentStage": self.current_stage,
                },
                "images": [_public_image(value) for value in self.images.values()],
                "error": self.error,
            }


def _public_image(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in ("inputName", "status", "stage", "stages", "error", "outputName")}


def safe_input_name(name: Any) -> str:
    """Same rules as preprocessing input names."""
    if not isinstance(name, str) or not name or len(name) > 240 or name.startswith(".") or Path(name).name != name or "/" in name or "\\" in name:
        raise ServiceJobError("INVALID_FILENAME", "Each inputName must be a plain file name of at most 240 characters.")
    if any(ord(char) < 32 for char in name):
        raise ServiceJobError("INVALID_FILENAME", "An inputName contains control characters.")
    if Path(name).suffix.lower() not in ACCEPTED_EXTENSIONS:
        raise ServiceJobError("UNSUPPORTED_IMAGE", "Only PNG, JPEG and WebP inputs are accepted.")
    return name


def _digest_uploads(uploads: list[tuple[str, BinaryIO]]) -> dict[str, str]:
    """SHA-256 of each uploaded file's content, keyed by name. Streams are
    rewound so they can still be stored."""
    digests: dict[str, str] = {}
    for name, stream in uploads:
        digest = hashlib.sha256()
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        stream.seek(0)
        digests[name] = digest.hexdigest()
    return digests


def request_fingerprint(manifest: dict[str, Any], upload_digests: dict[str, str] | None) -> str:
    """Identity of a submission for clientJobKey replays: operation, batchId,
    normalised job params, every image entry (name, URL, per-image params, in
    order), the input mode and, for multipart, each file's content hash.
    Defaults are filled in first, so `{}` and `{"pngEffort": 4}` are the same
    request."""
    canonical = {
        "operation": manifest["operation"],
        "batchId": manifest["batchId"],
        "params": manifest["params"],
        "source": manifest["source"],
        "images": [
            {"inputName": item["inputName"], "url": item.get("url"), "params": item.get("params"),
             "sha256": (upload_digests or {}).get(item["inputName"])}
            for item in manifest["images"]
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _safe_label(value: Any, field_name: str, max_length: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > max_length or any(ord(c) < 32 for c in value):
        raise ServiceJobError("INVALID_REQUEST", f"'{field_name}' must be a non-empty string of at most {max_length} characters without control characters.")
    return value


class PostprocessingJobManager:
    def __init__(
        self,
        *,
        data_dir: Path,
        url_policy: UrlPolicy,
        fetcher: Fetcher | None,
        workers: int = 4,
        max_pending_jobs: int = 32,
        max_images: int = 200,
        max_file_bytes: int = 100 * 1024 * 1024,
        max_image_pixels: int = 100_000_000,
        retention_seconds: int = 24 * 60 * 60,
        operation_runner: Callable[..., Any] = run_operation,
    ):
        if workers < 1:
            raise ValueError("Post-processing needs at least one worker.")
        self.data_dir = data_dir.expanduser().resolve()
        self.url_policy = url_policy
        self.fetcher = fetcher
        self.workers = workers
        self.max_pending_jobs = max_pending_jobs
        self.max_images = max_images
        self.max_file_bytes = max_file_bytes
        self.max_image_pixels = max_image_pixels
        self.retention_seconds = retention_seconds
        self.operation_runner = operation_runner
        self._jobs: dict[str, PostprocessingJob] = {}
        self._keys: dict[str, str] = {}
        self._lock = threading.RLock()
        # Independent of JobManager's single GPU worker: CPU-only, per-image.
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="postprocess-cpu")
        self._load_persisted_jobs()

    # ---- lifecycle --------------------------------------------------------------

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def stats(self) -> dict[str, int]:
        with self._lock:
            jobs = list(self._jobs.values())
        active = queued = processing = 0
        for job in jobs:
            with job.lock:
                if job.state in ("queued", "processing"):
                    active += 1
                counts = job.counts()
                queued += counts["queued"]
                processing += counts["processing"]
        return {"workers": self.workers, "activeJobs": active, "queuedImages": queued, "processingImages": processing}

    def get(self, job_id: str) -> PostprocessingJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    # ---- submission -------------------------------------------------------------

    def _validate_request(self, body: Any, *, upload_mode: bool) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ServiceJobError("INVALID_REQUEST", "The request body must be a JSON object.")
        unknown = sorted(set(body) - TOP_LEVEL_KEYS)
        if unknown:
            raise ServiceJobError("INVALID_REQUEST", f"Unsupported request field(s): {', '.join(unknown)}.")
        operation = body.get("operation")
        if not isinstance(operation, str):
            raise ServiceJobError("INVALID_REQUEST", "'operation' is required.")
        if operation not in OPERATIONS:
            raise ServiceJobError("UNSUPPORTED_OPERATION", f"Unsupported operation '{operation}'. Supported: {', '.join(OPERATIONS)}.")
        if "params" not in body:
            raise ServiceJobError("INVALID_PARAMS", "'params' is required ({} when there are none).")
        try:
            params = validate_job_params(operation, body["params"])
        except ParamsError as exc:
            raise ServiceJobError("INVALID_PARAMS", str(exc)) from exc
        batch_id = _safe_label(body.get("batchId"), "batchId", 200)
        client_job_key = _safe_label(body.get("clientJobKey"), "clientJobKey", 200)

        images = body.get("images")
        if not isinstance(images, list):
            raise ServiceJobError("INVALID_REQUEST", "'images' must be an array.")
        if not images:
            raise ServiceJobError("EMPTY_BATCH", "At least one image is required.")
        if len(images) > self.max_images:
            raise ServiceJobError("IMAGE_LIMIT_EXCEEDED", f"A job may contain at most {self.max_images} images.", status_code=413)
        allowed_keys = {"inputName", "params"} if upload_mode else {"inputName", "url", "params"}
        normalized: list[dict[str, Any]] = []
        for entry in images:
            if not isinstance(entry, dict):
                raise ServiceJobError("INVALID_REQUEST", "Each images[] entry must be an object.")
            extra = sorted(set(entry) - allowed_keys)
            if extra:
                hint = " (multipart submissions send files, not URLs)" if upload_mode and "url" in extra else ""
                raise ServiceJobError("INVALID_REQUEST", f"Unsupported images[] field(s): {', '.join(extra)}{hint}.")
            name = safe_input_name(entry.get("inputName"))
            item: dict[str, Any] = {"inputName": name, "params": entry.get("params")}
            if not upload_mode:
                url = entry.get("url")
                try:
                    self.url_policy.check(url)
                except SourceHostNotAllowed as exc:
                    raise ServiceJobError("SOURCE_HOST_NOT_ALLOWED", f"{name}: {exc}") from exc
                except InvalidSourceUrl as exc:
                    raise ServiceJobError("INVALID_REQUEST", f"{name}: {exc}") from exc
                item["url"] = url
            normalized.append(item)
        names = [item["inputName"] for item in normalized]
        if len({n.casefold() for n in names}) != len(names):
            raise ServiceJobError("DUPLICATE_FILENAME", "inputName values must be unique, including case.")
        stems = [Path(n).stem.casefold() for n in names]
        if len(set(stems)) != len(stems):
            raise ServiceJobError("DUPLICATE_OUTPUT_NAME", "inputName values must not produce the same output name.")
        return {
            "operation": operation,
            "batchId": batch_id,
            "clientJobKey": client_job_key,
            "params": params,
            "images": normalized,
            "source": "upload" if upload_mode else "url",
        }

    def submit(self, body: Any, uploads: list[tuple[str, BinaryIO]] | None = None) -> tuple[PostprocessingJob, bool]:
        """Validate and admit a job. Returns (job, created). created is False
        when clientJobKey matched an existing job (HTTP 200, no new job)."""
        upload_mode = uploads is not None
        manifest = self._validate_request(body, upload_mode=upload_mode)
        if upload_mode:
            uploaded = [name for name, _ in uploads]
            if sorted(uploaded) != sorted(item["inputName"] for item in manifest["images"]):
                raise ServiceJobError("INVALID_REQUEST", "Uploaded file names must match the manifest's images[].inputName values exactly, one file each.")
        elif self.fetcher is None:
            raise ServiceJobError("URL_INPUT_UNAVAILABLE", "URL input is not configured on this service; use the multipart form.", status_code=503)
        if manifest["clientJobKey"] is not None:
            manifest["requestFingerprint"] = request_fingerprint(manifest, _digest_uploads(uploads) if upload_mode else None)

        with self._lock:
            key = manifest["clientJobKey"]
            if key is not None:
                existing = self._jobs.get(self._keys.get(key, ""))
                if existing is not None:
                    if existing.manifest.get("requestFingerprint") != manifest["requestFingerprint"]:
                        raise ServiceJobError(
                            "CLIENT_JOB_KEY_CONFLICT",
                            f"clientJobKey was already used for a different request (job {existing.id}). Send a new key for a new request.",
                            status_code=409,
                        )
                    return existing, False
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._cleanup_expired_locked()
            active = sum(job.state in ("queued", "processing") for job in self._jobs.values())
            if active >= self.max_pending_jobs:
                raise ServiceJobError("QUEUE_FULL", "The post-processing queue is full. Retry after a job finishes.", status_code=429)

            job_id = str(uuid.uuid4())
            workspace = (self.data_dir / job_id).resolve()
            if workspace.parent != self.data_dir:
                raise ServiceJobError("WORKSPACE_ERROR", "Could not create an isolated job workspace.", status_code=500)
            (workspace / "input").mkdir(parents=True, exist_ok=False)
            (workspace / "output").mkdir()
            images = {
                item["inputName"]: {"inputName": item["inputName"], "status": "queued", "stage": None, "stages": {}, "error": None, "outputName": None}
                for item in manifest["images"]
            }
            job = PostprocessingJob(job_id, workspace, manifest, images=images)
            if upload_mode:
                try:
                    self._store_uploads(job, uploads)
                except Exception:
                    shutil.rmtree(workspace, ignore_errors=True)
                    raise
            self._jobs[job_id] = job
            if key is not None:
                self._keys[key] = job_id
            self._save(job)
            with job.lock:
                for name in job.images:
                    job.futures[name] = self._executor.submit(self._process_image, job, name)
            return job, True

    def _store_uploads(self, job: PostprocessingJob, uploads: list[tuple[str, BinaryIO]]) -> None:
        input_dir = (job.workspace / "input").resolve()
        for name, stream in uploads:
            destination = (input_dir / name).resolve()
            if destination.parent != input_dir:
                raise ServiceJobError("UNSAFE_PATH", "The upload name was rejected.")
            size = 0
            too_large = False
            with destination.open("wb") as output_file:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_file_bytes:
                        too_large = True
                        break
                    output_file.write(chunk)
            if too_large:
                # Per-image failure, recorded when the worker reaches it.
                destination.unlink(missing_ok=True)
                job.images[name]["_uploadTooLarge"] = True

    # ---- per-image processing ------------------------------------------------------

    def _set_stage(self, job: PostprocessingJob, name: str, stage: str) -> None:
        with job.lock:
            image = job.images[name]
            previous = image.get("stage")
            if previous and image["stages"].get(previous) == "running":
                image["stages"][previous] = "completed"
            image["stage"] = stage
            image["stages"][stage] = "running"
            job.current_image = name
            job.current_stage = stage
            self._save(job)

    def _fail_image(self, job: PostprocessingJob, name: str, code: str, message: str) -> None:
        with job.lock:
            image = job.images[name]
            stage = image.get("stage")
            if stage:
                image["stages"][stage] = "failed"
            image.update(status="failed", error=self._safe_error(f"{code}: {message}", job.workspace))

    def _process_image(self, job: PostprocessingJob, name: str) -> None:
        try:
            with job.lock:
                image = job.images[name]
                if image["status"] != "queued":
                    return
                if job.cancel_requested:
                    image.update(status="cancelled", stage=None)
                    return
                image["status"] = "processing"
                if job.state == "queued":
                    job.state = "processing"
                    job.started_at = time.time()
                entry = next(item for item in job.manifest["images"] if item["inputName"] == name)
            try:
                # Per-image params are validated per image: a bad entry fails
                # only that image (handover: INVALID_PARAMS, that image only).
                self._set_stage(job, name, "fetch")
                try:
                    image_params = validate_image_params(job.manifest["operation"], entry.get("params"))
                except ParamsError as exc:
                    raise ImageFailure("INVALID_PARAMS", str(exc)) from exc
                source = self._fetch_source(job, name, entry)

                self._set_stage(job, name, "process")
                result = self.operation_runner(
                    job.manifest["operation"], source, job.manifest["params"], image_params, max_pixels=self.max_image_pixels,
                )

                self._set_stage(job, name, "save")
                output_name = f"{Path(name).stem}{result.extension}"
                self._write_output(job, output_name, result.data)
                artifact_id = uuid.uuid4().hex
                with job.lock:
                    job.outputs[artifact_id] = {
                        "inputName": name,
                        "outputName": output_name,
                        "diskName": output_name,
                        "contentType": result.content_type,
                        "metrics": result.metrics,
                        "retrieved": "false",
                    }
                    image["stages"]["save"] = "completed"
                    # Skipped images still return their original, unchanged.
                    image.update(
                        status="skipped" if result.skipped else "completed",
                        error=result.skipped or None,
                        outputName=output_name,
                    )
            except ImageFailure as exc:
                self._fail_image(job, name, exc.code, str(exc))
            except SourceFetchError as exc:
                self._fail_image(job, name, exc.code, str(exc))
            except Exception as exc:  # defensive boundary: never leak tracebacks
                self._fail_image(job, name, "PROCESSING_FAILED", str(exc) or exc.__class__.__name__)
        finally:
            self._finalize_if_done(job)

    def _fetch_source(self, job: PostprocessingJob, name: str, entry: dict[str, Any]) -> bytes:
        input_path = job.workspace / "input" / name
        if job.manifest["source"] == "upload":
            if job.images[name].get("_uploadTooLarge"):
                raise ImageFailure("FILE_LIMIT_EXCEEDED", f"The uploaded file exceeds the {self.max_file_bytes}-byte limit.")
            data = input_path.read_bytes()
            if not data:
                raise ImageFailure("INVALID_IMAGE", "The uploaded file is empty.")
            return data
        assert self.fetcher is not None
        data = self.fetcher(entry["url"])
        if len(data) > self.max_file_bytes:
            raise ImageFailure("FILE_LIMIT_EXCEEDED", f"The source exceeds the {self.max_file_bytes}-byte limit.")
        if not data:
            raise ImageFailure("SOURCE_FETCH_FAILED", "The source returned an empty body.")
        # Kept in the job workspace (same retention as outputs) for diagnosis.
        input_path.write_bytes(data)
        return data

    def _write_output(self, job: PostprocessingJob, output_name: str, data: bytes) -> None:
        output_dir = (job.workspace / "output").resolve()
        destination = (output_dir / output_name).resolve()
        if destination.parent != output_dir:
            raise ImageFailure("UNSAFE_PATH", "The output name was rejected.")
        temporary = output_dir / f".{secrets.token_hex(8)}.tmp"
        temporary.write_bytes(data)
        try:
            with Image.open(temporary) as written:
                written.verify()
        except Exception as exc:
            temporary.unlink(missing_ok=True)
            raise ImageFailure("OUTPUT_INVALID", "The generated output is not a valid image.") from exc
        os.replace(temporary, destination)

    def _finalize_if_done(self, job: PostprocessingJob) -> None:
        with job.lock:
            if job.state in TERMINAL_JOB_STATES:
                self._save(job)
                return
            if any(x["status"] in ACTIVE_IMAGE_STATES for x in job.images.values()):
                self._save(job)
                return
            counts = job.counts()
            if job.cancel_requested:
                job.state = "cancelled"
            elif counts["failed"] == 0:
                job.state = "completed"
            elif counts["completed"] + counts["skipped"] > 0:
                job.state = "partially_failed"
            else:
                job.state = "failed"
            job.current_image = None
            job.current_stage = None
            job.finished_at = time.time()
            self._save(job)

    # ---- cancel / results ----------------------------------------------------------

    def cancel(self, job_id: str) -> PostprocessingJob | None:
        job = self.get(job_id)
        if job is None:
            return None
        with job.lock:
            if job.state in TERMINAL_JOB_STATES:
                return job
            job.cancel_requested = True
            # Queued images are cancelled now; images already being processed
            # finish their current (short) step and keep their real outcome.
            for name, future in job.futures.items():
                if job.images[name]["status"] == "queued" and future.cancel():
                    job.images[name].update(status="cancelled", stage=None)
        self._finalize_if_done(job)
        return job

    def results_manifest(self, job: PostprocessingJob) -> dict[str, Any]:
        with job.lock:
            if job.state not in TERMINAL_JOB_STATES:
                raise ServiceJobError("JOB_NOT_FINISHED", "Results are not available until the job is terminal.", status_code=409)
            outputs = []
            for artifact_id, item in job.outputs.items():
                output = {
                    "artifactId": artifact_id,
                    "inputName": item["inputName"],
                    "outputName": item["outputName"],
                    "contentType": item["contentType"],
                    "downloadUrl": f"{API_PREFIX}/{job.id}/results/{artifact_id}",
                }
                if item.get("metrics"):
                    output["metrics"] = item["metrics"]
                outputs.append(output)
            return {
                "jobId": job.id,
                "status": job.state,
                "operation": job.manifest["operation"],
                "batchId": job.manifest.get("batchId"),
                "images": [_public_image(value) for value in job.images.values()],
                "outputs": outputs,
            }

    def artifact_path(self, job: PostprocessingJob, artifact_id: str) -> tuple[Path, dict[str, Any]] | None:
        with job.lock:
            artifact = job.outputs.get(artifact_id)
            if artifact is None:
                return None
            output_dir = (job.workspace / "output").resolve()
            path = (output_dir / artifact["diskName"]).resolve()
            if path.parent != output_dir or not path.is_file():
                return None
            return path, artifact

    def mark_artifact_retrieved(self, job: PostprocessingJob, artifact_id: str) -> None:
        with job.lock:
            artifact = job.outputs.get(artifact_id)
            if artifact is not None:
                artifact["retrieved"] = "true"
                self._save(job)

    # ---- persistence / retention -----------------------------------------------------

    @staticmethod
    def _safe_error(message: str, workspace: Path) -> str:
        text = str(message).replace(str(workspace), "<job workspace>")
        text = re.sub(r"(?:[A-Za-z]:\\|/)(?:[^\s:'\"]+[/\\])+[^\s:'\"]*", "<server path>", text)
        return text[:2000]

    def _save(self, job: PostprocessingJob) -> None:
        try:
            with job.lock:
                state = job.public()
                data = {
                    **state,
                    "manifest": job.manifest,
                    "imageRecords": list(job.images.values()),
                    "outputs": [{"artifactId": k, **v} for k, v in job.outputs.items()],
                }
            job.workspace.mkdir(parents=True, exist_ok=True)
            temp = job.workspace / f".job-{secrets.token_hex(8)}.tmp"
            temp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(temp, job.workspace / "job.json")
        except OSError:
            pass

    def _load_persisted_jobs(self) -> None:
        if not self.data_dir.exists():
            return
        for meta_path in self.data_dir.glob("*/job.json"):
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                workspace = meta_path.parent.resolve()
                if workspace.parent != self.data_dir:
                    continue
                job = PostprocessingJob(
                    id=data["jobId"], workspace=workspace, manifest=data["manifest"],
                    state=data["status"], created_at=data["createdAt"],
                    started_at=data.get("startedAt"), finished_at=data.get("finishedAt"),
                    cancel_requested=data.get("cancelRequested", False),
                    images={x["inputName"]: x for x in data.get("imageRecords", data.get("images", []))},
                    outputs={x["artifactId"]: {k: v for k, v in x.items() if k != "artifactId"} for x in data.get("outputs", [])},
                    error=data.get("error"),
                )
                if job.state not in TERMINAL_JOB_STATES:
                    job.error = {"code": "SERVICE_RESTARTED", "message": "The service restarted before this job finished."}
                    for image in job.images.values():
                        if image["status"] in ACTIVE_IMAGE_STATES:
                            image.update(status="failed", error=f"SERVICE_RESTARTED: {job.error['message']}")
                    counts = job.counts()
                    job.state = "cancelled" if job.cancel_requested else "partially_failed" if counts["completed"] + counts["skipped"] else "failed"
                    job.finished_at = time.time()
                    self._save(job)
                self._jobs[job.id] = job
                key = job.manifest.get("clientJobKey")
                if key:
                    self._keys[key] = job.id
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _cleanup_expired_locked(self) -> None:
        cutoff = time.time() - self.retention_seconds
        for job_id, job in list(self._jobs.items()):
            if job.state not in TERMINAL_JOB_STATES or (job.finished_at or job.created_at) > cutoff:
                continue
            with job.lock:
                if any(value.get("retrieved") != "true" for value in job.outputs.values()):
                    continue
            shutil.rmtree(job.workspace, ignore_errors=True)
            self._jobs.pop(job_id, None)
            key = job.manifest.get("clientJobKey")
            if key and self._keys.get(key) == job_id:
                self._keys.pop(key, None)
