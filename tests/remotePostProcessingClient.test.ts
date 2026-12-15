// Remote post-processing client (/api/v1/postprocessing/jobs): submission
// formats, idempotent resubmission, polling, cancellation, and strict
// validation of the results manifest and artifacts. The service is an
// in-memory fake behind an injected fetcher; no network.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import sharp from 'sharp'
import { runRemotePostProcessingJob } from '../apps/desktop/electron/sandbox/remotePostProcessingClient'

const BASE = 'http://service.test:8000'
const A1 = 'a'.repeat(32)
const A2 = 'b'.repeat(32)
const tempDirs: string[] = []

async function tempDir() {
  const dir = await mkdtemp(join(tmpdir(), 'wpa-remote-postprocess-test-'))
  tempDirs.push(dir)
  return dir
}

afterEach(async () => {
  vi.restoreAllMocks()
  await Promise.all(tempDirs.splice(0).map(path => rm(path, { recursive: true, force: true })))
})

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
const png = (width = 4, height = 3) => sharp({ create: { width, height, channels: 4, background: '#12345680' } }).png().toBuffer()
const WEBP = await sharp({ create: { width: 2, height: 2, channels: 4, background: '#ffffff' } }).webp().toBuffer()

type Image = { inputName: string; status: string; stage?: string; error?: string | null; outputName?: string | null }

interface FakeOptions {
  jobId?: string
  statuses?: string[]
  images: Image[]
  outputs?: { artifactId: string; inputName: string; outputName: string; contentType?: string; downloadUrl?: string; metrics?: Record<string, number> }[]
  artifacts?: Record<string, Buffer>
  submitStatus?: number
  submitBody?: unknown
  submitError?: unknown
}

function fakeService(options: FakeOptions) {
  const jobId = options.jobId ?? 'job-1'
  const statuses = [...(options.statuses ?? ['completed'])]
  const calls: { method: string; url: string; auth: string | null; contentType: string | null; body?: BodyInit | null }[] = []
  const fetcher = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input)
    const headers = new Headers(init?.headers)
    calls.push({ method: init?.method ?? 'GET', url, auth: headers.get('authorization'), contentType: headers.get('content-type'), body: init?.body })
    const path = url.slice(BASE.length)
    if (path === '/api/v1/postprocessing/jobs' && init?.method === 'POST') {
      if (options.submitError) throw options.submitError
      if (options.submitStatus) return json(options.submitBody ?? { error: { code: 'INVALID_PARAMS', message: "'pngEffort' must be between 1 and 10." } }, options.submitStatus)
      return json({ jobId, status: 'queued', statusUrl: `/api/v1/postprocessing/jobs/${jobId}`, resultsUrl: `/api/v1/postprocessing/jobs/${jobId}/results` }, 202)
    }
    if (path === `/api/v1/postprocessing/jobs/${jobId}/cancel`) return json({ jobId, status: 'cancelled', cancelRequested: true })
    if (path === `/api/v1/postprocessing/jobs/${jobId}`) {
      const status = statuses.length > 1 ? statuses.shift()! : statuses[0]
      const terminal = ['completed', 'partially_failed', 'failed', 'cancelled'].includes(status)
      return json({
        jobId, status, progress: { total: options.images.length, completed: 0, failed: 0, skipped: 0, currentImage: null, currentStage: null },
        images: terminal ? options.images : options.images.map(i => ({ ...i, status: 'processing', stage: 'fetch' })), error: null,
      })
    }
    if (path === `/api/v1/postprocessing/jobs/${jobId}/results`) {
      return json({
        jobId, status: statuses[statuses.length - 1], images: options.images,
        outputs: (options.outputs ?? []).map(o => ({ contentType: 'image/png', downloadUrl: `/api/v1/postprocessing/jobs/${jobId}/results/${o.artifactId}`, ...o })),
      })
    }
    for (const [artifactId, bytes] of Object.entries(options.artifacts ?? {})) {
      if (path === `/api/v1/postprocessing/jobs/${jobId}/results/${artifactId}`) return new Response(bytes, { headers: { 'content-type': 'image/png' } })
    }
    return json({ detail: { code: 'NOT_FOUND', message: `unexpected ${path}` } }, 404)
  })
  return { fetcher: fetcher as unknown as typeof fetch, calls }
}

async function sourceFiles(names: string[]) {
  const root = await tempDir()
  const inputDir = join(root, 'in')
  await mkdir(inputDir)
  for (const name of names) await writeFile(join(inputDir, name), await png())
  return { root, inputDir, outputDir: join(root, 'out') }
}

describe('remote post-processing client', () => {
  it('submits files as the multipart fallback, polls, and writes validated outputs matched by name', async () => {
    const { inputDir, outputDir } = await sourceFiles(['SKU1;frontImage.png', 'SKU2;frontImage.png'])
    const service = fakeService({
      statuses: ['queued', 'processing', 'completed'],
      images: [
        { inputName: 'SKU2;frontImage.png', status: 'completed', stage: 'save', outputName: 'SKU2;frontImage.png' },
        { inputName: 'SKU1;frontImage.png', status: 'completed', stage: 'save', outputName: 'SKU1;frontImage.png' },
      ],
      outputs: [
        { artifactId: A2, inputName: 'SKU2;frontImage.png', outputName: 'SKU2;frontImage.png', metrics: { inputBytes: 10, outputBytes: 5 } },
        { artifactId: A1, inputName: 'SKU1;frontImage.png', outputName: 'SKU1;frontImage.png' },
      ],
      artifacts: { [A1]: await png(7, 7), [A2]: await png(9, 9) },
    })
    const statuses: string[] = []
    const result = await runRemotePostProcessingJob({ baseUrl: `${BASE}/`, token: 'secret', fetcher: service.fetcher, pollIntervalMs: 0 }, {
      operation: 'compress', params: { pngEffort: 4 }, outputDir, batchId: 'batch-9', clientJobKey: 'key-1',
      images: ['SKU1;frontImage.png', 'SKU2;frontImage.png'].map(name => ({ inputName: name, filePath: join(inputDir, name) })),
      onStatus: s => statuses.push(s.status),
    })
    expect(result.ok).toBe(true)
    expect(statuses).toEqual(['queued', 'processing', 'completed'])
    expect(service.calls.every(c => c.auth === 'Bearer secret')).toBe(true)
    const form = service.calls[0].body as FormData
    expect(JSON.parse(String(form.get('manifest')))).toEqual({
      operation: 'compress', batchId: 'batch-9', clientJobKey: 'key-1', params: { pngEffort: 4 },
      images: [{ inputName: 'SKU1;frontImage.png' }, { inputName: 'SKU2;frontImage.png' }],
    })
    expect((form.getAll('files') as File[]).map(f => f.name)).toEqual(['SKU1;frontImage.png', 'SKU2;frontImage.png'])
    // Results are in submission order and matched by name, not array position.
    expect(result.images.map(i => [i.inputName, i.status])).toEqual([['SKU1;frontImage.png', 'completed'], ['SKU2;frontImage.png', 'completed']])
    expect(result.images[1].metrics).toEqual({ inputBytes: 10, outputBytes: 5 })
    expect((await sharp(await readFile(join(outputDir, 'SKU2;frontImage.png'))).metadata()).width).toBe(9)
    expect((await sharp(await readFile(join(outputDir, 'SKU1;frontImage.png'))).metadata()).width).toBe(7)
    expect((await readdir(outputDir)).sort()).toEqual(['SKU1;frontImage.png', 'SKU2;frontImage.png'])
  })

  it('submits by URL as JSON with per-image params', async () => {
    const root = await tempDir()
    const service = fakeService({
      images: [{ inputName: '48213_frontfull.png', status: 'completed', outputName: '48213_frontfull.png' }],
      outputs: [{ artifactId: A1, inputName: '48213_frontfull.png', outputName: '48213_frontfull.png' }],
      artifacts: { [A1]: await png() },
    })
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher, pollIntervalMs: 0 }, {
      operation: 'pad', params: {}, outputDir: root,
      images: [{ inputName: '48213_frontfull.png', url: 'https://cdn.example.com/x/SKU;frontFullImage.png', params: { top: 0, bottom: 12 } }],
    })
    expect(result.ok).toBe(true)
    const submitted = service.calls[0]
    expect(submitted.contentType).toBe('application/json')
    const body = JSON.parse(String(submitted.body))
    expect(body).toMatchObject({ operation: 'pad', params: {}, images: [{ inputName: '48213_frontfull.png', url: 'https://cdn.example.com/x/SKU;frontFullImage.png', params: { top: 0, bottom: 12 } }] })
    expect(typeof body.clientJobKey).toBe('string')
  })

  it('retries a submit lost to a network error once with the same clientJobKey', async () => {
    const { inputDir, outputDir } = await sourceFiles(['a.png'])
    const service = fakeService({
      images: [{ inputName: 'a.png', status: 'completed', outputName: 'a.png' }],
      outputs: [{ artifactId: A1, inputName: 'a.png', outputName: 'a.png' }],
      artifacts: { [A1]: await png() },
    })
    const keys: string[] = []
    let attempts = 0
    const flaky = (async (input: string | URL | Request, init?: RequestInit) => {
      if (String(input).endsWith('/api/v1/postprocessing/jobs') && init?.method === 'POST') {
        keys.push(JSON.parse(String((init.body as FormData).get('manifest'))).clientJobKey)
        if (attempts++ === 0) throw new TypeError('fetch failed')
      }
      return service.fetcher(input, init)
    }) as typeof fetch
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: flaky, pollIntervalMs: 0 }, {
      operation: 'compress', params: {}, outputDir, images: [{ inputName: 'a.png', filePath: join(inputDir, 'a.png') }],
    })
    expect(result.ok).toBe(true)
    expect(keys).toHaveLength(2)
    expect(keys[0]).toBe(keys[1])
  })

  it('reports per-image failures and skips without failing the transport, keeping the skipped original', async () => {
    const { inputDir, outputDir } = await sourceFiles(['ok.png', 'bad.png', 'blank.png'])
    const original = await png(5, 5)
    const service = fakeService({
      statuses: ['partially_failed'],
      images: [
        { inputName: 'ok.png', status: 'completed', outputName: 'ok.png' },
        { inputName: 'bad.png', status: 'failed', stage: 'process', error: 'INVALID_IMAGE: The file is not a readable image.' },
        { inputName: 'blank.png', status: 'skipped', stage: 'save', error: 'The image is fully transparent; there is nothing to trim.', outputName: 'blank.png' },
      ],
      outputs: [{ artifactId: A1, inputName: 'ok.png', outputName: 'ok.png' }, { artifactId: A2, inputName: 'blank.png', outputName: 'blank.png' }],
      artifacts: { [A1]: await png(), [A2]: original },
    })
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher, pollIntervalMs: 0 }, {
      operation: 'trim_necklace', params: {}, outputDir,
      images: ['ok.png', 'bad.png', 'blank.png'].map(name => ({ inputName: name, filePath: join(inputDir, name) })),
    })
    expect(result).toMatchObject({ ok: true, jobStatus: 'partially_failed' })
    expect(result.images.map(i => [i.inputName, i.status, i.error ?? null])).toEqual([
      ['ok.png', 'completed', null],
      ['bad.png', 'failed', 'INVALID_IMAGE: The file is not a readable image.'],
      ['blank.png', 'skipped', 'The image is fully transparent; there is nothing to trim.'],
    ])
    // A skipped image comes back unchanged, so it is written like any other output.
    expect((await readdir(outputDir)).sort()).toEqual(['blank.png', 'ok.png'])
    expect((await readFile(join(outputDir, 'blank.png'))).equals(original)).toBe(true)
    expect(result.images.find(i => i.inputName === 'blank.png')?.outputPath).toBe(join(outputDir, 'blank.png'))
  })

  it('surfaces whole-job 400s as submission failures with the service error code', async () => {
    const { inputDir, outputDir } = await sourceFiles(['a.png'])
    const service = fakeService({ images: [], submitStatus: 400 })
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher, pollIntervalMs: 0 }, {
      operation: 'compress', params: { pngEffort: 11 }, outputDir, images: [{ inputName: 'a.png', filePath: join(inputDir, 'a.png') }],
    })
    expect(result).toMatchObject({ ok: false, phase: 'submission' })
    expect(result.error).toContain('INVALID_PARAMS')
    expect(service.calls).toHaveLength(1)
  })

  it('surfaces a clientJobKey reused for a different request (409) as a submission failure', async () => {
    const { inputDir, outputDir } = await sourceFiles(['a.png'])
    const service = fakeService({
      images: [], submitStatus: 409,
      submitBody: { error: { code: 'CLIENT_JOB_KEY_CONFLICT', message: 'clientJobKey was already used for a different request (job j-0).' } },
    })
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher, pollIntervalMs: 0 }, {
      operation: 'compress', params: {}, outputDir, clientJobKey: 'reused', images: [{ inputName: 'a.png', filePath: join(inputDir, 'a.png') }],
    })
    expect(result).toMatchObject({ ok: false, phase: 'submission' })
    expect(result.error).toContain('CLIENT_JOB_KEY_CONFLICT')
    expect(service.calls.filter(c => c.method === 'POST')).toHaveLength(1)     // a 409 is not retried
  })

  it('cancels the remote job when the Sandbox run is cancelled while polling', async () => {
    const { inputDir, outputDir } = await sourceFiles(['a.png'])
    const service = fakeService({ statuses: ['processing'], images: [{ inputName: 'a.png', status: 'processing' }] })
    let polls = 0
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher, pollIntervalMs: 0 }, {
      operation: 'compress', params: {}, outputDir, images: [{ inputName: 'a.png', filePath: join(inputDir, 'a.png') }],
      isCancelled: () => polls++ >= 2,
    })
    expect(result).toMatchObject({ ok: false, cancelled: true, jobId: 'job-1' })
    await vi.waitFor(() => expect(service.calls.some(c => c.url.endsWith('/job-1/cancel') && c.method === 'POST')).toBe(true))
  })

  it('cancels the remote job when the client times out', async () => {
    const { inputDir, outputDir } = await sourceFiles(['a.png'])
    const service = fakeService({ statuses: ['processing'], images: [{ inputName: 'a.png', status: 'processing' }] })
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher, pollIntervalMs: 5, timeoutMs: 40 }, {
      operation: 'compress', params: {}, outputDir, images: [{ inputName: 'a.png', filePath: join(inputDir, 'a.png') }],
    })
    expect(result).toMatchObject({ ok: false, phase: 'processing' })
    await vi.waitFor(() => expect(service.calls.some(c => c.url.endsWith('/job-1/cancel'))).toBe(true))
  })

  const invalidResults: [string, Partial<FakeOptions>][] = [
    ['an output for an input that was never submitted', { outputs: [{ artifactId: A1, inputName: 'other.png', outputName: 'other.png' }] }],
    ['an output name that does not follow <stem>.png', { outputs: [{ artifactId: A1, inputName: 'a.png', outputName: 'b.png' }] }],
    ['a non-PNG content type (outputs are PNG only)', { outputs: [{ artifactId: A1, inputName: 'a.png', outputName: 'a.avif', contentType: 'image/avif' }] }],
    ['a PNG-labelled artifact that is not a PNG', { artifacts: { [A1]: WEBP } }],
    ['a skipped image with no artifact', { images: [{ inputName: 'a.png', status: 'skipped', outputName: 'a.png' }], outputs: [] }],
    ['an artifact URL on another origin', { outputs: [{ artifactId: A1, inputName: 'a.png', outputName: 'a.png', downloadUrl: 'https://evil.test/api/v1/postprocessing/jobs/job-1/results/' + A1 }] }],
    ['an artifact URL outside this job', { outputs: [{ artifactId: A1, inputName: 'a.png', outputName: 'a.png', downloadUrl: '/api/v1/jobs/job-1/results/' + A1 }] }],
    ['a path-traversing output name', { outputs: [{ artifactId: A1, inputName: 'a.png', outputName: '../a.png' }] }],
    ['a completed image with no artifact', { outputs: [] }],
    ['an artifact that is not an image', { artifacts: { [A1]: Buffer.from('not an image') } }],
    ['a results list that omits an input', { images: [] }],
  ]
  it.each(invalidResults)('rejects %s', async (_label, override) => {
    const { inputDir, outputDir } = await sourceFiles(['a.png'])
    const service = fakeService({
      images: [{ inputName: 'a.png', status: 'completed', outputName: 'a.png' }],
      outputs: [{ artifactId: A1, inputName: 'a.png', outputName: 'a.png' }],
      artifacts: { [A1]: await png() },
      ...override,
    })
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher, pollIntervalMs: 0 }, {
      operation: 'compress', params: { pngEffort: 4 }, outputDir, images: [{ inputName: 'a.png', filePath: join(inputDir, 'a.png') }],
    })
    expect(result).toMatchObject({ ok: false, phase: 'retrieval' })
    expect(await readdir(outputDir).catch(() => [])).not.toContain('../a.png')
  })

  it('refuses to mix URL and file images in one job', async () => {
    const { inputDir, outputDir } = await sourceFiles(['a.png'])
    const service = fakeService({ images: [] })
    const result = await runRemotePostProcessingJob({ baseUrl: BASE, token: 't', fetcher: service.fetcher }, {
      operation: 'compress', params: {}, outputDir,
      images: [{ inputName: 'a.png', filePath: join(inputDir, 'a.png') }, { inputName: 'b.png', url: 'https://cdn.example.com/b.png' }],
    })
    expect(result).toMatchObject({ ok: false, phase: 'submission' })
    expect(service.calls).toHaveLength(0)
  })
})
