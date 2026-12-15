// End-to-end: the real Sandbox adapters and client against the real FastAPI
// service (preprocessing/service) running locally. Opt-in, because it needs a
// Python interpreter with the service's test requirements:
//
//   WPA_TEST_SERVICE_PYTHON=/path/to/python npx vitest run tests/remotePostProcessingService.integration.test.ts
//
// Covers the multipart path the desktop Sandbox uses (compressorNew, imageResizeNew)
// and the URL path (the service fetching from an allow-listed host — here a
// local HTTP server, explicitly allowed via the HTTP/private-network flags).
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { spawn, type ChildProcess } from 'node:child_process'
import { createServer as createHttpServer, type Server } from 'node:http'
import { createServer as createNetServer } from 'node:net'
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import sharp from 'sharp'

const PYTHON = process.env.WPA_TEST_SERVICE_PYTHON
const REPO = join(__dirname, '..')
let scratch = tmpdir()
vi.mock('electron', () => ({ app: { getPath: () => scratch, getAppPath: () => join(__dirname, '..', 'apps', 'desktop') } }))

async function freePort(): Promise<number> {
  return new Promise(resolve => {
    const server = createNetServer()
    server.listen(0, '127.0.0.1', () => {
      const port = (server.address() as { port: number }).port
      server.close(() => resolve(port))
    })
  })
}

const rgba = (width: number, height: number, pixel: (x: number, y: number) => [number, number, number, number]) => {
  const data = Buffer.alloc(width * height * 4)
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) data.set(pixel(x, y), (y * width + x) * 4)
  return sharp(data, { raw: { width, height, channels: 4 } }).png().toBuffer()
}

describe.skipIf(!PYTHON)('remote post-processing against the real service', () => {
  let service: ChildProcess
  let cdn: Server
  let baseUrl = ''
  let cdnBase = ''
  const cdnFiles = new Map<string, Buffer>()
  const log: string[] = []

  beforeAll(async () => {
    scratch = await mkdtemp(join(tmpdir(), 'wpa-pp-integration-'))
    const cdnPort = await freePort()
    cdn = createHttpServer((req, res) => {
      const body = cdnFiles.get(req.url ?? '')
      if (req.url === '/redirect-out') { res.writeHead(302, { Location: 'http://not-allowed.test/x.png' }); res.end(); return }
      if (!body) { res.writeHead(404); res.end(); return }
      res.writeHead(200, { 'content-type': 'image/png', 'content-length': body.length })
      res.end(body)
    }).listen(cdnPort, '127.0.0.1')
    cdnBase = `http://127.0.0.1:${cdnPort}`

    const port = await freePort()
    baseUrl = `http://127.0.0.1:${port}`
    service = spawn(PYTHON!, ['-m', 'uvicorn', 'preprocessing.service.app:app', '--host', '127.0.0.1', '--port', String(port)], {
      cwd: REPO,
      env: {
        ...process.env,
        PYTHONPATH: REPO,
        WPA_PREPROCESSING_API_TOKEN: 'pre-integration-token',
        WPA_POSTPROCESSING_API_TOKEN: 'integration-token',
        WPA_PREPROCESSING_DATA_DIR: join(scratch, 'pre-jobs'),
        WPA_POSTPROCESSING_DATA_DIR: join(scratch, 'post-jobs'),
        WPA_POSTPROCESSING_WORKERS: '4',
        WPA_POSTPROCESSING_ALLOWED_HOSTS: `127.0.0.1:${cdnPort}`,
        WPA_POSTPROCESSING_ALLOW_HTTP: '1',
        WPA_POSTPROCESSING_ALLOW_PRIVATE_NETWORKS: '1',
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
    cdn?.close()
    delete process.env.WPA_SANDBOX_POSTPROCESSING_BACKEND
    await rm(scratch, { recursive: true, force: true })
  })

  it('runs the desktop compressorNew and imageResizeNew steps remotely (multipart)', async () => {
    process.env.WPA_SANDBOX_POSTPROCESSING_BACKEND = 'remote'
    process.env.WPA_PREPROCESSING_SERVICE_URL = baseUrl
    process.env.WPA_POSTPROCESSING_SERVICE_TOKEN = 'integration-token'
    const editing = join(scratch, 'editing')
    await mkdir(editing)
    await writeFile(join(editing, 'R1;frontImage.png'), await rgba(6, 10, (x, y) => [x * 40, y * 20, 90, 255]))
    await writeFile(join(editing, 'R1;frontFullImage.png'), await rgba(6, 7, (x, y) => [200, x * 30, y * 30, 128]))
    const { imageResizeNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/imageResizeNewAdapter')
    const { compressorNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/compressorNewAdapter')
    const base = { runId: 'r', productType: 'ring' as const, batchId: 'b' }

    const resized = await imageResizeNewAdapter.run({ ...base, scriptId: 'imageResizeNew', inputDir: editing, outputDir: join(scratch, 'pp-resize') })
    expect(resized.ok).toBe(true)
    const padded = await sharp(join(scratch, 'pp-resize', 'R1;frontFullImage.png')).raw().toBuffer({ resolveWithObject: true })
    const original = await sharp(join(editing, 'R1;frontFullImage.png')).raw().toBuffer()
    expect([padded.info.width, padded.info.height]).toEqual([6, 10])
    // Straight copy of the original rows (alpha 128 is not re-composited), then transparent rows.
    expect(padded.data.subarray(0, original.length).equals(original)).toBe(true)
    expect(padded.data.subarray(original.length).every(v => v === 0)).toBe(true)

    const compressed = await compressorNewAdapter.run({ ...base, scriptId: 'compressorNew', inputDir: join(scratch, 'pp-resize'), outputDir: join(scratch, 'pp-compress') })
    expect(compressed.ok).toBe(true)
    expect((await readdir(join(scratch, 'pp-compress'))).sort()).toEqual(['R1;frontFullImage.png', 'R1;frontImage.png'])
    const opaque = await sharp(await readFile(join(scratch, 'pp-compress', 'R1;frontImage.png'))).metadata()
    expect(opaque).toMatchObject({ format: 'png', width: 6, height: 10, paletteBitDepth: 8 })   // palette-quantised
    // Semi-transparent source keeps its alpha via the palette's tRNS entries.
    const translucent = await sharp(await readFile(join(scratch, 'pp-compress', 'R1;frontFullImage.png'))).metadata()
    expect(translucent).toMatchObject({ format: 'png', width: 6, height: 10, hasAlpha: true, paletteBitDepth: 8 })
  })

  it('fetches by URL for every operation and fails only the bad images', async () => {
    const { runRemotePostProcessingJob } = await import('../apps/desktop/electron/sandbox/remotePostProcessingClient')
    cdnFiles.set('/watch.png', await rgba(8, 4, (x, y) => (x >= 2 && x < 6 && y >= 1 ? [10, 20, 30, 200] : [0, 0, 0, 40])))
    cdnFiles.set('/necklace.png', await rgba(8, 6, (x, y) => (x >= 3 && x < 5 && y >= 2 && y < 4 ? [1, 2, 3, 255] : [0, 0, 0, 0])))
    cdnFiles.set('/gem.png', await rgba(4, 4, () => [50, 60, 70, 255]))
    cdnFiles.set('/broken.png', Buffer.from('not an image'))
    const options = { baseUrl, token: 'integration-token', pollIntervalMs: 20 }
    const out = join(scratch, 'url-out')

    const shadows = await runRemotePostProcessingJob(options, { operation: 'remove_shadows', params: {}, outputDir: out, images: [
      { inputName: 'w1_edited.png', url: `${cdnBase}/watch.png` },
      { inputName: 'w2_edited.png', url: `${cdnBase}/missing.png` },
      { inputName: 'w3_edited.png', url: `${cdnBase}/broken.png` },
      { inputName: 'w4_edited.png', url: `${cdnBase}/redirect-out` },
    ] })
    expect(shadows.ok).toBe(true)
    expect(shadows.jobStatus).toBe('partially_failed')
    expect(shadows.images.map(i => [i.inputName, i.status, i.error?.split(':')[0] ?? null])).toEqual([
      ['w1_edited.png', 'completed', null],
      ['w2_edited.png', 'failed', 'SOURCE_FETCH_FAILED'],
      ['w3_edited.png', 'failed', 'INVALID_IMAGE'],
      ['w4_edited.png', 'failed', 'SOURCE_HOST_NOT_ALLOWED'],
    ])
    expect(await sharp(join(out, 'w1_edited.png')).metadata()).toMatchObject({ width: 3, height: 4 })   // rotated + trimmed

    const necklace = await runRemotePostProcessingJob(options, { operation: 'trim_necklace', params: {}, outputDir: out, images: [{ inputName: 'n1_edited.png', url: `${cdnBase}/necklace.png` }] })
    expect(necklace.images[0]).toMatchObject({ status: 'completed', metrics: { width: 2, height: 4 } })

    const gem = await runRemotePostProcessingJob(options, { operation: 'fit_to_canvas', params: {}, outputDir: out, images: [
      { inputName: 'g1_edited.png', url: `${cdnBase}/gem.png`, params: { targetWidthPx: 3, targetHeightPx: 5, canvasWidthPx: 8 } },
    ] })
    expect(gem.images[0].status).toBe('completed')
    expect(await sharp(join(out, 'g1_edited.png')).metadata()).toMatchObject({ width: 8, height: 5 })

    const outside = await runRemotePostProcessingJob(options, { operation: 'pad', params: {}, outputDir: out, images: [{ inputName: 'x.png', url: 'https://cdn.example.com/x.png', params: { top: 1, bottom: 1 } }] })
    expect(outside).toMatchObject({ ok: false, phase: 'submission' })
    expect(outside.error).toContain('SOURCE_HOST_NOT_ALLOWED')
  })

  it('returns the same job for a repeated clientJobKey and 409 for a different request', async () => {
    const request = { operation: 'compress', clientJobKey: 'integration-key', params: {}, images: [{ inputName: 'a.png', url: `${cdnBase}/gem.png` }] }
    const headers = { Authorization: 'Bearer integration-token', 'content-type': 'application/json' }
    const post = (body: unknown) => fetch(`${baseUrl}/api/v1/postprocessing/jobs`, { method: 'POST', headers, body: JSON.stringify(body) })
    const first = await post(request)
    const second = await post(request)
    expect([first.status, second.status]).toEqual([202, 200])
    expect((await second.json()).jobId).toBe((await first.json()).jobId)
    const changed = await post({ ...request, params: { pngEffort: 9 } })
    expect(changed.status).toBe(409)
    expect((await changed.json()).error.code).toBe('CLIENT_JOB_KEY_CONFLICT')
  })

  it('keeps the two APIs on separate tokens', async () => {
    const as = (token: string, path: string) => fetch(`${baseUrl}${path}`, { headers: { Authorization: `Bearer ${token}` } })
    expect((await as('pre-integration-token', '/api/v1/postprocessing/jobs/x')).status).toBe(401)
    expect((await as('integration-token', '/api/v1/jobs/x')).status).toBe(401)
    expect((await as('integration-token', '/api/v1/postprocessing/jobs/x')).status).toBe(404)
    expect((await as('pre-integration-token', '/api/v1/jobs/x')).status).toBe(404)
    const health = await (await fetch(`${baseUrl}/health`)).json()
    expect(health.postprocessing.pngCompressorAvailable).toBe(true)
  })

  it('returns skipped and zero-padded images unchanged', async () => {
    const { runRemotePostProcessingJob } = await import('../apps/desktop/electron/sandbox/remotePostProcessingClient')
    const blank = await rgba(5, 3, () => [0, 0, 0, 0])
    cdnFiles.set('/blank.png', blank)
    const options = { baseUrl, token: 'integration-token', pollIntervalMs: 20 }
    const out = join(scratch, 'unchanged-out')
    const skipped = await runRemotePostProcessingJob(options, { operation: 'remove_shadows', params: {}, outputDir: out, images: [{ inputName: 'blank.png', url: `${cdnBase}/blank.png` }] })
    expect(skipped).toMatchObject({ ok: true, jobStatus: 'completed' })
    expect(skipped.images[0].status).toBe('skipped')
    expect((await readFile(join(out, 'blank.png'))).equals(blank)).toBe(true)
    const padded = await runRemotePostProcessingJob(options, { operation: 'pad', params: {}, outputDir: out, images: [{ inputName: 'g0.png', url: `${cdnBase}/gem.png`, params: { top: 0, bottom: 0 } }] })
    expect(padded.images[0].status).toBe('completed')
    expect((await readFile(join(out, 'g0.png'))).equals(cdnFiles.get('/gem.png')!)).toBe(true)
  })
})
