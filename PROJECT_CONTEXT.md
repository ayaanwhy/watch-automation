# PROJECT_CONTEXT.md — Handoff Context for Coding Agents

> **Purpose:** a durable technical briefing for another coding agent (e.g. Codex) taking over this repository. It describes the project as verified in the current working tree; this checkout may contain uncommitted changes. The implementation state was refreshed on 2026-10-19.
>
> **Authority rule:** where this document, `README.md`, `PROJECT_BRIEF.md`, `PROJECT_SPEC.md`, `IMPLEMENTATION_PLAN.md`, the Sandbox plan docx/md, or code comments disagree with the code, **the code wins**. Several comments in the repo are stale (see §22). Verify before relying on any single claim here that you are about to act on.
>
> **Originally written on 2026-10-05; refreshed for Gemstone on 2026-10-14 and the preprocessing service on 2026-10-19.** Nothing in this document is a plan for new work. The "next architectural direction" (§23) is stated only as direction.

---

## Table of contents

1. Project overview
2. Current architecture
3. Legacy workflow
4. Sandbox workflow
5. Automation Engine
6. Processing pipelines by product
7. Preprocessing
8. Editing
9. Post-processing
10. Temporary Batch input contract
11. Measurements and product metadata
12. Watch AI detection
13. Concurrency
14. Progress / events
15. Review / approval
16. Retry system
17. Persistence and recovery
18. External dependencies
19. Packaging / deployment reality
20. Testing
21. Architectural decision log
22. Known limitations / technical debt
23. Current state
24. How to work safely in this repository

---

## 1. Project overview

### What it is

**WatchAutomation / WPA ("Watch Processing Automation Tool")**, window title **"VTO Automation"**, npm package `@wpa/desktop`. A local-first **Electron desktop app** that prepares jewellery/watch product photography for a **Virtual Try-On (VTO)** platform: raw photos → standardized, transparent, correctly-scaled PNG assets (with consistent shadows) plus some measurement data.

It started as a Watch-only tool (scale the dial to its true mm width, splice/compress straps, centre on a 2000×2000 canvas, drop shadow) and grew product lines: **Ring, Bracelet, Earring** (Python runners), **Gemstone** (shared Legacy and Sandbox Editing runner), with **Necklace** modelled but having no pipeline.

### Two coexisting products inside one app

| | **Legacy** ("Core") | **Sandbox** |
|---|---|---|
| Entry model | User picks Input/Output folders (+ spreadsheet for Watch/Earring/Gemstone as required by the module) | User picks a **Temporary Batch** (from a Sandbox API — currently a mock — or a local-Legacy-batch test bridge) and one **Universal Configuration** |
| Workflow | Manual/Automatic per module: Preprocessing, Watch annotation + processing queue, Ring & Bracelet console, Earring console, each tracked as a **Batch** with **Stages** | One **SandboxRun** drives every product type in the batch end-to-end: Preprocessing → Editing → Post-processing → **Unified Final Review** → approve/reject + handoff |
| Human-in-the-loop | Watch: operator places (or confirms AI-predicted) boundary guides; other products: review in Batch Details | Fully automatic processing; the human checkpoint is **Final Review** |
| Persistence | `userData/batches/` (Batch/Stage registry), session files, preferences | `userData/sandbox-runs/` (SandboxRun registry + per-run workspace) — but each SandboxRun product pipeline *also* creates an ordinary Legacy Batch record underneath |
| Status | Production logic, treated as frozen unless explicitly reopened | Active development area |

"Core" and "Legacy" are used interchangeably in conversation for the non-Sandbox app. Code/comment vocabulary is "Legacy".

### How the pieces relate

```
Renderer (React)                         Electron main process
  Legacy screens ──IPC──► ipc/*Handlers ─► services/* / shared Gemstone handler ─► Python runners  ┐
  Sandbox screens ─IPC──► ipc/sandboxHandlers (thin transport adapter)                      │ same runner singletons
                                │                                                           │ and queues are shared
                                ▼                                                           │
                    sandbox/engine/automationEngine.ts  ← "Automation Engine" interface     │
                                │                                                           │
                    sandbox/sandboxOrchestrator.ts (job lifecycle + per-product pipeline)  ─┘
                                │
          ┌─────────────────────┼───────────────────────────────┐
          ▼                     ▼                               ▼
   preprocessing           editing                        post-processing
   (local UBG / remote     (Python runners; Watch =       (headless Python wrappers in
    HTTP service / sharp)   AI API + @wpa/processing)       postProcessing/ via adapters)
                                │
                  external: Watch boundary-detection API (HTTPS)
```

- **`packages/processing`** (`@wpa/processing`): pure TypeScript, no React/Electron — the Watch processing engine (splice → scale → compress/centre → shadow → export) plus data/spreadsheet helpers. Called by the Electron main process (and a Phase-0 CLI).
- **Electron app** (`apps/desktop`): renderer (React), preload bridge, main-process services/IPC.
- **Python pipelines** (`preprocessing/`, `postProcessing/`, `post-scripts/`): spawned as subprocesses; communication is NDJSON on stdout (preprocessing/editing runners, including shared Gemstone Editing) or a final `RESULT_JSON:` line (most post-processing wrappers). An optional standalone FastAPI process accepts image uploads and wraps only the existing UBG runner.
- **Sandbox**: a second workflow built on top of the same runners; its Automation Engine API/state orchestration avoids renderer and window transport, with Electron IPC as a client. The implementation still imports Electron IPC handler modules for direct main-process runner access; it is not independently decoupled from Electron (§5).
- **External services:** the Watch boundary-detection API (`watchdialcoord.clouddeploy.in`) and, only when Sandbox remote preprocessing is explicitly enabled, the separately deployed preprocessing HTTP service. The "Sandbox API" (Temporary Batches, editors, QA/manual handoff) **does not exist yet** — only `MockSandboxApiClient`.

### Major workflows (user-visible)

1. **Preprocessing (Legacy):** upscale + background removal (+ product plugin) over a folder; optional hand-off "Continue to Watch Processing" (trim + rotate 90° CCW into a `<output> - WatchReady` folder).
2. **Watch Processing (Legacy):** batch setup (input folder + spreadsheet + output folder) → annotate each image (splice/scale guides; AI-prefilled in Automatic mode) → processing queue → `SKU;frontImage.png`.
3. **Ring & Bracelet / Earring / Gemstone consoles (Legacy):** run product-specific editing runners over preprocessed folders; Batch Details for review/needs-fixing flags; Hoop Manual boundary editor. Gemstone uses the same shared five-substage pipeline as Sandbox (§6).
4. **Sandbox run:** select Temporary Batch → Universal Configuration → Start → live progress panel → Final Review → approve (QA handoff) / reject (manual-editor handoff). Individual failed images can be retried.

---

## 2. Current architecture

### Layering

```
Renderer (apps/desktop/src)
  → window.api.invoke(channel, payload) / window.api.on(channel, listener)   [preload.ts; typed only via src/types/electron.d.ts]
  → Electron IPC (apps/desktop/electron/ipc/*Handlers.ts)                   [thin; "logic lives in services/"]
  → Main-process services (apps/desktop/electron/services/*)                 [registries, runners, detection, prefs]
  → Automation Engine (apps/desktop/electron/sandbox/…)                      [Sandbox execution]
  → Python subprocesses / @wpa/processing (TS) / sharp / external HTTPS
  → Artifacts (workspace dirs) + persisted state (JSON registries)
```

Responsibility classification:

| Concern | Where |
|---|---|
| **UI** | `apps/desktop/src/**` (React 18, hand-rolled navigation in `App.tsx` — no router lib; CSS modules) |
| **Orchestration** | `electron/sandbox/sandboxOrchestrator.ts` (Sandbox); renderer job contexts + `useSubprocessJob` queues (Legacy) |
| **Processing** | Python runners (`preprocessing/**`, `postProcessing/**`), optional standalone FastAPI service (UBG preprocessing wrapper plus CPU post-processing operations), `packages/processing` (Watch), sharp-based steps inside the Sandbox preprocessing pipeline |
| **Persistence** | `electron/services/batchRegistry.ts` (Legacy Batch/Stage), `electron/sandbox/sandboxRunRegistry.ts` (SandboxRun), `services/atomicFile.ts` |
| **Adapters** | `sandbox/sandboxPostProcessing/*Adapter.ts` (script → engine contract), `sandbox/processingBackend.ts` (runner seam), `ipc/sandboxHandlers.ts` (engine → renderer transport) |
| **External dependencies** | Watch API (HTTPS), optional preprocessing/post-processing service (HTTPS/private network), local/service Python envs, model files (BiRefNet/SAM2/Real-ESRGAN, PixelForge ONNX), `sharp` native module |

### Directory map (what each important area is *for*)

```
/
├─ apps/desktop/                      Electron app (package @wpa/desktop; electron-vite)
│  ├─ electron/
│  │  ├─ main.ts                      App bootstrap: reconcileBatchesOnStartup → engine.recoverInterruptedJobs → hydrate prefs → register handlers → window
│  │  ├─ preload.ts                   contextBridge: window.api.invoke/on
│  │  ├─ logger.ts                    NDJSON logs in userData/logs/wpa-YYYY-MM-DD.log (14-day retention)
│  │  ├─ ipc/                         One *Handlers.ts per feature (thin). sandboxHandlers.ts = Sandbox transport adapter
│  │  ├─ services/                    Legacy + shared main-process logic (see below)
│  │  └─ sandbox/                     Sandbox + Automation Engine (see §4/§5)
│  │     ├─ engine/                   automationEngine.ts (interface), events.ts (bus), progress.ts, stagePlan.ts, failures.ts, sourceProbe.ts, runtime.ts (host seam), README.md
│  │     ├─ sandboxOrchestrator.ts    Job lifecycle + per-product pipeline + Retry Image (1087 lines — the engine core)
│  │     ├─ sandboxPreprocessingPipeline.ts / remotePreprocessingClient.ts / sandboxNonePreprocessing.ts
│  │     ├─ sandboxEditingPipeline.ts Ring/Bracelet/Earring/Watch/Gemstone editing dispatch + Watch headless loop
│  │     ├─ sandboxPostProcessing/    registry, contracts, runner, scriptSubprocess, 7 real adapters, unavailableAdapter, `remotePostProcessing.ts` (opt-in service backend)
│  │     ├─ sandboxReviewService.ts   Final Review assembly + approve/reject
│  │     ├─ sandboxRunRegistry.ts     SandboxRun persistence
│  │     ├─ sandboxWorkspace.ts       Per-run workspace paths, safeSegment/assertWithinDir
│  │     ├─ sandboxPreflight.ts       Pre-run readiness checks
│  │     ├─ sandboxApiClient.ts       SandboxApiClient interface + MockSandboxApiClient (only impl)
│  │     ├─ temporaryBatchResolver.ts / localLegacyBatchSource.ts   Temporary Batch id → detail; local-Legacy test bridge
│  │     ├─ processingBackend.ts      Direct (in-process) handle on the Legacy runners
│  │     └─ waitForJobDone.ts         Bridges runner done/progress events to awaitable/observable
│  ├─ src/
│  │  ├─ App.tsx, screens/, components/, context/, hooks/, lib/, constants/, types/   Legacy UI
│  │  ├─ context/AnnotationContext.tsx + detectionController.ts   Watch annotation state + AI detection state machine
│  │  └─ sandbox/{components,context,constants,hooks,lib,screens,types}/   Sandbox UI + shared Sandbox types (types/ and lib/ are renderer-and-main shared, pure)
│  └─ electron.vite.config.ts, out/ (build output, gitignored), dist/
├─ packages/processing/               @wpa/processing — pure TS Watch engine + data layer
│  └─ src/{processing,data,types}/    processWatch, spliceEngine, scalingEngine, compressionEngine, exportEngine, shadowEngine; spreadsheetParser, skuMatcher, imageDiscovery, productMetadata
├─ preprocessing/
│  ├─ UBG/                            Universal Background-removal pipeline (BiRefNet + SAM2 + Real-ESRGAN + per-category plugins); electron_runner.py
│  ├─ service/                        Optional standalone FastAPI service: UBG preprocessing jobs + CPU post-processing API (`postprocessing_*.py`, `source_fetch.py`), API tests, acceptance harness, Docker/deployment files
│  ├─ RingBracelet/                   runner.py, shank_mask.py (bracelet CV), ring_mask.py (unused experimental), ring_segmentation/ (PixelForge-derived, Ring only)
│  ├─ Earring/                        runner.py, hoop_mask.py (placeholder detector)
│  ├─ runner_base.py, shadow.py, shadow_preview.py   Shared NDJSON/batch loop and shadow engine
├─ postProcessing/<script>/runner.py  Headless runners/adapters; includes shared Gemstone, rotateGems, and resizeGems implementations
├─ post-scripts/                      Original personal scripts; Gemstone app entry points call shared functions rather than their interactive mains (rotate/resize delegate to shared helpers)
├─ pixelForge/                        Coworker's complete ring/gem segmentation service project, tracked in git as REFERENCE ONLY (153 files incl. 58 MB of ONNX). Not imported at runtime.
├─ sampledata/                        Local fixtures (gitignored directory; 1688KM11.png is tracked from an earlier commit)
├─ tests/                             Vitest suites — see §20
├─ scripts/ benchmarks/ src/cli/      Phase-0 CLI and benchmark harness
└─ PROJECT_SPEC.md / IMPLEMENTATION_PLAN.md / PROJECT_BRIEF.md / README.md / CLAUDE.md / VTO_Automation_Sandbox_Implementation_Plan.{md,docx}
```

`electron/services/` (Legacy + shared): `batchRegistry.ts`+`batchModel.ts` (Batch/Stage registry), `subprocessRunner.ts`+`subprocessProtocol.ts` (generic Python job runner + NDJSON protocol), `pythonResolver.ts`, `boundaryDetection.ts` (Watch AI client), `boundaryEndpointPrefs.ts`, `singleFlightQueue.ts`, `workflowPreparation.ts` (trim/rotate handoff, `computeAlphaBoundingBox`, `mapWithConcurrency`), `imageRotation.ts`, `shadowProfileDefinitions.ts`, `preprocessingPresetDefinitions.ts`, `thumbnailCache.ts`, `folderHistory.ts`, `atomicFile.ts`.

### Build/run commands (verified in this repo)

- Dev app: `cd apps/desktop && npx electron-vite dev`
- Type check: `cd apps/desktop && npx tsc --noEmit` (the **tests/ directory is not covered** by this tsconfig; running `tsc` from the repo root errors on tests — that is expected)
- Tests: `npx vitest run` from repo root (`vitest.config.ts`: node env, globals, 20 s test timeout, `resolve.conditions: ['require']` so `@wpa/processing` subpaths resolve)
- Build: `cd apps/desktop && npx electron-vite build`
- Standalone service API tests (no GPU/model inference): install `preprocessing/service/test-requirements.txt` in an isolated Python venv, then run `PYTHONPATH=. python -m pytest -p no:cacheprovider preprocessing/service/tests/` from repo root (preprocessing and post-processing API tests; the acceptance tests skip without fixtures).
- Local service smoke: set `WPA_PREPROCESSING_API_TOKEN` and run `PYTHONPATH=. python -m uvicorn preprocessing.service.app:app --host 127.0.0.1 --port 8000`; `GET /health` does not require auth. Full UBG jobs require the separate service processing dependencies and model files.
- **Trap:** the app and tests that go through `@wpa/processing` from `apps/desktop` resolve it to the **prebuilt `packages/processing/dist/index.cjs`** (package `exports` only declares `require`). After editing `packages/processing/src/**` you must rebuild: `cd packages/processing && npx tsup`. `dist/` is gitignored. Tests that import `../packages/processing/src/index.js` directly (e.g. `processingPipeline.test.ts`) use source and do not need the rebuild — so a stale `dist` can make tests pass while the app is wrong.

---

## 3. Legacy workflow

> **Legacy is production logic. Do not modify it casually.** The Phase 0 processing engine (`packages/processing`) was frozen after verification; later phases were additive. The repo's `CLAUDE.md`/`AGENTS.md` mandate: one phase at a time, explain architecture → list files → identify risks → **wait for approval** → implement → explain/how-to-test/assumptions → stop. (Note: `CLAUDE.md` is listed in `.gitignore`; the rules also appear in `AGENTS.md`.)

### Batch/Stage model (shared by Legacy and, underneath, Sandbox)

- A **Batch** (`src/types/batch.ts`) is an execution-history item with an ordered `pipeline` of **Stages** (`StageType = 'preprocessing' | 'watch' | 'editing' | 'qa' | 'export'`). Stage statuses: `not_started | configuring | queued | running | completed | failed | cancelled`. Batch statuses: `draft | queued | in_progress | completed | failed | cancelled`. `BatchMode`: `testing | production` (separate numbering).
- Per-image outcomes are `StageImageRecord { name, status, outputPath, assets?, error, durationMs, needsFixing?, reviewStage?, reviewReason?, technicalMessage?, errorCode?, failedStage? }`. Assets include the standard front/compare/detected paths plus Gemstone `initialTrim` and `correctedImage`. `needsFixing` is the existing review flag (image stays `completed` and is excluded from succeeded counts); Gemstone uses it for tilt-correction review while retaining machine reason/stage details.
- Persisted by `batchRegistry.ts` under `userData/batches/` (index + one detail file per batch, atomic writes, corrupt files quarantined, index rebuilt from details). `reconcileBatchesOnStartup()` marks stages left `running`/`queued` by a crash as interrupted.
- `BatchProductType = 'watch' | 'ring' | 'bracelet' | 'earring' | 'gemstone' | 'generic'`. `batchModel.computeProductType()` recognizes Gemstone from both preprocessing `config.objectType` and Editing `config.product`, so the product classification persists through its Editing stage.

### Preprocessing (Legacy)

Spawns `preprocessing/UBG/electron_runner.py` via the singleton `preprocessRunner` (`ipc/preprocessHandlers.ts`). Operations: background removal and/or upscale (1×/2×/4× UI; factor only when upscale included), product type selector (includes Gemstone), SAM2 tuning in Settings. Cooperative cancel (stdin `{"cmd":"cancel"}`; checkpoints only between images/stages). Optional **hand-off to Watch**: `workflowPreparation.prepareForEditingHandoff` trims to alpha bbox, rotates (Legacy: 90° CCW), optional resize → `<output> - WatchReady`; the original output is untouched. Gemstone Editing consumes the selected preprocessed folder; it does not rerun background removal.

### Watch (Legacy)

- **Setup:** input folder of `<SKU>.png`, spreadsheet, output folder (must already exist). `@wpa/processing/data` parses the sheet (required headers, case-insensitive: `sku`, `width`, `height`, `measure by`) and matches SKUs to images.
- **Automatic vs Manual:** `batch.processingMode === 'automatic'` ⇒ AI detection enabled; Manual makes **zero** API calls.
- **Annotation:** per-SKU splice guides + scale guides (`AnnotationCanvas`), `AnnotationContext` holds annotations/index; session autosave (`sessionHandlers.ts`, v4 session files). "Measure By": `Case` mirrors the splice pair into scale; `Dial` uses a separate dial pair.
- **Queue:** submitted annotations go through the main-process queue (`ipc/queueHandlers.ts`), strictly one image at a time (`isProcessing` gate), calling `runProcessWatch` (`ipc/processHandlers.ts`) → `@wpa/processing.processWatch` → `<out>/<SKU>;frontImage.png`.
- **Watch output is a single file** (`;frontImage.png`); no `frontFullImage` for Watch.
- Watch shadow settings come from `shadowProfileDefinitions` profile `'watch'` and are mapped to the TS `ShadowSettings` (`processHandlers.ts`).

### Ring & Bracelet (Legacy)

`preprocessing/RingBracelet/runner.py --product ring|bracelet` over preprocessed (background-removed, transparent) PNG/WEBP. Per image writes `SKU;frontFullImage.png` (the preprocessed image, unmodified) and `SKU;frontImage.png` (rear-shank alpha reduced by a mask, then Ring&Bracelet shadow). `--processing-mode automatic|manual` (manual skips masking, shadow only). The mask is **product-routed** (see §6 for the Ring model). `StageImageRecord.outputPath` = frontFullImage; `assets.frontImage`, `assets.detected` (low-confidence ⇒ `detected:false`). Idempotent re-runs: images whose both outputs already exist are skipped.

### Earring (Legacy)

`preprocessing/Earring/runner.py`. Earring type (stud/drop/hoop) is resolved **in Electron** from the metadata sheet's `Sub-Category` (`src/constants/earringClassification.ts`, exact-match singular/plural, never defaulted) and passed to the runner as a sidecar JSON (`--metadata-file`). Outputs: `SKU;compare.png` (preprocessed image, immutable), `SKU;frontImage.png` (stud/drop: shadowed compare; hoop: rear half made transparent + shadow), `SKU;frontFullImage.png` (hoop only: duplicate of compare). Hoop Automatic uses `hoop_mask.py`, which is a **placeholder detector that always returns `detected=False`** (every hoop is routed to manual review); Hoop Manual reads per-SKU split positions from `--splits-file` written from the batch registry (`config.hoopSplits`, edited in `HoopBoundaryEditor`). Metadata sheet required headers: `sku`, `category`, `sub-category`, `dimensions`.

### Gemstone (Legacy)

`EditingSetup.tsx` exposes Gemstone alongside Ring/Bracelet/Earring, with input/output folder selection and a required Gemstone metadata sheet. It validates that the input folder contains supported images, then starts `gemstoneRunner` through `gemstoneHandlers.ts`. The shared Python runner accepts the explicit folders, metadata path, and a workspace under `<output>/.gemstone-workspace/<batchId-or-uuid>`. The metadata sheet requires `SKU`, `Width`, `Height`, and `Shape`; optional `Stock Code` and `Stock Item ID` control tilt eligibility. CSV, XLS, XLSX, and XLSM are supported. See §6 for actual stages, outputs, review state, and the limitation that Legacy does not expose Sandbox's per-image substage Retry Image API.

### Queues / runners (Legacy, shared with Sandbox)

Module-level subprocess runners created by `createSubprocessRunner`: `preprocessRunner` (`ipc/preprocessHandlers.ts`), `ringBraceletRunner` (`ipc/ringBraceletHandlers.ts`), `earringRunner` (`ipc/earringHandlers.ts`), and `gemstoneRunner` (`ipc/gemstoneHandlers.ts`). Each allows **one active job**; a second `start()` while active is rejected ("already running"). They resolve Python via `resolvePreprocessingPython()` (an interpreter that can `import torch, sam2, basicsr`). Gemstone additionally imports Pillow, NumPy, OpenCV, and OpenPyXL at startup, and uses xlrd for `.xls` metadata. A 60 s inactivity watchdog kills silent jobs. The Legacy renderer queues starts itself (`useSubprocessJob` / job contexts); Sandbox orders its own starts with module-level `SingleFlightQueue`s (§13). **The Legacy UI and a Sandbox run share these singletons** (see §13 traps).

### What not to touch casually

`packages/processing/**` math (splice/scale/compress), `preprocessing/UBG/**`, `RingBracelet/shank_mask.py`, Earring shadow/composite logic, batch registry/stage schema (`batch.ts`, `batchModel.ts`, `batchRegistry.ts`), session v4 format. Sandbox deliberately adds *around* these (Option B grouping) rather than changing them. The one deliberate Legacy-adjacent shared edits made during Sandbox work were: exports/seams (runners exported, `notifyAllWindows` also emits on `mainProcessJobEvents`, `DonePayload.failureKind/fatalError`), the Ring runner's product-routed mask, and the `exportEngine.ts` right-strap gap fix (§22).

---

## 4. Sandbox workflow

### Screens (renderer, `apps/desktop/src/sandbox/`)

`SandboxDashboard` (Temporary Batch picker + dev-only "local Legacy batch" source) → `SandboxUniversalConfiguration` (config + run progress panel `SandboxRunPanel`) → `SandboxFinalReview`. State lives in `SandboxWorkflowContext` (selected batch, config, activeRun; subscribes to `sandbox:run-updated`; no polling).

### Temporary Batch

What Sandbox selects instead of folders. Shape: `SandboxTemporaryBatchDetail { id, name, productTypes[], imageCount, images: SandboxTemporaryBatchImage[] }` (§10). Sources: `sandboxApiClient` (only `MockSandboxApiClient` exists: three fixed `mock-temp-batch-*` batches) or the **local-Legacy test bridge** (`local-legacy:<legacyBatchId>` ids, `localLegacyBatchSource.ts`). Resolution in main: `temporaryBatchResolver.resolveTemporaryBatchDetail`. For a local-test id the renderer's copy is **never trusted** — `sandbox:start-run` re-resolves it from the Legacy registry.

### Universal Configuration (`SandboxUniversalConfig`, `src/sandbox/types/sandboxUniversalConfig.ts`)

```
temporaryBatchId
preprocessing: { operation: 'both'|'background_removal'|'upscale'|'none', upscaleFactor: 2|4, trim: boolean, rotate: 0|90|180|270|-90 (RotationDegrees), resizeToHeight: number|null }
editingByProduct[product] = { productType, available, unavailableReason? }     // static availability, no knobs: Sandbox is Automatic-only
postProcessingByProduct[product] = { <optionalScriptId>: boolean }              // compulsory scripts implied; optional default off
```

One **universal preprocessing config applies to every product** in the run (no per-product override; `preprocessingConfigFor()` is the single seam where one could exist). Defaults: `both`, 2×, no trim/rotate/resize. Validation (`validateSandboxUniversalConfig`) only checks: a batch selected, ≥1 product type, ≥1 available product, resize > 0.

Post-processing catalog (`src/sandbox/types/sandboxPostProcessing.ts`, canonical **fixed order**):

| Product | Scripts (compulsory ✔ / optional ○) |
|---|---|
| ring, bracelet | imageResizeNew ✔ → compressorNew ✔ → makeCompareRB ✔ → autoMCFF ○ |
| earring | compressorNew ✔ → autoMeasurementCalculator ○ |
| necklace | compressorNew ✔ (unavailable product — never runs) |
| watch | removeShadows ✔ → compressorNew ✔ |
| gemstone | compressorNew ✔ |

`resolveSelectedScripts(product, selection)` is the only source of "which scripts run, in what order".

### SandboxRun vs Legacy Batch/Stage (Option B grouping — **important**)

- A **SandboxRun** (`SandboxRunDetail`, `src/sandbox/types/sandboxRun.ts`) is Sandbox's own record: one run → one `SandboxProductPipeline` per product type → each pipeline has a **`batchId` pointing at an ordinary Legacy Batch** created via `batchRegistry.createBatch` (`pipeline: ['preprocessing','watch']` for Watch, `['preprocessing','editing']` otherwise; title `Sandbox — <batch name> — <product>`, mode `production`).
- Sandbox uses the ordinary Batch/Stage APIs and runner-written `StageImageRecord`s, but keeps its richer per-image plan, substage statuses, structured failure, attempt/history and run-level state on the separate SandboxRun. Gemstone's `StageImageRecord` also carries its machine-review details. The Sandbox UI never shows raw Legacy batch ids, and **Final Review reads stage records** to find editing outputs (`sandboxReviewService.gatherStageSources`).
- Consequence: Sandbox-created Legacy Batches show up in the Legacy Home list too. `localLegacyBatchSource` explicitly **excludes** them (anything whose source dir is under `userData/sandbox-runs/`) from being offered back as a Temporary Batch.
- Per-image Sandbox state (`SandboxRunItemState`) is separate from Legacy `StageImageRecord`: it carries stages, structured failure, attempt/history.

### Execution flow (engine)

`createJob` (validate config → preflight → normalize batch → collect input failures → persist `draft` run with per-image plan + `inputItems`) → `startJob` (background `executeJob`) → per available product concurrently (`Promise.all`): create Legacy Batch → materialize images into the run workspace → probe sources → **Preprocessing** → **Editing** → **Post-processing** → mark pipeline `completed` with `postProcessingOutputDir`/artifacts → run status computed. Details in §5–§9.

### Run/pipeline/item statuses

- Run: `draft | validating | running | completed | partially_completed | failed | cancelled`.
- Pipeline/item: `queued | running | completed | failed | unavailable | cancelled`. `unavailable` = permanent capability state (Necklace), distinct from `failed`.
- `computeFinalStatus`: unavailable pipelines are ignored; all remaining completed ⇒ `completed` (or `partially_completed` if any item failed); some completed ⇒ `partially_completed`; none ⇒ `failed`; cancellation with some completed ⇒ `partially_completed`, else `cancelled`.

### Preflight (`sandboxPreflight.ts`)

Checks (ids → structured error mapping in `orchestrator.preflightFailure`): `sandboxRunStorage` (write probe in `userData/sandbox-runs`), `watchEndpointReachable` (GET `<endpoint>/openapi.json`, **connectivity only**), `sandboxApiClient` (calls `listEditors()`; reports `[mock]`), `postProcessingCapability` and `preprocessingRuntime` (Python resolvers), `compressorRuntime`, `configurationValid`. A failing preflight ⇒ **no job is created**.

`compressorRuntime` (→ `POSTPROCESSING_DEPENDENCY_MISSING`, `stageDetail: 'compressorNew'`) runs only in the run preflight, only when post-processing is local and an available product has `compressorNew` in its chain (every available product today; not Necklace-only batches, not remote post-processing, not the app-level `runSandboxPreflight`, not Legacy). `sandboxPostProcessing/pngCompressorRuntime.ts` runs `preprocessing/service/png_compress/compress-png.mjs --probe` under the exact Node the runner will get (`pngHelperNodeEnv`: `WPA_POSTPROCESSING_NODE`, else the app executable with `ELECTRON_RUN_AS_NODE=1`) and requires libimagequant `2.4.1` (`EXPECTED_LIBIMAGEQUANT`, tested equal to the Python `BSD_LIBIMAGEQUANT`). The failing check's `failureDetail` names the dependency and expected version, e.g. `sharp with bundled libimagequant 2.4.1` or `libimagequant 2.4.1 bundled with sharp (found 2.15.1)`. A success is cached per Node/helper for the app session; a failure is not, so a fixed install is picked up by the next Start without restarting. It only probes versions: no encoder choice or fallback. The runner keeps its own once-per-run `require_bsd_quantiser()` check; retries (`retryImage`) do not re-run preflight and rely on that. Tests that inject a broken `compressorNew` through a fake project root symlink the real `preprocessing/` into it so preflight passes.

### Cancellation

`cancelJob`: sets `cancelRequested` on the persisted run + in-memory set, fires registered `CancelHooks` (which call the runners' cooperative `cancel`). Queued work never starts; in-flight work finishes; completed/failed images are never relabelled. Watch checks `isCancelled()` before each image. Post-processing checks before each script.

### Final Review, approval/rejection, QA/manual handoff, recovery, Retry Image

See §15, §16, §17.

---

## 5. Automation Engine

**Location:** `apps/desktop/electron/sandbox/engine/` (interface, event bus, progress, stage plan, failure mapping, source probe, runtime seam, README) + `sandboxOrchestrator.ts` (execution core). Its public engine contract does not depend on React, the renderer, or a window; Electron IPC (`ipc/sandboxHandlers.ts`) is one client that forwards calls and republishes engine events as `sandbox:run-updated`. The implementation is not fully independent of Electron or IPC modules: the orchestrator/pipelines import IPC handler modules to call main-process runners directly (see the coupling list below).

### Interface (`engine/automationEngine.ts`, object `automationEngine`)

| Call | Behavior as implemented |
|---|---|
| `createJob(batch, config)` | Validates config → preflight → normalizes → input-failure collection → refuses if **nothing runnable** (returns first concrete input failure) → persists a `draft` SandboxRun (items with planned stages, `inputItems` snapshot) → remembers `{batch,config}` in an in-memory `pendingJobs` map. No job on failure; returns structured `AutomationError`. |
| `startJob(jobId)` | Requires the job to be in this process's `pendingJobs` (**a job created by another process / before restart cannot be started**) → runs `executeJob` in background; unexpected crash ⇒ run `failed` with structured failure. |
| `submitJob(batch, config)` | `createJob` + `startJob`. Used by the IPC `sandbox:start-run`. |
| `getJobState(id)` | Latest **persisted** `SandboxRunDetail` — the source of truth. |
| `listJobs()` | `SandboxRunSummary[]` from the registry index. |
| `subscribeToJobProgress(listener, jobId?)` | Subscribes to the in-process `EventEmitter` bus (`events.ts`); each event is the **full persisted state**. Returns unsubscribe. |
| `cancelJob(id)` | Cooperative (above). |
| `getJobArtifacts(id)` | Per product: `finalArtifactDir` (only if pipeline `completed`) + `metadataArtifacts` (measurementData: CSV/XLSX info) + `failure`. |
| `retryImage(id, product, sku)` | §16. |
| `recoverInterruptedJobs()` | §17. Called once from `main.ts` at startup. |

`startSandboxRun` in the orchestrator is a legacy convenience alias for create+start.

### Responsibility split

- **Engine:** job lifecycle, validation/preflight, per-image planning, orchestration, queues/concurrency, persistence, structured progress and errors, retry/recovery, artifact bookkeeping.
- **Electron transport/UI layer:** window broadcast (`notifyAllWindows`), IPC argument handling, **re-resolving local-test batches**, renderer state. The renderer is never the source of truth; after any reload it calls `sandbox:get-run`.

### Job state

The persisted `SandboxRunDetail` *is* the job state. Key parts:

- Run: `id, seq, title, status, temporaryBatchId, productTypes, createdAt, updatedAt, startedAt, finishedAt, cancelRequested, universalConfig (snapshot), failure, dispositions, handoffResults, inputItems`.
- `pipelines[]`: `{productType, batchId, status, stage ('preprocessing'|'editing'|'post_processing'|null), error, failure, activity, postProcessingOutputDir, postProcessingArtifacts}`.
- `items[]` (`SandboxRunItemState`): `{sku, productType, status, stage (label), stages[], error, failure, startedAt, finishedAt, attempt, history[]}`.
- `stages[]` (`SandboxItemStage`): `{id, label, phase: 'preprocessing'|'editing'|'post_processing', status: 'pending'|'running'|'done'|'failed'|'skipped', batchGlobal?}`. **Planned up-front from the real config** by `planItemStages` (`engine/stagePlan.ts`): `upscale`, `background_removal` (per `operation`), `trim`, `rotate`, `resize` (per config), then product editing stages — Watch: `ai_detection`, `editing`; **Ring: `ring_segmentation`, `editing`**; Bracelet/Earring/Necklace: `editing`; Gemstone: `initial_trim`, `tilt_correction`, `post_correction_trim`, `compare_generation`, `front_image_generation` — then one `pp:<scriptId>` per selected script (`batchGlobal: true`). Editing stage labels: `EDITING_STAGE_LABELS`.

### Events / progress

`publishJobState(state)` after every persisted write. `queueRunUpdate(runId, mutate)` serializes read-modify-write per run (a per-run promise chain) and publishes the result. `JobProgressRecorder` buffers real per-image/stage mutations for ~150 ms and folds them into one write. Details §14.

### Errors

Every failure is an `AutomationError` (`src/sandbox/types/automationError.ts`): `{code, stage, stageDetail?, productType?, sku?, message, technicalMessage?, retryable, action?, cause?}` built from one catalog (`makeAutomationError`), ~70 codes in groups: input (`SOURCE_IMAGE_*`, `SKU_*`, `MISSING_WATCH_*`, `MISSING_EARRING_CLASSIFICATION`, `MISSING_GEMSTONE_SHAPE`, `INVALID_GEMSTONE_DIMENSIONS`, …), preprocessing (`PYTHON_*`, `BACKGROUND_REMOVAL_FAILED`, `UPSCALE_FAILED`, `TRIM_FAILED`, …), watch AI (`WATCH_BOUNDARY_*`, `WATCH_PROCESSING_FAILED`), editing (`EDITING_*`), ring segmentation (`RING_SEGMENTATION_*`), post-processing (`POSTPROCESSING_*`), filesystem, run (`PREFLIGHT_FAILED`, `CONFIGURATION_INVALID`, `RUN_INTERRUPTED`, `RETRY_NOT_APPLICABLE`, `INTERNAL_ERROR`). Rules: **never parse free-text from external services**; classification uses structured signals only (errno codes, runner `failureKind`/counts, Python exception class name `ModuleNotFoundError`, the detection side-channel `getDetectionFailureInfo`, and the `[RING_SEGMENTATION_*]` token our own runner emits). Technical text only in `technicalMessage`/`cause`. `failures.ts` maps runner done payloads → errors.

### Artifacts

Per-run workspace under `<dataDir>/sandbox-runs/<runId>/workspace/<product>/{source,preprocessed,editing-input,editing-output,post-processing/<scriptId>}`. Gemstone checkpoints are under `editing-output/.gemstone-workspace/{initial-trim,tilt-correction,corrected-pool}`. Final images are in the **last post-processing script's output dir**, recorded as `pipeline.postProcessingOutputDir`; for Gemstone this follows `compressorNew`. Details §6, §9, §17.

### Host seam and remaining Electron coupling

`engine/runtime.ts` — `configureEngineRuntime({dataDir, projectRoot, tempDir})` (defaults bind to Electron `app.getPath('userData')`, `join(app.getAppPath(),'..','..')`, `app.getPath('temp')`). Used by: `sandboxRunRegistry`, `sandboxWorkspace`, `orchestrator` (retry dir), `scriptSubprocess` (post-processing script paths), `sandboxApiClient` (sample image), `resizeGemsAdapter` (sidecar dir), `localLegacyBatchSource`.

**Still Electron-bound (honest list):**
- `electron/services/batchRegistry.ts` (reads `app.getPath('userData')` directly) — every product pipeline runs on a Legacy Batch.
- `electron/services/subprocessRunner.ts` + `ipc/{preprocess,ringBracelet,earring}Handlers.ts` (import `electron`'s `ipcMain/app`; `getRunnerPath()` uses `app.getAppPath()` — **not** the engine `projectRoot` seam; temp sidecars use `app.getPath('temp')` in earringHandlers; the `mainProcessJobEvents` bus the engine observes lives in `subprocessRunner.ts`, and `notifyAllWindows` also touches `BrowserWindow`).
- `logger.ts` (`app.getPath('userData')`), `services/pythonResolver.ts` (via logger), `services/boundaryEndpointPrefs.ts` (`app.getPath`), `services/shadowProfileDefinitions.ts`.
- `sandboxEditingPipeline` imports `ipc/earringHandlers` (`runner`) and `ipc/processHandlers` (`runProcessWatch`); `processingBackend.ts` imports three `ipc/*Handlers`. The engine therefore **imports from `ipc/` modules** for runner access.
- `ipc/sandboxHandlers.ts` imports `notifyAllWindows` from `subprocessRunner`.

`engine/README.md` documents the same list; note its interface table omits `retryImage`.

---

## 6. Processing pipelines by product

Availability (`SANDBOX_PRODUCT_AVAILABILITY`, static): watch ✔, ring ✔, bracelet ✔, earring ✔, **gemstone ✔** (per-item metadata gates it), **necklace ✘** ("Necklace has no processing pipeline yet.").

General shape for every supported product: *source image → materialize into workspace → probe → Preprocessing (universal config) → Editing (product-specific) → Post-processing (batch-global scripts, fixed order) → final artifact dir → Final Review.*

### Ring — fully implemented

- Preprocessing: universal config (default: Real-ESRGAN upscale + BiRefNet/SAM2 background removal).
- Editing: `preprocessing/RingBracelet/runner.py --product ring`, stage `ring_segmentation` then `editing` (the runner announces `progress` events with `stage: "ring_segmentation"` then `"shadow"`).
  - **Ring segmentation is the PixelForge-derived ONNX model** (below). It receives the already-background-removed image.
  - Writes `SKU;frontFullImage.png` (preprocessing output, **unmodified, pixel-identical**) and `SKU;frontImage.png` (our own alpha with the model's **rear band** removed, then the existing Ring&Bracelet shadow step).
- Post-processing: `imageResizeNew` → `compressorNew` → `makeCompareRB` → (opt) `autoMCFF` (assumed width **20 mm** for rings).
- Final artifact: `SKU;frontFullImage.png` is the editing record's `outputPath` and therefore the reviewed image; `SKU;frontImage.png` and `SKU;compare.png` (made by makeCompareRB) sit beside it in the final dir.

#### Ring segmentation model integration (PixelForge-derived)

- **Source:** the coworker's `pixelForge/` project (tracked, reference only; release `v15_layer_refiner_v8_exact_e6`). **Only the ring inference path was extracted**, into `preprocessing/RingBracelet/ring_segmentation/`:
  - `pixelforge_ring.py` — from `pixelForge/deploy/serve.py`: ONNX session creation (lazy, CPU only, per process), `_forward`, `_predict_crop`, `_clean_alpha`, `_refine_final_ownership`, `_segment_native`, `_ring_processing_shape`, `segment`. Numeric settings are PixelForge's validated defaults (do not tune without its benchmark).
  - `pixelforge_post.py` — verbatim subset (22 functions) of `pixelForge/vto/post.py` that the ring path reaches.
  - `front_ownership.py` — **our adapter** and the integration contract (below).
  - `install_models.py` (hash-verified copy of `model.onnx` + `ownership_refiner.onnx` from `pixelForge/deploy` into `ring_segmentation/models/`), `requirements.txt` (`onnxruntime`, `numpy`, `opencv-python-headless`), `README.md`, `.gitignore` (ignores `models/`).
- **Why Ring-only / why not the whole project:** Bracelets keep the original CV (`shank_mask.generate_wrap_mask`, unchanged); the runner routes explicitly `if product == "ring": front_ownership.generate_ring_model_mask(arr) else: generate_wrap_mask(...)`. The model is imported **lazily and never loaded for bracelets or for `--processing-mode manual`**. Nothing from FastAPI/web/gem endpoints/training was taken, and **PixelForge has no background-removal stage** (its ring matte is a model output), so no second BG-removal runs.
- **What it consumes / produces:** the RGBA preprocessing output; it is composited onto flat white with an 8 % white margin (so the model's border-colour estimate doesn't sample the ring), run through the two ONNX graphs (`model.onnx` 384×384 ring+back maps; `ownership_refiner.onnx` 512×512 learned final-layer refiner), and **only the rear-band ownership mask** is kept (`uint8`, 255 = rear). The model's own full/front mattes are *not* used, so `frontFullImage`/`frontImage` keep the preprocessing silhouette and dimensions. `masked_alpha = alpha × (1 − mask/255)`.
- **Semantics:** `frontFullImage` = the preprocessing artifact (unmodified); `frontImage` = the segmented front (rear band removed) + shadow. Naming/layout unchanged (`SKU;frontFullImage.png`, `SKU;frontImage.png`); no PixelForge-specific output folders.
- **Review flag:** `detected = 0.02 ≤ back_fraction ≤ 0.40` (PixelForge's own heuristic: training back/ring pixel fractions were 0.02–0.33). Outside that range the runner reports `detected:false` → the image is flagged low-confidence in Legacy's records (`assets.detected`). Synthetic rings will often trip it.
- **Packaging:** the two ONNX files are ~58 MB, **git-ignored** under `ring_segmentation/models/`, installed locally by `install_models.py`; `RING_SEGMENTATION_MODEL_DIR` relocates them. No developer/`/pixelForge` paths in production code (a test asserts this). Runtime: Python with `onnxruntime` in the **same interpreter** that `resolvePreprocessingPython()` returns (also needs torch/sam2/basicsr for the interpreter to be selected at all). CPU inference ≈ 1–4 s/image.
- **Failure behavior:** the runner prefixes failures with a stable token `[RING_SEGMENTATION_<KIND>] ` (`MODEL_UNAVAILABLE`, `RUNTIME_ERROR`, `INFERENCE_FAILED`, `OUTPUT_MISSING`, `OUTPUT_INVALID`). A job-level preflight (missing/corrupt model, missing `onnxruntime`) emits a `fatal` event before any image; per-image failures emit `error` events. `engine/failures.ts#ringSegmentationFailure` and `sandboxEditingPipeline.observeEditingRunner` turn the token into structured errors on stage `ring_segmentation` (`RING_SEGMENTATION_*`; `OUTPUT_MISSING` is non-retryable, others retryable). Also: a Ring segmentation failure is attributed to the item's `ring_segmentation` stage in `failItem`.
- **Not used:** `ring_mask.py` (older experimental ring algorithm) is still imported by `runner.py` but not called.

### Bracelet — fully implemented

Same runner/outputs/post-processing as Ring but the mask is the **original CV `shank_mask.generate_wrap_mask`** and there is **no `ring_segmentation` stage**; autoMCFF assumed width **60 mm**. Progress stage emitted by the runner: `shank_mask` (mapped to the single `editing` stage).

### Earring — fully implemented

Editing: `preprocessing/Earring/runner.py` with a **Sandbox-built sidecar** (earring type from the Temporary Batch item instead of Legacy's metadata sheet). Outputs `;compare`, `;frontImage` (+ `;frontFullImage` for hoops). Post-processing: `compressorNew` → (opt) `autoMeasurementCalculator` (writes `measurements.xlsx`; needs pandas+openpyxl). Hoop automatic detection is a placeholder (always low confidence). Hoop **Manual** splits are a Legacy-only feature; Sandbox is Automatic-only (`runSandboxEarringEditing` passes an **empty splits sidecar**).

### Watch — fully implemented

Preprocessing (universal config) → Editing: **sequential per image**: AI boundary detection (`boundaryDetection.detectBoundaries`, single-flight) → `runProcessWatch` (`@wpa/processing`) writes `SKU;frontImage.png` → per-image `updateStage(batchId,'watch',…)`. Needs `measureBy` (Case/Dial) and `widthMm` from the Temporary Batch (never defaulted). Post-processing: `removeShadows` → `compressorNew`. No `frontFullImage`. Note: unlike Legacy's hand-off, Sandbox does **not** rotate Watch images by default (`rotate: 0`); the operator must configure rotation in the universal config.

### Gemstone — shared Legacy and Sandbox Editing pipeline

The regular Legacy product-specific Editing console and Sandbox both invoke `apps/desktop/electron/ipc/gemstoneHandlers.ts` → the same `postProcessing/gemstone/runner.py` subprocess. `runSandboxGemstoneEditing` adapts normalized Sandbox items and its event stream into Sandbox state; Legacy starts the same runner with a selected metadata sheet and maps its events into ordinary Editing `StageImageRecord`s. The app does not invoke the interactive `main()` entry points in `post-scripts/`.

After the existing preprocessing output (Sandbox may also apply its configured trim/rotate/resize post-step), Gemstone Editing runs:

`Initial Trim → Tilt Correction → Post-Correction Trim → corrected image pool → Compare Generation + Front Image Generation → Editing artifacts`

Sandbox then runs its compulsory `compressorNew` step and enters Final Review. Legacy records the same Editing artifacts and review flag in its ordinary Batch/Batch Details workflow; it has no separate Sandbox Final Review.

The runner currently executes the two independent branches in stage order (compare, then front image); the `+` indicates sibling outputs from the same source pool, not a data dependency or parallel execution.

- Initial and post-correction trim use the alpha bounding box, write PNG checkpoints, and validate that outputs decode. Intermediate workspace folders are `initial-trim/`, `tilt-correction/`, and `corrected-pool/` under `.gemstone-workspace/`; public results are named `<SKU>;compare.png` and `<SKU>;frontImage.png`. The canonical `corrected-pool` image is the direct source for both independent branches and remains in the run workspace after both branches finish; no general cleanup is performed.
- Tilt correction reuses `post-scripts/tiltCorrection.py`'s `process_image` contour/symmetry algorithm. Eligible shapes contain `Pear`, `Heart`, or `Rectangle` (case-insensitive) **and** a normalized Stock Code or Stock Item ID exactly matches or occurs in the image SKU stem. SKU is not substituted for either stock identifier. Missing/unmatched identifiers or a non-target shape mean successful pass-through; an eligible correction returning failure or throwing is flagged for manual review and does not proceed to post-trim/normal outputs.
- Compare generation calls `postProcessing/rotateGems/runner.py`'s shared `process_one`: it applies the original measurement-vs-pixel orientation rule (90° CCW only when both orientations are nonsquare and disagree), with no physical scaling. It writes `;compare` from the corrected pool.
- Front-image generation independently calls `postProcessing/resizeGems/runner.py`'s shared `process_one` on the corrected pool. Its existing 2000 px-wide transparent canvas (height follows the resized image) / 100 px per mm scaling, pear forced 90° CW rotation and Height sizing, other-shape conditional orientation rotation, and orientation check enabled by default are preserved. It writes `;frontImage`. Compare and front orientations can intentionally differ; neither branch consumes the other branch's output.
- Images must pass Pillow image validation after each operation. Runner NDJSON reports five Editing substages: `initial_trim`, `tilt_correction`, `post_correction_trim`, `compare_generation`, `front_image_generation`. Missing dependencies/startup (`PYTHON_DEPENDENCY_MISSING`), malformed metadata sheets (`METADATA_INVALID`), absent SKU rows, invalid dimensions/Shape, trim, compare and front failures have structured codes/stages and technical details. Legacy row-level dimension/Shape checks occur when each downstream stage needs those fields; Sandbox's normalized validation rejects missing/invalid dimensions and Shape before processing that item.
- Legacy obtains SKU/Width/Height/Shape from a selected CSV/XLS/XLSX/XLSM sheet (`SKU`, `Width`, `Height`, `Shape` headers required; `Stock Code` and `Stock Item ID` optional). Sandbox obtains normalized widthMm/heightMm/shape and optional stockCode/stockItemId from each Temporary Batch item, passed through a JSON sidecar. Width and Height must be finite and positive where used; Shape is required for front-image resizing. No values are guessed. Missing tilt identifiers alone do not fail the image; it passes through and still needs valid dimensions/Shape for subsequent outputs.
- A Legacy eligible-tilt failure is stored as `status: completed`, `needsFixing: true`, with review stage/reason/code and technical detail; this reuses the existing Ring/manual-QA Needs Fixing state and is excluded from the succeeded count. Batch Details shows it under Needs Fixing and the editing workspace shows the review reason. The Legacy Batch record does not persist the five substage statuses; the runner events drive live UI stage status, while the final record persists image state and artifact/review metadata. Sandbox persists the five substages and records a retryable failed item with `GEMSTONE_TILT_REVIEW`, stage detail `tilt_correction`, and technical context; it is not a successful Final Review disposition. Normal compare/front generation is suppressed. A successful Sandbox retry clears the item failure through normal retry completion; Legacy has no corresponding per-image retry path, so do not assume an automatic review-flag clear there.
- Sandbox Final Review resolves the final `;frontImage` in the final post-processing output directory and uses `;compare` as its before/reference. `compressorNew` is the Gemstone post-processing step after Editing. The `resizeGems` adapter remains registered/tested for direct post-processing use, but is not in the Gemstone post-processing catalog; resizeGems is part of shared Editing now.
- Sandbox keeps the per-run workspace and successful retry checkpoints/artifacts. Retry uses an isolated per-attempt workspace, copies only reusable SKU checkpoints, and merges that SKU's outputs/checkpoints into the run workspace only on success. Scratch attempt directories are removed when that same SKU is retried again; there is no general Gemstone workspace cleanup. Legacy uses `output/.gemstone-workspace/<batchId-or-uuid>` and does not expose Sandbox's substage Retry Image API.

### Necklace — unsupported (modelled, no pipeline)

Listed as a product type, `available:false`; items become `unavailable`, the pipeline `unavailable`; it is excluded from run completion and ignored by `computeFinalStatus`. A `compressorNew`-only script list exists in the catalog but never executes. No Necklace pipeline is invented anywhere. The standalone preprocessing service does accept Necklace (generic plugin) for direct API callers; see §7. (Some old comments still say Gemstone is unavailable — they are stale.)

---

## 7. Preprocessing

### UBG (Universal Background removal) — `preprocessing/UBG/`

Python pipeline run by `electron_runner.py` (headless; all config via CLI): **Real-ESRGAN upscale** (`services/upscaler.py`, weights `models/RealESRGAN_x2plus.pth` / `x4plus.pth`) → **BiRefNet background removal** (`stage0/`, loaded only when background removal is requested) → **SAM2 segmentation** (lazy, `services/sam_segmenter.py`, `models/sam2/`) → **category plugin** (`plugins/{watch,ring,bracelet,earring,generic}.py`). Gemstone is a selectable target, but there is no dedicated Gemstone UBG plugin; `plugin_loader` falls back to `generic.py`. Model dirs are **git-ignored** (`preprocessing/UBG/.gitignore`, `models/`). `services/upscaler.py` accepts `WPA_REALESRGAN_MODEL_DIR` before its existing candidate paths. `requirements.txt`: torch, torchvision, transformers, safetensors, pillow, numpy, einops, timm, kornia, realesrgan, basicsr, opencv-python, openpyxl, xlrd, `sam-2 @ git+https://github.com/facebookresearch/sam2.git`, and `protobuf>=4.25.8,<5`. Patches for basicsr compat in `patch_basicsr_compat.py`/`PATCHES.md`.

NDJSON events: `initializing`, `start`, `progress` (per-image stage `upscale|birefnet|sam|plugin|save`, `status: start|done`), `heartbeat` (every ~2 s, **ignored by the engine**), `complete`, `error`, `done`, `cancel_requested`. Exit codes: 0 all ok, 1 fatal/none succeeded, 2 partial, 3 cancelled.

### Standalone preprocessing HTTP service (`preprocessing/service/`)

This is a separate FastAPI application that wraps the same `electron_runner.py` as a subprocess; it does not import Electron, React, or Sandbox, and does not copy the UBG algorithms. Its versioned routes are `GET /health`, `POST /api/v1/jobs`, `GET /api/v1/jobs/{job_id}`, `POST /api/v1/jobs/{job_id}/cancel`, `GET /api/v1/jobs/{job_id}/results`, and `GET /api/v1/jobs/{job_id}/results/{artifact_id}`. Submission is multipart: a validated JSON manifest plus repeated uploaded image files, never desktop paths. The manifest includes the Sandbox config and an effective runner-options snapshot. The service validates PNG/JPEG/WebP bytes and size/dimensions, generates UUID workspaces and artifact ids, uses bearer-token authentication on all job routes, and exposes no local paths.

**Preprocessing is product-type agnostic (2026-12-15).** `productType` in the manifest is optional metadata, not an eligibility rule: any 1–64 character value without control characters (Necklace, an unfamiliar type) or none is accepted, stored verbatim and echoed as `productType`/`batchId` on the job status and results manifest (never inferred or rewritten; `null` when omitted). It only selects the UBG plugin (`job_manager.ubg_object_type`): `watch`/`ring`/`bracelet`/`earring` keep their plugins; anything else, including Gemstone and Necklace, uses `generic` (the same fallback UBG's `plugin_loader` applies). SAM 2 (`--sam-checkpoint`, `SAM2_MODEL_MISSING`) stays Watch-only. Previously the manifest was a closed `Literal` of five types, so every Necklace job was rejected with `400 INVALID_CONFIGURATION`. Image/request validation is unchanged. The desktop client already forwarded `necklace`; the desktop Sandbox still never submits Necklace because its whole pipeline is `unavailable` (no Editing pipeline, see Necklace below), which is an editing decision, not a preprocessing one. Regression tests: `preprocessing/service/tests/test_product_type_agnostic.py`, `tests/remotePreprocessingService.integration.test.ts` (opt-in, `WPA_TEST_SERVICE_PYTHON`, stand-in UBG runner).

`JobManager` persists job manifests under `WPA_PREPROCESSING_DATA_DIR`, serializes GPU work with one worker per service process, bounds pending jobs, translates UBG NDJSON into queued/processing/completed/partially_failed/failed/cancelled job state, validates output files, and keeps outputs until every artifact has been downloaded. Cleanup runs during later admissions after the retention window; there is no periodic cleanup worker. A process restart marks unfinished jobs failed/interrupted; the API is not a distributed queue. One Uvicorn process/container per GPU is the supported initial shape. The UBG runner remains a subprocess per job, so model weights are loaded per job, not cached across HTTP requests.

Deployment assets: service-specific `requirements.txt`, `constraints-cu121.txt`, `Dockerfile`, and `README.md`. The intended image uses PyTorch 2.5.1 / CUDA 12.1 with the optional SAM 2 CUDA extension built, and preserves `protobuf>=4.25.8,<5`; model weights are external read-only mounts, never part of the image. The full UBG dependency set is inherited from the existing requirements rather than fully locked, so dependency drift remains a deployment concern. `README.md` documents API examples, model paths, secrets, local startup, host NVIDIA driver/Container Toolkit, TLS/private-network requirements, and Docker invocation. Docker/T4 execution has not been verified in this repository.

**Post-processing API in the same service (`/api/v1/postprocessing/`).** Same FastAPI app; everything else is separate, including its bearer token (`WPA_POSTPROCESSING_API_TOKEN`; the preprocessing token does not open these routes, and vice versa; unset → `503 AUTH_NOT_CONFIGURED` for post-processing only): `PostprocessingJobManager` (`postprocessing_jobs.py`) has its own data directory (`WPA_POSTPROCESSING_DATA_DIR`), job index, pending-job bound and a CPU `ThreadPoolExecutor` (`WPA_POSTPROCESSING_WORKERS`, default 4) scheduled per image; it never shares the preprocessing GPU executor. Operations (`postprocessing_ops.py`) are `compress` (PNG only: sharp/libvips palette PNG, quality 98, zlib 9, effort `pngEffort` default 4, run through the Node helper `png_compress/compress-png.mjs` by `png_compressor.py`), `remove_shadows` (alpha threshold → rotate 90° clockwise → trim), `trim_necklace`, `pad` and `fit_to_canvas` (its resize also runs in the Node helper: sharp `resize(w, h, {fit: 'fill'})`, default lanczos3, no Pillow fallback), implemented from the handover document's behaviour table, **not** from `post-scripts/`. Input is JSON with `url` sources (primary; fetched by `source_fetch.SafeFetcher` only from `WPA_POSTPROCESSING_ALLOWED_HOSTS`, with DNS-pinned public-address checks and per-hop redirect validation) or the multipart fallback (`manifest` + `files`). Per-image outcomes are `completed`/`failed`/`skipped` with a `stage` of `fetch`/`process`/`save` and string errors `"CODE: message"`; results add `outputs[].contentType` (always `image/png`) and optional `metrics`. Decisions agreed with the Sandbox team: a fully transparent `remove_shadows` input (or one with nothing above the threshold) and a fully transparent `trim_necklace` input are `skipped` **and returned unchanged** (original PNG bytes, or a lossless PNG of the same pixels for JPEG/WebP); `pad` 0/0 returns the original as `completed`; EXIF orientation is never applied. `clientJobKey`: the same request again → `200` with the original job; the same key with a different request (operation, batchId, params, image names/URLs/per-image params/order, input mode, or multipart file contents, compared after defaults) → `409 CLIENT_JOB_KEY_CONFLICT`. Limits: 200 images/job, 100 MB/file, 100 MP/image. Restart/retention behaviour mirrors preprocessing. The preprocessing routes, manifest and `/health` keys are unchanged; `/health` gains a `postprocessing` key. Details and env vars: `preprocessing/service/README.md`.

### Sandbox preprocessing (`sandboxPreprocessingPipeline.ts`)

Order inside one product:
1. `operation === 'none'` → `sandboxNonePreprocessing` (plain file copy, **no Python, no sharp transform**; Sandbox-only, accepts png/webp/jpg/jpeg). A test asserts `'none'` can never leak into Legacy.
2. otherwise the default backend is local: map `both` → `['background_removal','upscale']`, pass the selected factor when upscale is included, and call `localProcessingBackend.preprocessing.start(...)` through **`preprocessingDispatchQueue`** (module-level `SingleFlightQueue`), observing `preprocess:event`/`preprocess:done` on `mainProcessJobEvents`. Set `WPA_SANDBOX_PREPROCESSING_BACKEND=remote` to use `remotePreprocessingClient.ts`: it uploads the materialized batch and exact Sandbox config, plus the current persisted Balanced preset values used by the local runner; polls remote stage/per-image state; downloads and validates each PNG; and maps by original filename. Required environment variables are `WPA_PREPROCESSING_SERVICE_URL` and `WPA_PREPROCESSING_SERVICE_TOKEN`. There is no remote-to-local fallback. `none` stays local. In both modes UBG stages map as `upscale→upscale`, `birefnet/sam/plugin→background_removal`, `save` ends background removal.
3. Optional **post-step** (`applyTrimRotateResize`, sharp, concurrency 3): **trim** (alpha bbox via `computeAlphaBoundingBox`) → **rotate** (`services/imageRotation.rotateImage`) → **resize to height** (last), writing to `editing-input/`. Errors map to `TRIM_FAILED/ROTATE_FAILED/RESIZE_FAILED`.
4. Output dir passed to Editing: `editing-input/` if the post-step ran, else `preprocessed/`.

Which stages are image-level vs batch/global: UBG upscale/background-removal are **per-image** (the runner loops images; progress events per image) but each local or remote UBG job covers a product batch; trim/rotate/resize are per-image and remain in Sandbox; post-processing scripts are **batch-global**. Preprocessing is product-agnostic in code but each product gets its own isolated batch/job workspace.

Source probing before preprocessing (`engine/sourceProbe.ts`): reads headers via sharp; accepted formats png/jpeg/webp; corrupt/unsupported images fail **individually** and their workspace copy is removed.

Python requirements: an interpreter importing `torch, sam2, basicsr` (`resolvePreprocessingPython`, cached for process lifetime) — search order: `$CONDA_PREFIX`, `~/miniconda3`, `~/miniforge3`, `~/anaconda3`, then `which python3`. Windows candidates exist but this repo has been exercised on macOS.

---

## 8. Editing

Dispatched by `sandboxOrchestrator.dispatchEditing`:

| Product | Entry | Mechanism |
|---|---|---|
| ring, bracelet | `runSandboxRingOrBraceletEditing` | `localProcessingBackend.ringBracelet.start` through `ringBraceletDispatchQueue` (Ring & Bracelet **share one runner instance**); `processingMode:'automatic'`; observes `ring-bracelet:event/done` |
| earring | `runSandboxEarringEditing` | `earringRunner.start` directly with metadata/splits/shadow sidecars written to `engineTempDir()/wpa-sandbox-earring-*`; empty splits |
| watch | `runSandboxWatchEditing` | headless loop (detect → `runProcessWatch`), sequential; per-item validation via `validateSandboxProductData` |
| gemstone | `runSandboxGemstoneEditing` | Shared `gemstoneHandlers` Python subprocess → five Editing substages and independent `;compare` / `;frontImage` outputs |
| necklace | — | not dispatched |

### Measurements entering the pipeline

Only through the **normalized** item (`SandboxNormalizedProductItem`, §11): Watch `{measureBy,widthMm}` → `runProcessWatch` (`widthMm` + splice/scale boundaries); Earring `earringType` → sidecar; Gemstone `{widthMm,heightMm,shape}` plus optional `stockCode`/`stockItemId` → common Gemstone JSON sidecar; Ring/Bracelet generic width/height are **not consumed by any pipeline** (autoMCFF uses fixed assumed widths instead). Editing code never re-parses raw Sandbox batch data.

### Output naming conventions (project-wide)

`<SKU>;<tag>.<ext>` with tags `frontImage`, `frontFullImage`, `compare` (and `frontViews` in some external assets, unused here). `SKU` = input filename stem (Watch/Ring/Bracelet/Earring/Gemstone have no cross-source SKU matching in Sandbox beyond the batch's own `sku`). `;` is part of the filename — treat as an opaque tag separator; `skuOfFile()` in the orchestrator takes the stem up to the first `;`. Legacy `StageImageRecord.name` is bare for Watch but carries the file extension for runner-based products — `sandboxReviewData` compares stems.

### Watch AI boundary detection

See §12. Ring segmentation: §6. Gemstone editing: §6.

---

## 9. Post-processing

### Architecture (`electron/sandbox/sandboxPostProcessing/`)

- **Registry** (`registry.ts`): script id → adapter. Real adapters: `imageResizeNew`, `removeShadows`, `resizeGems`, `compressorNew`, `autoMCFF`, `autoMeasurementCalculator`, `makeCompareRB`. `unavailableAdapter.ts` still exists (the honest "not available" adapter used before real scripts existed) but nothing in the registry currently maps to it. **`autoMCforIndividual` and `autoMCRB` are intentionally not wired.**
- **Contract** (`contracts.ts`): `adapter.run({runId, productType, scriptId, inputDir, outputDir, batchId, items?}) → {ok:true, outputDir, artifact?} | {ok:false, error, unavailable?, failure?}`; `artifact` is `{kind:'images', dir}` or `{kind:'measurementData', data}`; adapters declare a `concurrency` hint (all current adapters: `batch-global`).
- **Runner** (`sandboxPostProcessingRunner.ts`): runs a product's selected scripts **strictly sequentially in canonical order**, chaining `inputDir` ← previous script's `outputDir`; first script reads the Editing output dir. Each script gets its own `post-processing/<scriptId>/` dir. Cancel is checked before each script. A thrown exception becomes `POSTPROCESSING_PATH_FAILURE`/`INTERNAL_ERROR`, never an unhandled rejection. It returns `completedScriptIds`, the final `outputDir`, artifacts.
- **Subprocess primitive** (`scriptSubprocess.ts`): spawns `<python> <engineProjectRoot>/postProcessing/<id>/runner.py <args>` (argument array, never a shell string), parses the **last `RESULT_JSON:` line**, classifies `failureKind` (`python_unavailable|script_missing|launch_failed|dependency_missing|nonzero_exit|malformed_result`). **Neither the exit code nor the script's own `ok` is trusted alone:** every adapter verifies output files exist on disk (gemstone additionally verifies byte/format/diff rules).
- Python for post-processing: `resolvePostProcessingPython()` — a **separate** resolver/cache that only needs `import PIL` (does not require torch/sam2). `autoMeasurementCalculator` additionally checks `pandas, openpyxl` per script.

### Batch-global semantics

Each script processes **a whole directory at once** (no per-image progress). The engine reports `Running <script> — batch post-processing` and marks the `pp:<id>` stage on **every still-active image** of the product simultaneously (`recorder.productStage`). Never a per-image percentage.

### Per script (headless wrapper vs original)

| Script | Products | Behavior in Sandbox | Deviation from `post-scripts/` original |
|---|---|---|---|
| `imageResizeNew` | ring, bracelet | Works on a **copy** of the editing output; pads the shorter of `;frontImage`/`;frontFullImage` per SKU to equal height (only `;frontFullImage` mutated) | No interactive confirm; takes `--dir`; emits `RESULT_JSON` |
| `compressorNew` | all | The service's encoder, loaded by path from `preprocessing/service/png_compressor.py`: sharp palette PNG (quality 98, zlib 9, effort 4, dither 1.0, BSD libimagequant 2.4.1) on Pillow-decoded RGBA; 16 threads. Output is byte-identical to remote `compress`. Node runs the helper: `WPA_POSTPROCESSING_NODE`, else the adapter passes the app's own executable with `ELECTRON_RUN_AS_NODE=1`. If sharp cannot load or reports another libimagequant, it fails with `dependencyMissing: "sharp"` (→ `POSTPROCESSING_DEPENDENCY_MISSING`) before writing anything; **no fallback encoder** | **PNG-only** (AVIF removed from the standalone script too); no `imagequant`; no hardcoded folders. `post-scripts/compressorNew.py` keeps its folders/prompt but uses the same encoder |
| `makeCompareRB` | ring, bracelet | Adds `SKU;compare.<ext>` (trim fully-transparent rows of frontFullImage); never overwrites | Original blocked on a Tkinter preview window — headless always proceeds |
| `autoMCFF` | ring, bracelet (optional) | Reads `;compare` (fallback frontFullImage), computes width×height mm assuming a **fixed assumed width: Bracelet 60 mm, Ring 20 mm**; writes `dimensions.csv` (`SKU,Width,Height`) as a **`measurementData` artifact**; images pass through unchanged | Blend of `autoMCFF.py` (aspect-ratio math) + `autoMCRB.py` (CSV output); the fixed per-product width is an **explicit product decision, not the item's real `widthMm`** |
| `autoMeasurementCalculator` | earring (optional) | Classifies Long/Squareish by px aspect (assumes height=1000 px canvas), derives mm; writes `measurements.xlsx` as `measurementData`; images pass through | No hardcoded folder; no interactivity existed |
| `removeShadows` | watch | Drops pixels below alpha threshold (**90**) to transparent | **Drops the original's unconditional 270° rotate + left-edge trim** (written for an unrelated dataset; would rotate Sandbox's already-oriented Watch output). Not related to Watch shadow *generation* in `processWatch` |
| `resizeGems` | direct adapter availability; not selected in Gemstone catalog | See §6 for current use as one independent branch of Gemstone Editing | Shared `postProcessing/resizeGems/runner.py` helper is used by the Gemstone runner and by the standalone script; the old resizeGems post-processing adapter remains registered but is not in the current Gemstone post-processing list |

### Remote post-processing backend (opt-in)

`WPA_SANDBOX_POSTPROCESSING_BACKEND=remote` (default `local`; any other value is a `CONFIGURATION_INVALID` failure and a preflight failure) makes two adapters call the service instead of their Python wrappers. It needs its own `WPA_POSTPROCESSING_SERVICE_TOKEN` (the preprocessing token is never used) and takes the URL from `WPA_POSTPROCESSING_SERVICE_URL`, falling back to `WPA_PREPROCESSING_SERVICE_URL` because one service hosts both APIs. `remotePostProcessing.ts` chooses the backend; `remotePostProcessingClient.ts` submits multipart (Sandbox images are local files), polls, validates the results manifest (every input exactly once, `<stem>.png` output names, `image/png` only, same-origin download URLs, artifacts that decode as PNG; completed and skipped images must both have an artifact) and writes outputs atomically; it cancels the remote job when the Sandbox run is cancelled or times out.

- `compressorNew` → `compress` with `{}` (PNG, default effort 4) on every non-hidden `.png`, outputs under the original names, 200 images per remote job. Local and remote use the same encoder and settings and produce byte-identical files for the same input.
- `imageResizeNew` → the Sandbox still copies the Editing output and **plans** padding locally (`planImageResizePadding`: per SKU, when `;frontImage` is taller than `;frontFullImage`, pad the full image's bottom by the difference); only the planned images are sent to `pad`. Remote `pad` copies source pixels unchanged, whereas the local wrapper pastes with an alpha mask, so semi-transparent pixels can differ slightly between backends.
- `removeShadows`, `resizeGems`, `makeCompareRB`, `autoMCFF`, `autoMeasurementCalculator` always run locally. The service's `remove_shadows` rotates and trims, which this Sandbox's already-oriented Watch output must not get (see the table above); measurement and preview planning stay in the Sandbox by design.
- Any submission (including a `409` key conflict), polling, validation or per-image failure fails the step (`compress` and `pad` never skip, so a `skipped` image there is treated as unexpected and also fails it) with `POSTPROCESSING_REMOTE_START_FAILED`, `POSTPROCESSING_REMOTE_FAILED` or `POSTPROCESSING_OUTPUT_INVALID`. **There is no local fallback.** The runner passes `isCancelled` to adapters, and a cancelled remote step returns `cancelled: true`.
- The two remote switches are independent: preprocessing can be remote while post-processing is local, and the reverse.

### `post-scripts/` vs `postProcessing/`

- `post-scripts/` retains standalone script entry points and their personal-folder settings/prompts. The Gemstone app path does not call those `main()` functions: `postProcessing/gemstone/runner.py` accepts dynamic CLI paths and metadata, imports `tiltCorrection.process_image`, and calls shared rotate/resize per-image helpers. `post-scripts/rotateGems.py` and `post-scripts/resizeGems.py` delegate their algorithm calls to those helpers so the orientation/scaling logic is not duplicated; `tiltCorrection.py` remains the tilt algorithm source.
- Most `postProcessing/<id>/runner.py` files are headless wrappers used by Sandbox (`RESULT_JSON:`). `postProcessing/gemstone/runner.py` is instead the shared NDJSON Editing runner used by both Legacy and Sandbox; it accepts explicit input, output, workspace and metadata paths, derives the repository root from its own file location (not the current working directory), and has no interactive prompts. The standalone script mains still contain personal paths/prompts; the application does not invoke them.

### Final output semantics

The final images are in the **last executed script's `outputDir`** (`pipeline.postProcessingOutputDir`). Measurement CSV/XLSX are in the same dir but registered separately as `postProcessingArtifacts[kind='measurementData']`; the review UI does not render them. Final Review resolves each image's final path against that dir by filename (Gemstone Editing independently creates compare/frontImage; Final Review maps its `;compare` editing record to the `;frontImage` final filename). Legacy Editing records both public artifact paths directly in `StageImageRecord.assets`.

---

## 10. Temporary Batch input contract

### What Sandbox's code actually accepts (verified in source)

```ts
// src/sandbox/types/sandboxTemporaryBatch.ts
SandboxTemporaryBatchSummary { id, name, productTypes[], imageCount }
SandboxTemporaryBatchImage {
  sku: string
  imagePath: string          // a LOCAL filesystem path (not a URL)
  productType: 'watch'|'ring'|'bracelet'|'earring'|'necklace'|'gemstone'
  widthMm?: number
  heightMm?: number
  measureBy?: 'Case' | 'Dial'
  earringType?: 'stud'|'drop'|'hoop'
  shape?: string             // Gemstone only
  stockCode?: string         // optional Gemstone tilt eligibility identifier
  stockItemId?: string       // optional Gemstone tilt eligibility identifier
}
SandboxTemporaryBatchDetail = Summary & { images: SandboxTemporaryBatchImage[] }
```

**Discrepancy to be aware of:** the task description for the next phase lists "image URL, SKU, Title, Product Type, Measurements". The **current implementation has no `Title` field and no URL field.** `imagePath` is a local file path (`""` allowed in mock data → normalizes to `null` → `SOURCE_IMAGE_MISSING`). `name` exists only at batch level (used as the run title). Do not assume Title/URL exist.

### Sample Temporary Batch spreadsheet

**None exists in the repository or in uploaded files**, so no Temporary Batch column names can be recorded. The only spreadsheets involved are *Legacy* ones:
- **Watch sheet (Legacy parser, `packages/processing/src/data/spreadsheetParser.ts`)** — required headers (case-insensitive, trimmed): `sku`, `width`, `height`, `measure by`.
- A real Legacy sheet found on the developer's external drive (`.../seiko/sheets/Seiko(Sample (8)).csv`, **not in the repo**) has exactly these columns: `SKU, Name, Width, Height, Measure By, Gender, Category, Sub-Category` (values like `40 mm`, `Dial`).
- **Earring/product metadata sheet** (`parseProductMetadata`): required `sku`, `category`, `sub-category`, `dimensions`; Earring type derives from `Sub-Category` exact match (`stud/studs/drop/drops/hoop/hoops`).

### Local Legacy Batch test bridge (`localLegacyBatchSource.ts`, DEVELOPMENT/TESTING ONLY)

Offers existing local Legacy batches as Temporary Batches (`local-legacy:<id>`), strictly **read-only** toward Legacy. Conversion `legacyBatchToSandboxTemporaryBatch`:
- Product type from the Legacy batch (`watch|ring|bracelet|earring` only; `generic`/unknown excluded with a reason, never guessed). Sandbox-owned batches are excluded.
- One image per source file (stem = SKU, case-insensitive dedupe, first wins); extensions `.png .webp .jpg .jpeg`; `assertWithinDir` on paths.
- **Watch:** `widthMm`/`heightMm` from the batch's own spreadsheet rows (value `0` from the parser = "no value" → left absent), `measureBy` normalized to `Case`/`Dial`.
- **Earring:** `earringType` from the batch's metadata sheet via `classifyMatchedSkus`.
- Ring/Bracelet: no metadata. Gemstone is not currently offered by the local Legacy-to-Sandbox bridge; Sandbox Gemstone metadata is supplied on its normalized Temporary Batch items, including optional stock identifiers.
- Nothing is copied here; the run later materializes its own copies into its workspace.

### Mock source (`sandboxApiClient.ts`)

`MockSandboxApiClient` (the only `SandboxApiClient` implementation) serves three fixed batches (`mock-temp-batch-1/2/3`) with deliberate edge cases (Dial vs Case watches, missing/negative width, earring without type, a Gemstone with width/height/shape, a Necklace). Only the Watch entries point at a real image (`sampledata/1688KM11.png`); everything else has `imagePath:''`. It also records handoff attempts in an in-memory `handoffLog` (test inspection only). `listEditors()` returns two fixed mock editors.

---

## 11. Measurements and product metadata

**One normalization boundary:** `src/sandbox/lib/normalizeSandboxProductData.ts` (pure; usable in renderer, main, tests). Raw `SandboxTemporaryBatchImage` → `normalizeSandboxProductItem` → `SandboxNormalizedProductItem { sku, productType, imagePath|null, availability, measurement }` → `validateSandboxProductData` → `{level: 'valid'|'valid_with_warnings'|'invalid'|'unavailable', issues[]}`. Downstream code must **never re-derive/default** this data. Deterministic; never guesses or coerces.

### Measurement variants (`sandboxProductData.ts`)

| `kind` | Fields | Meaning |
|---|---|---|
| `watch` | `measureBy: 'Case'|'Dial'|null`, `widthMm: number|null`, `unit:'mm'`, `provenance` | `widthMm` is **the width of whichever boundary `measureBy` selects** (Case or Dial) — not an independent "product width". No default for `measureBy` (guessing is a correctness risk) |
| `earring` | `earringType: 'stud'|'drop'|'hoop'|null` | Classification, not a number |
| `gemstone` | `widthMm, heightMm, shape` | Required; Shape opaque, trimmed and case-preserved string. Optional `stockCode` and `stockItemId` are carried separately for tilt eligibility and are not substitutes for SKU. |
| `generic` | `widthMm, heightMm` | Ring/Bracelet/Necklace catalog dimensions; **not consumed by any pipeline**; missing ⇒ warning only |

`provenance`: `{kind:'metadata', raw}` | `manual` | `ai` | `ai-adjusted` (vocabulary borrowed from Legacy's `BoundarySource`). Sandbox's own values are always `metadata` today. `normalizeMm`: a value is valid only if finite and > 0; **present-but-invalid** (NaN/0/negative) keeps provenance (so the error is "invalid" not "missing").

### Validation (invalid ⇒ that item fails at input, structured, **non-retryable**; run continues for siblings)

- Missing SKU (`SKU_MISSING`), missing image path (`SOURCE_IMAGE_MISSING`).
- Watch: missing `measureBy` (`MISSING_WATCH_MEASURE_BY`), missing width (`MISSING_WATCH_WIDTH`) or invalid width (`MEASUREMENT_INVALID`).
- Earring: missing type (`MISSING_EARRING_CLASSIFICATION`).
- Gemstone: missing shape (`MISSING_GEMSTONE_SHAPE`), missing/invalid width/height (`INVALID_GEMSTONE_DIMENSIONS`).
- Duplicate SKU within a product (case-insensitive): first runs, later ones fail `SKU_DUPLICATE` (`collectInputFailures`).
- Unknown product type: unavailable ("Unknown/unsupported product type."), never mapped to a nearby type.

### Units

`mm` is the only unit used anywhere in the repo. Other products' interpretation: Watch width ↔ scale reference (Case: splice pair mirrored into scale; Dial: dial pair from `dial_bbox`). Ring/Bracelet widths currently unused (autoMCFF assumed widths). Gemstone width/height feed both measurement-based compare orientation and resizeGems' physical scaling (20 mm per 2000 px).

---

## 12. Watch AI detection

### The external service (as implemented in `electron/services/boundaryDetection.ts`)

- **Endpoint:** default `https://watchdialcoord.clouddeploy.in` ("SAM3 Watch Segmentation API"); operator override persisted in `userData/boundary-endpoint.json` (`boundaryEndpointPrefs.ts`), read fresh per call by the IPC handler and per Sandbox Watch editing step. Trailing slashes stripped.
- **Request:** `POST {endpoint}/bbox/predict`, `multipart/form-data`, field **`image`** = raw file bytes (`Blob` without explicit MIME, filename `image.png`). No auth. Timeout **20 s per attempt** (`REQUEST_TIMEOUT_MS`; was 10 s, deliberately not to be changed again without evidence).
- **Response shape captured live and relied on:** `{ success: boolean, message: string, case_bbox: [x1,y1,x2,y2]|null, dial_bbox: [x1,y1,x2,y2]|null }`, coordinates in the source image's pixel space. `message` is **free text** (sometimes a leaked internal exception) and is **never interpreted**; only `success`/the quads are trusted.
- The API reports a `/openapi.json`; there is also `/bbox/download` (unused).

### Mapping (`mapSegmentationResponse`, pure)

Only x-values are used (the app's boundary model is 1D). `case_bbox` → **splice boundaries** always. Scale boundaries: Measure By `Case` ⇒ mirror of `case_bbox`; `Dial` ⇒ `dial_bbox` (clamped to `[0,imageWidth]`, width ≥ `MIN_GUIDE_SEPARATION` else rejected). A valid `case_bbox` with missing/implausible `dial_bbox` on a Dial watch is a **partial success** (scale `null`). `success:false` or non-finite `case_bbox` ⇒ `no_detection`; clamped case width below the minimum ⇒ `implausible`. `confidence` is always `null` (API has none).

### Failure model and structured result (`BoundaryDetectResult`, `src/types/ipc.ts`)

Failure carries `error`, `retryable`, **`code`** (`image_unreadable|network|timeout|http_error|malformed_response|no_detection|implausible`), `technicalMessage`, `httpStatus?`, `durationMs?`, `endpoint?`, `attempts?`, `cause?`, `requestId?`. `error` stays a short safe string; raw detail (API message, body excerpt, exception) only in `technicalMessage`/`cause`. A second channel — `getDetectionFailureInfo(result)` (a `WeakMap` keyed by result identity) — is what **Sandbox's `watchDetectionFailure`** reads; it must keep working (never replace result objects with copies; `detectBoundariesOnce` mutates in place for this reason).

### Retry and queue behavior

- **Network-level** failure (connection error / abort) inside one attempt: **one transparent retry** (so up to 2 HTTP requests).
- **`success:false` / null `case_bbox` ("no_detection") ⇒ exactly one automatic retry** of the same request, still inside the same single-flight job (sequential), then reported as failure with **`attempts` = total HTTP requests** (typically 2) and the first attempt's text appended to `technicalMessage`. Rationale (diagnosed externally, recorded here as a fact): the API's backend returns HTTP 200 + `success:false` + message `[StatusCode.UNAVAILABLE] recvmsg:Connection timed out` for the **first request after ~6+ minutes idle**, and an immediate second request succeeds; image size/content/Core's bytes were ruled out. The message text is **not** parsed — only the shape triggers the retry. Other failures (HTTP 5xx, malformed JSON, implausible bbox) are **not** retried.
- **`detectBoundaries()` is the single authoritative entry point**: module-level `detectionQueue = new SingleFlightQueue()` (strict FIFO, one in flight app-wide). Legacy's `boundary:detect` IPC handler and Sandbox's Watch editing both call it, so they can never overlap. Reason: the API **cannot tolerate concurrent requests** (reproduced: two at once hang the service).
- Each request logs endpoint, duration, HTTP status, attempt number, and (for the POST line) file name, byte size, format/dimensions and SHA-256 prefix; optional correlation id prefix `[<sku>#<n>] `.

### Renderer side: `detectionController.ts` + `AnnotationContext.tsx`

All Watch-annotation detection state lives in **`DetectionController`** (pure TS, `src/context/detectionController.ts`), one per `AnnotationProvider`; React just mirrors it (`useReducer` re-render on change) and feeds it a refreshed `invoke` via a ref (so it never holds a stale `batch`).

- **State per SKU:** `statuses` (`idle|pending|success|failed`), `predictions`, `errors` (structured failure), plus global `circuitBroken` and `consecutiveFailures`. Per-SKU maps ⇒ **a failure for SKU A cannot appear on SKU B**.
- **Entry points:** `select(sku)` (current SKU — the trigger effect, only for `unannotated` SKUs with no boundaries, Automatic mode only), `prefetch(sku)` (next SKU; gated by `isPrefetchEligible` so it never starts before the current SKU settles; **disabled while the breaker is open**), `retry(sku)` (forced — Retry button and breaker auto-recovery).
- **Renderer `SingleFlightQueue<K>`** (keyed, in `detectionController.ts`, re-exported from `AnnotationContext.tsx`): one job at a time **and at most one request per key outstanding** — `enqueue(key)` for the key currently in flight is **dropped** (forced or not). This fixed a real bug: a duplicate queued behind an in-flight request could fail *after* the first succeeded and overwrite its success ("AI detection failed" despite a good API answer).
- **Correlation/stale guard:** every request gets `requestId = "${sku}#${seq}"` (threaded through IPC payload → `detectBoundaries` logs → echoed on the result); a response whose id is not the latest for that SKU is discarded (`discarded-stale`). With the queue fix this is defense in depth.
- **Circuit breaker:** `shouldTripCircuitBreaker(n) ⇔ n ≥ 3` consecutive failed detections (a retry-recovered detection is a success; two failed attempts of one SKU count as **one** failure). A success anywhere resets the counter and closes the breaker. While open: prefetch is off; **selecting a SKU still sends a single probe** (only when nothing else is outstanding — otherwise skipped, no pile-up); success closes the breaker. (Previously an open breaker silently blocked every later SKU — fixed.)
- **Auto-recovery:** while the breaker is open (and Automatic mode), a self-rescheduling timer in `AnnotationContext.tsx` calls `detection.retry(currentSku)` after `nextCircuitRetryDelayMs(attempt)` = `min(15 s · 2^attempt, 120 s)`; it stops when the breaker clears or the provider unmounts.
- **UI (`InfoPanel.tsx`):** `detectionBadge(status, circuitBroken)` — the SKU's **own state wins**: `success` always shows success (so the global "AI detection unavailable" badge cannot stay on a SKU whose probe/retry succeeded), `pending` ⇒ "Detecting…", `failed` ⇒ "Detection failed — using default guides" (or "AI detection unavailable — continuing manually" when the breaker is open), `idle` ⇒ unavailable if breaker open else detecting. Failed states show a **Details** expander (code, httpStatus, duration, endpoint, attempts, cause, technicalMessage). Retry button always present in failed states.
- Manual mode: **zero** detection requests.

---

## 13. Concurrency

### Rules (the load-bearing ones)

1. **Across products: concurrent.** `executeJob` runs `Promise.all(availableProductTypes.map(runProductPipelineGuarded))`. A failure in one product never aborts another.
2. **Within a product: strictly sequential stages** — preprocessing → editing → post-processing; and post-processing scripts strictly sequential in canonical order (each script's output feeds the next).
3. **Preprocessing runner is a process-wide singleton** (`preprocessRunner`, one active job). Sandbox serializes starts with a **module-level** `preprocessingDispatchQueue` (shared across all runs in the process).
4. **Ring & Bracelet share one runner instance** (`ringBraceletRunner`). Serialized by module-level `ringBraceletDispatchQueue`. Earring has its own runner (no queue needed within a run beyond the runner's own guard).
5. **Watch AI detection:** one request at a time app-wide via `boundaryDetection.detectionQueue`. Watch images are processed **one at a time** (a plain `for` loop), mirroring Legacy's own one-at-a-time Watch queue. Optional remote UBG preprocessing is serialized separately by one worker in the service process; use one service process per GPU.
6. **Per-run persisted writes** are serialized by `queueRunUpdate` (per-runId promise chain). `sandboxRunRegistry` additionally serializes **all** registry writes (single shared `index.json`). `sandboxReviewService` serializes review actions per run. `batchRegistry` serializes its own writes; `subprocessRunner` chains each job's stage persists.
7. **Retry Image:** different images of the same or different products can be retried **concurrently**; each uses an isolated workspace and per-SKU recorder methods; the same image cannot be retried twice at once (`retrying` set). Retries use the **same** dispatch queues/SingleFlight — a Watch retry goes through the one detection queue; Ring/Bracelet retries go through `ringBraceletDispatchQueue`; preprocessing retries through `preprocessingDispatchQueue`.
8. **Product pipeline must be terminal** (not running/queued/unavailable) before an image of it can be retried — a retry never races its own product's in-flight pipeline.

### Why things must NOT run concurrently

- Watch API: concurrent requests hang the whole service (renderer and main both enforce single flight).
- Preprocessing/ring/earring/Gemstone runners: a second `start()` is rejected outright; preprocessing models (BiRefNet/SAM2/ESRGAN) are large and loaded per process.
- Post-processing scripts: each consumes the previous script's directory; they are whole-directory batch jobs.
- Registry/index files: read-modify-write on one JSON file races without serialization (this caused a real rename-failure bug earlier).

### Dangerous shared mutable state

- **Module-level singletons shared with Legacy:** the four subprocess runners' `activeJob` slots, `mainProcessJobEvents` (a shared EventEmitter — runner done/progress events for *any* job; filtering is by `jobId`), the dispatch queues, `detectionQueue`, `retrying`, `pendingJobs`, `activeJobs`, `cancelRequestedRuns`, `cancelHookSets`, `runWriteQueues`. A Legacy-initiated preprocessing or Gemstone job in flight makes a Sandbox start on that same runner fail with "already running" (Sandbox's queues only order Sandbox's own starts), and vice versa. There is no cross-feature arbiter.
- `observeJobEvents` assumes the runners are single-flight per channel and only sees the job the caller started.
- `pythonResolver` caches resolved interpreters for the process lifetime.
- Per-key `predictedRef`-style caches in the renderer controller (a SKU with any result is never auto-re-requested; only forced `retry`).
- `pendingJobs` is in-memory: `startJob` only works in the process that created the job.

---

## 14. Progress / events

- **Event bus:** `engine/events.ts` — a Node `EventEmitter`; `publishJobState(fullState)` after every persisted update; `subscribeToJobProgress(listener, jobId?)`. IPC adapter: `registerSandboxHandlers()` subscribes once and calls `notifyAllWindows('sandbox:run-updated', state)`; the renderer (`SandboxWorkflowContext`) adopts events for the run it is watching and ignores older `updatedAt`. Because each event carries the full persisted state, a late subscriber is as informed as an early one; `sandbox:get-run` reconstructs after reload.
- **Real signals only** (no fabricated progress): runner NDJSON `progress/complete/error` (heartbeats ignored), Watch per-step calls, the orchestrator's own stage boundaries. Mappings: UBG (`upscale/birefnet/sam/plugin/save`), Ring/Bracelet/Earring (`progress start` ⇒ editing running; Ring: `ring_segmentation` stage then later stage ⇒ segmentation done; `complete` ⇒ done; `error` ⇒ structured fail on the right stage), Gemstone NDJSON stage starts/completions across all five Editing substages (tilt failure becomes `GEMSTONE_TILT_REVIEW`), Watch (`ai_detection` then `editing`), post-processing scripts (`pp:<id>` running/done/failed — batch-global).
- **Recorder:** `JobProgressRecorder` buffers mutations ~150 ms into **one** persisted write + event; `flush()` at product settle points. `failItem/completeItem/cancelItem/setItemStage/finishStages` are pure transitions: terminal items are never relabelled; cancel only affects pending/running stages; failing an item marks the matching stage failed (Ring segmentation failures are attributed to `ring_segmentation`).
- **Per-image state:** `stage` (current label), `stages[]` with `pending|running|done|failed|skipped`, `startedAt/finishedAt`, structured `failure`, `attempt/history`.
- **Product-level:** pipeline `status`, `stage`, `activity` (e.g. "Running compressorNew — batch post-processing"), `failure`.
- **Derived (pure, renderer-safe) — `summarizeImageProgress` in `src/sandbox/lib/sandboxRunProgress.ts`:** images complete/failed/cancelled/unavailable out of runnable products' images, per-product counts, "current" images with stage, elapsed time, **throughput (images/min)** and **ETA**. ETA is `null` unless ≥2 images have finished per-image work after ≥3 s of runtime; it covers **image processing only** (post-processing time unknown) and is labelled so. `summarizeSandboxRunProgress` is the older pipeline-level rollup.
- **Intentionally not fabricated:** per-image percentages, post-processing percentages, an ETA when data is insufficient.
- **UI:** `SandboxRunPanel` (counts, current image/stage, per-product expandable image lists with stage chains `✓ → ○`, batch labels, structured error blocks with action + "Technical details" expander, Cancel/Review/Retry Run/Retry Image; header shows "Retrying image…" when only a retry is active).

---

## 15. Review / approval

### Item construction (`sandboxReviewService.getSandboxReviewItems` → `buildSandboxReviewItems`)

One `SandboxReviewItem` per normalized batch image, **including failed/unavailable** (never silently dropped). Fields: `sandboxRunId, productType, sku, processingStatus, processingError, sourceImagePath, outputPath, compareOutputPath, measurement, disposition, postProcessingComplete`. Built from: the run, the **re-resolved Temporary Batch** (via `resolveTemporaryBatchDetail` — review therefore fails/returns null if the batch can no longer be resolved), and the **Legacy Batch stage records** of each pipeline (`type 'editing'|'watch'`, matched by SKU stem).

**Artifact paths:** an item's `outputPath` is the **final post-processing artifact**, not the editing output: `resolveFinalArtifactPath(postProcessingOutputDir, editing outputPath, productType)` joins the pipeline's final dir with the editing file's basename (Gemstone: `;compare` → `;frontImage`); returns `null` if the file isn't actually there (never falls back to the editing path). `compareOutputPath` = the editing record's `assets.compare` resolved the same way (Earring and Gemstone have it from Editing; **Ring/Bracelet have no `assets.compare` from Editing** — their `;compare` is created later by `makeCompareRB` and is not wired into the review item).

### Eligibility

`isItemReviewable = processingStatus==='completed' && outputPath!==null && postProcessingComplete===true` (pipeline `completed` + `postProcessingOutputDir` set). `isItemActionable = reviewable && disposition pending`. Run reachability: terminal run status, ≥1 reviewable item; `cancelled` is never reviewable.

### Disposition model

`SandboxDisposition { state: 'pending'|'approved'|'rejected', reason, instructions, assignedEditor, decidedAt }`, stored on the run: `dispositions[productType:sku]` and `handoffResults[productType:sku]` (keyed by **product+SKU**, never SKU alone). Absence ⇒ pending. Transitions are one-way: only `pending → approved|rejected`.

### Actions (`approveSandboxItems` / `rejectSandboxItems`, serialized per run)

- **Approve:** requires reviewable + pending → writes `approved` + calls `sandboxApiClient.handoffApprovedToQa({sandboxRunId, productType, sku, outputArtifactRef, compareArtifactRef})`.
- **Reject:** requires a non-empty **reason** and an **assigned editor** (`SandboxEditor {id,name}` from `listEditors()`); optional instructions → writes `rejected` + `handoffRejectedToManualEditor({…, outputArtifactRef, sourceArtifactRef, reason, instructions, assignedEditor})`.
- Handoff outcome stored in `handoffResults` (`ok`, `error`, `handedOffAt`). Disposition is written even if handoff fails (the failure is recorded; no automatic re-handoff exists).
- **Current reality:** both handoffs go to `MockSandboxApiClient`, which only appends to an in-memory log and returns `{ok:true}`. **No real QA or manual-editor system exists.**
- Image-level actions in UI: multi-select + bulk approve/reject, filters (all/pending/approved/rejected/failed, by product), before/after slider (`BeforeAfterSlider`; "before" = source image, or `;compare` for Gemstone), zoom, fullscreen. (The slider labels read "Source" / "Editing Output" even though the "after" is the final post-processed artifact — stale label.)
- **Persistence/recovery:** dispositions/handoffs persist in the SandboxRun JSON; survive restart. `getSandboxReviewItems` recomputes everything else from disk on demand.
- After a successful **Retry Image**, the retried item becomes reviewable again (pipeline `completed`, artifacts merged); its old disposition (if any) is not reset by retry code — retry only applies to **failed** images, which could never have been approved.

---

## 16. Retry system

### Retry Image (`retryImage(runId, productType, sku)` in `sandboxOrchestrator.ts`)

**Purpose:** re-run exactly one failed image through the same stages/runners/queues as a normal run, never touching other images.

**Refused with `RETRY_NOT_APPLICABLE` (nothing changed) when:** run/image unknown; item isn't `failed`; failure is `retryable:false`; already being retried; its product pipeline is `running|queued|unavailable` (or run mid-cancel); the run has no `inputItems` snapshot (runs created before this feature).

**Restart boundary** (`determineRestartBoundary`): from the item's **own persisted stage state** — the failed stage's `phase` (fallback: `failure.stage`): `post_processing` ⇒ restart at post-processing **if the editing artifact for that SKU still exists**, else falls back to `editing`; `editing` ⇒ restart at editing **if** an editing-input or preprocessed file for the SKU exists, else falls back to `preprocessing`; otherwise `preprocessing`. Upstream artifacts are reused, never recomputed.

Gemstone refines an Editing retry within the shared Python runner using the failed substage and its per-SKU checkpoints: `initial_trim` starts without copied checkpoints; `tilt_correction` reuses initial trim; `post_correction_trim` reuses initial trim and tilt output; compare failure reuses the corrected pool but regenerates compare; front-image failure reuses the corrected pool and a valid compare, regenerating frontImage only. Checkpoints are validated before reuse, and missing/invalid checkpoints are recreated by the runner. A `GEMSTONE_TILT_REVIEW` Sandbox failure is retryable and follows this Editing retry path. Legacy currently has no per-image Retry Image operation.

**Mechanics (`executeRetry`):**
1. Under `queueRunUpdate`: append the failed attempt to `item.history` (`{attempt, failure, failedAt, restartedFrom}`), `attempt++`, `status='running'`, clear failure/error, reset stages from the boundary on to `pending`; a finished run stays terminal (`cancelRequested` cleared if terminal).
2. Work happens in an **isolated per-attempt workspace** `sandbox-runs/<runId>/retry/<sku>-<attempt>/` (the path helpers are called with `workspaceId = "<runId>/retry/<safe>-<attempt>"`), with its own temporary Legacy Batch (`Sandbox retry — …`). Earlier attempts' scratch dirs for that SKU are removed (exact-match regex, so `A` never touches `A-1`).
3. Preprocessing boundary: re-materializes the image, probes it, runs preprocessing through the shared queue. Editing boundary: copies the SKU's preprocessed/editing-input artifact into the retry workspace. Post-processing boundary: copies the SKU's existing editing-output files.
4. Editing and post-processing run as a **single-image chain** in the retry workspace using the same adapters/runners/queues.
5. **Commit only on success:** if measurement scripts (`autoMCFF`/`autoMeasurementCalculator`) are selected, a **staged merged directory** (existing final dir + the retried image, excluding old CSV/XLSX) is built and those scripts re-run over it so batch-level measurement data covers all images; then **only that SKU's files** are copied into the real final dir (overwriting only its own files), earlier-stage artifacts are copied back into the product's `preprocessed/`, `editing-input/`, `editing-output/`, the retried SKU's Legacy stage record is upserted into the product's **original** Legacy Batch (`mergeStageRecord`, paths rebased), the item is completed and the pipeline set `completed` with `postProcessingOutputDir`/artifacts; run status is re-derived **in the same write** (`withDerivedStatus`) so a reader never sees a finished image beside a stale run status.
6. **On failure:** structured failure replaces `item.failure` (history keeps the previous one); the run status is re-derived (e.g. `failed` ⇄ `partially_completed`); nothing is merged.

Properties: successful images are byte-for-byte unchanged (tested via snapshots incl. mtimes); attempt history is cumulative; retry state is persisted so it survives renderer reloads; `recoverInterruptedJobs` marks an image left `running` in an otherwise-finished run as `RUN_INTERRUPTED` (retryable again, history intact).

UI: `SandboxRunPanel` shows **Retry Image** on a failed, retryable image when its product is not mid-pipeline (button disabled while the request is in flight), "attempt N", and an expandable "Previous attempts (n)" list.

### Run-level behavior today

There is **no engine-level "retry run"**. The UI's **Retry Run** button simply clears the active run and calls `startRun()` again — a **brand-new SandboxRun** from the same batch + config (the previous run stays untouched in the registry). Interrupted/failed runs are recorded as such; nothing is resumed or partially re-executed automatically. Cancellation is per-run and cooperative.

---

## 17. Persistence and recovery

### What is persisted where (under `<dataDir>` = Electron `userData` by default)

```
userData/
  batches/                      Legacy registry (index.json + <id>.json; quarantine/)
  sandbox-runs/
    index.json                  { version, nextSeq, runs: SandboxRunSummary[] }  (summary fields only)
    <runId>.json                SandboxRunDetail (items, pipelines, universalConfig, inputItems, dispositions, handoffResults, failure, timestamps)
    <runId>/workspace/<product>/{source,preprocessed,editing-input,editing-output/.gemstone-workspace/{initial-trim,tilt-correction,corrected-pool},post-processing/<scriptId>/}
    <runId>/retry/<sku>-<n>/…   Retry Image scratch (+ -merge staging dirs)
    quarantine/                 Corrupt registry files (renamed *.corrupt)
  logs/wpa-YYYY-MM-DD.log       NDJSON, 14-day retention
  boundary-endpoint.json, prefs/*.json (folder history, presets, shadow profiles, appearance…), session files (Watch annotations v4)
```

- **Atomic writes** (`services/atomicFile.ts`: write tmp + rename) for registry/index/prefs. `sandboxRunRegistry` mirrors `batchRegistry`: index rebuilt from detail files if missing/corrupt; unreadable detail files quarantined.
- **Workspace** is Sandbox-owned (`sandboxWorkspace.ts`); `safeSegment` strips separators/`..` from SKUs and `assertWithinDir` rejects paths escaping the workspace (`UNSAFE_PATH`).
- Sources are **copied** into the workspace (`materializeProductImages`); originals are never modified.

### Startup recovery (`main.ts`)

`reconcileBatchesOnStartup()` (Legacy) then `automationEngine.recoverInterruptedJobs()`:
- Runs/jobs with status `draft|validating|running` that this process isn't executing (`activeJobs`/`pendingJobs`) are recorded truthfully: a `draft` never started ⇒ `cancelled`; otherwise every non-terminal item becomes failed `RUN_INTERRUPTED`, pipelines failed, run `failed` with `failure.code RUN_INTERRUPTED`. **Completed work is never relabelled; nothing is resumed or duplicated.**
- Terminal runs updated in the last 30 days that still show items `running|queued` (an interrupted Retry Image) ⇒ those items failed `RUN_INTERRUPTED`, status re-derived.
- Idempotent (second call returns `[]`).

### What survives restart / what does not

Survives: run records, per-image state, dispositions/handoffs, artifacts on disk, retry history, Legacy batches, session files. **Does not:** in-flight subprocess work (a dead process cannot resume — execution state is in memory), `pendingJobs` (a `draft` run created before restart cannot be started afterward by `startJob`), the in-memory cancel/queue state, renderer detection state (rebuilt on mount), the mock API's handoff log.

---

## 18. External dependencies

**Desktop local runtime**
- **Node/Electron:** electron-vite, React 18, TypeScript, `sharp` (native N-API module; used by main process and by `@wpa/processing`), `xlsx` (in `@wpa/processing`), `commander` (Phase-0 CLI), Vitest.
- **Python (macOS-tested; developer's interpreter `~/miniconda3/bin/python`, Python 3.11):**
  - Preprocessing/runners: torch, torchvision, transformers, safetensors, pillow, numpy, einops, timm, kornia, realesrgan, basicsr, opencv, sam-2 (git), plus numpy/Pillow/cv2 for Ring/Bracelet/Earring runners. The interpreter chosen by `resolvePreprocessingPython()` is used for **all** of preprocessing, Ring/Bracelet and Earring runners.
  - Ring segmentation: **onnxruntime** (+ numpy, opencv) in that same interpreter; `preprocessing/RingBracelet/ring_segmentation/requirements.txt` declares its runtime dependencies and protobuf constraint.
  - Gemstone Editing: uses the same `resolvePreprocessingPython()` interpreter (so it must satisfy the UBG torch/sam2/basicsr probe) plus Pillow, NumPy, OpenCV, OpenPyXL, and xlrd for `.xls` metadata. `preprocessing/UBG/requirements.txt` contains the Python Gemstone/UBG requirements.
  - Post-processing wrappers: Pillow only (own resolver, `import PIL`); `autoMeasurementCalculator`: pandas + openpyxl. `compressorNew` also needs a Node runtime (the app's Electron binary by default) and the repository's `node_modules` sharp 0.33.5; it no longer uses `imagequant` (GPL libimagequant 2.15.1) and has no numpy requirement.
- **Optional remote preprocessing service:** separate Python process/container; API requires FastAPI, Uvicorn, python-multipart, and Pillow in addition to UBG dependencies. Its post-processing API additionally needs numpy and, for `compress` and `fit_to_canvas`, Node.js ≥ 18.17 with sharp 0.33.5 (`preprocessing/service/png_compress/`, own `package-lock.json`; Docker copies Node and `npm ci` output from a `node:22-bookworm-slim` stage). sharp's prebuilt libvips bundles the BSD-2-Clause libimagequant 2.4.1 fork; the previously used `imagequant` Python package (libimagequant 2.15.1, GPL-3.0-or-later/commercial) was removed. AVIF is not supported anywhere in the API. It uses `WPA_PYTHON_EXECUTABLE` (defaults to that service interpreter), not the desktop's `resolvePreprocessingPython()`. Its `constraints-cu121.txt` pins torch 2.5.1+cu121 / torchvision 0.20.1+cu121 and preserves `protobuf>=4.25.8,<5`; remaining UBG dependencies are inherited from the current loose UBG requirements rather than locked transitively.
- **Model files (local, git-ignored, not committed):** UBG: `preprocessing/UBG/models/RealESRGAN_x2plus.pth`, `RealESRGAN_x4plus.pth`, `models/sam2/`; BiRefNet weights loaded by `stage0/` (Hugging Face/transformers-style; see `UBG/docs`, `download_models.py`). Ring: `ring_segmentation/models/model.onnx` (SHA-256 `fb44a8ca…`) and `ownership_refiner.onnx` (`803b83a6…`) from PixelForge release `v15_layer_refiner_v8_exact_e6`.
- **protobuf compatibility:** both `preprocessing/UBG/requirements.txt` and `preprocessing/RingBracelet/ring_segmentation/requirements.txt` require `protobuf>=4.25.8,<5`. Repository notes explain the upper bound: `wandb 0.16.x` pulled through timm/BiRefNet is incompatible with protobuf 5+, and the current PixelForge/ONNXRuntime environment also requires the 4.25.8 floor. Keep the environments compatible when resolving Python dependency updates.
- **`pixelForge/`** is tracked in git (including the two ONNX files) purely as the source/reference project; production code does not reference its path.

**External (remote)**
- **Watch boundary-detection API:** `https://watchdialcoord.clouddeploy.in` (§12), used by Watch AI mode.
- **Preprocessing service:** separate internal endpoint used only when `WPA_SANDBOX_PREPROCESSING_BACKEND=remote`; local is the default. Its auth token is `WPA_PREPROCESSING_SERVICE_TOKEN` in the desktop and `WPA_PREPROCESSING_API_TOKEN` on the service. Configure HTTPS/private networking and secret delivery outside this repository. The same endpoint serves post-processing when `WPA_SANDBOX_POSTPROCESSING_BACKEND=remote`, with its own token (`WPA_POSTPROCESSING_SERVICE_TOKEN` desktop / `WPA_POSTPROCESSING_API_TOKEN` service); for URL inputs it fetches only from hosts IT lists in `WPA_POSTPROCESSING_ALLOWED_HOSTS`. Staging images: `https://minio.clouddeploy.in/testing` (allow-list via deployment env only; `preprocessing/service/staging.postprocessing.env.example`).
- **Sandbox API:** *does not exist*. `SandboxApiClient` (list Temporary Batches, get detail, list editors, QA handoff, manual-editor handoff) has only a mock; the real wire protocol was never supplied and **must not be invented**.
- **Hugging Face / model hosting:** needed only when (re)downloading UBG models (not at runtime if already local).

---

## 19. Packaging / deployment reality

Honest status:

- **The Automation Engine is not independently packaged.** It lives inside the Electron app's main-process source tree (`apps/desktop/electron/sandbox/**`) and imports Electron-bound modules (§5 list). There is **no separate package.json, build, or entry point** for it; `engine/runtime.ts` is a *seam*, not a finished host abstraction. A standalone (non-Electron) host cannot start the engine today without shimming `electron`'s `app`, `ipcMain`, `BrowserWindow`.
- **Electron dependencies that remain:** `batchRegistry` (userData), `subprocessRunner` + feature `*Handlers.ts` (`app.getAppPath()` for runner paths; `app.getPath('temp')` in Earring/Gemstone sidecars; `ipcMain`; `BrowserWindow` broadcast), `logger`, `pythonResolver` (logger), `boundaryEndpointPrefs`, `shadowProfileDefinitions`, `sandboxHandlers` (transport).
- **`@wpa/processing`** is consumed as a prebuilt CJS bundle (`dist/index.cjs`, `dist/data.cjs`) — must be rebuilt after source changes (§2 trap).
- **Python:** no bundled interpreter, no lockfile/venv management in the repo; discovery relies on conda-style home directories or PATH. Candidate directories are the only interpreter path assumptions in production code (no developer-specific absolute Python path in app code); **three test files hardcode `/Users/apple/miniconda3/bin/python`** (`earringRunnerIntegration`, `subprocessRunnerIncrementalPersistence`, `shadowEngineRegression`).
- **Standalone preprocessing service:** `preprocessing/service/` has its own FastAPI entry point and requirements; it does not make the Sandbox Automation Engine standalone. Sandbox selects it only with `WPA_SANDBOX_PREPROCESSING_BACKEND=remote`; local remains default, `none` stays local, and trim/rotate/resize/editing remain in Sandbox. API URL/token are environment configuration; remote errors do not fall back locally. The service container has not been built here; its intended CUDA/T4 runtime is unverified.
- **Remote post-processing:** the same service image serves the CPU post-processing API; the Dockerfile sets `WPA_POSTPROCESSING_DATA_DIR=/var/lib/wpa-postprocessing/jobs` (mount durable storage). Sandbox selects it only with `WPA_SANDBOX_POSTPROCESSING_BACKEND=remote` for `compressorNew` and `imageResizeNew`; everything else stays local and remote errors never fall back locally. Post-processing has no release dependency on preprocessing (separate token, data dir, queue) and can be enabled when ready. The Docker build (including the Node/sharp stage, which fails unless sharp reports libimagequant 2.4.1) has not been run here.
- **Gemstone runner path:** `gemstoneHandlers.runnerPath()` resolves `postProcessing/gemstone/runner.py` relative to `app.getAppPath()` (`../../postProcessing/...`), following existing runner-path conventions. The repository does not establish that this layout is included in a packaged installer; packaged-app runner and model/runtime availability have not been verified.
- **Model distribution is manual:** UBG weights, SAM2 and BiRefNet must be placed/downloaded by the developer; Ring ONNX files via `install_models.py` (copies from the tracked `pixelForge/deploy`, SHA-verified) or `RING_SEGMENTATION_MODEL_DIR`. No packaging step bundles them (`electron-builder`/installer config was not found in the repo).
- **Service deployment is deliberately separate:** `preprocessing/service/Dockerfile` is built with repository-root context, excludes model weights, mounts BiRefNet/SAM2/RealESRGAN paths and a durable job directory, and runs one Uvicorn worker/GPU. IT must provide NVIDIA Container Toolkit/driver, HTTPS or private network access, reverse-proxy limits, and a secret source. `requirements.txt` inherits unpinned UBG dependencies (the PyTorch CUDA/protobuf constraints and API deps are pinned, but it is not a complete transitive lock). Do not treat the current Dockerfile as T4-validated.
- **Platform:** developed/tested on macOS (Apple Silicon, MPS-aware cooperative cancellation); Windows paths are coded in the resolver but unverified here.
- **GPU/CPU:** UBG uses torch (MPS/CUDA/CPU as available); Ring ONNX is CPU-only by design.
- **Remote service model loads:** it launches the existing UBG subprocess once per job, so BiRefNet/SAM/RealESRGAN do not stay resident between requests. Its queue is per service process, not distributed; run one service process/container per GPU. Job metadata survives restart, but queued/running work is marked failed and not resumed. Outputs persist until every artifact is retrieved and retention cleanup is triggered by a later submission.
- **Hardcoded/local risks:** default Watch endpoint URL constant; `DEFAULT_WATCH_ENDPOINT` duplicated in `sandboxPreflight.ts`; `sandboxApiClient` sample image path under `projectRoot/sampledata`; development batches under an external SSD path appear only in the developer's userData files, not in code.
- **What would have to change before handing the engine to another application** (listed, **not** to be solved here): replace/inject the Electron-bound modules above behind a host interface (data dir, project root, temp dir, logger, event broadcast, runner path resolution, Python resolution); decide how Legacy `Batch` records (currently required per product pipeline) are provided or removed; provide a real Temporary Batch source and handoff targets (the Sandbox API); define packaging/distribution for Python env + models; define process model for the singleton runners; give `startJob` a durable queue (today `pendingJobs` is in-memory).

---

## 20. Testing

### Organization

`tests/*.test.ts` (Vitest, node env; most use `vi.mock('electron', …)` with a scratch `userData` dir, `vi.resetModules()` between tests, and `sharp`-generated synthetic images). `tests/fixtures/boundaryApi/*.json` = captured/hand-built Watch API responses (each with provenance). **There is no jsdom/React Testing Library** — UI logic is tested by extracting pure functions/classes (`isPrefetchEligible`, `DetectionController`, `detectionBadge`, `summarizeImageProgress`, …) and by `renderToStaticMarkup` for presentational components (`SandboxRunPanel`). Effects/hooks are **not** rendered in tests.

### Important suites

- **Engine/Sandbox:** `automationEngineBoundary` (interface only, no UI), `automationProgress`, `automationFailures` (failure injection through the real engine; fetch is the only substituted edge), `automationRuntimeAndRunners`, `automationGemstone`, `automationRetryImage`, `automationRunPanel`, `automationErrorModel`, `sandboxOrchestratorExecution`, `sandboxFullEndToEnd` (Watch with mocked HTTP + real `processWatch`, Ring/Bracelet/Earring with real Python runners and real post-processing, real review/approve/reject, simulated reload), `sandboxPostProcessing*`, `sandboxPreprocessing*`, `sandboxReview*`, `sandboxRunRegistry`, `sandboxHandlersIpc`, `sandboxLocal*`, `sandboxWorkspacePathSafety`, `sandboxWatchEditingIsolation`, `normalizeSandboxProductData`, `sandboxUniversalConfig`, `sandboxPreflight`, `pngCompressorPreflight` (compressor runtime check: success, missing sharp, wrong libimagequant, missing Node, session caching, and no check for Necklace-only/remote/app-level preflight).
- **Gemstone:** `automationGemstone` uses synthetic images, `preprocessing.operation='none'`, the real headless Gemstone runner and Python image processing for tilt/pass-through, trims, orientation/scaling, artifact selection, and retry orchestration. It covers ineligible pass-through, eligible correction, tilt-to-manual-review, metadata rejection, independent corrected-pool branches, output naming, and Final Review mapping. Retry harness cases substitute the per-branch algorithm functions to force stage failures and count which stages are reused; Sandbox compressor failure tests exercise isolated post-processing retry. No UBG model inference is part of these tests.
- **Ring model:** `ringSegmentationModel.test.ts` — real runner + real ONNX model: frontFullImage pixel-identical, frontImage only ever loses alpha, naming/layout, Bracelet output byte-equal to the original CV path (with `onnxruntime` poisoned), no torch/rembg/sam2/basicsr/fastapi imported on the Ring path, no `/pixelForge` or user paths in code, structured failure tokens, engine retry on a broken model. Real-photo cases use two background-removed ring images placed in `sampledata/` and are `skipIf`-guarded.
- **Watch AI/detection:** `boundaryDetectionMapping` (mapping, timeouts, network/HTTP/malformed/`success:false`, retry, structured diagnostics, requestId), `detectionController` (cross-SKU isolation, stale guard, breaker, probe, badge, retry interaction using the **real** `detectBoundaries` with mocked fetch), `singleFlightQueue` (renderer queue incl. same-key rule), `mainProcessSingleFlightQueue`, `annotation*`, `boundaryProvenance`, `sessionAiSource`.
- **Processing core:** `processingPipeline` (incl. the dial/right-strap gap regression at `widthMm: 20.0`), `knownGoodProcessing`, `shadowEngineRegression`, `dataLayer`, `metadataLayer`.
- **Legacy infra:** `batchModel`, `batchRegistry*`, `subprocessProtocol`, `subprocessRunnerIncrementalPersistence`, `earringRunnerIntegration`, `workflowPreparation`, `imageRotation`, `preprocessing*`.
- **Remote preprocessing:** `tests/remotePreprocessingClient.test.ts` covers request config propagation, auth, image upload/output mapping, partial image failures, status/progress, request/network timeout, malformed responses and missing artifacts. `preprocessing/service/tests/test_service.py` covers health/auth, multipart validation, config-to-runner CLI propagation, progress/results/download, partial failures, workspace isolation, missing models, runner startup failure, and invalid outputs with a fake runner; it tests the HTTP/process boundary, not real UBG inference.
- **Remote post-processing:** `preprocessing/service/tests/test_postprocessing_ops.py` (each operation's pixels and params; transparent inputs skipped and returned unchanged; no EXIF rotation; pad 0/0; PNG-only; real sharp compression: palette PNG, zlib level 9, transparency, composited-PSNR quality, the bundled libimagequant version; `fit_to_canvas` resizing exactly equal to sharp's `resize(fill)` for enlarging, shrinking and mixed sizes, same size without Node, `DEPENDENCY_MISSING` without Node; skipped with a stated reason when Node/sharp is absent), `test_source_fetch.py` (allow-list parsing, SSRF address checks, DNS pinning, redirects, size/timeouts against a local HTTP server; the staging allow-list configured through env only), `test_postprocessing_api.py` (routes, separate tokens, JSON and multipart, validation codes, per-image failures/skips returning originals, idempotency and `409` conflicts, cancel, restart, retention, and that a blocked GPU job does not delay post-processing). `test_local_compressor.py` (the desktop's local compressorNew: byte-identical to the service for RGBA/RGB/palette/LA inputs, numpy-free import, the BSD-libimagequant guard, `DEPENDENCY_MISSING` without Node and no output, no AVIF/`imagequant` in either script). `tests/acceptance/` is a pixel-diff harness against the API team's reference fixtures (skips until they exist). Desktop: `tests/remotePostProcessingClient.test.ts` (client protocol, retries, cancellation/timeouts, results validation), `tests/sandboxPostProcessingRemote.test.ts` (backend selection, local mode untouched, no fallback, chunking, pad planning, runner cancellation), and `tests/remotePostProcessingService.integration.test.ts` (real adapters against a real local service; runs only with `WPA_TEST_SERVICE_PYTHON` set).

### Known failing / skipped / flaky (do not hide)

- **Known failing fixture:** `tests/knownGoodProcessing.test.ts` → `processes 'TH1710451W-real-sample'` fails with `Missing fixture: sampledata/TH1710451W.png`. That file has **never** existed in this checkout; it is the single expected failure. The two synthetic cases in the same file pass.
- **3 tests skipped** (`itReal.skipIf`): the real-ring-photo cases of `ringSegmentationModel.test.ts` need `sampledata/ring-real-heart-band.png` / `ring-real-oval-solitaire.png`, which are no longer present (`sampledata/` currently holds `1688KM11.png` and `HAB007J1.png`).
- **`sampledata/` is gitignored** as a directory, but `1688KM11.png` is tracked from an early commit (it was once deleted from the working tree and had to be restored with `git checkout`); many tests (Watch mapping/E2E/failure injection) depend on it.
- **Observed intermittent flakes (not root-caused):** a Gemstone retry test once failed transiently in a full-suite run; two `automationRetryImage` tests failed once in one full run and passed in isolation and in the next full run. The Gemstone implementation's later focused verification reported these suites passing. These involve real subprocesses/timers under load.
- `npx tsc` from repo root fails on `tests/` (import extensions / implicit any) — that is not the project's gate; the gate is `apps/desktop` `tsc --noEmit`.

### Verification records

**Earlier full-suite baseline (2026-09-30):** desktop `tsc --noEmit` and `electron-vite build` succeeded; Vitest reported 508 passed, 3 skipped, and 1 failure for the known missing `sampledata/TH1710451W.png` fixture. This is historical baseline data, not a claim about the current full suite.

**Gemstone implementation verification (reported 2026-10-14; not rerun during the documentation update):** 120 focused Vitest tests passed across `automationGemstone`, `normalizeSandboxProductData`, `automationProgress`, `sandboxPostProcessing`, `batchModel`, `subprocessProtocol`, and `automationRetryImage`; the desktop TypeScript check passed; `@wpa/processing` and desktop builds passed; Python compilation for the relevant scripts and adapters passed; `git diff --check` passed in that implementation run. Gemstone tests used `preprocessing.operation='none'`, so no real UBG/model inference or external service ran. Sandbox integration and real headless Python processing were exercised. Legacy was built/type-checked but not driven interactively in a desktop session. Packaged-app path handling remains unverified. This documentation task separately runs `git diff --check` after editing.

**Remote preprocessing implementation verification (2026-10-19):** CPU-only API tests ran in an isolated `/tmp` venv with a fake UBG runner (no package install into the developer's environment); Sandbox client/pipeline tests, the desktop TypeScript check, and desktop Electron build were run. Uvicorn started locally without Electron and `/health` returned `200`. Python files were compiled. These checks do not include real BiRefNet/SAM2/Real-ESRGAN inference, the Docker build (Docker is unavailable in this environment), CUDA, or T4 hardware. The UBG subprocess protocol and model outputs therefore remain to be validated in the deployment environment.

**Remote post-processing implementation verification (2026-12-08, first pass; AVIF and `imagequant` since removed, see the next record):** service tests 99 passed, 2 skipped (AVIF in the Pillow 11 test env; acceptance fixtures absent), in the `wpa-service-test` conda env; AVIF encoding checked manually in the `wpa-service` env. The new desktop tests passed (17 client, 11 Sandbox, 3 real-service integration with `WPA_TEST_SERVICE_PYTHON`). Full Vitest: 516 passed, 30 failed, 14 skipped, plus one failed suite (`ringSegmentationModel`, no resolvable Python); every failure was already failing before this change and is environment-related (no UBG-capable interpreter on this machine, hardcoded `/Users/apple/miniconda3` paths, missing fixture). Preprocessing suites also passed with `WPA_SANDBOX_POSTPROCESSING_BACKEND=remote` set. Desktop `tsc --noEmit`, `build:packages` and `electron-vite build` passed. Not verified: comparison against the reference implementation (no fixtures yet), the Docker image, and fetching from a real CDN.

**Sandbox-team decisions, PNG-only compression, sharp encoder and separate token (2026-12-08):** service tests 128 passed, 1 skipped (acceptance fixtures absent) with Node on `PATH`; without Node the 7 sharp-dependent tests skip with an explicit reason. Desktop remote tests 36 passed (20 client, 11 Sandbox, 5 real-service integration with `WPA_TEST_SERVICE_PYTHON`, which ran sharp inside the spawned service). Full Vitest: 519 passed, 30 failed, 16 skipped, plus the `ringSegmentationModel` suite failure: the same files and per-file counts as the baseline above, all environment-related. Preprocessing suites passed with remote post-processing on. `tsc --noEmit`, `build:packages`, `electron-vite build` passed. Staging: `minio.clouddeploy.in` resolved to a public address and served valid TLS from a development machine (not the deployment network); no staging image was fetched. Not verified: reference fixtures, the Docker build.

**Local/remote compression unification (2026-12-15):** six images (the real `1688KM11` watch cut-out; synthetic photographic ring with soft shadow alpha, flat-colour earring, opaque RGB photo, palette-with-transparency and greyscale+alpha inputs) compressed by the service's `compress`, the new local runner (Homebrew Python 3 with Pillow only, Node and the Electron binary as Node both tried earlier with identical output), the old local runner's `imagequant` settings, and its plain-optimize fallback. Local and remote were **byte-identical on all six**; dimensions kept; all outputs valid palette PNGs (`verify()`), opaque inputs with no alpha. Compared with the old local `imagequant` path: file sizes within −3%/+8% (watch 628 KB vs 583 KB from 2.0 MB; opaque photo 439 KB vs 454 KB); composited PSNR 0.4–1.8 dB lower on photographic images (watch 37.5 vs 39.3 dB over white; ring 47.4 vs 48.6) and similar on flat colour (63.5 vs 62.6), except an already-palettised 64-colour input (60.5 vs 65.7 dB; both far above the 38 dB acceptance threshold). The sharp quantiser dithers alpha more: on the watch 1.2% of fully opaque pixels become slightly translucent (mean −4/255, min alpha 224) vs 0.2% (min 243), and 456 of 581k fully transparent pixels get alpha ≤ 22 (vs 16, ≤ 12). This is the encoder the service already used; changing its settings would change both paths together. On this machine the old local path never quantised at all: its resolved Python had no `imagequant`, so it wrote lossless `optimize=True` PNGs 2.3–3.5× larger than either quantiser. Tests: service suite 161 passed, 1 skipped (acceptance fixtures); desktop real-service integration 5 passed. Full Vitest: 30 failed / 524 passed / 20 skipped plus the `ringSegmentationModel` suite failure without a UBG-capable interpreter (pre-change baseline 31 failed / 487 passed / 11 skipped); with `CONDA_PREFIX` set to the `wpa` env and a `functional_tensor` shim on `PYTHONPATH`, 12 failed / 550 passed / 12 skipped, all 12 being hardcoded `/Users/apple/miniconda3` paths (10), the missing `TH1710451W` fixture, and `sandboxPostProcessingRunner`'s Gemstone case, which still expects `resizeGems` although Gemstone post-processing has been `compressorNew` only since `0d66f14`. One `automationRetryImage` case failed once under load and passed alone and in the next full run. Desktop `tsc --noEmit`, `build:packages` and `electron-vite build` passed.

**Compressor runtime preflight (2026-12-16):** `tests/pngCompressorPreflight.test.ts` 7 passed. Full Vitest with the `wpa` env and shim: 12 failed / 557 passed / 12 skipped (the same 12 environment/stale failures listed in the previous record). Without them: 30 failed / 531 passed / 20 skipped. Two engine tests (`automationGemstone` compressorNew failure/retry and `automationRetryImage` post-processing retry) failed until their fake project roots got the `preprocessing/` symlink, because preflight correctly found no PNG helper there. Desktop `tsc --noEmit`, `build:packages` and `electron-vite build` passed.

**fit_to_canvas resize through sharp (2026-12-28):** the Sandbox team's live check passed `compress`, `remove_shadows`, `trim_necklace` and `pad`, but found `fit_to_canvas` differing from sharp's `resize(w, h, {fit: 'fill'})` when enlarging (edge alpha off by up to ~160; shrinking matched). Reproduced on a 40×30 soft-edged RGBA image: Pillow `LANCZOS` vs sharp, enlarging to 100×75 gave max alpha difference 67 with 1,256 of 7,500 pixels off by more than 8; shrinking to 20×15 gave 2. The resize now runs in the Node helper (`compress-png.mjs --resize`, `SharpPngCompressor.resize`), as agreed ("lanczos3, sharp default"); canvas placement stays in Python. The helper's raw-RGBA path was checked byte-identical to sharp reading the PNG itself for enlarging, shrinking, mixed directions and 1×1, and a same-size resize is an exact no-op in sharp (the service skips Node then). No Pillow fallback. Service tests 171 passed, 1 skipped (acceptance fixtures); without Node 152 passed, 20 skipped. Desktop remote/preflight tests 43 passed, including the real-service integration with `WPA_TEST_SERVICE_PYTHON`. The desktop does not call `fit_to_canvas` (Gemstone `resizeGems` stays local), so no desktop code changed. Not verified: the Sandbox team's own re-run against the deployed service.

**`ringSegmentationModel` failure (investigated 2026-12-15): environment, not a regression.** `resolvePreprocessingPython()` accepts an interpreter only if `import torch, sam2, basicsr` works. The `wpa` conda env has them, but it is a candidate only when `CONDA_PREFIX` points at it, and its `basicsr/data/degradations.py` imports `torchvision.transforms.functional_tensor`, which torchvision 0.29 removed; the file was unpatched (modified 2026-12-08). The suite already failed this way in the pre-change baseline run. With `CONDA_PREFIX` set and an import-alias shim it passes (8 passed, 3 skipped for the missing real-photo samples). The fix is environment-side: re-run `preprocessing/UBG/patch_basicsr_compat.py` in the `wpa` env and launch with `CONDA_PREFIX` set (or point the resolver at that interpreter). The same cause fails the engine end-to-end tests that need Editing (`EDITING_LAUNCH_FAILED` / `PYTHON_UNAVAILABLE`).

### Verified against real external services vs not

Verified live against the real Watch API: request/response contract, `case_bbox`/`dial_bbox` mapping, the idle-stale-backend behavior and the single retry (real controller + real `detectBoundaries` over multiple SKUs incl. forced `no_detection`), Watch processing on real images (HAB007J1 at many widths, gap fix). Verified with real Python runners (synthetic inputs): Ring/Bracelet/Earring runners, real post-processing wrappers, real PixelForge ONNX model on two real ring photos (visually inspected).

**NOT verified automatically / possibly never verified end-to-end in this repo:** the real UBG pipeline (BiRefNet/SAM2/Real-ESRGAN) is not exercised by the Gemstone focused tests (they use `operation:'none'`); the full Electron UI was not clicked through in tests (only presentational/pure logic); anything involving a real Sandbox API, real QA/manual-editor handoff, Windows, or large (500–3000 image) batches; Retry/Recover after a *real* process kill (recovery is tested by seeding persisted state); and packaged installer runner-path/model/runtime availability.

---

## 21. Important architectural decisions

(Only those supported by the current code/history.)

1. **SandboxRun grouping over storing Sandbox orchestration state in Legacy Batch/Stage ("Option B").** Sandbox owns a separate registry; each product pipeline runs on an ordinary Legacy Batch created through `batchRegistry` so existing runners/persistence work. Per-image stages, retries, and dispositions stay on SandboxRun; Gemstone adds review metadata fields to the shared `StageImageRecord`, not SandboxRun state.
2. **One authoritative main-process Watch detection queue.** `boundaryDetection.detectionQueue` serializes every caller (Legacy IPC + Sandbox) because the API breaks under concurrency; the renderer keeps its own keyed queue only for UX bookkeeping.
3. **Direct main-process access for internal processing, not renderer IPC round-trips.** The orchestrator runs in the main process and calls runners/functions directly (`processingBackend`, `waitForJobDone`, `mainProcessJobEvents`); it does import IPC handler modules where they expose those runner instances/functions. `ipc/sandboxHandlers.ts` remains renderer transport. Main-process work is never routed through a renderer IPC round-trip.
4. **Stage-specific queues/concurrency.** Cross-product `Promise.all`; sequential within a product; module-level dispatch queues scoped to each shared singleton runner (preprocessing; ring/bracelet).
5. **Normalized Sandbox product data as the only input model.** One pure normalization/validation boundary; no defaults for Watch `measureBy`, Gemstone `shape`, etc.
6. **Headless post-processing adapters** (registry/contract/runner), whole-directory batch scripts run sequentially in fixed order; outputs verified on disk, never trusted from exit codes.
7. **Keep standalone scripts separate from application entry points while sharing algorithms.** Most Sandbox post-processing wrappers are beside the original scripts; Gemstone is a shared NDJSON Editing runner. It imports the original tilt algorithm's callable and uses shared rotate/resize helpers also used by the standalone rotate/resize scripts; the application avoids their interactive mains and hardcoded folder workflows.
8. **Retry Image restarts at the failed stage** from persisted per-stage state, in an isolated per-attempt workspace, merging only that image on success; cumulative attempt history; reuse of the same queues.
9. **Ring-only PixelForge segmentation**, Bracelet keeps original CV; model used for the **ownership decision only**; `frontFullImage` = preprocessing artifact, `frontImage` = segmented front; no second background removal; models git-ignored with an installer.
10. **Gemstone artifact flow:** Editing trims/corrects once to a canonical corrected pool; the independent rotateGems and resizeGems branches produce `;compare` and `;frontImage`; Final Review selects `;frontImage` with `;compare` as the reference. Orientation differences are intentional.
11. **Sandbox output/review architecture:** final artifacts resolved against the last post-processing dir; Editing success alone is not reviewable; disposition/handoff stored on the run keyed by product+SKU.
12. **Structured `AutomationError` everywhere**, built from one catalog; external free text never parsed; technical detail only in expanders.
13. **Renderer is a client of the engine**: persisted job state is the source of truth; events carry full state; reload recovers via `get-run`.
14. **Honest states over optimistic ones:** `unavailable` ≠ `failed`; cancelled work never relabelled; interrupted jobs recorded, never resumed; no fabricated progress/ETA.
15. **Detection state machine extracted into a pure controller** with per-SKU isolation, same-key single flight, request-id stale guard, probing circuit breaker and per-SKU-first badge (so UI logic is testable without a DOM).
16. **Pixel-geometry fix in the shared export engine:** the right strap's canvas position derives from the dial's own rounded left+width (not an independently rounded sum) to remove a 1-px dial/right gap.
17. **Remote post-processing is a second job type in the existing service, not a second service or config system.** It shares the app and (by default) the service URL, but has its own bearer token, data directory, job index and CPU pool so the GPU preprocessing queue and the post-processing queue never block each other. Sandbox keeps planning (padding sizes, measurements, previews); the service only executes pixel operations. The Sandbox uses the multipart fallback because its inputs are local files; the URL/JSON form is for callers whose images are already on an allow-listed CDN.

---

## 22. Known limitations / technical debt

- **Known test fixture failure:** `sampledata/TH1710451W.png` missing (`knownGoodProcessing`). Plus 3 skipped real-ring tests; occasional unexplained flakes under full-suite load.
- **Engine not detachable yet**; remaining Electron coupling (§5/§19). `engine/README.md` is slightly behind the code (no `retryImage` in its table).
- **Shared singleton runners between Legacy and Sandbox** — no global arbiter; concurrent use fails with "already running".
- **`startJob` depends on in-memory `pendingJobs`**; a created-but-unstarted job does not survive a restart (recovery cancels it).
- **No real Sandbox API:** Temporary Batches are mock/local-bridge only; Temporary Batch has **no `Title`/URL fields**; handoffs are mocked; `sandboxPreflight` reports `[mock]`.
- **Review compare gap for Ring/Bracelet:** `compareOutputPath` is only populated from Editing's `assets.compare` (Earring, Gemstone); Ring/Bracelet's `;compare` (makeCompareRB) exists in the final dir but is not wired to the review item.
- **Unavailable/placeholder pipelines:** Necklace (no pipeline). Earring Hoop automatic detection is a placeholder (always low confidence); Sandbox Earring has no manual hoop splits. `autoMCforIndividual`/`autoMCRB` not wired. `ring_mask.py` unused.
- **autoMCFF uses fixed assumed widths** (Ring 20 mm, Bracelet 60 mm), not per-SKU measurements — an intentional product decision, easy to mistake for a bug.
- **Remote post-processing open points:** not yet compared against the reference implementation (the Sandbox team will build ~10 fixtures per operation from staging); `fit_to_canvas` uses Pillow Lanczos, which may differ slightly from the reference resizer. A `remove_shadows` input with visible pixels that all fall below the threshold is treated like a fully transparent one (skipped, returned unchanged); the fixtures should confirm. `compress` starts one Node process per image (≈0.1–0.15 s overhead). HTTP proxies for source fetches are unsupported. Remote `pad` and the local `imageResizeNew` treat semi-transparent pixels slightly differently. The staging bucket answered an unauthenticated `GET /testing/` with a large XML body (likely public listing): an infrastructure question, not a service change.
- **Universal preprocessing config applies to all products** (no per-product overrides); Sandbox does not rotate Watch images by default (Legacy's hand-off does, 90° CCW).
- **Python/runtime assumptions:** one interpreter must satisfy torch+sam2+basicsr for preprocessing, Ring/Bracelet/Earring and Gemstone; Gemstone also needs Pillow, NumPy, OpenCV, OpenPyXL, and xlrd for `.xls` metadata. Ring needs onnxruntime in that interpreter. Other post-processing uses a separate lighter Pillow resolver. No environment management; hardcoded interpreter path in 3 tests; macOS-centric.
- **Remote preprocessing service is an initial single-host boundary, not a durable distributed queue:** one worker per process; running jobs fail on process restart; completed outputs are retained until fetched and a later admission triggers retention cleanup; no periodic cleanup or cross-instance state. Model weights load once per batch subprocess, not once for the service lifetime. Docker build, CUDA execution, and T4 performance remain unverified; service dependencies inherit loose UBG entries and are not fully locked.
- **Model distribution:** manual; ONNX files git-ignored locally (but tracked inside `pixelForge/` — 58 MB of binaries are in git history).
- **Stale comments / labels (code wins):** `processingBackend.ts` header (says Watch/Necklace/Gemstone have no pipeline), `sandboxReview.ts`/`sandboxReviewData.ts` comments ("no real post-processing yet"), `sandboxRun.ts` (items "currently: Watch"), `sandboxProduct.ts` (older Gemstone wording), `validateSandboxProductData` comments (Necklace/Gemstone unavailable), `SandboxFinalReview` labels ("Editing Output"), `IMPLEMENTATION_PLAN.md` phase text. Check code before trusting.
- **UI testing limits:** no DOM tests; effects (`AnnotationProvider`, auto-recovery timer, trigger/prefetch effects) are verified only through extracted pure logic.
- **Dial/right-strap gap fix** touched the *shared* `packages/processing/exportEngine.ts` (used by both Legacy and Sandbox); the app only picks it up after `npx tsup` rebuilds `dist/`.
- **Watch API behavior is external:** idle-stale backend (first request after ~6+ min idle returns HTTP 200 `success:false` with a gRPC `UNAVAILABLE` message) is mitigated client-side by one retry; it is not fixed server-side.
- **Retry Image requires `inputItems`** (absent on runs created before it existed). General products restart at preprocessing/editing/post-processing boundaries; Gemstone has substage-aware checkpoint reuse inside Editing, but cannot resume in the middle of one executing Python operation. Legacy has no per-image Retry Image API.
- **Observability:** logs are NDJSON files only; no in-app log viewer.
- The Automation Engine cannot cancel/retry across processes, and has no durable job queue or multi-host story. The separate preprocessing service has its own persisted job manifests but also has no distributed queue or multi-host coordination.

---

## 23. Current state

**Implemented**
- Legacy: Preprocessing, Watch (manual + AI-assisted annotation, queue, session autosave), Ring & Bracelet, Earring (Stud/Drop; Hoop with manual editor), Gemstone Editing with machine-routed tilt Needs Fixing state, Batch/Stage registry with crash reconciliation.
- Sandbox pipelines for **Watch, Ring, Bracelet, Earring, Gemstone**: Temporary Batch (mock + local-Legacy bridge) → Universal Configuration → preflight → run → live progress → Final Review → approve/reject with (mock) handoff → persistence/recovery. UI and packaged-app end-to-end verification is limited as described in §20.
- Automation Engine interface (`create/start/submit/getState/list/subscribe/cancel/getArtifacts/retryImage/recoverInterruptedJobs`), structured errors, persisted per-image/per-stage state, Retry Image, startup recovery.
- Ring PixelForge model integration (Ring-only); shared Legacy/Sandbox Gemstone pipeline with five Editing substages and independent `;compare`/`;frontImage` outputs; headless Sandbox post-processing adapters (including a retained resizeGems adapter not selected by the current Gemstone catalog).
- Watch AI detection hardening: single retry, structured diagnostics, correlation ids, per-SKU-isolated controller, probing breaker with auto-recovery, per-SKU-first badge.
- Optional headless preprocessing HTTP service (`preprocessing/service/`) wrapping the existing UBG NDJSON runner, with isolated upload workspaces, bearer auth, bounded one-GPU queue, status/results/cancel endpoints, model path configuration, and a CUDA/T4-oriented Docker recipe. Sandbox remote mode uses it only when configured; local preprocessing remains the default.
- CPU post-processing API in the same service (`/api/v1/postprocessing/`: compress, remove_shadows, trim_necklace, pad, fit_to_canvas; URL sources with an allow-list and SSRF checks, or multipart; idempotent submit; independent CPU queue) plus an acceptance pixel-diff harness. Sandbox can run `compressorNew` and `imageResizeNew` on it with `WPA_SANDBOX_POSTPROCESSING_BACKEND=remote`; local remains the default.

**Working (verified)**: see §20 "Verification records".

**Partially implemented**: Sandbox API integration (interface + mock only); Earring Hoop automatic detection (placeholder); Final Review compare for Ring/Bracelet; engine host seam (`runtime.ts` covers data dir/project root/temp dir only).

**Intentionally deferred / not built**: Necklace pipeline; a real Sandbox API client and real QA/manual-editor handoff; `autoMCforIndividual`/`autoMCRB` wiring; per-product preprocessing overrides; durable job queue/multi-process Automation Engine; standalone packaging of the engine; installer/model bundling; CLI or HTTP adapters for the Automation Engine (the preprocessing HTTP service is a separate UBG wrapper, not an engine host).

**Next architectural direction (stated, not designed):** the next major effort is to further **detach and package the Automation Engine** so it can be consumed by Sandbox as an independent processing module.

---

## 24. How to work safely in this repository

1. **Inspect the current implementation before changing anything.** Read the actual file, its tests, and its callers. Prefer `git log -p` on a file over its comments.
2. **Don't trust stale documentation over code.** §22 lists known-stale comments/docs. `IMPLEMENTATION_PLAN.md` is a historical phase log, not a spec of the present.
3. **Preserve Legacy behavior.** Do not alter Batch/Stage schema, session v4, `packages/processing` math, UBG, shank/hoop/shadow engines, or Legacy IPC contracts without an explicit request. Add *around* them (seams/exports) as Sandbox work did.
4. **Don't duplicate processing logic.** Reuse runners (`processingBackend`), `@wpa/processing`, `workflowPreparation`, `imageRotation`, the adapter registry. A new product behavior goes into the product's own editing function/adapter, not into shared orchestration.
5. **Don't invent Sandbox APIs, columns, or contracts.** The Sandbox API, a Temporary Batch spreadsheet, Title/URL fields, QA/editor systems do not exist. Keep `SandboxApiClient` narrow; never default missing required data (Watch `measureBy`, Gemstone `shape`, Earring type).
6. **Keep product-specific processing isolated** (Ring-only model, Gemstone-only artifact flow, Watch-only detection). Make routing explicit; never let the Ring model run for Bracelets.
7. **Respect concurrency constraints (§13).** One Watch detection at a time via `detectBoundaries`; sequential stages/scripts per product; dispatch queues for singleton runners; serialize registry writes; never add a second queue for the same resource; beware module-level shared state and Legacy/Sandbox contention.
8. **Use the existing abstractions:** `AutomationEngine` for execution, `publishJobState`/`queueRunUpdate` for state, `JobProgressRecorder` for progress, `makeAutomationError` for failures (add a catalog code instead of ad-hoc strings; never parse external free text), `normalizeSandboxProductData` for measurements.
9. **Keep failures honest:** `unavailable` ≠ `failed`; never relabel completed work; never fabricate progress/ETA/success; verify output files on disk.
10. **Update tests alongside behavior.** Match conventions (scratch `userData`, `vi.resetModules()`, real runners where a seam matters, mocks only at true external edges). Run `cd apps/desktop && npx tsc --noEmit`, `npx vitest run`, `npx electron-vite build`; **rebuild `packages/processing` (`npx tsup`) after editing it**. A 2026-09-30 full-suite run had one known missing `TH1710451W` fixture failure and 3 ring-photo skips; check the current test output rather than assuming that historical count still applies.
11. **Mind the git hygiene traps:** `sampledata/` is gitignored (but `1688KM11.png` is tracked), `*.png` and `CLAUDE.md` are gitignored, model weights are not committed, `dist/`/`out/` are ignored. Check `git status` before any destructive command.
12. **Don't implement future phases prematurely.** The repo's own rule (`AGENTS.md`/`CLAUDE.md`): one phase at a time — explain architecture, list files, identify risks, wait for approval, then implement, explain how to test, list assumptions, and stop. Engine detachment/packaging is the next direction but is **not** started.
