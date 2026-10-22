# WPA preprocessing HTTP service

This package exposes the existing `preprocessing/UBG/electron_runner.py` as a
headless HTTP service. It does not import Electron, React, or Sandbox. The UBG
runner and product plugins remain the processing implementation. Sandbox keeps
orchestration, workflow state, per-image review/progress, and the existing
trim/rotate/resize post-step.

The service accepts a batch of image uploads and a JSON manifest. One service
process runs one UBG subprocess at a time; requests beyond the bounded queue
receive `429 QUEUE_FULL`. Each job has a UUID workspace. Job metadata and output
files are persisted under the configured data directory. A worker reloads the
models at the beginning of each job because the established UBG runner is a
job-scoped subprocess; the service does not keep a second inference engine or
duplicate the algorithms.

## API v1

All endpoints except `/health` require `Authorization: Bearer <token>`.

- `GET /health` — liveness and active/queued counts; no model paths or secrets.
- `POST /api/v1/jobs` — multipart form with a `manifest` JSON field and one or
  more repeated `files` image fields. Returns `202` and a `jobId`.
- `GET /api/v1/jobs/{job_id}` — status, actual runner stage events, image
  outcomes, and completed/failed counts.
- `POST /api/v1/jobs/{job_id}/cancel` — cooperative cancellation.
- `GET /api/v1/jobs/{job_id}/results` — terminal per-image outcomes and output
  manifest.
- `GET /api/v1/jobs/{job_id}/results/{artifact_id}` — retrieve one PNG artifact.

Example manifest (the config fields mirror Sandbox's current selected config):

```json
{
  "productType": "gemstone",
  "batchId": "batch-2026-01",
  "config": {
    "operation": "both",
    "upscaleFactor": 2,
    "trim": false,
    "rotate": 0,
    "resizeToHeight": null
  },
  "runnerOptions": {
    "analysisLongestSide": 1024,
    "refineForeground": false,
    "maskBlur": 0,
    "maskOffset": -2,
    "maskThreshold": null,
    "maskContrast": 1.0,
    "maskAntialiasScale": 1,
    "edgeMode": "sharpen",
    "edgeStrength": 1.0,
    "alphaSharpen": 0.0,
    "samMaxImageSize": 1024,
    "samPointsPerSide": 32,
    "samPointsPerBatch": 16,
    "samPredIouThresh": 0.8,
    "samStabilityScoreThresh": 0.92,
    "samMaxMasks": 32,
    "samMultimaskOutput": true
  }
}
```

Supported product types are `watch`, `ring`, `bracelet`, `earring`, and
`gemstone`. Gemstone uses UBG's existing generic preprocessing plugin; its
product-specific editing remains local. The API validates the complete current
Sandbox config, but the UBG subprocess applies `operation` and
`upscaleFactor`. Sandbox's existing post-step continues to apply `trim`,
`rotate`, and `resizeToHeight` locally after validated files are downloaded.
`runnerOptions` is the effective Balanced preset definition that the existing
Sandbox local runner resolves from the desktop's current persisted
preprocessing settings. The Sandbox UI does not independently select a preset;
this snapshot is sent to keep remote output aligned with the local runner.
`none` is currently handled by Sandbox's existing local copy path and does not
submit a remote job. Unsupported config properties are rejected.

Submission returns a response shaped like:

```json
{
  "jobId": "7b17f8c4-...",
  "status": "queued",
  "statusUrl": "/api/v1/jobs/7b17f8c4-...",
  "resultsUrl": "/api/v1/jobs/7b17f8c4-.../results"
}
```

Job states are `queued`, `processing`, `completed`, `partially_failed`,
`failed`, and `cancelled`. Per-image stage values come from the UBG NDJSON
progress protocol (`upscale`, `birefnet`, `sam`, `plugin`, `save`). A terminal
results manifest maps each `inputName` to the generated `<stem>.png` name and
an opaque download URL. Inputs must have unique basenames and output stems;
only PNG, JPEG, and WebP files are accepted. Service filenames are server
validated and server paths are never accepted from the client.

## Configuration

### Desktop Sandbox backend

Sandbox preserves its current local behavior unless explicitly switched:

| Variable | Value | Purpose |
| --- | --- | --- |
| `WPA_SANDBOX_PREPROCESSING_BACKEND` | `local` by default; `remote` to opt in | Selects the Sandbox UBG execution location. Invalid values fail the stage. |
| `WPA_PREPROCESSING_SERVICE_URL` | no default | Base URL for the internal service, e.g. `https://preprocessing.internal`. Required in remote mode. |
| `WPA_PREPROCESSING_SERVICE_TOKEN` | no default | Bearer token issued by IT for the service. Required in remote mode. |

Set these in the environment inherited by the Electron main process. Remote
mode uploads batch images and the exact Sandbox config plus the active global
Balanced runner-options snapshot. There is no local fallback on remote errors.
The Sandbox `none` operation remains its existing local copy path. Trim,
rotate, and resize stay in Sandbox after remote outputs are validated.

### Service process

The service reads these environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `WPA_PREPROCESSING_API_TOKEN` | none | Required bearer token. Protected API returns `503` until configured. |
| `WPA_PREPROCESSING_DATA_DIR` | `~/.local/state/wpa-preprocessing/jobs` | Job metadata, isolated inputs, and retained outputs. |
| `WPA_UBG_DIR` | repository `preprocessing/UBG` | Existing UBG code and `electron_runner.py`. |
| `WPA_PYTHON_EXECUTABLE` | service interpreter | Python executable used for the UBG subprocess. |
| `WPA_BIREFNET_MODEL_ROOT` | `$WPA_UBG_DIR/stage0/BiRefNet` | BiRefNet code/config/weight directory. Needed for `both` and `background_removal`. |
| `WPA_SAM_CHECKPOINT` | `$WPA_UBG_DIR/models/sam2/sam2.1_hiera_tiny.pt` | SAM 2 checkpoint. Needed for Watch background removal. |
| `WPA_REALESRGAN_MODEL_DIR` | `$WPA_UBG_DIR/models` | Real-ESRGAN checkpoint directory. Needed when upscale is selected. |
| `WPA_PREPROCESSING_MAX_PENDING_JOBS` | `8` | Maximum active plus queued jobs per service process. |
| `WPA_PREPROCESSING_MAX_IMAGES` | `200` | Maximum number of files in one request. |
| `WPA_PREPROCESSING_MAX_FILE_BYTES` | `104857600` | Per-image byte limit. |
| `WPA_PREPROCESSING_MAX_REQUEST_BYTES` | `5368709120` | Total multipart body limit. |
| `WPA_PREPROCESSING_RETENTION_SECONDS` | `86400` | Minimum retention before safe cleanup; outputs remain while any artifact is un-retrieved. |

Missing models fail the job with a specific model error. Upscale-only jobs do
not require BiRefNet or SAM 2. SAM 2 is only loaded by the existing Watch
plugin. Model files are not included in the Docker image or Git. Keep the
checkpoint files in an access-controlled model store and mount them read-only
to the service. The BiRefNet directory must contain
`BiRefNet_dynamic.safetensors`, `birefnet.py`, and `BiRefNet_config.py`.

## Local development

From the repository root, prepare an isolated Python environment and install
the service requirements. For CPU-only API tests, install the lightweight test
requirements instead; no real model execution is needed because tests use a
fake headless runner.

```sh
python3 -m venv .venv-preprocessing-service
. .venv-preprocessing-service/bin/activate
python -m pip install -r preprocessing/service/test-requirements.txt
export WPA_PREPROCESSING_API_TOKEN='use-a-local-development-secret'
uvicorn preprocessing.service.app:app --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/health
```

Do not use the full CUDA requirements file on a desktop environment unless its
PyTorch platform matches. `preprocessing/service/tests/test_service.py` tests
the HTTP contract with fake runner/model paths and does not run inference. For
the processing dependencies, install `preprocessing/service/requirements.txt`
with the CUDA-compatible constraints for the target machine.

## Ubuntu + NVIDIA T4 deployment

The Docker build context is the repository root. The image uses the PyTorch
2.5.1 CUDA 12.1 development base, the repository UBG dependency set, and
`protobuf>=4.25.8,<5`. SAM 2's CUDA extension is compiled with errors treated as
build failures, preserving its existing post-processing path. The runtime host
still needs a working NVIDIA driver and NVIDIA Container Toolkit. This
repository has not been built or run on T4 hardware; validate driver/runtime
compatibility, memory use, and actual model outputs on the target instance
before production.

```sh
docker build -f preprocessing/service/Dockerfile -t wpa-preprocessing:local .
docker run --rm --gpus all \
  --name wpa-preprocessing \
  -p 127.0.0.1:8000:8000 \
  -e WPA_PREPROCESSING_API_TOKEN="$WPA_PREPROCESSING_API_TOKEN" \
  -v /srv/wpa/models/birefnet:/models/birefnet:ro \
  -v /srv/wpa/models/sam2:/models/sam2:ro \
  -v /srv/wpa/models/realesrgan:/models/realesrgan:ro \
  -v /srv/wpa/preprocessing-jobs:/var/lib/wpa-preprocessing/jobs \
  wpa-preprocessing:local
```

Use one Uvicorn process/one container per GPU until measured otherwise; each
process owns one serialized GPU queue. Ensure the host job directory is
writable by the container's service UID `10001`. Keep the data volume on durable
storage with sufficient free space and restrictive permissions. Configure a reverse
proxy or private network path with TLS, request-size limits compatible with
the service, and an IT-managed secret source. Do not expose port 8000 to the
public internet. Rotate the bearer token through the secret manager. Copy
weights through the approved secure model-transfer channel, verify checksums,
and do not place them in the repository or Docker build context.

## Dependency and packaging notes

The Python service dependencies reuse `preprocessing/UBG/requirements.txt` to
avoid a second processing stack. `constraints-cu121.txt` fixes the PyTorch
CUDA 12.1 line and protobuf compatibility constraint for the intended image;
the other upstream UBG entries are still inherited from that requirements
file rather than a complete transitive lock. Pin and review those dependencies
in the deployment build pipeline before treating image rebuilds as
bit-for-bit reproducible. Packaged desktop builds are not involved: remote mode
uses only the configured HTTP URL and token. Sandbox remains local by default.
