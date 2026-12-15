// Client for the remote post-processing API (/api/v1/postprocessing/jobs). It
// is hosted by the same service as remote preprocessing but uses its own
// bearer token (see remotePostProcessing.ts for configuration). The service does pixel work only: callers
// decide which images to send, the operation, its parameters and the order of
// operations, and where results go.
//
// Images are sent either by URL (JSON body; the service fetches them from an
// allow-listed CDN) or as local files (the handover's documented multipart
// fallback: a `manifest` field plus repeated `files`). The desktop Sandbox only
// has local workspace files, so its adapters use the multipart form; one call
// never mixes the two.
//
// Results are matched by inputName (never by array position), every returned
// artifact is validated (origin, path, name, PNG content type, decodable PNG)
// and written atomically. Every output is PNG. A `skipped` image (nothing to
// do) still comes back with its original, unchanged. There is no local
// fallback: a remote failure is reported as a failure.
import { randomUUID } from 'node:crypto'
import { openAsBlob } from 'node:fs'
import { mkdir, rename, unlink, writeFile } from 'node:fs/promises'
import { basename, extname, join } from 'node:path'
import sharp from 'sharp'

export type RemotePostProcessingOperation = 'compress' | 'remove_shadows' | 'trim_necklace' | 'pad' | 'fit_to_canvas'

export type RemotePostProcessingImage =
  | { inputName: string; filePath: string; url?: undefined; params?: Record<string, unknown> }
  | { inputName: string; url: string; filePath?: undefined; params?: Record<string, unknown> }

export type RemoteImageStatus = 'queued' | 'processing' | 'completed' | 'failed' | 'skipped' | 'cancelled'

export interface RemotePostProcessingImageResult {
  inputName: string
  status: RemoteImageStatus
  stage?: string | null
  error?: string | null
  // Set for completed and skipped images once the artifact was downloaded and validated.
  outputPath?: string
  outputName?: string
  contentType?: string
  metrics?: Record<string, number>
}

export interface RemotePostProcessingResult {
  ok: boolean
  cancelled?: boolean
  // Where a transport/contract failure happened (absent on success).
  phase?: 'submission' | 'processing' | 'retrieval'
  error?: string
  jobId?: string
  jobStatus?: string
  images: RemotePostProcessingImageResult[]
}

export interface RemotePostProcessingOptions {
  baseUrl: string
  token: string
  timeoutMs?: number
  pollIntervalMs?: number
  fetcher?: typeof fetch
}

export interface RemotePostProcessingStatus {
  jobId: string
  status: 'queued' | 'processing' | 'completed' | 'partially_failed' | 'failed' | 'cancelled'
  progress: { total: number; completed: number; failed: number; skipped?: number; currentImage: string | null; currentStage: string | null }
  images: { inputName: string; status: RemoteImageStatus; stage?: string | null; error?: string | null; outputName?: string | null }[]
  error?: { code: string; message: string } | null
}

interface RemoteOutput {
  artifactId: string
  inputName: string
  outputName: string
  contentType: string
  downloadUrl: string
  metrics?: Record<string, number>
}

const API = '/api/v1/postprocessing/jobs'
const JOB_STATES = ['queued', 'processing', 'completed', 'partially_failed', 'failed', 'cancelled']
const IMAGE_STATES = ['queued', 'processing', 'completed', 'failed', 'skipped', 'cancelled']
const TERMINAL = new Set(['completed', 'partially_failed', 'failed', 'cancelled'])
// The service only produces PNG.
const OUTPUT_CONTENT_TYPE = 'image/png'
const OUTPUT_EXTENSION = '.png'
// Images that come back with an artifact: processed, or skipped and returned unchanged.
const WITH_OUTPUT = new Set(['completed', 'skipped'])

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

class PhaseError extends Error {
  constructor(readonly phase: 'submission' | 'processing' | 'retrieval', message: string) {
    super(message)
  }
}

function validateStatus(value: unknown): RemotePostProcessingStatus {
  if (!isRecord(value) || typeof value.jobId !== 'string' || !JOB_STATES.includes(String(value.status)) || !Array.isArray(value.images) || !isRecord(value.progress)) {
    throw new Error('The post-processing service returned an invalid job status response.')
  }
  const progress = value.progress
  if (![progress.total, progress.completed, progress.failed].every(Number.isFinite)) throw new Error('The post-processing service returned invalid progress counts.')
  for (const item of value.images) {
    if (!isRecord(item) || typeof item.inputName !== 'string' || !IMAGE_STATES.includes(String(item.status))) {
      throw new Error('The post-processing service returned an invalid per-image status.')
    }
  }
  return value as unknown as RemotePostProcessingStatus
}

function validateResults(value: unknown): { jobId: string; status: string; images: RemotePostProcessingStatus['images']; outputs: RemoteOutput[] } {
  if (!isRecord(value) || typeof value.jobId !== 'string' || !Array.isArray(value.outputs) || !Array.isArray(value.images)) {
    throw new Error('The post-processing service returned an invalid results manifest.')
  }
  for (const image of value.images) {
    if (!isRecord(image) || typeof image.inputName !== 'string' || !IMAGE_STATES.includes(String(image.status))) {
      throw new Error('The post-processing service returned an invalid per-image result.')
    }
  }
  for (const output of value.outputs) {
    if (
      !isRecord(output) || typeof output.artifactId !== 'string' || !/^[a-f0-9]{32}$/.test(output.artifactId) ||
      typeof output.inputName !== 'string' || typeof output.outputName !== 'string' || typeof output.downloadUrl !== 'string' ||
      output.contentType !== OUTPUT_CONTENT_TYPE ||
      (output.metrics !== undefined && (!isRecord(output.metrics) || !Object.values(output.metrics).every(Number.isFinite)))
    ) {
      throw new Error('The post-processing service returned an invalid output artifact entry.')
    }
    if (basename(output.outputName) !== output.outputName || output.outputName.startsWith('.')) {
      throw new Error('The post-processing service returned an unsafe output filename.')
    }
  }
  return value as unknown as { jobId: string; status: string; images: RemotePostProcessingStatus['images']; outputs: RemoteOutput[] }
}

const stem = (name: string) => name.slice(0, name.length - extname(name).length)

export async function runRemotePostProcessingJob(options: RemotePostProcessingOptions, params: {
  operation: RemotePostProcessingOperation
  params: Record<string, unknown>
  images: RemotePostProcessingImage[]
  outputDir: string
  batchId?: string
  // Idempotency key: resubmitting the same request with the same key returns
  // the same job; the same key with a different request is refused (409).
  clientJobKey?: string
  // Where a completed image's artifact is written (default: outputDir/outputName).
  destinationFor?: (inputName: string, outputName: string) => string
  isCancelled?: () => boolean | Promise<boolean>
  onStatus?: (status: RemotePostProcessingStatus) => void
}): Promise<RemotePostProcessingResult> {
  const fetcher = options.fetcher ?? fetch
  const baseUrl = options.baseUrl.replace(/\/+$/, '')
  const auth = { Authorization: `Bearer ${options.token}` }
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(new Error('Remote post-processing timed out.')), options.timeoutMs ?? 30 * 60 * 1000)
  const clientJobKey = params.clientJobKey ?? randomUUID()
  let jobId: string | undefined
  let terminal = false
  let phase: 'submission' | 'processing' | 'retrieval' = 'submission'

  const request = async (url: string, init?: RequestInit): Promise<Response> => {
    const response = await fetcher(url, { ...init, headers: { ...auth, ...init?.headers }, signal: controller.signal })
    if (!response.ok) {
      let detail = `HTTP ${response.status}`
      try {
        const body: unknown = await response.json()
        const error = isRecord(body) ? (isRecord(body.error) ? body.error : isRecord(body.detail) ? body.detail : null) : null
        if (error && typeof error.message === 'string') detail = typeof error.code === 'string' ? `${error.code}: ${error.message}` : error.message
      } catch { /* response may not be JSON */ }
      throw new PhaseError(phase, `Post-processing service request failed (${detail}).`)
    }
    return response
  }

  const cancelRemote = () => {
    if (!jobId) return
    void fetcher(`${baseUrl}${API}/${encodeURIComponent(jobId)}/cancel`, { method: 'POST', headers: auth, signal: AbortSignal.timeout(5000) }).catch(() => {})
  }

  try {
    const names = params.images.map(image => image.inputName)
    if (!names.length) throw new PhaseError('submission', 'No images were given for remote post-processing.')
    if (new Set(names).size !== names.length) throw new PhaseError('submission', 'Remote post-processing input names must be unique.')
    const byUrl = params.images.every(image => typeof image.url === 'string')
    const byFile = params.images.every(image => typeof image.filePath === 'string')
    if (!byUrl && !byFile) throw new PhaseError('submission', 'A remote post-processing job must send every image by URL or every image as a file.')

    const manifest = {
      operation: params.operation,
      ...(params.batchId ? { batchId: params.batchId } : {}),
      clientJobKey,
      params: params.params,
      images: params.images.map(image => ({
        inputName: image.inputName,
        ...(byUrl ? { url: image.url } : {}),
        ...(image.params ? { params: image.params } : {}),
      })),
    }
    const buildBody = async (): Promise<RequestInit> => {
      if (byUrl) return { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(manifest) }
      const form = new FormData()
      form.append('manifest', JSON.stringify(manifest))
      for (const image of params.images) form.append('files', await openAsBlob(image.filePath!), image.inputName)
      return { method: 'POST', body: form }
    }

    // A submit whose response is lost (network error) is retried once with
    // the same clientJobKey; the service returns the original job (200)
    // instead of creating a duplicate.
    let submitted: Response
    try {
      submitted = await request(`${baseUrl}${API}`, await buildBody())
    } catch (error) {
      if (error instanceof PhaseError || controller.signal.aborted) throw error
      submitted = await request(`${baseUrl}${API}`, await buildBody())
    }
    const accepted: unknown = await submitted.json()
    if (!isRecord(accepted) || typeof accepted.jobId !== 'string') throw new PhaseError('submission', 'The post-processing service submission response did not contain a job ID.')
    jobId = accepted.jobId
    phase = 'processing'

    let status: RemotePostProcessingStatus
    while (true) {
      if (controller.signal.aborted) throw new PhaseError('processing', 'Remote post-processing timed out.')
      if (params.isCancelled && (await params.isCancelled())) {
        cancelRemote()
        terminal = true
        return { ok: false, cancelled: true, jobId, error: 'Remote post-processing was cancelled.', images: [] }
      }
      const response = await request(`${baseUrl}${API}/${encodeURIComponent(jobId)}`)
      status = validateStatus(await response.json())
      if (status.jobId !== jobId) throw new PhaseError('processing', 'The post-processing service returned status for a different job.')
      params.onStatus?.(status)
      if (TERMINAL.has(status.status)) {
        terminal = true
        break
      }
      await new Promise(resolve => setTimeout(resolve, options.pollIntervalMs ?? 500))
    }
    if (status.status === 'cancelled') {
      return { ok: false, cancelled: true, jobId, jobStatus: status.status, error: 'The remote post-processing job was cancelled.', images: [] }
    }

    phase = 'retrieval'
    const results = validateResults(await (await request(`${baseUrl}${API}/${encodeURIComponent(jobId)}/results`)).json())
    if (results.jobId !== jobId) throw new PhaseError('retrieval', 'The post-processing service returned results for a different job.')
    const resultNames = results.images.map(image => image.inputName)
    if (new Set(resultNames).size !== resultNames.length || resultNames.length !== names.length || names.some(name => !resultNames.includes(name))) {
      throw new PhaseError('retrieval', 'The post-processing service results do not account for every submitted input exactly once.')
    }
    const images = new Map<string, RemotePostProcessingImageResult>(results.images.map(image => [image.inputName, {
      inputName: image.inputName, status: image.status, stage: image.stage ?? null, error: image.error ?? null,
    }]))
    const seen = new Set<string>()
    await mkdir(params.outputDir, { recursive: true })
    for (const artifact of results.outputs) {
      const image = images.get(artifact.inputName)
      const resultImage = results.images.find(item => item.inputName === artifact.inputName)
      if (!image || !WITH_OUTPUT.has(image.status) || seen.has(artifact.inputName) ||
          artifact.outputName !== `${stem(artifact.inputName)}${OUTPUT_EXTENSION}` || (resultImage?.outputName && resultImage.outputName !== artifact.outputName)) {
        throw new PhaseError('retrieval', `The post-processing service returned an output that does not match the submitted input ${artifact.inputName}.`)
      }
      seen.add(artifact.inputName)
      const artifactUrl = new URL(artifact.downloadUrl, `${baseUrl}/`)
      if (artifactUrl.origin !== new URL(baseUrl).origin || !artifactUrl.pathname.startsWith(`${API}/${encodeURIComponent(jobId)}/results/`)) {
        throw new PhaseError('retrieval', 'The post-processing service returned an unsafe artifact URL.')
      }
      const bytes = Buffer.from(await (await request(artifactUrl.toString())).arrayBuffer())
      let metadata: sharp.Metadata
      try {
        metadata = await sharp(bytes).metadata()
      } catch {
        throw new PhaseError('retrieval', `The output for ${artifact.inputName} is not a readable image.`)
      }
      if (metadata.format !== 'png' || !metadata.width || !metadata.height) {
        throw new PhaseError('retrieval', `The output for ${artifact.inputName} is not a valid PNG image.`)
      }
      const destination = params.destinationFor?.(artifact.inputName, artifact.outputName) ?? join(params.outputDir, artifact.outputName)
      const temporary = `${destination}.${randomUUID()}.tmp`
      try {
        await writeFile(temporary, bytes, { flag: 'wx' })
        await rename(temporary, destination)
      } catch (error) {
        await unlink(temporary).catch(() => {})
        throw error
      }
      Object.assign(image, { outputPath: destination, outputName: artifact.outputName, contentType: artifact.contentType, ...(artifact.metrics ? { metrics: artifact.metrics } : {}) })
    }
    for (const image of images.values()) {
      if (WITH_OUTPUT.has(image.status) && !seen.has(image.inputName)) {
        throw new PhaseError('retrieval', `The post-processing service reported ${image.inputName} ${image.status} but omitted its output artifact.`)
      }
    }
    return { ok: true, jobId, jobStatus: results.status, images: names.map(name => images.get(name)!) }
  } catch (error) {
    const failedPhase = error instanceof PhaseError ? error.phase : phase
    const message = error instanceof Error ? error.message : String(error)
    return { ok: false, phase: failedPhase, jobId, error: message, images: [] }
  } finally {
    // A lost connection or client timeout must not leave a job running
    // without a caller; cancellation is best-effort.
    if (jobId && !terminal) cancelRemote()
    clearTimeout(timeout)
  }
}
