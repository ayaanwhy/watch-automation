// End-to-end: the real Sandbox remote preprocessing client against the real
// FastAPI preprocessing service (preprocessing/service) running locally.
// Opt-in, because it needs a Python interpreter with the service's test
// requirements:
//
//   WPA_TEST_SERVICE_PYTHON=/path/to/python npx vitest run tests/remotePreprocessingService.integration.test.ts
//
// The UBG runner is replaced by a small stand-in (WPA_UBG_DIR) that speaks the
// same NDJSON protocol and records the arguments the service passed, so no GPU
// or model weights are needed. The service's model-file checks still run
// against placeholder files; the SAM 2 checkpoint is deliberately absent.
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { spawn, type ChildProcess } from 'node:child_process'
import { createServer as createNetServer } from 'node:net'
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import sharp from 'sharp'
import { runRemotePreprocessing } from '../apps/desktop/electron/sandbox/remotePreprocessingClient'
import type { SandboxProductType } from '../apps/desktop/src/sandbox/types/sandboxProduct'

const PYTHON = process.env.WPA_TEST_SERVICE_PYTHON
const REPO = join(__dirname, '..')
const TOKEN = 'pre-integration-token'

const FAKE_RUNNER = String.raw`import argparse, json, os, sys
from pathlib import Path
from PIL import Image
p = argparse.ArgumentParser()
p.add_argument("--input-dir"); p.add_argument("--output-dir"); p.add_argument("--object-type")
p.add_argument("--scale-factor"); p.add_argument("--output-suffix", default=".png")
a, _ = p.parse_known_args()
files = sorted(Path(a.input_dir).iterdir())
log = Path(os.environ["FAKE_RUNNER_LOG"]) / (files[0].stem + ".json")
log.write_text(json.dumps({"objectType": a.object_type, "argv": sys.argv[1:]}))
for i, path in enumerate(files, 1):
    print(json.dumps({"type": "progress", "index": i, "total": len(files), "image": path.name, "stage": "upscale", "status": "start"}), flush=True)
    with Image.open(path) as image:
        image.convert("RGBA").save(Path(a.output_dir) / (path.stem + a.output_suffix))
    print(json.dumps({"type": "complete", "index": i, "total": len(files), "image": path.name}), flush=True)
print(json.dumps({"type": "done", "summary": {"total": len(files), "succeeded": len(files), "failed": 0}}), flush=True)
`

async function freePort(): Promise<number> {
  return new Promise(resolve => {
    const server = createNetServer()
    server.listen(0, '127.0.0.1', () => {
      const port = (server.address() as { port: number }).port
      server.close(() => resolve(port))
    })
  })
}

const runnerOptions = { analysisLongestSide: 1024, refineForeground: false, maskBlur: 0, maskOffset: -2, maskThreshold: null, maskContrast: 1, maskAntialiasScale: 1, edgeMode: 'sharpen' as const, edgeStrength: 1, alphaSharpen: 0, samMaxImageSize: 1024, samPointsPerSide: 32, samPointsPerBatch: 16, samPredIouThresh: 0.8, samStabilityScoreThresh: 0.92, samMaxMasks: 32, samMultimaskOutput: true }
const config = { operation: 'both' as const, upscaleFactor: 2 as const, trim: false, rotate: 0 as const, resizeToHeight: null }

describe.skipIf(!PYTHON)('remote preprocessing against the real service', () => {
  let service: ChildProcess
  let scratch = ''
  let baseUrl = ''
  let runnerLog = ''
  const log: string[] = []

  beforeAll(async () => {
    scratch = await mkdtemp(join(tmpdir(), 'wpa-pre-integration-'))
    const ubg = join(scratch, 'ubg')
    const birefnet = join(scratch, 'birefnet')
    const esrgan = join(scratch, 'esrgan')
    runnerLog = join(scratch, 'runner-log')
    await Promise.all([ubg, birefnet, esrgan, runnerLog].map(dir => mkdir(dir)))
    await writeFile(join(ubg, 'electron_runner.py'), FAKE_RUNNER)
    for (const name of ['BiRefNet_dynamic.safetensors', 'birefnet.py', 'BiRefNet_config.py']) await writeFile(join(birefnet, name), 'placeholder')
    await writeFile(join(esrgan, 'RealESRGAN_x2plus.pth'), 'placeholder')

    const port = await freePort()
    baseUrl = `http://127.0.0.1:${port}`
    service = spawn(PYTHON!, ['-m', 'uvicorn', 'preprocessing.service.app:app', '--host', '127.0.0.1', '--port', String(port)], {
      cwd: REPO,
      env: {
        ...process.env,
        PYTHONPATH: REPO,
        WPA_PREPROCESSING_API_TOKEN: TOKEN,
        WPA_POSTPROCESSING_API_TOKEN: 'unused-post-token',
        WPA_PREPROCESSING_DATA_DIR: join(scratch, 'pre-jobs'),
        WPA_POSTPROCESSING_DATA_DIR: join(scratch, 'post-jobs'),
        WPA_UBG_DIR: ubg,
        WPA_BIREFNET_MODEL_ROOT: birefnet,
        WPA_REALESRGAN_MODEL_DIR: esrgan,
        WPA_SAM_CHECKPOINT: join(scratch, 'absent-sam.pt'),
        WPA_PYTHON_EXECUTABLE: PYTHON!,
        FAKE_RUNNER_LOG: runnerLog,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    service.stdout?.on('data', d => log.push(String(d)))
    service.stderr?.on('data', d => log.push(String(d)))
    for (let i = 0; i < 200; i++) {
      try {
        if ((await fetch(`${baseUrl}/health`)).ok) return
      } catch { /* not up yet */ }
      await new Promise(resolve => setTimeout(resolve, 100))
    }
    throw new Error(`service did not start:\n${log.join('')}`)
  }, 30_000)

  afterAll(async () => {
    service?.kill()
    if (scratch) await rm(scratch, { recursive: true, force: true })
  })

  async function batch(name: string, files: Record<string, Buffer>) {
    const sourceDir = join(scratch, name, 'source')
    await mkdir(sourceDir, { recursive: true })
    for (const [file, bytes] of Object.entries(files)) await writeFile(join(sourceDir, file), bytes)
    return { sourceDir, outputDir: join(scratch, name, 'preprocessed') }
  }

  const run = (dirs: { sourceDir: string; outputDir: string }, productType: SandboxProductType, batchId: string) =>
    runRemotePreprocessing({ baseUrl, token: TOKEN, pollIntervalMs: 20 }, { ...dirs, productType, batchId, config, runnerOptions })

  it('preprocesses a Necklace batch end to end and keeps the input-to-output mapping', async () => {
    const png = await sharp({ create: { width: 7, height: 9, channels: 4, background: '#80a0c0' } }).png().toBuffer()
    const jpg = await sharp({ create: { width: 5, height: 4, channels: 3, background: '#203040' } }).jpeg().toBuffer()
    const dirs = await batch('necklace', { 'NK-001.png': png, 'NK-002.jpg': jpg })
    const result = await run(dirs, 'necklace', 'batch-necklace')

    expect(result).toEqual({ ok: true, imageFailures: [] })
    expect((await readdir(dirs.outputDir)).sort()).toEqual(['NK-001.png', 'NK-002.png'])
    expect(await sharp(join(dirs.outputDir, 'NK-002.png')).metadata()).toMatchObject({ format: 'png', width: 5, height: 4 })
    const recorded = JSON.parse(await readFile(join(runnerLog, 'NK-001.json'), 'utf8'))
    expect(recorded.objectType).toBe('generic')
    expect(recorded.argv).not.toContain('--sam-checkpoint')
  })

  it('keeps product-specific plugin routing for existing product types', async () => {
    const png = await sharp({ create: { width: 4, height: 4, channels: 4, background: '#ffffff' } }).png().toBuffer()
    const dirs = await batch('ring', { 'RG-001.png': png })
    expect(await run(dirs, 'ring', 'batch-ring')).toEqual({ ok: true, imageFailures: [] })
    expect(JSON.parse(await readFile(join(runnerLog, 'RG-001.json'), 'utf8')).objectType).toBe('ring')
  })

  it('echoes the submitted productType and batchId on status and results', async () => {
    const png = await sharp({ create: { width: 3, height: 3, channels: 4, background: '#123456' } }).png().toBuffer()
    const form = new FormData()
    form.append('manifest', JSON.stringify({ productType: 'necklace', batchId: 'batch-echo', config, runnerOptions }))
    form.append('files', new Blob([new Uint8Array(png)], { type: 'image/png' }), 'NK-ECHO.png')
    const auth = { Authorization: `Bearer ${TOKEN}` }
    const submitted = await fetch(`${baseUrl}/api/v1/jobs`, { method: 'POST', body: form, headers: auth })
    expect(submitted.status).toBe(202)
    const { jobId } = await submitted.json() as { jobId: string }
    let status: { status: string; productType: string; batchId: string } | undefined
    for (let i = 0; i < 200; i++) {
      status = await (await fetch(`${baseUrl}/api/v1/jobs/${jobId}`, { headers: auth })).json()
      if (status && ['completed', 'partially_failed', 'failed', 'cancelled'].includes(status.status)) break
      await new Promise(resolve => setTimeout(resolve, 20))
    }
    expect(status).toMatchObject({ status: 'completed', productType: 'necklace', batchId: 'batch-echo' })
    const results = await (await fetch(`${baseUrl}/api/v1/jobs/${jobId}/results`, { headers: auth })).json()
    expect(results).toMatchObject({ productType: 'necklace', batchId: 'batch-echo', outputs: [{ inputName: 'NK-ECHO.png', outputName: 'NK-ECHO.png' }] })
  })

  it('still rejects a Necklace batch that contains an unreadable image', async () => {
    const dirs = await batch('necklace-invalid', { 'NK-BAD.png': Buffer.from('not a png at all') })
    const result = await run(dirs, 'necklace', 'batch-invalid')
    expect(result.ok).toBe(false)
    expect(result.failureCode).toBe('PREPROCESSING_START_FAILED')
    expect(result.error).toContain('not a readable image')
  })
})
