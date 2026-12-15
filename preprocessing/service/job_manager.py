from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from typing import BinaryIO
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image


SUPPORTED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
STAGE_NAMES = {"upscale", "birefnet", "sam", "plugin", "save"}
OBJECT_TYPES = {
    "watch": "watch",
    "ring": "ring",
    "bracelet": "bracelet",
    "earring": "earring",
    # Gemstone uses the existing generic UBG plugin. Its product-specific
    # editing runs downstream in Sandbox and is not part of this service.
    "gemstone": "generic",
}


def ubg_object_type(product_type: str | None) -> str:
    """The UBG plugin for a product type. Preprocessing (upscale and
    background removal) is product-agnostic: a product type without its own
    plugin (Necklace, an unfamiliar type, or none) uses the generic plugin,
    exactly as UBG's plugin_loader does. Never a reason to reject an image."""
    return OBJECT_TYPES.get(product_type or "", "generic")


class ServiceJobError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass
class Job:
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
    outputs: dict[str, dict[str, str]] = field(default_factory=dict)
    error: dict[str, str] | None = None
    process: subprocess.Popen[str] | None = None
    future: Future[None] | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def total(self) -> int:
        return len(self.images)

    def public(self) -> dict[str, Any]:
        with self.lock:
            completed = sum(x["status"] == "completed" for x in self.images.values())
            failed = sum(x["status"] == "failed" for x in self.images.values())
            return {
                "jobId": self.id,
                "status": self.state,
                # Submitted metadata, echoed verbatim for downstream editing.
                "productType": self.manifest.get("productType"),
                "batchId": self.manifest.get("batchId"),
                "createdAt": self.created_at,
                "startedAt": self.started_at,
                "finishedAt": self.finished_at,
                "cancelRequested": self.cancel_requested,
                "progress": {
                    "total": self.total,
                    "completed": completed,
                    "failed": failed,
                    "terminal": completed + failed,
                    "currentImage": self.current_image,
                    "currentStage": self.current_stage,
                },
                "images": [dict(value) for value in self.images.values()],
                "error": self.error,
            }


class JobManager:
    """One GPU worker, isolated workspaces, durable job manifests."""

    def __init__(
        self,
        *,
        data_dir: Path,
        ubg_dir: Path,
        birefnet_model_root: Path,
        sam_checkpoint: Path,
        realesrgan_model_dir: Path,
        python_executable: str = sys.executable,
        max_pending_jobs: int = 8,
        max_images: int = 200,
        max_file_bytes: int = 100 * 1024 * 1024,
        max_image_pixels: int = 100_000_000,
        retention_seconds: int = 24 * 60 * 60,
        validate_models: bool = True,
    ):
        self.data_dir = data_dir.expanduser().resolve()
        self.ubg_dir = ubg_dir.expanduser().resolve()
        self.birefnet_model_root = birefnet_model_root.expanduser().resolve()
        self.sam_checkpoint = sam_checkpoint.expanduser().resolve()
        self.realesrgan_model_dir = realesrgan_model_dir.expanduser().resolve()
        self.python_executable = python_executable
        self.max_pending_jobs = max_pending_jobs
        self.max_images = max_images
        self.max_file_bytes = max_file_bytes
        self.max_image_pixels = max_image_pixels
        self.retention_seconds = retention_seconds
        self.validate_models = validate_models
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()
        # Exactly one UBG process may use the GPU at a time. The executor's
        # queue holds bounded requests; API admission applies the bound.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preprocess-gpu")
        self._load_persisted_jobs()

    def close(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.state == "processing":
                self.cancel(job.id)
        self._executor.shutdown(wait=False, cancel_futures=False)

    def _load_persisted_jobs(self) -> None:
        if not self.data_dir.exists():
            return
        for meta_path in self.data_dir.glob("*/job.json"):
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                workspace = meta_path.parent.resolve()
                if workspace.parent != self.data_dir:
                    continue
                job = Job(
                    id=data["jobId"], workspace=workspace, manifest=data["manifest"],
                    state=data["status"], created_at=data["createdAt"],
                    started_at=data.get("startedAt"), finished_at=data.get("finishedAt"),
                    cancel_requested=data.get("cancelRequested", False),
                    current_image=data.get("progress", {}).get("currentImage"),
                    current_stage=data.get("progress", {}).get("currentStage"),
                    images={x["inputName"]: x for x in data.get("images", [])},
                    outputs={x["artifactId"]: x for x in data.get("outputs", [])},
                    error=data.get("error"),
                )
                if job.state in {"queued", "processing"}:
                    job.state = "partially_failed" if any(x["status"] == "completed" for x in job.images.values()) else "failed"
                    job.finished_at = time.time()
                    job.error = {"code": "SERVICE_RESTARTED", "message": "The service restarted before this job finished."}
                    for image in job.images.values():
                        if image["status"] in {"queued", "processing"}:
                            image.update(status="failed", stage=image.get("stage") or "preprocessing", error=job.error["message"])
                    self._save(job)
                self._jobs[job.id] = job
            except (OSError, ValueError, KeyError, TypeError):
                # Corrupt metadata is ignored; it is never interpreted as a path.
                continue

    @staticmethod
    def safe_filename(name: str) -> str:
        if not name or len(name) > 240 or name.startswith(".") or Path(name).name != name or "/" in name or "\\" in name:
            raise ServiceJobError("INVALID_FILENAME", "Uploaded image names must be simple file names.")
        if any(ord(char) < 32 for char in name):
            raise ServiceJobError("INVALID_FILENAME", "Uploaded image name contains control characters.")
        if Path(name).suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise ServiceJobError("UNSUPPORTED_IMAGE", "Only PNG, JPEG, and WebP images are accepted.")
        return name

    def admit(self, manifest: dict[str, Any], uploads: list[tuple[str, BinaryIO]]) -> Job:
        if not uploads:
            raise ServiceJobError("EMPTY_BATCH", "At least one image is required.")
        if len(uploads) > self.max_images:
            raise ServiceJobError("IMAGE_LIMIT_EXCEEDED", f"A job may contain at most {self.max_images} images.", status_code=413)
        names = [self.safe_filename(name) for name, _ in uploads]
        if len({name.casefold() for name in names}) != len(names):
            raise ServiceJobError("DUPLICATE_FILENAME", "Uploaded image names must be unique, including case.")
        stems = [Path(name).stem.casefold() for name in names]
        if len(set(stems)) != len(stems):
            raise ServiceJobError("DUPLICATE_OUTPUT_NAME", "Input files must not have names that produce the same PNG output name.")

        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._cleanup_expired_locked()
            active = sum(job.state in {"queued", "processing"} for job in self._jobs.values())
            if active >= self.max_pending_jobs:
                raise ServiceJobError("QUEUE_FULL", "The preprocessing queue is full. Retry after a job finishes.", status_code=429)

            job_id = str(uuid.uuid4())
            workspace = (self.data_dir / job_id).resolve()
            if workspace.parent != self.data_dir:
                raise ServiceJobError("WORKSPACE_ERROR", "Could not create an isolated job workspace.", status_code=500)
            input_dir = workspace / "input"
            output_dir = workspace / "output"
            input_dir.mkdir(parents=True, exist_ok=False)
            output_dir.mkdir()
            images = {name: {"inputName": name, "status": "queued", "stage": None, "stages": {}, "error": None, "outputName": None} for name in names}
            job = Job(job_id, workspace, manifest, images=images)
            for (_original_name, stream), safe_name in zip(uploads, names):
                destination = (input_dir / safe_name).resolve()
                if destination.parent != input_dir.resolve():
                    shutil.rmtree(workspace, ignore_errors=True)
                    raise ServiceJobError("UNSAFE_PATH", "The upload name was rejected.")
                size = 0
                with destination.open("wb") as output_file:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > self.max_file_bytes:
                            shutil.rmtree(workspace, ignore_errors=True)
                            raise ServiceJobError("FILE_LIMIT_EXCEEDED", f"The uploaded image {safe_name} exceeds the per-file size limit.", status_code=413)
                        output_file.write(chunk)
                if size == 0:
                    shutil.rmtree(workspace, ignore_errors=True)
                    raise ServiceJobError("EMPTY_FILE", f"The uploaded image {safe_name} is empty.")
                try:
                    with Image.open(destination) as image:
                        width, height = image.size
                        if width <= 0 or height <= 0 or width * height > self.max_image_pixels:
                            raise ServiceJobError("IMAGE_DIMENSIONS_EXCEEDED", f"The uploaded image {safe_name} exceeds the supported pixel dimensions.", status_code=413)
                        image.verify()
                except ServiceJobError:
                    shutil.rmtree(workspace, ignore_errors=True)
                    raise
                except Exception as exc:
                    shutil.rmtree(workspace, ignore_errors=True)
                    raise ServiceJobError("INVALID_IMAGE", f"The uploaded file {safe_name} is not a readable image.") from exc

            self._jobs[job_id] = job
            self._save(job)
            job.future = self._executor.submit(self._run, job)
            return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> Job | None:
        job = self.get(job_id)
        if job is None:
            return None
        with job.lock:
            if job.state not in {"queued", "processing"}:
                return job
            job.cancel_requested = True
            process = job.process
            future = job.future
            if process is None and future is not None and future.cancel():
                job.state = "cancelled"
                job.finished_at = time.time()
                for image in job.images.values():
                    if image["status"] == "queued":
                        image["status"] = "cancelled"
                self._save(job)
            elif process is not None and process.stdin:
                try:
                    process.stdin.write('{"cmd":"cancel"}\n')
                    process.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass
            self._save(job)
        return job

    def results_manifest(self, job: Job) -> dict[str, Any]:
        with job.lock:
            if job.state not in {"completed", "partially_failed", "failed", "cancelled"}:
                raise ServiceJobError("JOB_NOT_FINISHED", "Results are not available until the job is terminal.", status_code=409)
            return {
                "jobId": job.id,
                "status": job.state,
                "productType": job.manifest.get("productType"),
                "batchId": job.manifest.get("batchId"),
                "images": [dict(value) for value in job.images.values()],
                "outputs": [
                    {"artifactId": artifact_id, "inputName": item["inputName"], "outputName": item["outputName"], "downloadUrl": f"/api/v1/jobs/{job.id}/results/{artifact_id}"}
                    for artifact_id, item in job.outputs.items()
                ],
            }

    def artifact_path(self, job: Job, artifact_id: str) -> tuple[Path, dict[str, str]] | None:
        with job.lock:
            artifact = job.outputs.get(artifact_id)
            if artifact is None:
                return None
            path = (job.workspace / "output" / artifact["diskName"]).resolve()
            if path.parent != (job.workspace / "output").resolve() or not path.is_file():
                return None
            return path, artifact

    def mark_artifact_retrieved(self, job: Job, artifact_id: str) -> None:
        with job.lock:
            artifact = job.outputs.get(artifact_id)
            if artifact is not None:
                artifact["retrieved"] = "true"
                self._save(job)

    def _runner_args(self, job: Job) -> list[str]:
        cfg = job.manifest["config"]
        options = job.manifest["runnerOptions"]
        operation = cfg["operation"]
        object_type = ubg_object_type(job.manifest.get("productType"))
        args = [
            str((self.ubg_dir / "electron_runner.py").resolve()),
            "--input-dir", str(job.workspace / "input"),
            "--output-dir", str(job.workspace / "output"),
            "--object-type", object_type,
            "--output-suffix", ".png",
        ]
        if operation in {"upscale", "both"}:
            args.extend(["--scale-factor", str(cfg["upscaleFactor"])])
        else:
            args.extend(["--scale-factor", "1"])
        if operation in {"upscale", "none"}:
            args.append("--skip-background-removal")
        if self.birefnet_model_root:
            args.extend(["--birefnet-model-root", str(self.birefnet_model_root)])
        # SAM 2 masks are consumed only by the Watch plugin.
        if cfg["operation"] in {"both", "background_removal"} and object_type == "watch":
            args.extend(["--sam-checkpoint", str(self.sam_checkpoint)])
        if options["refineForeground"]:
            args.append("--refine-foreground")
        args.extend(["--edge-mode", options["edgeMode"], "--edge-strength", str(options["edgeStrength"])])
        args.extend(["--alpha-sharpen", str(options["alphaSharpen"])])
        args.extend(["--mask-blur", str(options["maskBlur"]), "--mask-offset", str(options["maskOffset"])])
        if options["maskThreshold"] is not None:
            args.extend(["--mask-threshold", str(options["maskThreshold"])])
        args.extend(["--mask-contrast", str(options["maskContrast"]), "--mask-antialias-scale", str(options["maskAntialiasScale"])])
        args.extend(["--analysis-longest-side", str(options["analysisLongestSide"])])
        args.extend(["--sam-max-image-size", str(options["samMaxImageSize"])])
        args.extend(["--sam-points-per-side", str(options["samPointsPerSide"]), "--sam-points-per-batch", str(options["samPointsPerBatch"])])
        args.extend(["--sam-pred-iou-thresh", str(options["samPredIouThresh"]), "--sam-stability-score-thresh", str(options["samStabilityScoreThresh"])])
        args.extend(["--sam-max-masks", str(options["samMaxMasks"]), "--sam-multimask-output", "1" if options["samMultimaskOutput"] else "0"])
        return args

    def _validate_models(self, job: Job) -> None:
        if not self.validate_models:
            return
        cfg = job.manifest["config"]
        op = cfg["operation"]
        if op in {"both", "background_removal"}:
            expected = ["BiRefNet_dynamic.safetensors", "birefnet.py", "BiRefNet_config.py"]
            if not all((self.birefnet_model_root / name).is_file() for name in expected):
                raise ServiceJobError("BIREFNET_MODEL_MISSING", "BiRefNet files are missing; configure WPA_BIREFNET_MODEL_ROOT with the model weights and model code.", status_code=503)
            if ubg_object_type(job.manifest.get("productType")) == "watch" and not self.sam_checkpoint.is_file():
                raise ServiceJobError("SAM2_MODEL_MISSING", "The Watch preprocessing configuration requires SAM 2; configure WPA_SAM_CHECKPOINT with sam2.1_hiera_tiny.pt.", status_code=503)
        if op in {"both", "upscale"}:
            model = f"RealESRGAN_x{cfg['upscaleFactor']}plus.pth"
            if not (self.realesrgan_model_dir / model).is_file():
                raise ServiceJobError("REALESRGAN_MODEL_MISSING", f"The selected upscale factor requires {model}; configure WPA_REALESRGAN_MODEL_DIR.", status_code=503)
        if op != "none" and not (self.ubg_dir / "electron_runner.py").is_file():
            raise ServiceJobError("RUNNER_MISSING", "The UBG preprocessing runner is not installed in this service image.", status_code=503)

    @staticmethod
    def _safe_error(message: str, workspace: Path) -> str:
        text = str(message).replace(str(workspace), "<job workspace>")
        # Paths are useful in server logs but unnecessary to the API client,
        # and can reveal filesystem and model-mount layout.
        text = re.sub(r"(?:[A-Za-z]:\\|/)(?:[^\s:'\"]+[/\\])+[^\s:'\"]*", "<server path>", text)
        return text[:2000]

    def _persistable(self, job: Job) -> dict[str, Any]:
        state = job.public()
        return {
            **state,
            "manifest": job.manifest,
            "outputs": [{"artifactId": k, **v} for k, v in job.outputs.items()],
        }

    def _save(self, job: Job) -> None:
        try:
            job.workspace.mkdir(parents=True, exist_ok=True)
            path = job.workspace / "job.json"
            temp = job.workspace / f".job-{secrets.token_hex(8)}.tmp"
            temp.write_text(json.dumps(self._persistable(job)), encoding="utf-8")
            os.replace(temp, path)
        except OSError:
            # A persistence failure is surfaced by the worker if possible;
            # never mask the processing error in this best-effort checkpoint.
            pass

    def _cleanup_expired_locked(self) -> None:
        cutoff = time.time() - self.retention_seconds
        for job_id, job in list(self._jobs.items()):
            if job.state not in {"completed", "partially_failed", "failed", "cancelled"} or (job.finished_at or job.created_at) > cutoff:
                continue
            with job.lock:
                if any(value.get("retrieved") != "true" for value in job.outputs.values()):
                    continue
            shutil.rmtree(job.workspace, ignore_errors=True)
            self._jobs.pop(job_id, None)

    def _run(self, job: Job) -> None:
        with job.lock:
            if job.cancel_requested:
                job.state = "cancelled"
                job.finished_at = time.time()
                for image in job.images.values():
                    if image["status"] == "queued":
                        image["status"] = "cancelled"
                self._save(job)
                return
            job.state = "processing"
            job.started_at = time.time()
            self._save(job)

        try:
            self._validate_models(job)
            cfg = job.manifest["config"]
            if cfg["operation"] == "none":
                self._run_copy(job)
            else:
                self._run_runner(job)
        except ServiceJobError as exc:
            with job.lock:
                job.error = {"code": exc.code, "message": self._safe_error(str(exc), job.workspace)}
                for image in job.images.values():
                    if image["status"] in {"queued", "processing"}:
                        image.update(status="failed", stage="preprocessing", error=job.error["message"])
        except Exception as exc:  # defensive boundary: never leak tracebacks/paths
            with job.lock:
                job.error = {"code": "WORKER_FAILED", "message": self._safe_error(str(exc) or exc.__class__.__name__, job.workspace)}
                for image in job.images.values():
                    if image["status"] in {"queued", "processing"}:
                        image.update(status="failed", stage="preprocessing", error=job.error["message"])
        finally:
            with job.lock:
                if job.cancel_requested:
                    for image in job.images.values():
                        if image["status"] in {"queued", "processing"}:
                            image.update(status="cancelled", stage=None)
                completed = sum(x["status"] == "completed" for x in job.images.values())
                failed = sum(x["status"] == "failed" for x in job.images.values())
                cancelled = job.cancel_requested or any(x["status"] == "cancelled" for x in job.images.values())
                job.state = "cancelled" if cancelled else "completed" if completed == job.total and failed == 0 else "partially_failed" if completed else "failed"
                job.current_image = None
                job.current_stage = None
                job.finished_at = time.time()
                self._save(job)

    def _run_copy(self, job: Job) -> None:
        output_dir = job.workspace / "output"
        for name, image in job.images.items():
            if job.cancel_requested:
                image.update(status="cancelled", stage=None)
                continue
            output_name = f"{Path(name).stem}.png"
            try:
                with Image.open(job.workspace / "input" / name) as source:
                    source.convert("RGBA").save(output_dir / output_name)
                self._record_output(job, name, output_name)
                image.update(status="completed", stage=None, outputName=output_name)
            except Exception as exc:
                image.update(status="failed", stage="save", error=self._safe_error(str(exc), job.workspace))
            self._save(job)

    def _run_runner(self, job: Job) -> None:
        try:
            runner_env = os.environ.copy()
            # The bearer token is only for the HTTP boundary; do not expose it
            # to image/model subprocesses. Runtime model/CUDA variables remain.
            runner_env.pop("WPA_PREPROCESSING_API_TOKEN", None)
            runner_env["WPA_UBG_PROFILE_DIR"] = str(job.workspace / "profiling")
            runner_env["WPA_REALESRGAN_MODEL_DIR"] = str(self.realesrgan_model_dir)
            process = subprocess.Popen(
                [self.python_executable, *self._runner_args(job)],
                cwd=str(self.ubg_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=runner_env,
            )
        except OSError as exc:
            raise ServiceJobError("RUNNER_START_FAILED", "Could not start the UBG runner. Verify the configured Python runtime and service installation.", status_code=503) from exc
        with job.lock:
            job.process = process
            if job.cancel_requested and process.stdin:
                process.stdin.write('{"cmd":"cancel"}\n')
                process.stdin.flush()
        stderr_lines: list[str] = []

        def read_stderr() -> None:
            assert process.stderr is not None
            for line in process.stderr:
                stderr_lines.append(line.rstrip())
                if len(stderr_lines) > 80:
                    del stderr_lines[:20]

        stderr_thread = threading.Thread(target=read_stderr, daemon=True)
        stderr_thread.start()
        saw_done = False
        fatal_error: str | None = None
        assert process.stdout is not None
        for line in process.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            name = event.get("image")
            image = job.images.get(name) if isinstance(name, str) else None
            with job.lock:
                if event_type == "fatal":
                    fatal_error = str(event.get("error", "Preprocessing runner reported a fatal error."))
                    job.error = {"code": "RUNNER_FATAL", "message": self._safe_error(fatal_error, job.workspace)}
                elif event_type == "progress" and image:
                    stage = event.get("stage")
                    status = event.get("status")
                    if stage in STAGE_NAMES:
                        image["status"] = "processing"
                        image["stage"] = stage
                        image.setdefault("stages", {})[stage] = "running" if status == "start" else "completed"
                        job.current_image = name
                        job.current_stage = stage
                elif event_type == "complete" and image:
                    image.update(status="completed", stage=None, outputName=f"{Path(name).stem}.png", error=None)
                elif event_type == "error" and image:
                    stage = image.get("stage") or "preprocessing"
                    image.update(status="failed", stage=stage, error=self._safe_error(str(event.get("error", "Image processing failed.")), job.workspace))
                elif event_type == "done":
                    saw_done = True
                    if event.get("cancelled"):
                        job.cancel_requested = True
                if event_type in {"progress", "complete", "error", "fatal", "done"}:
                    self._save(job)
        code = process.wait()
        stderr_thread.join(timeout=2)
        with job.lock:
            job.process = None
        if (not saw_done or code not in {0, 2, 3}) and not fatal_error and not job.error:
            tail = "\n".join(stderr_lines[-12:])
            job.error = {"code": "RUNNER_EXITED", "message": self._safe_error(tail or f"The UBG runner exited unexpectedly ({code}).", job.workspace)}

        for name, image in job.images.items():
            with job.lock:
                if image["status"] != "completed":
                    continue
                output_name = image.get("outputName") or f"{Path(name).stem}.png"
            output_path = (job.workspace / "output" / output_name).resolve()
            if output_path.parent != (job.workspace / "output").resolve() or not output_path.is_file():
                with job.lock:
                    image.update(status="failed", stage="save", error="The runner reported success but its output artifact is missing.")
                continue
            try:
                with Image.open(output_path) as output:
                    output.verify()
            except Exception:
                with job.lock:
                    image.update(status="failed", stage="save", error="The runner output is not a valid image.")
                continue
            self._record_output(job, name, output_name)

    def _record_output(self, job: Job, input_name: str, output_name: str) -> None:
        artifact_id = uuid.uuid4().hex
        with job.lock:
            job.outputs[artifact_id] = {"inputName": input_name, "outputName": output_name, "diskName": output_name, "retrieved": "false"}

