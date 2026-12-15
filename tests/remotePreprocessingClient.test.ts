import { afterEach, describe, expect, it, vi } from 'vitest'
import { mkdtemp, mkdir, readFile, readdir, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import sharp from 'sharp'
import { runRemotePreprocessing } from '../apps/desktop/electron/sandbox/remotePreprocessingClient'

const tempDirs: string[] = []
async function tempDir() {
  const dir = await mkdtemp(join(tmpdir(), 'wpa-remote-preprocess-test-'))
  tempDirs.push(dir)
  return dir
}

afterEach(async () => {
  vi.restoreAllMocks()
  await Promise.all(tempDirs.splice(0).map(path => rm(path, { recursive: true, force: true })))
})

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
}

const runnerOptions = { analysisLongestSide: 1024, refineForeground: false, maskBlur: 0, maskOffset: -2, maskThreshold: null, maskContrast: 1, maskAntialiasScale: 1, edgeMode: 'sharpen' as const, edgeStrength: 1, alphaSharpen: 0, samMaxImageSize: 1024, samPointsPerSide: 32, samPointsPerBatch: 16, samPredIouThresh: 0.8, samStabilityScoreThresh: 0.92, samMaxMasks: 32, samMultimaskOutput: true }

describe('remote preprocessing client', () => {
  it('uploads the batch and exact Sandbox config, validates and maps returned outputs', async () => {
    const root = await tempDir()
    const sourceDir = join(root, 'source')
    const outputDir = join(root, 'output')
    await mkdir(sourceDir)
    const input = await sharp({ create: { width: 4, height: 3, channels: 4, background: '#123456' } }).png().toBuffer()
    await import('node:fs/promises').then(fs => fs.writeFile(join(sourceDir, 'SKU-01.png'), input))
    const output = await sharp({ create: { width: 8, height: 6, channels: 4, background: '#654321' } }).png().toBuffer()
    const config = { operation: 'upscale' as const, upscaleFactor: 4 as const, trim: true, rotate: 90 as const, resizeToHeight: 512 }
    const seen: { manifest?: Record<string, unknown>; auth: string[] } = { auth: [] }
    let statusCalls = 0
    const fetcher = vi.fn(async (inputUrl: string | URL | Request, init?: RequestInit) => {
      const url = String(inputUrl)
      seen.auth.push(new Headers(init?.headers).get('authorization') ?? '')
      if (url.endsWith('/api/v1/jobs')) {
        const form = init?.body as FormData
        seen.manifest = JSON.parse(String(form.get('manifest')))
        expect(form.getAll('files')).toHaveLength(1)
        return json({ jobId: 'remote-123' }, 202)
      }
      if (url.endsWith('/api/v1/jobs/remote-123')) {
        statusCalls++
        return json({ jobId: 'remote-123', status: 'completed', progress: { total: 1, completed: 1, failed: 0, currentImage: null, currentStage: null }, images: [{ inputName: 'SKU-01.png', status: 'completed', stages: { upscale: 'completed' }, outputName: 'SKU-01.png' }] })
      }
      if (url.endsWith('/api/v1/jobs/remote-123/results')) {
        return json({ jobId: 'remote-123', status: 'completed', images: [{ inputName: 'SKU-01.png', status: 'completed', outputName: 'SKU-01.png' }], outputs: [{ artifactId: 'a'.repeat(32), inputName: 'SKU-01.png', outputName: 'SKU-01.png', downloadUrl: '/api/v1/jobs/remote-123/results/' + 'a'.repeat(32) }] })
      }
      if (url.endsWith('/' + 'a'.repeat(32))) return new Response(output, { headers: { 'content-type': 'image/png' } })
      throw new Error(`Unexpected request ${url}`)
    })
    const reporter = { skuForFile: () => 'SKU-01', stage: vi.fn(), stagesDone: vi.fn(), fail: vi.fn() }
    const result = await runRemotePreprocessing({ baseUrl: 'http://127.0.0.1:8080', token: 'secret-test-token', fetcher: fetcher as typeof fetch, pollIntervalMs: 0 }, {
      sourceDir, outputDir, productType: 'gemstone', batchId: 'batch-1', config, runnerOptions, reporter,
    })
    expect(result).toEqual({ ok: true, imageFailures: [] })
    expect(seen.manifest).toEqual({ productType: 'gemstone', batchId: 'batch-1', config, runnerOptions })
    expect(seen.auth.every(value => value === 'Bearer secret-test-token')).toBe(true)
    expect(statusCalls).toBeGreaterThan(0)
    expect(await readdir(outputDir)).toEqual(['SKU-01.png'])
    expect(await sharp(await readFile(join(outputDir, 'SKU-01.png'))).metadata()).toMatchObject({ width: 8, height: 6, format: 'png' })
    expect(reporter.stagesDone).toHaveBeenCalledWith('SKU-01', ['upscale', 'background_removal'], 'preprocessing')
  })

  it('submits Necklace images like any other product and accepts the echoed productType/batchId metadata', async () => {
    const root = await tempDir()
    const sourceDir = join(root, 'source')
    const outputDir = join(root, 'output')
    await mkdir(sourceDir)
    const image = await sharp({ create: { width: 3, height: 5, channels: 4, background: '#abcdef' } }).png().toBuffer()
    const fs = await import('node:fs/promises')
    await fs.writeFile(join(sourceDir, 'NK-001.png'), image)
    await fs.writeFile(join(sourceDir, 'NK-002.jpg'), await sharp(image).jpeg().toBuffer())
    const config = { operation: 'both' as const, upscaleFactor: 2 as const, trim: false, rotate: 0 as const, resizeToHeight: null }
    const echoed = { productType: 'necklace', batchId: 'batch-nk' }
    let manifest: Record<string, unknown> | undefined
    let uploaded: string[] = []
    const fetcher = vi.fn(async (inputUrl: string | URL | Request, init?: RequestInit) => {
      const url = String(inputUrl)
      if (url.endsWith('/api/v1/jobs')) {
        const form = init?.body as FormData
        manifest = JSON.parse(String(form.get('manifest')))
        uploaded = form.getAll('files').map(file => (file as File).name)
        return json({ jobId: 'nk-1', status: 'queued' }, 202)
      }
      const images = [{ inputName: 'NK-001.png', status: 'completed', outputName: 'NK-001.png', stages: {} }, { inputName: 'NK-002.jpg', status: 'completed', outputName: 'NK-002.png', stages: {} }]
      if (url.endsWith('/api/v1/jobs/nk-1')) return json({ jobId: 'nk-1', status: 'completed', ...echoed, progress: { total: 2, completed: 2, failed: 0, terminal: 2, currentImage: null, currentStage: null }, images, error: null })
      if (url.endsWith('/results')) return json({ jobId: 'nk-1', status: 'completed', ...echoed, images, outputs: [
        { artifactId: 'c'.repeat(32), inputName: 'NK-001.png', outputName: 'NK-001.png', downloadUrl: `/api/v1/jobs/nk-1/results/${'c'.repeat(32)}` },
        { artifactId: 'd'.repeat(32), inputName: 'NK-002.jpg', outputName: 'NK-002.png', downloadUrl: `/api/v1/jobs/nk-1/results/${'d'.repeat(32)}` },
      ] })
      return new Response(new Uint8Array(image), { headers: { 'content-type': 'image/png' } })
    })
    const reporter = { skuForFile: (file: string) => file.slice(0, 6), stage: vi.fn(), stagesDone: vi.fn(), fail: vi.fn() }
    const result = await runRemotePreprocessing({ baseUrl: 'http://preprocess.local', token: 't', fetcher: fetcher as typeof fetch, pollIntervalMs: 0 }, {
      sourceDir, outputDir, productType: 'necklace', batchId: 'batch-nk', config, runnerOptions, reporter,
    })
    expect(result).toEqual({ ok: true, imageFailures: [] })
    expect(manifest).toEqual({ productType: 'necklace', batchId: 'batch-nk', config, runnerOptions })
    expect(uploaded).toEqual(['NK-001.png', 'NK-002.jpg'])
    expect((await readdir(outputDir)).sort()).toEqual(['NK-001.png', 'NK-002.png'])
    expect(reporter.fail).not.toHaveBeenCalled()
    expect(reporter.stagesDone).toHaveBeenCalledWith('NK-001', ['upscale', 'background_removal'], 'preprocessing')
    expect(reporter.stagesDone).toHaveBeenCalledWith('NK-002', ['upscale', 'background_removal'], 'preprocessing')
  })

  it('retains partial batch failures while returning validated successful outputs', async () => {
    const root = await tempDir()
    const sourceDir = join(root, 'source')
    await mkdir(sourceDir)
    const image = await sharp({ create: { width: 2, height: 2, channels: 4, background: '#123456' } }).png().toBuffer()
    const fs = await import('node:fs/promises')
    await fs.writeFile(join(sourceDir, 'SKU-01.png'), image)
    await fs.writeFile(join(sourceDir, 'SKU-02.png'), image)
    const fetcher = vi.fn(async (inputUrl: string | URL | Request) => {
      const url = String(inputUrl)
      if (url.endsWith('/api/v1/jobs')) return json({ jobId: 'partial-1' }, 202)
      if (url.endsWith('/api/v1/jobs/partial-1')) return json({ jobId: 'partial-1', status: 'partially_failed', progress: { total: 2, completed: 1, failed: 1, currentImage: null, currentStage: null }, images: [{ inputName: 'SKU-01.png', status: 'completed', outputName: 'SKU-01.png', stages: {} }, { inputName: 'SKU-02.png', status: 'failed', stage: 'upscale', error: 'model error' }] })
      if (url.endsWith('/results')) return json({ jobId: 'partial-1', status: 'partially_failed', images: [{ inputName: 'SKU-01.png', status: 'completed', outputName: 'SKU-01.png' }, { inputName: 'SKU-02.png', status: 'failed', stage: 'upscale', error: 'model error' }], outputs: [{ artifactId: 'b'.repeat(32), inputName: 'SKU-01.png', outputName: 'SKU-01.png', downloadUrl: `/api/v1/jobs/partial-1/results/${'b'.repeat(32)}` }] })
      return new Response(image, { headers: { 'content-type': 'image/png' } })
    })
    const reporter = { skuForFile: (file: string) => file.startsWith('SKU-') ? file.slice(0, 6) : null, stage: vi.fn(), stagesDone: vi.fn(), fail: vi.fn() }
    const result = await runRemotePreprocessing({ baseUrl: 'http://preprocess.local', token: 't', fetcher: fetcher as typeof fetch, pollIntervalMs: 0 }, {
      sourceDir, outputDir: join(root, 'output'), productType: 'ring', batchId: 'batch', config: { operation: 'upscale', upscaleFactor: 2, trim: false, rotate: 0, resizeToHeight: null }, runnerOptions, reporter,
    })
    expect(result.ok).toBe(true)
    expect(result.imageFailures).toEqual([{ file: 'SKU-02.png', error: 'model error', stage: 'upscale' }])
    expect(reporter.fail).toHaveBeenCalledWith('SKU-02', expect.objectContaining({ code: 'UPSCALE_FAILED' }), 'upscale')
    expect(await readdir(join(root, 'output'))).toEqual(['SKU-01.png'])
  })

  it('fails clearly on network errors, malformed responses, unsafe mappings, and missing artifacts', async () => {
    const root = await tempDir()
    const sourceDir = join(root, 'source')
    await mkdir(sourceDir)
    const image = await sharp({ create: { width: 1, height: 1, channels: 4, background: '#123456' } }).png().toBuffer()
    await import('node:fs/promises').then(fs => fs.writeFile(join(sourceDir, 'SKU.png'), image))
    const base = { sourceDir, outputDir: join(root, 'output'), productType: 'watch' as const, batchId: 'batch', config: { operation: 'background_removal' as const, upscaleFactor: 2 as const, trim: false, rotate: 0 as const, resizeToHeight: null }, runnerOptions }
    const network = await runRemotePreprocessing({ baseUrl: 'http://preprocess.local', token: 't', fetcher: (async () => { throw new Error('offline') }) as typeof fetch }, base)
    expect(network.ok).toBe(false)
    expect(network.error).toContain('offline')
    const malformed = await runRemotePreprocessing({ baseUrl: 'http://preprocess.local', token: 't', fetcher: (async () => json({ nope: true }, 202)) as typeof fetch }, base)
    expect(malformed.error).toContain('job ID')

    const completedStatus = { jobId: 'bad-result', status: 'completed', progress: { total: 1, completed: 1, failed: 0 }, images: [{ inputName: 'SKU.png', status: 'completed', outputName: 'SKU.png' }] }
    const missingArtifactFetcher = vi.fn(async (inputUrl: string | URL | Request) => {
      const url = String(inputUrl)
      if (url.endsWith('/api/v1/jobs')) return json({ jobId: 'bad-result' }, 202)
      if (url.endsWith('/api/v1/jobs/bad-result')) return json(completedStatus)
      return json({ jobId: 'bad-result', status: 'completed', images: completedStatus.images, outputs: [] })
    })
    const missingArtifact = await runRemotePreprocessing({ baseUrl: 'http://preprocess.local', token: 't', fetcher: missingArtifactFetcher as typeof fetch, pollIntervalMs: 0 }, base)
    expect(missingArtifact.error).toContain('omitted its output artifact')

    const timedOut = await runRemotePreprocessing({
      baseUrl: 'http://preprocess.local', token: 't', timeoutMs: 5,
      fetcher: ((_, init) => new Promise((_resolve, reject) => init?.signal?.addEventListener('abort', () => reject(new Error('request timed out'))))) as typeof fetch,
    }, base)
    expect(timedOut.ok).toBe(false)
    expect(timedOut.error).toContain('timed out')
  })
})
