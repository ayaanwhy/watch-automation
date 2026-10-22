import { mkdir, readFile, rename, unlink } from 'node:fs/promises'
import { basename, extname, join } from 'node:path'
import { randomUUID } from 'node:crypto'
import sharp from 'sharp'
import type { SandboxPreprocessingConfig } from '../../src/sandbox/types/sandboxUniversalConfig'
import type { SandboxProductType } from '../../src/sandbox/types/sandboxProduct'
import type { PreprocessingPresetValues } from '../../src/constants/preprocessingPresets'
import type { ProductReporter } from './engine/progress'
import { makeAutomationError } from '../../src/sandbox/types/automationError'

type RemoteImage = {
  inputName: string
  status: 'queued' | 'processing' | 'completed' | 'failed' | 'cancelled'
  stage?: string | null
  stages?: Record<string, 'running' | 'completed'>
  error?: string | null
  outputName?: string | null
}

type RemoteStatus = {
  jobId: string
  status: 'queued' | 'processing' | 'completed' | 'partially_failed' | 'failed' | 'cancelled'
  progress: { total: number; completed: number; failed: number; currentImage: string | null; currentStage: string | null }
  images: RemoteImage[]
  error?: { code: string; message: string } | null
}

type RemoteResults = {
  jobId: string
  status: RemoteStatus['status']
  images: RemoteImage[]
  outputs: { artifactId: string; inputName: string; outputName: string; downloadUrl: string }[]
}

export type RemotePreprocessingOptions = {
  baseUrl: string
  token: string
  timeoutMs?: number
  pollIntervalMs?: number
  fetcher?: typeof fetch
}

export type RemotePreprocessingResult = {
  ok: boolean
  error?: string
  failureCode?: 'PREPROCESSING_START_FAILED' | 'PREPROCESSING_FAILED' | 'PREPROCESSING_INVALID_OUTPUT'
  imageFailures: { file: string; error: string; code?: string; stage?: string }[]
}

const EXTENSIONS = new Set(['.png', '.webp', '.jpg', '.jpeg'])
const STAGE_MAP: Record<string, string> = { upscale: 'upscale', birefnet: 'background_removal', sam: 'background_removal', plugin: 'background_removal' }

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function validateStatus(value: unknown): RemoteStatus {
  if (!isRecord(value) || typeof value.jobId !== 'string' || !['queued', 'processing', 'completed', 'partially_failed', 'failed', 'cancelled'].includes(String(value.status)) || !Array.isArray(value.images) || !isRecord(value.progress)) {
    throw new Error('The preprocessing service returned an invalid job status response.')
  }
  const progress = value.progress
  if (![progress.total, progress.completed, progress.failed].every(Number.isFinite)) throw new Error('The preprocessing service returned invalid progress counts.')
  const images = value.images.map(item => {
    if (!isRecord(item) || typeof item.inputName !== 'string' || !['queued', 'processing', 'completed', 'failed', 'cancelled'].includes(String(item.status))) {
      throw new Error('The preprocessing service returned an invalid per-image status.')
    }
    return item as unknown as RemoteImage
  })
  return value as unknown as RemoteStatus
}

function validateResults(value: unknown): RemoteResults {
  if (!isRecord(value) || typeof value.jobId !== 'string' || !Array.isArray(value.outputs) || !Array.isArray(value.images)) {
    throw new Error('The preprocessing service returned an invalid results manifest.')
  }
  for (const image of value.images) {
    if (!isRecord(image) || typeof image.inputName !== 'string' || !['queued', 'processing', 'completed', 'failed', 'cancelled'].includes(String(image.status))) {
      throw new Error('The preprocessing service returned an invalid per-image result.')
    }
  }
  for (const output of value.outputs) {
    if (!isRecord(output) || typeof output.artifactId !== 'string' || !/^[a-f0-9]{32}$/.test(output.artifactId) || typeof output.inputName !== 'string' || typeof output.outputName !== 'string' || typeof output.downloadUrl !== 'string') {
      throw new Error('The preprocessing service returned an invalid output artifact entry.')
    }
    if (basename(output.outputName) !== output.outputName || extname(output.outputName).toLowerCase() !== '.png') throw new Error('The preprocessing service returned an unsafe output filename.')
  }
  return value as unknown as RemoteResults
}

export async function runRemotePreprocessing(options: RemotePreprocessingOptions, params: {
  sourceDir: string
  outputDir: string
  productType: SandboxProductType
  batchId: string
  config: SandboxPreprocessingConfig
  runnerOptions: PreprocessingPresetValues
  reporter?: ProductReporter
  registerCancel?: (cancel: () => void) => () => void
}): Promise<RemotePreprocessingResult> {
  const fetcher = options.fetcher ?? fetch
  const timeoutMs = options.timeoutMs ?? 30 * 60 * 1000
  const baseUrl = options.baseUrl.replace(/\/+$/, '')
  const auth = { Authorization: `Bearer ${options.token}` }
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(new Error('Remote preprocessing timed out.')), timeoutMs)
  let jobId: string | undefined
  let terminal = false
  let phase: 'submission' | 'processing' | 'retrieval' = 'submission'
  let unregisterCancel: (() => void) | undefined

  const request = async (url: string, init?: RequestInit): Promise<Response> => {
    const response = await fetcher(url, { ...init, headers: { ...auth, ...init?.headers }, signal: controller.signal })
    if (!response.ok) {
      let detail = `HTTP ${response.status}`
      try {
        const body: unknown = await response.json()
        if (isRecord(body) && isRecord(body.error) && typeof body.error.message === 'string') detail = body.error.message
        else if (isRecord(body) && isRecord(body.detail) && typeof body.detail.message === 'string') detail = body.detail.message
      } catch { /* response may not be JSON */ }
      throw new Error(`Preprocessing service request failed (${detail}).`)
    }
    return response
  }

  try {
    const { readdir, writeFile } = await import('node:fs/promises')
    const { openAsBlob } = await import('node:fs')
    const entries = await readdir(params.sourceDir, { withFileTypes: true })
    const names = entries.filter(entry => entry.isFile() && EXTENSIONS.has(extname(entry.name).toLowerCase()) && !entry.name.startsWith('._')).map(entry => entry.name).sort()
    if (!names.length) throw new Error('No supported images were found for remote preprocessing.')
    const form = new FormData()
    form.append('manifest', JSON.stringify({
      productType: params.productType,
      batchId: params.batchId,
      config: params.config,
      runnerOptions: params.runnerOptions,
    }))
    for (const name of names) {
      const filePath = join(params.sourceDir, name)
      form.append('files', await openAsBlob(filePath), basename(name))
    }
    const submitted = await request(`${baseUrl}/api/v1/jobs`, { method: 'POST', body: form })
    const accepted: unknown = await submitted.json()
    if (!isRecord(accepted) || typeof accepted.jobId !== 'string') throw new Error('The preprocessing service submission response did not contain a job ID.')
    jobId = accepted.jobId
    phase = 'processing'
    unregisterCancel = params.registerCancel?.(() => {
      void fetcher(`${baseUrl}/api/v1/jobs/${encodeURIComponent(jobId!)}/cancel`, { method: 'POST', headers: auth }).catch(() => {})
    })

    let status: RemoteStatus
    while (true) {
      const response = await request(`${baseUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`)
      status = validateStatus(await response.json())
      for (const image of status.images) {
        const sku = params.reporter?.skuForFile(image.inputName)
        if (!sku) continue
        for (const [stage, state] of Object.entries(image.stages ?? {})) {
          if (stage === 'save' && state === 'running') {
            params.reporter?.stagesDone(sku, ['background_removal'], 'preprocessing')
            continue
          }
          const planStage = STAGE_MAP[stage]
          if (planStage) params.reporter?.stage(sku, planStage, state === 'running' ? 'running' : 'done')
        }
        if (image.status === 'completed') params.reporter?.stagesDone(sku, ['upscale', 'background_removal'], 'preprocessing')
        if (image.status === 'failed') {
          const planStage = STAGE_MAP[image.stage ?? ''] ?? (params.config.operation === 'upscale' ? 'upscale' : 'background_removal')
          const code = planStage === 'upscale' ? 'UPSCALE_FAILED' : 'BACKGROUND_REMOVAL_FAILED'
          params.reporter?.fail(sku, makeAutomationError(code, { productType: params.productType, sku, technicalMessage: image.error || 'Remote preprocessing failed.' }), planStage)
        }
      }
      if (['completed', 'partially_failed', 'failed', 'cancelled'].includes(status.status)) {
        terminal = true
        break
      }
      await new Promise(resolve => setTimeout(resolve, options.pollIntervalMs ?? 1000))
    }

    if (status.status === 'cancelled') return { ok: false, error: 'Remote preprocessing was cancelled.', failureCode: 'PREPROCESSING_FAILED', imageFailures: [] }
    phase = 'retrieval'
    const resultResponse = await request(`${baseUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/results`)
    const results = validateResults(await resultResponse.json())
    if (results.jobId !== jobId) throw new Error('The preprocessing service returned results for a different job.')
    const expected = new Set(names)
    const completed = new Map(results.images.filter(image => image.status === 'completed').map(image => [image.inputName, image]))
    const resultNames = results.images.map(image => image.inputName)
    if (new Set(resultNames).size !== resultNames.length || resultNames.length !== names.length || names.some(name => !resultNames.includes(name))) {
      throw new Error('The preprocessing service results do not account for every submitted input exactly once.')
    }
    const outputInputs = new Set<string>()
    await mkdir(params.outputDir, { recursive: true })
    const failures: RemotePreprocessingResult['imageFailures'] = []
    for (const item of results.images) {
      if (item.status === 'failed') failures.push({ file: item.inputName, error: item.error || 'Remote preprocessing failed.', stage: item.stage ?? undefined })
    }
    for (const artifact of results.outputs) {
      const expectedOutput = `${artifact.inputName.slice(0, artifact.inputName.length - extname(artifact.inputName).length)}.png`
      if (!expected.has(artifact.inputName) || outputInputs.has(artifact.inputName) || artifact.outputName !== expectedOutput || completed.get(artifact.inputName)?.outputName !== artifact.outputName) {
        throw new Error('The preprocessing service returned an output that does not match the submitted input batch.')
      }
      outputInputs.add(artifact.inputName)
      const artifactUrl = new URL(artifact.downloadUrl, `${baseUrl}/`)
      if (artifactUrl.origin !== new URL(baseUrl).origin || !artifactUrl.pathname.startsWith(`/api/v1/jobs/${encodeURIComponent(jobId)}/results/`)) {
        throw new Error('The preprocessing service returned an unsafe artifact URL.')
      }
      const artifactResponse = await request(artifactUrl.toString())
      const bytes = Buffer.from(await artifactResponse.arrayBuffer())
      const metadata = await sharp(bytes).metadata()
      if (metadata.format !== 'png' || !metadata.width || !metadata.height) throw new Error(`The output for ${artifact.inputName} is not a valid PNG image.`)
      const destination = join(params.outputDir, artifact.outputName)
      const temporary = `${destination}.${randomUUID()}.tmp`
      try {
        await writeFile(temporary, bytes, { flag: 'wx' })
        await rename(temporary, destination)
      } catch (error) {
        await unlink(temporary).catch(() => {})
        throw error
      }
    }
    for (const name of names) if (completed.has(name) && !outputInputs.has(name)) throw new Error(`The preprocessing service reported ${name} completed but omitted its output artifact.`)
    const totalFailure = failures.length === names.length
    const ok = !totalFailure && status.status !== 'failed'
    return { ok, imageFailures: failures, ...(!ok ? { failureCode: 'PREPROCESSING_FAILED' as const } : {}), ...(status.error ? { error: `${status.error.code}: ${status.error.message}` } : {}) }
  } catch (error) {
    const failureCode = phase === 'submission' ? 'PREPROCESSING_START_FAILED' : phase === 'retrieval' ? 'PREPROCESSING_INVALID_OUTPUT' : 'PREPROCESSING_FAILED'
    return { ok: false, failureCode, error: error instanceof Error ? error.message : String(error), imageFailures: [] }
  } finally {
    if (jobId && !terminal) {
      // A lost connection or client timeout must not leave a GPU job running
      // without a Sandbox caller. Cancellation remains cooperative and is
      // best-effort if the service itself is unavailable.
      void fetcher(`${baseUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/cancel`, {
        method: 'POST',
        headers: auth,
        signal: AbortSignal.timeout(5000),
      }).catch(() => {})
    }
    clearTimeout(timeout)
    unregisterCancel?.()
  }
}
