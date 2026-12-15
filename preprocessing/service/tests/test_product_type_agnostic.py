"""Preprocessing eligibility must not depend on product type.

Background removal and upscaling are product-agnostic. The manifest's
productType is metadata for downstream editing: it is kept and echoed back,
and it only selects a UBG plugin when it names one that exists. It never
decides whether an otherwise valid image is accepted or processed.
"""
from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from preprocessing.service.app import create_app
from preprocessing.service.tests.test_service import make_manager, png_bytes, wait_terminal

AUTH = {"Authorization": "Bearer test-token"}
RUNNER_OPTIONS = {
    "analysisLongestSide": 1024, "refineForeground": False, "maskBlur": 0, "maskOffset": -2,
    "maskThreshold": None, "maskContrast": 1.0, "maskAntialiasScale": 1, "edgeMode": "sharpen",
    "edgeStrength": 1.0, "alphaSharpen": 0.0, "samMaxImageSize": 1024, "samPointsPerSide": 32,
    "samPointsPerBatch": 16, "samPredIouThresh": 0.8, "samStabilityScoreThresh": 0.92,
    "samMaxMasks": 32, "samMultimaskOutput": True,
}
BOTH = {"operation": "both", "upscaleFactor": 2, "trim": False, "rotate": 0, "resizeToHeight": None}
_OMIT = object()


def submit(client: TestClient, files: list[tuple[str, bytes]], product=_OMIT, *, config: dict | None = None, batch_id="necklace-batch"):
    manifest: dict = {"batchId": batch_id, "config": config or BOTH, "runnerOptions": RUNNER_OPTIONS}
    if product is not _OMIT:
        manifest["productType"] = product
    return client.post(
        "/api/v1/jobs",
        headers=AUTH,
        data={"manifest": json.dumps(manifest)},
        files=[("files", (name, content, "image/png")) for name, content in files],
    )


def runner_record(tmp_path: Path, job_id: str) -> dict:
    return json.loads((tmp_path / "jobs" / job_id / "runner-args.json").read_text())


@pytest.fixture
def service(tmp_path: Path):
    manager = make_manager(tmp_path)
    yield manager, TestClient(create_app(manager, api_token="test-token"))
    manager.close()


def test_necklace_images_are_accepted_and_preprocessed(tmp_path: Path, service):
    # Regression: the manifest previously allowed only watch/ring/bracelet/
    # earring/gemstone, so every Necklace job was rejected with
    # 400 INVALID_CONFIGURATION before any image was processed.
    manager, client = service
    response = submit(client, [("NK-001.png", png_bytes()), ("NK-002.jpg", png_bytes())], "necklace")
    assert response.status_code == 202, response.text
    job_id = response.json()["jobId"]

    status = wait_terminal(client, job_id)
    assert status["status"] == "completed"
    assert status["progress"]["completed"] == 2 and status["progress"]["failed"] == 0
    assert status["productType"] == "necklace"
    assert status["batchId"] == "necklace-batch"

    record = runner_record(tmp_path, job_id)
    assert record["parsed"]["object_type"] == "generic"
    assert record["parsed"]["skip_background_removal"] is False
    # SAM 2 belongs to the Watch plugin only; Necklace does not request it.
    assert "--sam-checkpoint" not in record["argv"]

    results = client.get(f"/api/v1/jobs/{job_id}/results", headers=AUTH).json()
    assert results["productType"] == "necklace"
    assert results["batchId"] == "necklace-batch"
    assert {(o["inputName"], o["outputName"]) for o in results["outputs"]} == {("NK-001.png", "NK-001.png"), ("NK-002.jpg", "NK-002.png")}
    for output in results["outputs"]:
        downloaded = client.get(output["downloadUrl"], headers=AUTH)
        assert downloaded.status_code == 200
        assert Image.open(BytesIO(downloaded.content)).format == "PNG"


@pytest.mark.parametrize(
    ("product", "object_type", "uses_sam"),
    [
        ("watch", "watch", True),
        ("ring", "ring", False),
        ("bracelet", "bracelet", False),
        ("earring", "earring", False),
        ("gemstone", "generic", False),
    ],
)
def test_existing_product_types_keep_their_plugin_routing(tmp_path: Path, service, product, object_type, uses_sam):
    _manager, client = service
    response = submit(client, [("SKU-1.png", png_bytes())], product)
    assert response.status_code == 202, response.text
    job_id = response.json()["jobId"]
    assert wait_terminal(client, job_id)["status"] == "completed"
    record = runner_record(tmp_path, job_id)
    assert record["parsed"]["object_type"] == object_type
    assert ("--sam-checkpoint" in record["argv"]) is uses_sam
    assert client.get(f"/api/v1/jobs/{job_id}/results", headers=AUTH).json()["productType"] == product


@pytest.mark.parametrize("product", [_OMIT, None, "pendant", "Necklace", "anklet / chain"])
def test_missing_or_unfamiliar_product_type_does_not_drop_valid_images(tmp_path: Path, service, product):
    _manager, client = service
    response = submit(client, [("A.png", png_bytes()), ("B.webp", png_bytes())], product)
    assert response.status_code == 202, response.text
    job_id = response.json()["jobId"]
    status = wait_terminal(client, job_id)
    assert status["status"] == "completed"
    assert status["progress"]["completed"] == 2
    assert runner_record(tmp_path, job_id)["parsed"]["object_type"] == "generic"
    # Metadata is echoed exactly as supplied: never invented or rewritten.
    expected = None if product is _OMIT else product
    assert status["productType"] == expected
    assert client.get(f"/api/v1/jobs/{job_id}/results", headers=AUTH).json()["productType"] == expected


@pytest.mark.parametrize("product", ["", 7, ["necklace"], "x" * 65, "neck\nlace"])
def test_malformed_product_type_value_is_still_rejected(service, product):
    _manager, client = service
    response = submit(client, [("A.png", png_bytes())], product)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_CONFIGURATION"


def test_necklace_jobs_still_enforce_image_and_request_validation(tmp_path: Path):
    manager = make_manager(tmp_path, max_file_bytes=200)
    client = TestClient(create_app(manager, api_token="test-token"))
    corrupt = submit(client, [("NK-1.png", b"definitely not a png")], "necklace")
    assert corrupt.status_code == 400 and corrupt.json()["error"]["code"] == "INVALID_IMAGE"
    wrong_ext = submit(client, [("NK-1.txt", png_bytes())], "necklace")
    assert wrong_ext.status_code == 400 and wrong_ext.json()["error"]["code"] == "UNSUPPORTED_IMAGE"
    unsafe_name = submit(client, [("../NK-1.png", png_bytes())], "necklace")
    assert unsafe_name.status_code == 400
    oversized = submit(client, [("NK-1.png", png_bytes() + b"\0" * 400)], "necklace")
    assert oversized.status_code == 413 and oversized.json()["error"]["code"] == "FILE_LIMIT_EXCEEDED"
    collision = submit(client, [("NK-1.png", png_bytes()), ("NK-1.jpg", png_bytes())], "necklace")
    assert collision.status_code == 400 and collision.json()["error"]["code"] == "DUPLICATE_OUTPUT_NAME"
    bad_config = submit(client, [("NK-1.png", png_bytes())], "necklace", config={**BOTH, "upscaleFactor": 8})
    assert bad_config.status_code == 400 and bad_config.json()["error"]["code"] == "INVALID_CONFIGURATION"
    extra_key = client.post(
        "/api/v1/jobs", headers=AUTH,
        data={"manifest": json.dumps({"productType": "necklace", "config": BOTH, "runnerOptions": RUNNER_OPTIONS, "unexpected": 1})},
        files=[("files", ("NK-1.png", png_bytes(), "image/png"))],
    )
    assert extra_key.status_code == 400 and extra_key.json()["error"]["code"] == "INVALID_CONFIGURATION"
    unauthenticated = client.post("/api/v1/jobs", data={"manifest": "{}"})
    assert unauthenticated.status_code == 401
    assert not any((tmp_path / "jobs").glob("*/job.json"))
    manager.close()


def test_necklace_partial_failure_keeps_per_image_mapping_and_persisted_metadata(tmp_path: Path, service):
    manager, client = service
    response = submit(client, [("NK-OK.png", png_bytes()), ("fail.png", png_bytes())], "necklace")
    job_id = response.json()["jobId"]
    status = wait_terminal(client, job_id)
    assert status["status"] == "partially_failed"
    by_name = {image["inputName"]: image for image in status["images"]}
    assert by_name["NK-OK.png"]["status"] == "completed" and by_name["NK-OK.png"]["outputName"] == "NK-OK.png"
    assert by_name["fail.png"]["status"] == "failed" and by_name["fail.png"]["outputName"] is None
    results = client.get(f"/api/v1/jobs/{job_id}/results", headers=AUTH).json()
    assert [(o["inputName"], o["outputName"]) for o in results["outputs"]] == [("NK-OK.png", "NK-OK.png")]
    persisted = json.loads((tmp_path / "jobs" / job_id / "job.json").read_text())
    assert persisted["manifest"]["productType"] == "necklace"
    assert persisted["manifest"]["batchId"] == "necklace-batch"


def test_sam_requirement_stays_watch_specific_when_models_are_validated(tmp_path: Path, service):
    # A genuine product-specific requirement (the Watch plugin's SAM 2
    # checkpoint) must not turn into a rejection of other product types.
    manager, client = service
    manager.validate_models = True
    birefnet = tmp_path / "birefnet"
    birefnet.mkdir()
    for name in ("BiRefNet_dynamic.safetensors", "birefnet.py", "BiRefNet_config.py"):
        (birefnet / name).write_text("fixture")
    config = {**BOTH, "operation": "background_removal"}

    necklace = submit(client, [("NK-1.png", png_bytes())], "necklace", config=config)
    assert wait_terminal(client, necklace.json()["jobId"])["status"] == "completed"
    unknown = submit(client, [("X-1.png", png_bytes())], None, config=config)
    assert wait_terminal(client, unknown.json()["jobId"])["status"] == "completed"

    watch = submit(client, [("W-1.png", png_bytes())], "watch", config=config)
    watch_status = wait_terminal(client, watch.json()["jobId"])
    assert watch_status["status"] == "failed"
    assert watch_status["error"]["code"] == "SAM2_MODEL_MISSING"
