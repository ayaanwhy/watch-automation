"""HTTP contract and job lifecycle for /api/v1/postprocessing/jobs.

Uses an injected fetcher (no network, no CDN) and synthetic images. The real
SafeFetcher is covered by test_source_fetch.py.
"""
from __future__ import annotations

import json
import threading
import time
from functools import partial
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from preprocessing.service.app import create_app
from preprocessing.service.job_manager import JobManager
from preprocessing.service.postprocessing_jobs import PostprocessingJobManager
from preprocessing.service.postprocessing_ops import run_operation
from preprocessing.service.source_fetch import SourceFetchError, UrlPolicy, parse_allowed_hosts

# Post-processing and preprocessing use separate tokens.
AUTH = {"Authorization": "Bearer post-token"}
PRE_AUTH = {"Authorization": "Bearer pre-token"}


class FakePngCompressor:
    """Stands in for sharp so these HTTP tests need no Node.js; compression
    and resizing are covered against real sharp in test_postprocessing_ops.py."""

    def __init__(self):
        self.calls = []

    def compress(self, pixels, *, effort, quality):
        self.calls.append((effort, quality))
        buffer = BytesIO()
        Image.fromarray(np.ascontiguousarray(pixels), "RGBA").save(buffer, format="PNG")
        return buffer.getvalue()

    def resize(self, pixels, width, height):
        # Geometry only; sharp's resize is covered in test_postprocessing_ops.py.
        return np.array(Image.fromarray(np.ascontiguousarray(pixels), "RGBA").resize((width, height), Image.Resampling.NEAREST))

    def probe(self):
        return {"available": True}


FAKE_COMPRESSOR = FakePngCompressor()
CDN = "https://cdn.example.com/assets"
TERMINAL = {"completed", "partially_failed", "failed", "cancelled"}


def png(width=6, height=4, fill=(10, 20, 30, 255)) -> bytes:
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    arr[...] = fill
    buffer = BytesIO()
    Image.fromarray(arr, "RGBA").save(buffer, format="PNG")
    return buffer.getvalue()


class FakeCdn:
    """Maps URL -> bytes or exception; optionally blocks until released and
    records how many fetches run at once."""

    def __init__(self, files: dict[str, bytes | Exception] | None = None, *, block: bool = False):
        self.files = dict(files or {})
        self.release = threading.Event()
        if not block:
            self.release.set()
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.started = threading.Semaphore(0)

    def __call__(self, url: str) -> bytes:
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self.started.release()
        try:
            assert self.release.wait(10), "test fetcher was never released"
            value = self.files.get(url, SourceFetchError("HTTP 404 from the source host."))
            if isinstance(value, Exception):
                raise value
            return value
        finally:
            with self.lock:
                self.active -= 1


def post_manager(tmp_path: Path, cdn: FakeCdn | None = None, **kwargs) -> PostprocessingJobManager:
    options = {"workers": 4, "retention_seconds": 3600, "operation_runner": partial(run_operation, compressor=FAKE_COMPRESSOR), **kwargs}
    return PostprocessingJobManager(
        data_dir=tmp_path / "post-jobs",
        url_policy=UrlPolicy(allowed_hosts=parse_allowed_hosts("cdn.example.com")),
        fetcher=cdn if cdn is not None else FakeCdn(),
        **options,
    )


def pre_manager(tmp_path: Path, runner_source: str | None = None) -> JobManager:
    ubg = tmp_path / "ubg"
    ubg.mkdir(exist_ok=True)
    (ubg / "electron_runner.py").write_text(runner_source or "print('{\"type\":\"done\"}')\n", encoding="utf-8")
    return JobManager(
        data_dir=tmp_path / "pre-jobs", ubg_dir=ubg, birefnet_model_root=tmp_path / "b",
        sam_checkpoint=tmp_path / "s.pt", realesrgan_model_dir=tmp_path / "e", validate_models=False,
    )


def app_for(pre, post, *, post_token="post-token"):
    return create_app(pre, api_token="pre-token", postprocessing_manager=post, postprocessing_api_token=post_token, png_compressor=FAKE_COMPRESSOR)


@pytest.fixture
def make_client(tmp_path):
    managers = []

    def build(cdn=None, *, pre=None, **kwargs):
        post = post_manager(tmp_path, cdn, **kwargs)
        pre = pre or pre_manager(tmp_path)
        managers.extend([post, pre])
        return TestClient(app_for(pre, post)), post

    yield build
    for manager in managers:
        manager.close()


def submit(client, body, headers=AUTH):
    return client.post("/api/v1/postprocessing/jobs", headers=headers, json=body)


def wait_terminal(client, job_id, timeout=10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        response = client.get(f"/api/v1/postprocessing/jobs/{job_id}", headers=AUTH)
        assert response.status_code == 200
        if response.json()["status"] in TERMINAL:
            return response.json()
        time.sleep(0.01)
    raise AssertionError("post-processing job did not finish")


def image_by_name(body, name):
    return next(i for i in body["images"] if i["inputName"] == name)


# ---- auth / health -----------------------------------------------------------------------


def test_postprocessing_has_its_own_token_and_health_reports_cpu_queue(make_client):
    client, _ = make_client()
    assert client.get("/api/v1/postprocessing/jobs/x").status_code == 401
    assert submit(client, {}, headers={"Authorization": "Bearer wrong"}).status_code == 401
    # Each token opens only its own API.
    assert submit(client, {}, headers=PRE_AUTH).status_code == 401
    assert client.get("/api/v1/postprocessing/jobs/x", headers=PRE_AUTH).status_code == 401
    assert client.get("/api/v1/jobs/x", headers=AUTH).status_code == 401
    assert client.get("/api/v1/jobs/x", headers=PRE_AUTH).status_code == 404     # preprocessing auth unchanged
    assert client.get("/api/v1/postprocessing/jobs/x", headers=AUTH).status_code == 404
    health = client.get("/health").json()
    assert health["worker"] == {"active": 0, "queued": 0}           # preprocessing shape unchanged
    assert health["postprocessing"] == {"workers": 4, "activeJobs": 0, "queuedImages": 0, "processingImages": 0, "pngCompressorAvailable": True}


def test_unconfigured_postprocessing_token_disables_only_postprocessing(tmp_path, monkeypatch):
    monkeypatch.delenv("WPA_POSTPROCESSING_API_TOKEN", raising=False)
    post, pre = post_manager(tmp_path), pre_manager(tmp_path)
    try:
        client = TestClient(create_app(pre, api_token="pre-token", postprocessing_manager=post, png_compressor=FAKE_COMPRESSOR))
        refused = client.get("/api/v1/postprocessing/jobs/x", headers=PRE_AUTH)
        assert refused.status_code == 503 and refused.json()["detail"]["code"] == "AUTH_NOT_CONFIGURED"
        assert "WPA_POSTPROCESSING_API_TOKEN" in refused.json()["detail"]["message"]
        assert client.get("/api/v1/jobs/x", headers=PRE_AUTH).status_code == 404   # preprocessing keeps working
        monkeypatch.setenv("WPA_POSTPROCESSING_API_TOKEN", "from-env")
        client = TestClient(create_app(pre, api_token="pre-token", postprocessing_manager=post, png_compressor=FAKE_COMPRESSOR))
        assert client.get("/api/v1/postprocessing/jobs/x", headers={"Authorization": "Bearer from-env"}).status_code == 404
    finally:
        post.close()
        pre.close()


# ---- happy path / manifests --------------------------------------------------------------


def test_compress_job_lifecycle_results_metrics_and_download(make_client):
    cdn = FakeCdn({f"{CDN}/SKU1;frontImage.png": png(), f"{CDN}/SKU2;frontImage.png": png(8, 8)})
    client, manager = make_client(cdn)
    response = submit(client, {
        "operation": "compress", "batchId": "BCH-1", "clientJobKey": "run-1-chunk-1", "params": {"format": "png"},
        "images": [
            {"inputName": "48214_edited.png", "url": f"{CDN}/SKU2;frontImage.png"},
            {"inputName": "48213_edited.png", "url": f"{CDN}/SKU1;frontImage.png"},
        ],
    })
    assert response.status_code == 202
    accepted = response.json()
    job_id = accepted["jobId"]
    assert accepted == {"jobId": job_id, "status": "queued", "statusUrl": f"/api/v1/postprocessing/jobs/{job_id}", "resultsUrl": f"/api/v1/postprocessing/jobs/{job_id}/results"}

    status = wait_terminal(client, job_id)
    assert status["status"] == "completed"
    assert status["batchId"] == "BCH-1" and status["operation"] == "compress"
    assert status["progress"] == {"total": 2, "completed": 2, "failed": 0, "skipped": 0, "terminal": 2, "currentImage": None, "currentStage": None}
    for image in status["images"]:
        assert image["stage"] == "save"
        assert image["stages"] == {"fetch": "completed", "process": "completed", "save": "completed"}
        assert image["error"] is None

    results = client.get(job_id and f"/api/v1/postprocessing/jobs/{job_id}/results", headers=AUTH).json()
    by_input = {o["inputName"]: o for o in results["outputs"]}
    assert set(by_input) == {"48213_edited.png", "48214_edited.png"}
    for name, output in by_input.items():
        assert output["outputName"] == name           # same stem + .png
        assert output["contentType"] == "image/png"
        assert output["metrics"]["inputBytes"] > 0 and output["metrics"]["outputBytes"] > 0
        assert output["downloadUrl"] == f"/api/v1/postprocessing/jobs/{job_id}/results/{output['artifactId']}"
    download = client.get(by_input["48214_edited.png"]["downloadUrl"], headers=AUTH)
    assert download.status_code == 200 and download.headers["content-type"] == "image/png"
    assert Image.open(BytesIO(download.content)).size == (8, 8)     # matched by name, not order
    assert manager.get(job_id).outputs[by_input["48214_edited.png"]["artifactId"]]["retrieved"] == "true"
    assert client.get(f"/api/v1/postprocessing/jobs/{job_id}/results/{'0' * 32}", headers=AUTH).status_code == 404


def transparent_png(width=6, height=6, box=None) -> bytes:
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    if box:
        top, left, bottom, right = box
        arr[top:bottom, left:right] = (200, 100, 0, 255)
    buffer = BytesIO()
    Image.fromarray(arr, "RGBA").save(buffer, format="PNG")
    return buffer.getvalue()


def test_every_operation_through_the_api(make_client):
    cdn = FakeCdn({
        f"{CDN}/a.png": transparent_png(box=(1, 1, 3, 5)),
        f"{CDN}/empty.png": transparent_png(),
        f"{CDN}/b.png": png(4, 3),
    })
    client, _ = make_client(cdn)

    def run(operation, params, images):
        response = submit(client, {"operation": operation, "params": params, "images": images})
        assert response.status_code == 202, response.json()
        job_id = response.json()["jobId"]
        status = wait_terminal(client, job_id)
        results = client.get(f"/api/v1/postprocessing/jobs/{job_id}/results", headers=AUTH).json()
        sizes = {o["inputName"]: Image.open(BytesIO(client.get(o["downloadUrl"], headers=AUTH).content)).size for o in results["outputs"]}
        return status, results, sizes

    status, _, sizes = run("remove_shadows", {}, [{"inputName": "a.png", "url": f"{CDN}/a.png"}])
    assert status["status"] == "completed" and sizes == {"a.png": (2, 4)}      # rotated + trimmed

    status, results, sizes = run("trim_necklace", {}, [{"inputName": "a.png", "url": f"{CDN}/a.png"}, {"inputName": "empty.png", "url": f"{CDN}/empty.png"}])
    assert status["status"] == "completed"                                       # skipped is not a failure
    assert sizes == {"a.png": (4, 3), "empty.png": (6, 6)}                       # skipped -> original returned
    metrics = {o["inputName"]: o["metrics"] for o in results["outputs"]}
    assert metrics == {"a.png": {"width": 4, "height": 3}, "empty.png": {"width": 6, "height": 6}}
    skipped = image_by_name(status, "empty.png")
    assert skipped["status"] == "skipped" and "transparent" in skipped["error"] and skipped["outputName"] == "empty.png"
    assert status["progress"]["skipped"] == 1

    status, results, sizes = run("pad", {}, [{"inputName": "b.png", "url": f"{CDN}/b.png", "params": {"top": 2, "bottom": 1}}])
    assert sizes == {"b.png": (4, 6)} and "metrics" not in results["outputs"][0]

    status, _, sizes = run("fit_to_canvas", {}, [
        {"inputName": "b.png", "url": f"{CDN}/b.png", "params": {"targetWidthPx": 3, "targetHeightPx": 5, "canvasWidthPx": 10}},
        {"inputName": "a.png", "url": f"{CDN}/a.png", "params": {"targetWidthPx": 11, "targetHeightPx": 5, "canvasWidthPx": 10}},
    ])
    assert status["status"] == "partially_failed"
    assert sizes == {"b.png": (10, 5)}
    bad = image_by_name(status, "a.png")
    assert bad["status"] == "failed" and bad["error"].startswith("INVALID_PARAMS:") and bad["stage"] == "fetch"


# ---- request validation (whole-job 400s) -----------------------------------------------------


@pytest.mark.parametrize("body,status,code", [
    ({"operation": "sharpen", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, 400, "UNSUPPORTED_OPERATION"),
    ({"operation": "compress", "params": {"format": "gif"}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, 400, "INVALID_PARAMS"),
    ({"operation": "compress", "params": {"format": "avif"}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, 400, "INVALID_PARAMS"),
    ({"operation": "remove_shadows", "params": {"alphaThreshold": 300}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, 400, "INVALID_PARAMS"),
    ({"operation": "compress", "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, 400, "INVALID_PARAMS"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": "https://evil.example.net/a.png"}]}, 400, "SOURCE_HOST_NOT_ALLOWED"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": "http://cdn.example.com/a.png"}]}, 400, "SOURCE_HOST_NOT_ALLOWED"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": "file:///etc/passwd"}]}, 400, "INVALID_REQUEST"),
    ({"operation": "compress", "params": {}, "images": []}, 400, "EMPTY_BATCH"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}, {"inputName": "A.png", "url": f"{CDN}/b.png"}]}, 400, "DUPLICATE_FILENAME"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}, {"inputName": "a.webp", "url": f"{CDN}/b.png"}]}, 400, "DUPLICATE_OUTPUT_NAME"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "../a.png", "url": f"{CDN}/a.png"}]}, 400, "INVALID_FILENAME"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "a.gif", "url": f"{CDN}/a.gif"}]}, 400, "UNSUPPORTED_IMAGE"),
    ({"operation": "compress", "params": {}, "images": [{"inputName": "a.png"}]}, 400, "INVALID_REQUEST"),
    ({"operation": "compress", "params": {}, "extra": 1, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, 400, "INVALID_REQUEST"),
    ({"operation": "compress", "params": {}, "clientJobKey": "", "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, 400, "INVALID_REQUEST"),
])
def test_invalid_requests_reject_the_whole_job(make_client, body, status, code):
    client, manager = make_client()
    response = submit(client, body)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert manager._jobs == {}


def test_image_limit_media_type_and_malformed_json(make_client):
    client, _ = make_client(max_images=2)
    images = [{"inputName": f"{i}.png", "url": f"{CDN}/{i}.png"} for i in range(3)]
    response = submit(client, {"operation": "compress", "params": {}, "images": images})
    assert response.status_code == 413 and response.json()["error"]["code"] == "IMAGE_LIMIT_EXCEEDED"
    bad = client.post("/api/v1/postprocessing/jobs", headers={**AUTH, "content-type": "application/json"}, content=b"{nope")
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_REQUEST"
    text = client.post("/api/v1/postprocessing/jobs", headers={**AUTH, "content-type": "text/plain"}, content=b"x")
    assert text.status_code == 415


# ---- per-image failures ------------------------------------------------------------------------


def test_one_bad_image_fails_only_that_image(make_client):
    cdn = FakeCdn({
        f"{CDN}/ok.png": png(),
        f"{CDN}/broken.png": b"this is not an image",
        f"{CDN}/huge.png": png(50, 50),
        f"{CDN}/redirected.png": SourceFetchError("Redirect rejected: not on the allow-list.", code="SOURCE_HOST_NOT_ALLOWED"),
    })
    client, _ = make_client(cdn, max_image_pixels=1000)
    response = submit(client, {"operation": "remove_shadows", "params": {}, "images": [
        {"inputName": "ok.png", "url": f"{CDN}/ok.png"},
        {"inputName": "missing.png", "url": f"{CDN}/missing.png"},
        {"inputName": "broken.png", "url": f"{CDN}/broken.png"},
        {"inputName": "huge.png", "url": f"{CDN}/huge.png"},
        {"inputName": "redirected.png", "url": f"{CDN}/redirected.png"},
        {"inputName": "params.png", "url": f"{CDN}/ok.png", "params": {"top": 1}},
    ]})
    body = wait_terminal(client, response.json()["jobId"])
    assert body["status"] == "partially_failed"
    assert body["progress"]["completed"] == 1 and body["progress"]["failed"] == 5
    assert image_by_name(body, "ok.png")["status"] == "completed"
    expectations = {
        "missing.png": ("fetch", "SOURCE_FETCH_FAILED: HTTP 404"),
        "broken.png": ("process", "INVALID_IMAGE:"),
        "huge.png": ("process", "IMAGE_DIMENSIONS_EXCEEDED:"),
        "redirected.png": ("fetch", "SOURCE_HOST_NOT_ALLOWED:"),
        "params.png": ("fetch", "INVALID_PARAMS:"),
    }
    for name, (stage, prefix) in expectations.items():
        image = image_by_name(body, name)
        assert image["status"] == "failed" and image["stage"] == stage and image["error"].startswith(prefix), image
        assert image["stages"][stage] == "failed"
        assert isinstance(image["error"], str)


def test_all_images_failing_marks_the_job_failed(make_client):
    client, _ = make_client(FakeCdn())
    response = submit(client, {"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]})
    assert wait_terminal(client, response.json()["jobId"])["status"] == "failed"


# ---- results / cancel / idempotency ---------------------------------------------------------------


def test_results_are_409_until_terminal(make_client):
    cdn = FakeCdn({f"{CDN}/a.png": png()}, block=True)
    client, _ = make_client(cdn)
    job_id = submit(client, {"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}).json()["jobId"]
    assert cdn.started.acquire(timeout=5)
    early = client.get(f"/api/v1/postprocessing/jobs/{job_id}/results", headers=AUTH)
    assert early.status_code == 409 and early.json()["error"]["code"] == "JOB_NOT_FINISHED"
    status = client.get(f"/api/v1/postprocessing/jobs/{job_id}", headers=AUTH).json()
    assert status["status"] == "processing"
    assert status["images"][0]["stage"] == "fetch" and status["images"][0]["stages"] == {"fetch": "running"}
    cdn.release.set()
    assert wait_terminal(client, job_id)["status"] == "completed"
    assert client.get(f"/api/v1/postprocessing/jobs/{job_id}/results", headers=AUTH).status_code == 200


def test_cancel_stops_queued_images_and_keeps_finished_work(make_client):
    files = {f"{CDN}/{i}.png": png() for i in range(4)}
    cdn = FakeCdn(files, block=True)
    client, _ = make_client(cdn, workers=1)
    job_id = submit(client, {"operation": "compress", "params": {}, "images": [{"inputName": f"{i}.png", "url": f"{CDN}/{i}.png"} for i in range(4)]}).json()["jobId"]
    assert cdn.started.acquire(timeout=5)                       # image 0 is in flight
    cancelled = client.post(f"/api/v1/postprocessing/jobs/{job_id}/cancel", headers=AUTH)
    assert cancelled.status_code == 200
    assert cancelled.json() == {"jobId": job_id, "status": "processing", "cancelRequested": True}
    cdn.release.set()
    body = wait_terminal(client, job_id)
    assert body["status"] == "cancelled" and body["cancelRequested"] is True
    statuses = {i["inputName"]: i["status"] for i in body["images"]}
    assert statuses == {"0.png": "completed", "1.png": "cancelled", "2.png": "cancelled", "3.png": "cancelled"}
    results = client.get(f"/api/v1/postprocessing/jobs/{job_id}/results", headers=AUTH).json()
    assert [o["inputName"] for o in results["outputs"]] == ["0.png"]
    again = client.post(f"/api/v1/postprocessing/jobs/{job_id}/cancel", headers=AUTH).json()
    assert again["status"] == "cancelled"
    assert client.post("/api/v1/postprocessing/jobs/nope/cancel", headers=AUTH).status_code == 404


def download_all(client, job_id) -> dict[str, bytes]:
    results = client.get(f"/api/v1/postprocessing/jobs/{job_id}/results", headers=AUTH).json()
    return {o["inputName"]: client.get(o["downloadUrl"], headers=AUTH).content for o in results["outputs"]}


def test_transparent_remove_shadows_input_is_skipped_and_returned_unchanged(make_client):
    blank = transparent_png(7, 5)
    cdn = FakeCdn({f"{CDN}/blank.png": blank, f"{CDN}/a.png": transparent_png(box=(1, 1, 3, 5))})
    client, _ = make_client(cdn)
    response = submit(client, {"operation": "remove_shadows", "params": {}, "images": [
        {"inputName": "blank.png", "url": f"{CDN}/blank.png"}, {"inputName": "a.png", "url": f"{CDN}/a.png"},
    ]})
    status = wait_terminal(client, response.json()["jobId"])
    assert status["status"] == "completed"
    blank_status = image_by_name(status, "blank.png")
    assert blank_status["status"] == "skipped" and blank_status["outputName"] == "blank.png" and blank_status["error"]
    assert image_by_name(status, "a.png")["status"] == "completed"
    assert download_all(client, status["jobId"])["blank.png"] == blank             # byte-for-byte original


def test_pad_zero_zero_returns_the_original_as_completed(make_client):
    original = png(4, 3, (5, 6, 7, 128))
    client, _ = make_client(FakeCdn({f"{CDN}/b.png": original}))
    response = submit(client, {"operation": "pad", "params": {}, "images": [{"inputName": "b.png", "url": f"{CDN}/b.png", "params": {"top": 0, "bottom": 0}}]})
    status = wait_terminal(client, response.json()["jobId"])
    assert image_by_name(status, "b.png")["status"] == "completed" and status["progress"]["skipped"] == 0
    assert download_all(client, status["jobId"])["b.png"] == original


def test_compress_outputs_are_always_png(make_client):
    jpeg = BytesIO()
    Image.new("RGB", (5, 4), (10, 20, 30)).save(jpeg, format="JPEG")
    client, _ = make_client(FakeCdn({f"{CDN}/a.jpg": jpeg.getvalue(), f"{CDN}/b.png": png()}))
    response = submit(client, {"operation": "compress", "params": {"format": "png", "pngEffort": 6}, "images": [
        {"inputName": "a.jpg", "url": f"{CDN}/a.jpg"}, {"inputName": "b.png", "url": f"{CDN}/b.png"},
    ]})
    status = wait_terminal(client, response.json()["jobId"])
    assert status["status"] == "completed"
    results = client.get(f"/api/v1/postprocessing/jobs/{status['jobId']}/results", headers=AUTH).json()
    assert {(o["outputName"], o["contentType"]) for o in results["outputs"]} == {("a.png", "image/png"), ("b.png", "image/png")}
    for content in download_all(client, status["jobId"]).values():
        assert Image.open(BytesIO(content)).format == "PNG"
    assert (6, 98) in FAKE_COMPRESSOR.calls
    for params in ({"format": "avif"}, {"quality": 90}):
        rejected = submit(client, {"operation": "compress", "params": params, "images": [{"inputName": "b.png", "url": f"{CDN}/b.png"}]})
        assert rejected.status_code == 400 and rejected.json()["error"]["code"] == "INVALID_PARAMS"


def test_client_job_key_is_idempotent_and_survives_restart(make_client, tmp_path):
    cdn = FakeCdn({f"{CDN}/a.png": png()})
    client, manager = make_client(cdn)
    body = {"operation": "compress", "clientJobKey": "run-812-chunk-1", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}
    first = submit(client, body)
    retry = submit(client, body)
    assert first.status_code == 202 and retry.status_code == 200
    assert retry.json()["jobId"] == first.json()["jobId"]
    assert retry.json()["statusUrl"] == first.json()["statusUrl"]
    other = submit(client, {**body, "clientJobKey": "run-812-chunk-2"})
    assert other.status_code == 202 and other.json()["jobId"] != first.json()["jobId"]
    no_key = {k: v for k, v in body.items() if k != "clientJobKey"}
    assert submit(client, no_key).json()["jobId"] != submit(client, no_key).json()["jobId"]
    # Defaults are normalised: an explicit default is the same request.
    assert submit(client, {**body, "params": {"format": "png", "pngEffort": 4}}).status_code == 200
    wait_terminal(client, first.json()["jobId"])
    # A replay after the job finished still returns it (the client may retry late).
    assert submit(client, body).status_code == 200
    manager.close()

    restarted = post_manager(tmp_path, cdn)
    try:
        client2 = TestClient(app_for(pre_manager(tmp_path), restarted))
        again = submit(client2, body)
        assert again.status_code == 200 and again.json()["jobId"] == first.json()["jobId"]
        changed = submit(client2, {**body, "params": {"pngEffort": 9}})       # job params differ
        assert changed.status_code == 409 and changed.json()["error"]["code"] == "CLIENT_JOB_KEY_CONFLICT"
    finally:
        restarted.close()


BASE_PAD = {"operation": "pad", "clientJobKey": "key-1", "batchId": "B1", "params": {}, "images": [
    {"inputName": "a.png", "url": f"{CDN}/a.png", "params": {"top": 1, "bottom": 2}},
    {"inputName": "b.png", "url": f"{CDN}/b.png", "params": {"top": 0, "bottom": 3}},
]}


@pytest.mark.parametrize("label,changed", [
    ("operation", {**BASE_PAD, "operation": "trim_necklace", "images": [{k: v for k, v in i.items() if k != "params"} for i in BASE_PAD["images"]]}),
    ("per-image params", {**BASE_PAD, "images": [BASE_PAD["images"][0], {**BASE_PAD["images"][1], "params": {"top": 0, "bottom": 4}}]}),
    ("source URL", {**BASE_PAD, "images": [BASE_PAD["images"][0], {**BASE_PAD["images"][1], "url": f"{CDN}/other.png"}]}),
    ("input name", {**BASE_PAD, "images": [BASE_PAD["images"][0], {**BASE_PAD["images"][1], "inputName": "c.png"}]}),
    ("image removed", {**BASE_PAD, "images": BASE_PAD["images"][:1]}),
    ("image order", {**BASE_PAD, "images": list(reversed(BASE_PAD["images"]))}),
    ("batchId", {**BASE_PAD, "batchId": "B2"}),
])
def test_same_client_job_key_with_a_different_request_is_409(make_client, label, changed):
    client, manager = make_client(FakeCdn({f"{CDN}/a.png": png(), f"{CDN}/b.png": png(), f"{CDN}/other.png": png()}))
    first = submit(client, BASE_PAD)
    assert first.status_code == 202
    conflict = submit(client, changed)
    assert conflict.status_code == 409, label
    error = conflict.json()["error"]
    assert error["code"] == "CLIENT_JOB_KEY_CONFLICT" and first.json()["jobId"] in error["message"]
    assert len(manager._jobs) == 1                                   # nothing new was created
    # The original request is still an idempotent replay.
    assert submit(client, BASE_PAD).json()["jobId"] == first.json()["jobId"]


def test_multipart_replay_compares_file_contents(make_client):
    client, _ = make_client()
    manifest = {"operation": "compress", "clientJobKey": "upload-key", "params": {}, "images": [{"inputName": "a.png"}]}
    first = multipart(client, manifest, [("a.png", png())])
    same = multipart(client, manifest, [("a.png", png())])
    assert (first.status_code, same.status_code) == (202, 200)
    assert same.json()["jobId"] == first.json()["jobId"]
    different = multipart(client, manifest, [("a.png", png(fill=(1, 2, 3, 255)))])
    assert different.status_code == 409 and different.json()["error"]["code"] == "CLIENT_JOB_KEY_CONFLICT"
    # A URL submission with the same key is a different request too.
    via_url = submit(client, {**manifest, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]})
    assert via_url.status_code == 409


def test_restart_marks_unfinished_jobs_failed(tmp_path):
    cdn = FakeCdn({f"{CDN}/a.png": png(), f"{CDN}/b.png": png()}, block=True)
    manager = post_manager(tmp_path, cdn, workers=1)
    job, _ = manager.submit({"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}, {"inputName": "b.png", "url": f"{CDN}/b.png"}]})
    assert cdn.started.acquire(timeout=5)
    restarted = post_manager(tmp_path, FakeCdn())
    try:
        recovered = restarted.get(job.id)
        assert recovered.state == "failed"
        assert recovered.error["code"] == "SERVICE_RESTARTED"
        assert all(i["status"] == "failed" and i["error"].startswith("SERVICE_RESTARTED") for i in recovered.images.values())
    finally:
        cdn.release.set()
        manager.close()
        restarted.close()


def test_retention_removes_retrieved_jobs_on_later_admission(make_client):
    cdn = FakeCdn({f"{CDN}/a.png": png()})
    client, manager = make_client(cdn, retention_seconds=0)
    body = {"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}
    job_id = submit(client, body).json()["jobId"]
    wait_terminal(client, job_id)
    workspace = manager.get(job_id).workspace
    submit(client, body)
    assert workspace.exists()                                    # not retrieved yet -> kept
    for output in client.get(f"/api/v1/postprocessing/jobs/{job_id}/results", headers=AUTH).json()["outputs"]:
        client.get(output["downloadUrl"], headers=AUTH)
    submit(client, body)
    assert not workspace.exists() and manager.get(job_id) is None


# ---- queue independence and concurrency ------------------------------------------------------------


BLOCKING_RUNNER = '''import argparse, json, time
from pathlib import Path
p = argparse.ArgumentParser(); p.add_argument("--input-dir"); p.add_argument("--output-dir")
a, _ = p.parse_known_args()
release = Path(a.output_dir).parents[2] / "release-gpu"
name = sorted(Path(a.input_dir).iterdir())[0].name
print(json.dumps({"type":"progress","image":name,"stage":"upscale","status":"start"}), flush=True)
for _ in range(1000):
    if release.exists():
        break
    time.sleep(0.01)
print(json.dumps({"type":"done"}), flush=True)
'''


def test_postprocessing_never_waits_behind_a_running_preprocessing_job(make_client, tmp_path):
    pre = pre_manager(tmp_path, BLOCKING_RUNNER)
    client, _ = make_client(FakeCdn({f"{CDN}/a.png": png()}), pre=pre)
    manifest = {"productType": "ring", "batchId": None, "config": {"operation": "upscale", "upscaleFactor": 2, "trim": False, "rotate": 0, "resizeToHeight": None}, "runnerOptions": {
        "analysisLongestSide": 1024, "refineForeground": False, "maskBlur": 0, "maskOffset": -2, "maskThreshold": None, "maskContrast": 1.0,
        "maskAntialiasScale": 1, "edgeMode": "sharpen", "edgeStrength": 1.0, "alphaSharpen": 0.0, "samMaxImageSize": 1024, "samPointsPerSide": 32,
        "samPointsPerBatch": 16, "samPredIouThresh": 0.8, "samStabilityScoreThresh": 0.92, "samMaxMasks": 32, "samMultimaskOutput": True}}
    gpu_jobs = [client.post("/api/v1/jobs", headers=PRE_AUTH, data={"manifest": json.dumps(manifest)}, files=[("files", ("g.png", png(), "image/png"))]).json()["jobId"] for _ in range(2)]
    deadline = time.time() + 10
    while client.get(f"/api/v1/jobs/{gpu_jobs[0]}", headers=PRE_AUTH).json()["status"] != "processing":
        assert time.time() < deadline
        time.sleep(0.01)
    assert client.get(f"/api/v1/jobs/{gpu_jobs[1]}", headers=PRE_AUTH).json()["status"] == "queued"   # GPU queue is busy

    job_id = submit(client, {"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}).json()["jobId"]
    assert wait_terminal(client, job_id, timeout=5)["status"] == "completed"
    assert client.get(f"/api/v1/jobs/{gpu_jobs[0]}", headers=PRE_AUTH).json()["status"] == "processing"  # still running
    (tmp_path / "pre-jobs" / "release-gpu").write_text("go")


def test_worker_pool_bounds_image_concurrency(make_client):
    files = {f"{CDN}/{i}.png": png() for i in range(8)}
    cdn = FakeCdn(files, block=True)
    client, _ = make_client(cdn, workers=3)
    job_a = submit(client, {"operation": "compress", "params": {}, "images": [{"inputName": f"{i}.png", "url": f"{CDN}/{i}.png"} for i in range(5)]}).json()["jobId"]
    job_b = submit(client, {"operation": "compress", "params": {}, "images": [{"inputName": f"{i}.png", "url": f"{CDN}/{i}.png"} for i in range(5, 8)]}).json()["jobId"]
    for _ in range(3):
        assert cdn.started.acquire(timeout=5)
    time.sleep(0.1)
    assert cdn.active == 3                                         # never more than the pool size
    health = client.get("/health").json()["postprocessing"]
    assert health["processingImages"] == 3 and health["queuedImages"] == 5
    cdn.release.set()
    assert wait_terminal(client, job_a)["status"] == "completed"
    assert wait_terminal(client, job_b)["status"] == "completed"
    assert cdn.max_active == 3


def test_queue_full_is_429(make_client):
    cdn = FakeCdn({f"{CDN}/a.png": png()}, block=True)
    client, _ = make_client(cdn, max_pending_jobs=1)
    body = {"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}
    assert submit(client, body).status_code == 202
    full = submit(client, body)
    assert full.status_code == 429 and full.json()["error"]["code"] == "QUEUE_FULL"
    cdn.release.set()


# ---- multipart fallback ----------------------------------------------------------------------------


def multipart(client, manifest, files):
    return client.post("/api/v1/postprocessing/jobs", headers=AUTH, data={"manifest": json.dumps(manifest)},
                       files=[("files", (name, content, "image/png")) for name, content in files])


def test_multipart_fallback_matches_json_contract(make_client):
    client, _ = make_client(max_file_bytes=10_000)
    manifest = {"operation": "pad", "params": {}, "images": [
        {"inputName": "SKU1;frontFullImage.png", "params": {"top": 0, "bottom": 3}},
        {"inputName": "big.png", "params": {"top": 1, "bottom": 1}},
        {"inputName": "bad.png", "params": {"top": 1, "bottom": 1}},
    ]}
    noise = np.random.default_rng(0).integers(0, 255, (80, 80, 4), dtype=np.uint8)
    big = BytesIO()
    Image.fromarray(noise, "RGBA").save(big, format="PNG")
    response = multipart(client, manifest, [("SKU1;frontFullImage.png", png(5, 2)), ("big.png", big.getvalue()), ("bad.png", b"nope")])
    assert response.status_code == 202, response.json()
    body = wait_terminal(client, response.json()["jobId"])
    assert body["status"] == "partially_failed"
    assert image_by_name(body, "SKU1;frontFullImage.png")["status"] == "completed"
    assert image_by_name(body, "big.png")["error"].startswith("FILE_LIMIT_EXCEEDED:")
    assert image_by_name(body, "bad.png")["error"].startswith("INVALID_IMAGE:")
    results = client.get(f"/api/v1/postprocessing/jobs/{body['jobId']}/results", headers=AUTH).json()
    output = results["outputs"][0]
    assert output["outputName"] == "SKU1;frontFullImage.png"
    assert Image.open(BytesIO(client.get(output["downloadUrl"], headers=AUTH).content)).size == (5, 5)


def test_multipart_rejects_urls_and_mismatched_files(make_client):
    client, _ = make_client()
    with_url = multipart(client, {"operation": "compress", "params": {}, "images": [{"inputName": "a.png", "url": f"{CDN}/a.png"}]}, [("a.png", png())])
    assert with_url.status_code == 400 and "multipart" in with_url.json()["error"]["message"]
    mismatch = multipart(client, {"operation": "compress", "params": {}, "images": [{"inputName": "a.png"}]}, [("b.png", png())])
    assert mismatch.status_code == 400 and mismatch.json()["error"]["code"] == "INVALID_REQUEST"
    missing = client.post("/api/v1/postprocessing/jobs", headers=AUTH, files=[("files", ("a.png", png(), "image/png"))])
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "MANIFEST_REQUIRED"
