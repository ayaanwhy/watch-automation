from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from preprocessing.service.app import create_app
from preprocessing.service.job_manager import JobManager


def make_manager(tmp_path: Path, *, max_file_bytes: int = 1_000_000) -> JobManager:
    ubg = tmp_path / "ubg"
    ubg.mkdir()
    runner = '''import argparse, json, shutil, sys
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--input-dir"); p.add_argument("--output-dir"); p.add_argument("--object-type")
p.add_argument("--scale-factor"); p.add_argument("--output-suffix", default=".png")
p.add_argument("--skip-background-removal", action="store_true")
a, _ = p.parse_known_args()
in_dir, out_dir = Path(a.input_dir), Path(a.output_dir)
(out_dir.parent / "runner-args.json").write_text(json.dumps({"parsed": vars(a), "argv": sys.argv}))
files = sorted(in_dir.iterdir())
for index, path in enumerate(files, 1):
    if path.stem == "fail":
        print(json.dumps({"type":"progress","index":index,"total":len(files),"image":path.name,"stage":"upscale","status":"start"}), flush=True)
        print(json.dumps({"type":"error","index":index,"total":len(files),"image":path.name,"error":"fixture failure"}), flush=True)
        continue
    stage = "upscale" if a.scale_factor != "1" else "birefnet"
    print(json.dumps({"type":"progress","index":index,"total":len(files),"image":path.name,"stage":stage,"status":"start"}), flush=True)
    if path.stem == "invalid":
        (out_dir / (path.stem + a.output_suffix)).write_bytes(b"not an image")
    else:
        shutil.copyfile(path, out_dir / (path.stem + a.output_suffix))
    print(json.dumps({"type":"complete","index":index,"total":len(files),"image":path.name}), flush=True)
print(json.dumps({"type":"done","summary":{"total":len(files),"succeeded":sum(path.stem != "fail" for path in files),"failed":sum(path.stem == "fail" for path in files)}}), flush=True)
raise SystemExit(2 if any(path.stem == "fail" for path in files) else 0)
'''
    (ubg / "electron_runner.py").write_text(runner, encoding="utf-8")
    return JobManager(
        data_dir=tmp_path / "jobs",
        ubg_dir=ubg,
        birefnet_model_root=tmp_path / "birefnet",
        sam_checkpoint=tmp_path / "sam.pt",
        realesrgan_model_dir=tmp_path / "esrgan",
        validate_models=False,
        max_file_bytes=max_file_bytes,
        retention_seconds=3600,
    )


def png_bytes() -> bytes:
    from io import BytesIO

    output = BytesIO()
    Image.new("RGBA", (5, 4), (10, 20, 30, 255)).save(output, format="PNG")
    return output.getvalue()


def wait_terminal(client: TestClient, job_id: str) -> dict:
    for _ in range(100):
        response = client.get(f"/api/v1/jobs/{job_id}", headers={"Authorization": "Bearer test-token"})
        assert response.status_code == 200
        body = response.json()
        if body["status"] in {"completed", "partially_failed", "failed", "cancelled"}:
            return body
        time.sleep(0.02)
    raise AssertionError("job did not finish in time")


def submit(client: TestClient, files: list[tuple[str, bytes]], config: dict | None = None, product: str = "gemstone"):
    manifest = {"productType": product, "batchId": "batch-1", "config": config or {
        "operation": "upscale", "upscaleFactor": 4, "trim": True, "rotate": 90, "resizeToHeight": 512,
    }, "runnerOptions": {
        "analysisLongestSide": 1024, "refineForeground": False, "maskBlur": 0, "maskOffset": -2,
        "maskThreshold": None, "maskContrast": 1.0, "maskAntialiasScale": 1, "edgeMode": "sharpen",
        "edgeStrength": 1.0, "alphaSharpen": 0.0, "samMaxImageSize": 1024, "samPointsPerSide": 32,
        "samPointsPerBatch": 16, "samPredIouThresh": 0.8, "samStabilityScoreThresh": 0.92,
        "samMaxMasks": 32, "samMultimaskOutput": True,
    }}
    return client.post(
        "/api/v1/jobs",
        headers={"Authorization": "Bearer test-token"},
        data={"manifest": json.dumps(manifest)},
        files=[("files", (name, content, "image/png")) for name, content in files],
    )


def test_health_and_authentication(tmp_path: Path):
    manager = make_manager(tmp_path)
    client = TestClient(create_app(manager, api_token="test-token"))
    assert client.get("/health").json()["apiVersion"] == "v1"
    assert client.get("/api/v1/jobs/missing").status_code == 401
    manager.close()


def test_submission_propagates_config_progress_and_results_mapping(tmp_path: Path):
    manager = make_manager(tmp_path)
    client = TestClient(create_app(manager, api_token="test-token"))
    response = submit(client, [("SKU-1.png", png_bytes()), ("SKU-2.png", png_bytes())], config={
        "operation": "both", "upscaleFactor": 4, "trim": True, "rotate": 90, "resizeToHeight": 512,
    })
    assert response.status_code == 202
    job_id = response.json()["jobId"]
    status = wait_terminal(client, job_id)
    assert status["status"] == "completed"
    assert status["progress"] == {"total": 2, "completed": 2, "failed": 0, "terminal": 2, "currentImage": None, "currentStage": None}
    record = json.loads((tmp_path / "jobs" / job_id / "runner-args.json").read_text())
    args = record["parsed"]
    assert args["object_type"] == "generic"
    assert args["scale_factor"] == "4"
    assert args["skip_background_removal"] is False
    assert "--edge-mode" in record["argv"] and record["argv"][record["argv"].index("--edge-mode") + 1] == "sharpen"
    assert "--analysis-longest-side" in record["argv"] and record["argv"][record["argv"].index("--analysis-longest-side") + 1] == "1024"
    assert manager.get(job_id).manifest["config"]["resizeToHeight"] == 512
    result = client.get(f"/api/v1/jobs/{job_id}/results", headers={"Authorization": "Bearer test-token"})
    assert result.status_code == 200
    assert {output["inputName"] for output in result.json()["outputs"]} == {"SKU-1.png", "SKU-2.png"}
    artifact = result.json()["outputs"][0]
    downloaded = client.get(artifact["downloadUrl"], headers={"Authorization": "Bearer test-token"})
    assert downloaded.status_code == 200
    assert Image.open(__import__("io").BytesIO(downloaded.content)).size == (5, 4)
    assert manager.get(job_id).outputs[artifact["artifactId"]]["retrieved"] == "true"
    manager.close()


def test_partial_failure_and_isolated_workspaces(tmp_path: Path):
    manager = make_manager(tmp_path)
    client = TestClient(create_app(manager, api_token="test-token"))
    first = submit(client, [("ok.png", png_bytes()), ("fail.png", png_bytes())])
    second = submit(client, [("other.png", png_bytes())])
    id1, id2 = first.json()["jobId"], second.json()["jobId"]
    result1 = wait_terminal(client, id1)
    result2 = wait_terminal(client, id2)
    assert result1["status"] == "partially_failed"
    assert result1["progress"]["completed"] == result1["progress"]["failed"] == 1
    assert next(i for i in result1["images"] if i["inputName"] == "fail.png")["error"] == "fixture failure"
    assert result2["status"] == "completed"
    assert manager.get(id1).workspace != manager.get(id2).workspace
    assert manager.get(id1).workspace.parent == manager.get(id2).workspace.parent
    manager.close()


def test_rejects_invalid_manifest_and_uploads(tmp_path: Path):
    manager = make_manager(tmp_path, max_file_bytes=8)
    client = TestClient(create_app(manager, api_token="test-token"))
    oversized = submit(client, [("large.png", png_bytes())])
    assert oversized.status_code == 413
    invalid = submit(client, [("unsafe.png", png_bytes())], config={"operation": "upscale", "upscaleFactor": 8, "trim": False, "rotate": 0, "resizeToHeight": None})
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "INVALID_CONFIGURATION"
    wrong_extension = submit(client, [("notes.txt", b"not an image")])
    assert wrong_extension.status_code == 400
    manager.close()


def test_missing_required_model_is_reported_as_actionable_job_error(tmp_path: Path):
    manager = make_manager(tmp_path)
    manager.validate_models = True
    client = TestClient(create_app(manager, api_token="test-token"))
    response = submit(client, [("SKU.png", png_bytes())])
    body = wait_terminal(client, response.json()["jobId"])
    assert body["status"] == "failed"
    assert body["error"]["code"] == "REALESRGAN_MODEL_MISSING"
    assert "WPA_REALESRGAN_MODEL_DIR" in body["error"]["message"]
    manager.close()


def test_runner_startup_and_invalid_output_are_reported_per_job(tmp_path: Path):
    manager = make_manager(tmp_path)
    manager.python_executable = str(tmp_path / "missing-python")
    client = TestClient(create_app(manager, api_token="test-token"))
    response = submit(client, [("SKU.png", png_bytes())])
    failed = wait_terminal(client, response.json()["jobId"])
    assert failed["error"]["code"] == "RUNNER_START_FAILED"
    manager.close()

    other_root = tmp_path / "other"
    other_root.mkdir()
    manager2 = make_manager(other_root)
    client2 = TestClient(create_app(manager2, api_token="test-token"))
    response2 = submit(client2, [("invalid.png", png_bytes())])
    output_failed = wait_terminal(client2, response2.json()["jobId"])
    assert output_failed["status"] == "failed"
    assert output_failed["images"][0]["stage"] == "save"
    assert "valid image" in output_failed["images"][0]["error"]
    manager2.close()
