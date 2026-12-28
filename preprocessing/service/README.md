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

The same process also hosts a CPU-only **post-processing API** (compress,
remove shadows, trim necklace, pad, fit to canvas) under
`/api/v1/postprocessing/`. It has its own bearer token, job manager, data
directory and thread pool, independent of the GPU preprocessing queue, and can
be enabled and released on its own schedule; see
[Post-processing API v1](#post-processing-api-v1).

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

Preprocessing is product-type agnostic. `productType` is optional metadata for
downstream editing, not an eligibility rule: any value (for example
`necklace`, or a type this service has never seen) is accepted, stored
verbatim and echoed back as `productType` (with `batchId`) on the job status
and results manifest. It is never inferred, defaulted or rewritten; when it is
omitted the echo is `null`. When present it must be a 1–64 character string
without control characters. It only chooses the UBG plugin: `watch`, `ring`,
`bracelet` and `earring` use their own plugins; every other value, or none,
uses the generic plugin (Gemstone and Necklace included). Only `watch` uses
SAM 2, so `SAM2_MODEL_MISSING` applies to Watch jobs alone. Image validation
(format, size, pixel limits, file names) is the same for every product type.
Product-specific editing remains downstream. The API validates the complete current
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

## Post-processing API v1

CPU image operations specified in the post-processing handover document. They
are implemented here from that document's behaviour table, not from the
historical `post-scripts/` Python scripts.

**Authentication.** Post-processing routes require
`Authorization: Bearer $WPA_POSTPROCESSING_API_TOKEN`. That token is separate
from `WPA_PREPROCESSING_API_TOKEN`: neither opens the other API, so each can be
rotated independently. There is no fallback between them. While
`WPA_POSTPROCESSING_API_TOKEN` is unset, post-processing routes return
`503 AUTH_NOT_CONFIGURED` and preprocessing is unaffected (and the reverse).
`/health` stays unauthenticated.

- `POST /api/v1/postprocessing/jobs` — submit a job. `202` with `jobId`,
  `statusUrl`, `resultsUrl`; `200` with the existing job when the same request
  is resubmitted with its `clientJobKey`; `409 CLIENT_JOB_KEY_CONFLICT` when
  that key was used for a different request.
- `GET /api/v1/postprocessing/jobs/{job_id}` — status, per-image `status`,
  current `stage` (`fetch` → `process` → `save`) and progress counts
  (`total`, `completed`, `failed`, `skipped`, `terminal`).
- `POST /api/v1/postprocessing/jobs/{job_id}/cancel` — stops images that have
  not started; images already processing finish.
- `GET /api/v1/postprocessing/jobs/{job_id}/results` — `409 JOB_NOT_FINISHED`
  until terminal, then per-image outcomes and `outputs[]` (`artifactId`,
  `inputName`, `outputName`, `contentType`, `downloadUrl`, optional `metrics`).
- `GET /api/v1/postprocessing/jobs/{job_id}/results/{artifact_id}` — the output
  file, served with its `contentType`.

Primary request format, `application/json`, with sources fetched by URL:

```json
{
  "operation": "pad",
  "batchId": "batch-2026-12",
  "clientJobKey": "3c1f0a5e-…",
  "params": {},
  "images": [
    { "inputName": "R1;frontFullImage.png", "url": "https://cdn.example.com/r1-full.png",
      "params": { "top": 0, "bottom": 120 } }
  ]
}
```

Fallback format, `multipart/form-data`: a `manifest` field holding the same
JSON without `url` values, plus one `files` field per image whose filename
equals its `inputName`. The desktop Sandbox uses this form because its images
are local files.

| Operation | Job `params` | Per-image `params` | Behaviour |
| --- | --- | --- | --- |
| `compress` | `pngEffort` 1–10 (default 4); `format` optional, `"png"` only | none | Palette-quantised PNG through sharp/libvips: quality 98, dithering 1.0, zlib level 9, `pngEffort` as sharp's `effort`. Metrics `inputBytes`, `outputBytes`. See [PNG compression and licensing](#png-compression-and-licensing). |
| `remove_shadows` | `alphaThreshold` 0–255 (default 90) | none | Pixels with alpha below the threshold become fully transparent; rotate 90° clockwise; trim all four sides to the remaining alpha. If nothing visible remains (a fully transparent input, or every pixel below the threshold), the image is `skipped` and returned unchanged. |
| `trim_necklace` | none | none | Crop left, right and bottom to the alpha bounding box; the top stays at row 0. Metrics `width`, `height`. A fully transparent input is `skipped` and returned unchanged (metrics are its own size). |
| `pad` | none | `top`, `bottom` (integers ≥ 0, required) | Add transparent rows above and below; the original pixels are copied unchanged. `top = bottom = 0` returns the original unchanged, as `completed`. |
| `fit_to_canvas` | none | `targetWidthPx`, `targetHeightPx`, `canvasWidthPx` (integers ≥ 1, required) | Resize to the target with sharp's `resize(w, h, {fit: 'fill'})` (default lanczos3, premultiplied alpha; see [fit_to_canvas resizing](#fit_to_canvas-resizing)), then place on a transparent canvas `canvasWidthPx × targetHeightPx` at x = ⌊(canvas − target) / 2⌋, y = 0. A target wider than the canvas fails that image with `INVALID_PARAMS`. |

Every output is PNG (`image/png`), named `<input stem>.png`. Inputs may be
PNG, JPEG or WebP. EXIF orientation is never applied (matching the Sandbox):
pixels are used in their stored order.

"Returned unchanged" means the original bytes when the input is a PNG, and a
lossless PNG of exactly the decoded pixels when it is JPEG or WebP (outputs are
always PNG).

Image outcomes are `completed`, `failed` or `skipped`. A skipped image has an
output (its unchanged original), an `outputName`, and its reason in `error`;
it is not a failure. `error` is otherwise a plain string, `"CODE: message"`.
Job states are the same as preprocessing; a job with any failed image and at
least one completed or skipped image is `partially_failed`.

Error codes added by this API:

| Code | Scope | Meaning |
| --- | --- | --- |
| `UNSUPPORTED_OPERATION` | job (400) | Unknown `operation`. |
| `INVALID_PARAMS` | job (400) or image | Unknown or out-of-range parameter, including any `format` other than `"png"`. Per-image parameters fail only that image. |
| `CLIENT_JOB_KEY_CONFLICT` | job (409) | The `clientJobKey` belongs to an existing job submitted with a different request. Nothing is created. |
| `SOURCE_HOST_NOT_ALLOWED` | job (400) or image | A `url` host is not in the allow-list (job), or DNS/a redirect led to a disallowed or non-public address (image). |
| `SOURCE_FETCH_FAILED` | image | Connection error, timeout, non-2xx status or too many redirects. |
| `INVALID_IMAGE` | image | The bytes are not a decodable PNG/JPEG/WebP image. |

Existing codes reused here: `INVALID_REQUEST`, `INVALID_FILENAME`,
`EMPTY_BATCH`, `DUPLICATE_FILENAME`, `DUPLICATE_OUTPUT_NAME`,
`IMAGE_LIMIT_EXCEEDED` (413), `FILE_LIMIT_EXCEEDED` (per image),
`IMAGE_DIMENSIONS_EXCEEDED` (per image), `QUEUE_FULL` (429),
`JOB_NOT_FINISHED` (409), plus `URL_INPUT_UNAVAILABLE` (503) when no
allow-list is configured and `DEPENDENCY_MISSING` (per image) when `compress`
or `fit_to_canvas` cannot run Node.js/sharp.

**Source fetching and SSRF.** URL inputs are accepted only for hosts in
`WPA_POSTPROCESSING_ALLOWED_HOSTS`. Every name is resolved before connecting
and every resolved address must be public (not private, loopback, link-local,
reserved, multicast or IPv4-mapped equivalents); the connection is then made
to that checked address, with TLS SNI and certificate validation still against
the hostname. Redirects are followed manually (at most 5) and each hop is
checked against the same rules. URLs with credentials and HTTP proxies are
not supported; plain `http://` is refused unless `WPA_POSTPROCESSING_ALLOW_HTTP=1`. Downloads stop at the per-file limit.

**Idempotency.** `clientJobKey` maps to the first job submitted with it, for
as long as the service holds that job (including after a restart; until
retention cleanup removes it). Resubmitting the **same request** returns that
job with `200`, whatever its state, so a client can safely retry a submit
whose response was lost. The same key with a **different request** is refused
with `409 CLIENT_JOB_KEY_CONFLICT`. Requests are compared after defaults are
filled in (`{}` equals `{"pngEffort": 4}`) on: operation, `batchId`, job
params, every image entry in order (`inputName`, `url`, per-image params), the
input mode (URL or multipart), and for multipart the SHA-256 of each uploaded
file. Send a new key for each new logical job.

**Queue.** One bounded job queue (`WPA_POSTPROCESSING_MAX_PENDING_JOBS`) feeds a
thread pool of `WPA_POSTPROCESSING_WORKERS` threads, scheduled per image so one
large job does not hold every worker idle. Preprocessing GPU jobs use their own
executor and are never blocked by post-processing work, or the reverse.
Restart and retention behave as for preprocessing: unfinished jobs are marked
failed with `SERVICE_RESTARTED`, and outputs stay until every artifact has
been downloaded and the retention period has passed.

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

Post-processing has its own switch and its own token:

| Variable | Value | Purpose |
| --- | --- | --- |
| `WPA_SANDBOX_POSTPROCESSING_BACKEND` | `local` by default; `remote` to opt in | Runs Sandbox `compressorNew` (as `compress`, PNG) and `imageResizeNew` (as `pad`) on the service. Invalid values fail preflight and the step. |
| `WPA_POSTPROCESSING_SERVICE_TOKEN` | no default | Post-processing bearer token (the service's `WPA_POSTPROCESSING_API_TOKEN`). Required in remote mode; the preprocessing token is never used for post-processing. |
| `WPA_POSTPROCESSING_SERVICE_URL` | `WPA_PREPROCESSING_SERVICE_URL` | Optional. Set it if post-processing is served from a different address; otherwise the shared service URL is used. |

In remote mode the Sandbox uploads its local files with the multipart form,
200 images per job, validates every result, and writes outputs atomically.
Any failed image fails the step (and so would an unexpected skip: neither
`compress` nor `pad` skips); there is no local fallback.
`removeShadows`, `resizeGems`, and the measurement scripts stay local: the
service's `remove_shadows` rotates and trims, which the Sandbox Watch output
must not do, and the other scripts have no service operation. Padding sizes
and all measurements are computed in the Sandbox.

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

Post-processing API:

| Variable | Default | Purpose |
| --- | --- | --- |
| `WPA_POSTPROCESSING_API_TOKEN` | none | Bearer token for the post-processing routes only. They return `503 AUTH_NOT_CONFIGURED` until it is set. |
| `WPA_POSTPROCESSING_DATA_DIR` | `~/.local/state/wpa-postprocessing/jobs` | Post-processing job metadata, inputs and outputs (separate from preprocessing). |
| `WPA_POSTPROCESSING_NODE` | `node` on `PATH` (image: `/usr/local/bin/node`) | Node.js used for `compress` and the `fit_to_canvas` resize (sharp). |
| `WPA_POSTPROCESSING_ALLOWED_HOSTS` | empty | Comma-separated hosts the service may fetch from: `cdn.example.com`, `cdn.example.com:8443`, or `*.example.com` (subdomains only, not the apex). Empty disables URL input (`503 URL_INPUT_UNAVAILABLE`); multipart still works. |
| `WPA_POSTPROCESSING_ALLOW_HTTP` | `0` | `1` permits `http://` sources. For local or staging object stores only. |
| `WPA_POSTPROCESSING_ALLOW_PRIVATE_NETWORKS` | `0` | `1` permits allow-listed hosts that resolve to private or loopback addresses. For staging only; this removes the SSRF address check. |
| `WPA_POSTPROCESSING_FETCH_TIMEOUT_SECONDS` | `30` | Connect and read timeout per source request. |
| `WPA_POSTPROCESSING_WORKERS` | `4` | CPU worker threads (recommended 4–8). |
| `WPA_POSTPROCESSING_MAX_PENDING_JOBS` | `32` | Active plus queued post-processing jobs. |
| `WPA_POSTPROCESSING_MAX_IMAGES` | `200` | Images per job. |
| `WPA_POSTPROCESSING_MAX_FILE_BYTES` | `104857600` | Per-image byte limit for uploads and fetched sources. |
| `WPA_POSTPROCESSING_RETENTION_SECONDS` | `86400` | Minimum retention before cleanup of fully downloaded jobs. |

The per-image pixel limit is 100 megapixels. Multipart requests share
`WPA_PREPROCESSING_MAX_REQUEST_BYTES` as the total body limit.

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

Post-processing tests are CPU-only and use the same test requirements. The
`compress` and `fit_to_canvas` tests also need Node.js (18.17+) and sharp: in a
development checkout the repository's own `node_modules` provides sharp;
elsewhere run `npm ci` in `preprocessing/service/png_compress`. Without them
those tests are skipped with the reason shown.

```sh
PYTHONPATH=. python -m pytest -p no:cacheprovider -q preprocessing/service/tests/
```

`test_postprocessing_ops.py` covers each operation, `test_source_fetch.py` the
allow-list, DNS and redirect checks against a local HTTP server, and
`test_postprocessing_api.py` the routes, separate tokens, validation,
per-image failures and skips, idempotency and `409` conflicts, cancellation,
restart and queue independence (its sharp helper is a stand-in; real sharp
compression and resizing are tested in `test_postprocessing_ops.py`).

**Acceptance against the reference implementation.**
`tests/acceptance/` compares service output with the reference outputs the
API team provides. Put fixtures in
`tests/acceptance/fixtures/<operation>/{input/,expected/,cases.json}` or point
`WPA_POSTPROCESSING_FIXTURES_DIR` at them, then run
`pytest preprocessing/service/tests/acceptance`. Pixels are compared in RGBA
with colour under fully transparent pixels ignored. `compress` passes at a
mean channel difference of at most 2 and a PSNR of at least 38 dB; all other
operations must match exactly. Failing cases write difference images to
`WPA_POSTPROCESSING_ACCEPTANCE_REPORT_DIR`. The tests skip until fixtures
exist. Check a delivered fixture tree first with
`PYTHONPATH=. python -m preprocessing.service.tests.acceptance.harness /path/to/fixtures`.
See `tests/acceptance/README.md` for the layout and `cases.json` format.

The desktop end-to-end test starts this service with a given interpreter and
runs the Sandbox remote adapters against it:

```sh
WPA_TEST_SERVICE_PYTHON=/path/to/python npx vitest run tests/remotePostProcessingService.integration.test.ts
```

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
  -v /srv/wpa/postprocessing-jobs:/var/lib/wpa-postprocessing/jobs \
  -e WPA_POSTPROCESSING_API_TOKEN="$WPA_POSTPROCESSING_API_TOKEN" \
  -e WPA_POSTPROCESSING_ALLOWED_HOSTS="cdn.example.com" \
  wpa-preprocessing:local
```

The image sets `WPA_POSTPROCESSING_DATA_DIR=/var/lib/wpa-postprocessing/jobs`;
mount durable storage there as for preprocessing. Post-processing needs no GPU
or models. To scale it separately, run the same image with more
`WPA_POSTPROCESSING_WORKERS` behind its own route; the preprocessing GPU queue
is still per process. Post-processing has no deployment dependency on
preprocessing: it needs only its own token, data directory and (for URL
inputs) allow-list, and can be switched on whenever it is ready. A first Docker
stage (`node:22-bookworm-slim`) installs the helper's locked sharp 0.33.5 and
fails the build unless sharp reports libimagequant 2.4.1; Node and those
modules are copied into the service image. The Docker build has not been run
here.

### Staging (`minio.clouddeploy.in`)

Staging images are served from `https://minio.clouddeploy.in/testing`. Put
the host in deployment configuration only; `staging.postprocessing.env.example`
has the settings for `docker run --env-file`:

- `WPA_POSTPROCESSING_ALLOWED_HOSTS=minio.clouddeploy.in` (exact host, port
  443; sub-domains and other ports stay refused).
- `WPA_POSTPROCESSING_ALLOW_HTTP` and `WPA_POSTPROCESSING_ALLOW_PRIVATE_NETWORKS`
  unset or `0`. The endpoint is HTTPS and resolved to a public address
  (`74.225.175.221`) when checked on 2026-12-08 from a development machine,
  not from the deployment network. Verify from the service host with
  `getent hosts minio.clouddeploy.in`; if it resolves privately there, fetches
  fail with `SOURCE_HOST_NOT_ALLOWED` by design.
- `WPA_POSTPROCESSING_API_TOKEN` from the secret manager.

### PNG compression and licensing

`compress` runs sharp 0.33.5 (`png_compress/compress-png.mjs`, called by
`png_compressor.py`): `png({palette: true, quality: 98, compressionLevel: 9,
effort: pngEffort, dither: 1})` on the RGBA pixels the service decoded.

- **Why not the `imagequant` Python package** (used previously): its wrapper
  is BSD-3-Clause, but version 1.1.6 bundles libimagequant 2.15.1, which is
  GPL-3.0-or-later or commercial. It has been removed from the requirements.
- **sharp/libvips:** sharp is Apache-2.0; its prebuilt libvips
  (`@img/sharp-libvips-*` 1.0.4, libvips 8.15.3, LGPL-3.0-or-later, dynamically
  loaded) bundles libimagequant 2.4.1 from the `lovell/libimagequant` fork,
  which is BSD-2-Clause per the package's licence table. Check the running
  versions with `node preprocessing/service/png_compress/compress-png.mjs --probe`.
- **Quality:** on a real product image the sharp output was marginally
  better than the previous encoder (composited PSNR 37.5 vs 37.4 dB over
  white, 37.3 vs 37.2 dB over black; mean absolute difference 1.62 vs 1.70).
  256-colour quantisation is not mathematically lossless on images with
  smooth gradients and 256 alpha levels; that is the specified behaviour. On
  flat-colour product shapes it measured 56–58 dB. Tests check palette PNG
  output, zlib level 9, transparency, and the quality thresholds.
- Feeding sharp the decoded pixels gives output pixel-identical to sharp
  reading the file itself, which is how a JavaScript reference would call it.
- Cost: one short-lived Node process per image (about 0.1–0.15 s overhead),
  each limited to one libvips thread so `WPA_POSTPROCESSING_WORKERS` remains
  the CPU budget.
- **The desktop's local compressor uses this same code.**
  `postProcessing/compressorNew/runner.py` (and the standalone
  `post-scripts/compressorNew.py`) load `png_compressor.py` by path, decode
  with Pillow to RGBA as the service does, and call `compress_rgba` with
  `PNG_QUALITY`/`DEFAULT_PNG_EFFORT`, so local and remote output are
  byte-identical (`tests/test_local_compressor.py`). The module needs only the
  standard library at import, because the desktop's post-processing Python is
  only guaranteed to have Pillow. Locally the helper runs under
  `WPA_POSTPROCESSING_NODE`, or the desktop's own Electron binary with
  `ELECTRON_RUN_AS_NODE=1`, and resolves sharp from the repository's
  `node_modules`. Both paths call `require_bsd_quantiser()` first and refuse
  to compress (`DEPENDENCY_MISSING`) unless sharp loads and reports
  libimagequant 2.4.1; there is no fallback encoder.

### fit_to_canvas resizing

The resize runs in the same Node helper (`compress-png.mjs --resize`, called
by `SharpPngCompressor.resize`): sharp's `resize(w, h, {fit: 'fill', kernel:
'lanczos3'})` on the decoded RGBA, which is the call the Sandbox makes. It
replaced Pillow's `LANCZOS`, which matched sharp when shrinking (within 2
levels) but not when enlarging: libvips handles the image edges differently,
and the Sandbox's live check found edge alpha off by up to about 160. Tests
compare the service against sharp reading the PNG directly for enlarging,
shrinking and mixed sizes, and require an exact match. A resize to the same
size returns the pixels unchanged without starting Node (sharp does the same).
There is no Pillow fallback: without Node.js/sharp the image fails with
`DEPENDENCY_MISSING`. The quantiser check does not apply, since resizing does
not use libimagequant.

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
