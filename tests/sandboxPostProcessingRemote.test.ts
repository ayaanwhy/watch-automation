// Sandbox integration of remote post-processing: opt-in backend selection,
// local mode unchanged (no network), remote compressorNew/imageResizeNew
// through the real adapters, no silent local fallback, cancellation, and
// Sandbox-side padding planning. The service is faked at the fetch boundary.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import sharp from 'sharp'

let scratchDir = tmpdir()
vi.mock('electron', () => ({ app: { getPath: () => scratchDir, getAppPath: () => join(__dirname, '..', 'apps', 'desktop') } }))

const runScript = vi.fn()
vi.mock('../apps/desktop/electron/sandbox/sandboxPostProcessing/scriptSubprocess', async importOriginal => {
  const actual = await importOriginal<typeof import('../apps/desktop/electron/sandbox/sandboxPostProcessing/scriptSubprocess')>()
  return { ...actual, runPostProcessingScript: (...args: unknown[]) => runScript(...args) }
})

const ENV_KEYS = ['WPA_SANDBOX_POSTPROCESSING_BACKEND', 'WPA_SANDBOX_PREPROCESSING_BACKEND', 'WPA_PREPROCESSING_SERVICE_URL', 'WPA_PREPROCESSING_SERVICE_TOKEN', 'WPA_POSTPROCESSING_SERVICE_URL', 'WPA_POSTPROCESSING_SERVICE_TOKEN'] as const
const savedEnv: Record<string, string | undefined> = {}
const tempDirs: string[] = []

beforeEach(async () => {
  for (const key of ENV_KEYS) { savedEnv[key] = process.env[key]; delete process.env[key] }
  scratchDir = await mkdtemp(join(tmpdir(), 'wpa-remote-pp-'))
  tempDirs.push(scratchDir)
  runScript.mockReset()
})

afterEach(async () => {
  for (const key of ENV_KEYS) { if (savedEnv[key] === undefined) delete process.env[key]; else process.env[key] = savedEnv[key] }
  vi.unstubAllGlobals()
  await Promise.all(tempDirs.splice(0).map(dir => rm(dir, { recursive: true, force: true })))
})

const solid = (width: number, height: number, background = '#c83c3cff') => sharp({ create: { width, height, channels: 4, background } }).png().toBuffer()

async function dirs(files: Record<string, Buffer>) {
  const inputDir = join(scratchDir, 'in')
  const outputDir = join(scratchDir, 'out')
  await mkdir(inputDir, { recursive: true })
  for (const [name, bytes] of Object.entries(files)) await writeFile(join(inputDir, name), bytes)
  return { inputDir, outputDir }
}

const context = (inputDir: string, outputDir: string, scriptId: string, isCancelled?: () => Promise<boolean>) => ({
  runId: 'run-1', productType: 'ring' as const, scriptId, inputDir, outputDir, batchId: 'batch-1', isCancelled,
})

function useRemote() {
  process.env.WPA_SANDBOX_POSTPROCESSING_BACKEND = 'remote'
  process.env.WPA_PREPROCESSING_SERVICE_URL = 'https://service.test'
  process.env.WPA_POSTPROCESSING_SERVICE_TOKEN = 'secret'
}

// A minimal in-memory service implementing the post-processing contract for
// `compress` (returns a smaller image) and `pad` (really pads with sharp).
function stubService(opts: { failImage?: string; jobStatus?: string } = {}) {
  const submitted: { manifest: Record<string, any>; files: Map<string, Buffer> }[] = []
  const outputs = new Map<string, Buffer>()
  const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(String(input))
    expect(new Headers(init?.headers).get('authorization')).toBe('Bearer secret')
    if (url.pathname === '/api/v1/postprocessing/jobs' && init?.method === 'POST') {
      const form = init.body as FormData
      const manifest = JSON.parse(String(form.get('manifest')))
      const files = new Map<string, Buffer>()
      for (const file of form.getAll('files') as File[]) files.set(file.name, Buffer.from(await file.arrayBuffer()))
      submitted.push({ manifest, files })
      return Response.json({ jobId: `job-${submitted.length}`, status: 'queued' }, { status: 202 })
    }
    const job = submitted[Number(url.pathname.split('/')[5]?.replace('job-', '')) - 1]
    const jobId = url.pathname.split('/')[5]
    const images = job.manifest.images.map((image: { inputName: string }) => image.inputName === opts.failImage
      ? { inputName: image.inputName, status: 'failed', stage: 'process', error: 'INVALID_IMAGE: The image could not be decoded.' }
      : { inputName: image.inputName, status: 'completed', stage: 'save', outputName: image.inputName.replace(/\.[^.]+$/, '.png') })
    const status = opts.jobStatus ?? (opts.failImage ? 'partially_failed' : 'completed')
    if (url.pathname.endsWith('/results')) {
      const list = []
      for (const [index, image] of job.manifest.images.entries()) {
        if (image.inputName === opts.failImage) continue
        const artifactId = `${index}`.padStart(32, 'a')
        const source = job.files.get(image.inputName)!
        const out = job.manifest.operation === 'pad'
          ? await sharp(source).extend({ top: image.params.top, bottom: image.params.bottom, left: 0, right: 0, background: { r: 0, g: 0, b: 0, alpha: 0 } }).png().toBuffer()
          : await sharp(source).png({ palette: true }).toBuffer()
        outputs.set(artifactId, out)
        list.push({ artifactId, inputName: image.inputName, outputName: image.inputName.replace(/\.[^.]+$/, '.png'), contentType: 'image/png', downloadUrl: `/api/v1/postprocessing/jobs/${jobId}/results/${artifactId}` })
      }
      return Response.json({ jobId, status, images, outputs: list })
    }
    if (url.pathname.includes('/results/')) return new Response(outputs.get(url.pathname.split('/').pop()!)!)
    if (url.pathname.endsWith('/cancel')) return Response.json({ jobId, status: 'cancelled', cancelRequested: true })
    return Response.json({ jobId, status, progress: { total: images.length, completed: 0, failed: 0, currentImage: null, currentStage: null }, images, error: null })
  })
  vi.stubGlobal('fetch', fetchMock)
  return { submitted, fetchMock }
}

describe('post-processing backend selection', () => {
  it('defaults to local and only goes remote when explicitly opted in', async () => {
    const { resolvePostProcessingBackend } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/remotePostProcessing')
    expect(resolvePostProcessingBackend({})).toEqual({ kind: 'local' })
    expect(resolvePostProcessingBackend({ WPA_SANDBOX_POSTPROCESSING_BACKEND: 'local', WPA_PREPROCESSING_SERVICE_URL: 'https://s' })).toEqual({ kind: 'local' })
    // Remote preprocessing alone never switches post-processing.
    expect(resolvePostProcessingBackend({ WPA_SANDBOX_PREPROCESSING_BACKEND: 'remote', WPA_PREPROCESSING_SERVICE_URL: 'https://s', WPA_PREPROCESSING_SERVICE_TOKEN: 't' })).toEqual({ kind: 'local' })
    // Its own token; the URL defaults to the shared service URL.
    expect(resolvePostProcessingBackend({ WPA_SANDBOX_POSTPROCESSING_BACKEND: 'remote', WPA_PREPROCESSING_SERVICE_URL: ' https://s ', WPA_POSTPROCESSING_SERVICE_TOKEN: 't' })).toEqual({ kind: 'remote', baseUrl: 'https://s', token: 't' })
    expect(resolvePostProcessingBackend({ WPA_SANDBOX_POSTPROCESSING_BACKEND: 'remote', WPA_PREPROCESSING_SERVICE_URL: 'https://s', WPA_POSTPROCESSING_SERVICE_URL: 'https://post', WPA_POSTPROCESSING_SERVICE_TOKEN: 't' })).toEqual({ kind: 'remote', baseUrl: 'https://post', token: 't' })
    // The preprocessing token is never used for post-processing.
    const preTokenOnly = resolvePostProcessingBackend({ WPA_SANDBOX_POSTPROCESSING_BACKEND: 'remote', WPA_PREPROCESSING_SERVICE_URL: 'https://s', WPA_PREPROCESSING_SERVICE_TOKEN: 'pre' })
    expect(preTokenOnly.kind).toBe('invalid')
    expect(preTokenOnly.kind === 'invalid' && preTokenOnly.reason).toContain('WPA_POSTPROCESSING_SERVICE_TOKEN')
    expect(resolvePostProcessingBackend({ WPA_SANDBOX_POSTPROCESSING_BACKEND: 'remote', WPA_POSTPROCESSING_SERVICE_TOKEN: 't' }).kind).toBe('invalid')
    expect(resolvePostProcessingBackend({ WPA_SANDBOX_POSTPROCESSING_BACKEND: 'remote' }).kind).toBe('invalid')
    expect(resolvePostProcessingBackend({ WPA_SANDBOX_POSTPROCESSING_BACKEND: 'cloud' }).kind).toBe('invalid')
  })
})

describe('local mode is unchanged', () => {
  it('compressorNew and imageResizeNew run the local scripts and never touch the network', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    runScript.mockResolvedValue({ ok: true, stdout: '', stderr: '', resultJson: { ok: true } })
    const { inputDir, outputDir } = await dirs({ 'SKU;frontImage.png': await solid(4, 6), 'SKU;frontFullImage.png': await solid(4, 3) })
    await mkdir(outputDir, { recursive: true })
    await writeFile(join(outputDir, 'SKU;frontImage.png'), await solid(4, 6))
    const { compressorNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/compressorNewAdapter')
    const { imageResizeNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/imageResizeNewAdapter')
    expect((await compressorNewAdapter.run(context(inputDir, outputDir, 'compressorNew'))).ok).toBe(true)
    expect((await imageResizeNewAdapter.run(context(inputDir, join(scratchDir, 'resize'), 'imageResizeNew'))).ok).toBe(true)
    expect(runScript).toHaveBeenCalledTimes(2)
    expect(String(runScript.mock.calls[0][0])).toMatch(/postProcessing\/compressorNew\/runner\.py$/)
    expect(runScript.mock.calls[0][1]).toEqual(['--input-dir', inputDir, '--output-dir', outputDir])
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('an invalid backend value fails the step as a configuration error without running anything', async () => {
    process.env.WPA_SANDBOX_POSTPROCESSING_BACKEND = 'remote' // no URL/token
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const { inputDir, outputDir } = await dirs({ 'a.png': await solid(2, 2) })
    const { compressorNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/compressorNewAdapter')
    const result = await compressorNewAdapter.run(context(inputDir, outputDir, 'compressorNew'))
    expect(result).toMatchObject({ ok: false, failure: { code: 'CONFIGURATION_INVALID', stageDetail: 'compressorNew', retryable: false } })
    expect(runScript).not.toHaveBeenCalled()
    expect(fetchMock).not.toHaveBeenCalled()
  })
})

describe('remote compressorNew', () => {
  it('sends every PNG (and only PNGs) and writes outputs under their original names', async () => {
    useRemote()
    const service = stubService()
    const { inputDir, outputDir } = await dirs({ 'SKU1;frontImage.png': await solid(5, 5), 'SKU2;compare.png': await solid(3, 3), 'notes.txt': Buffer.from('x'), '.hidden.png': await solid(1, 1) })
    const { compressorNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/compressorNewAdapter')
    const result = await compressorNewAdapter.run(context(inputDir, outputDir, 'compressorNew'))
    expect(result).toEqual({ ok: true, outputDir, artifact: { kind: 'images', dir: outputDir } })
    expect(service.submitted[0].manifest).toMatchObject({ operation: 'compress', batchId: 'batch-1', params: {} })
    expect(service.submitted[0].manifest.images.map((i: { inputName: string }) => i.inputName)).toEqual(['SKU1;frontImage.png', 'SKU2;compare.png'])
    expect((await readdir(outputDir)).sort()).toEqual(['SKU1;frontImage.png', 'SKU2;compare.png'])
    expect(runScript).not.toHaveBeenCalled()
  })

  it('a remote per-image failure fails the step with a structured error and never falls back to local', async () => {
    useRemote()
    stubService({ failImage: 'b.png' })
    const { inputDir, outputDir } = await dirs({ 'a.png': await solid(2, 2), 'b.png': await solid(2, 2) })
    const { compressorNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/compressorNewAdapter')
    const result = await compressorNewAdapter.run(context(inputDir, outputDir, 'compressorNew'))
    expect(result).toMatchObject({ ok: false, failure: { code: 'POSTPROCESSING_REMOTE_FAILED', stage: 'post_processing', stageDetail: 'compressorNew', retryable: true } })
    expect(result.ok === false && result.failure?.technicalMessage).toContain('b.png: failed (INVALID_IMAGE: The image could not be decoded.)')
    expect(runScript).not.toHaveBeenCalled()
  })

  it('an unreachable service is a retryable start failure, not a local run', async () => {
    useRemote()
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed') }))
    const { inputDir, outputDir } = await dirs({ 'a.png': await solid(2, 2) })
    const { compressorNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/compressorNewAdapter')
    const result = await compressorNewAdapter.run(context(inputDir, outputDir, 'compressorNew'))
    expect(result).toMatchObject({ ok: false, failure: { code: 'POSTPROCESSING_REMOTE_START_FAILED', retryable: true } })
    expect(runScript).not.toHaveBeenCalled()
  })

  it('chunks more than 200 images into separate jobs', async () => {
    useRemote()
    const service = stubService()
    const files: Record<string, Buffer> = {}
    const tiny = await solid(1, 1)
    for (let i = 0; i < 201; i++) files[`img-${String(i).padStart(3, '0')}.png`] = tiny
    const { inputDir, outputDir } = await dirs(files)
    const { runRemoteCompressorNew } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/remotePostProcessing')
    const result = await runRemoteCompressorNew(context(inputDir, outputDir, 'compressorNew'), { baseUrl: 'https://service.test', token: 'secret' })
    expect(result.ok).toBe(true)
    expect(service.submitted.map(job => job.manifest.images.length)).toEqual([200, 1])
    expect(await readdir(outputDir)).toHaveLength(201)
  })
})

describe('remote imageResizeNew', () => {
  it('plans padding in Sandbox with the local rule and only sends the ;frontFullImage that needs it', async () => {
    useRemote()
    const service = stubService()
    const { inputDir, outputDir } = await dirs({
      'R1;frontImage.png': await solid(4, 10), 'R1;frontFullImage.png': await solid(4, 6),   // A taller -> pad B bottom by 4
      'R2;frontImage.png': await solid(4, 5), 'R2;frontFullImage.png': await solid(4, 9),    // B taller -> unchanged (local rule)
      'R3;frontImage.png': await solid(4, 7),                                                // unpaired -> unchanged
    })
    const { imageResizeNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/imageResizeNewAdapter')
    const result = await imageResizeNewAdapter.run(context(inputDir, outputDir, 'imageResizeNew'))
    expect(result).toEqual({ ok: true, outputDir, artifact: { kind: 'images', dir: outputDir } })
    expect(service.submitted).toHaveLength(1)
    expect(service.submitted[0].manifest).toMatchObject({ operation: 'pad', params: {}, images: [{ inputName: 'R1;frontFullImage.png', params: { top: 0, bottom: 4 } }] })
    expect((await readdir(outputDir)).sort()).toEqual(['R1;frontFullImage.png', 'R1;frontImage.png', 'R2;frontFullImage.png', 'R2;frontImage.png', 'R3;frontImage.png'])
    const padded = await sharp(await readFile(join(outputDir, 'R1;frontFullImage.png'))).raw().toBuffer({ resolveWithObject: true })
    expect([padded.info.width, padded.info.height]).toEqual([4, 10])
    expect(padded.data[(9 * 4 + 0) * 4 + 3]).toBe(0)          // bottom rows transparent
    expect(padded.data[(0 * 4 + 0) * 4 + 3]).toBe(255)        // original content stays at the top
    expect((await sharp(join(outputDir, 'R2;frontFullImage.png')).metadata()).height).toBe(9)
    expect(await readFile(join(inputDir, 'R1;frontFullImage.png'))).toEqual(await solid(4, 6))   // Editing output untouched
  })

  it('makes no remote call when nothing needs padding', async () => {
    useRemote()
    const service = stubService()
    const { inputDir, outputDir } = await dirs({ 'R1;frontImage.png': await solid(4, 6), 'R1;frontFullImage.png': await solid(4, 6) })
    const { imageResizeNewAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/imageResizeNewAdapter')
    expect((await imageResizeNewAdapter.run(context(inputDir, outputDir, 'imageResizeNew'))).ok).toBe(true)
    expect(service.fetchMock).not.toHaveBeenCalled()
  })
})

describe('cancellation', () => {
  it('a run cancelled while waiting on the service cancels the remote job and the runner reports cancelled', async () => {
    useRemote()
    const service = stubService({ jobStatus: 'processing' })
    const { inputDir } = await dirs({ 'a.png': await solid(2, 2) })
    let checks = 0
    const isCancelled = async () => ++checks > 2
    const { runSandboxPostProcessingForProduct } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/sandboxPostProcessingRunner')
    const events: string[] = []
    const result = await runSandboxPostProcessingForProduct({
      runId: 'run-1', productType: 'earring', batchId: 'batch-1', editingOutputDir: inputDir, selection: {}, isCancelled,
      onScript: e => events.push(`${e.scriptId}:${e.status}`),
    })
    expect(result).toMatchObject({ ok: false, cancelled: true, completedScriptIds: [] })
    expect(events).toEqual(['compressorNew:running'])
    await vi.waitFor(() => expect(service.fetchMock.mock.calls.some(([url, init]) => String(url).endsWith('/job-1/cancel') && init?.method === 'POST')).toBe(true))
    expect(runScript).not.toHaveBeenCalled()
  })
})

describe('padding planner', () => {
  it('ignores hidden and unpaired files and splits SKU on the first semicolon', async () => {
    const dir = join(scratchDir, 'plan')
    await mkdir(dir)
    await writeFile(join(dir, 'A;B;frontImage.png'), await solid(2, 8))
    await writeFile(join(dir, 'A;B;frontFullImage.png'), await solid(2, 5))
    await writeFile(join(dir, '.X;frontImage.png'), await solid(2, 8))
    await writeFile(join(dir, 'plain.png'), await solid(2, 2))
    const { planImageResizePadding } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/remotePostProcessing')
    // "A;B;frontImage" splits as SKU "A" / tag "B;frontImage" (no tag match), exactly like the Python runner.
    expect(await planImageResizePadding(dir)).toEqual([])
    await writeFile(join(dir, 'C;frontImage.png'), await solid(2, 8))
    await writeFile(join(dir, 'C;frontFullImage.webp'), await sharp({ create: { width: 2, height: 3, channels: 4, background: '#000' } }).webp().toBuffer())
    expect(await planImageResizePadding(dir)).toEqual([{ file: 'C;frontFullImage.webp', top: 0, bottom: 5 }])
  })
})
