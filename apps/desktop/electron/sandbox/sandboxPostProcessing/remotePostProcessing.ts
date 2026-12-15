// Opt-in remote execution for Sandbox post-processing steps.
//
// Configuration follows the remote preprocessing pattern (sandboxPreprocessingPipeline.ts)
// with its own credential, so either API can rotate its token independently:
//   WPA_SANDBOX_POSTPROCESSING_BACKEND   'local' (default) | 'remote'
//   WPA_POSTPROCESSING_SERVICE_TOKEN     post-processing bearer token (required; the
//                                        preprocessing token is never used here)
//   WPA_POSTPROCESSING_SERVICE_URL       optional; defaults to WPA_PREPROCESSING_SERVICE_URL
//                                        because one service process hosts both APIs
// The post-processing switch is independent of WPA_SANDBOX_PREPROCESSING_BACKEND:
// either can be remote without the other. There is no remote-to-local fallback.
//
// Sandbox keeps the business rules: which files a step touches, the pairing
// and padding amounts for imageResizeNew, output naming, and step order (the
// runner still chains steps exactly as before). Only the pixel work goes to
// the service. Steps routed remotely, and why the others are not:
//   compressorNew  -> compress  (PNG, default effort; PNG is the only output)
//   imageResizeNew -> pad       (Sandbox plans which ;frontFullImage needs padding)
//   removeShadows   stays local: the API operation also rotates 90 deg and trims,
//                  which this Sandbox deliberately does not do (Phase 15.7).
//   resizeGems      stays local: Gemstone resizing runs inside shared Editing,
//                  not in post-processing.
//   (trim_necklace has no Sandbox pipeline: Necklace is unsupported.)
import { readdir } from 'node:fs/promises'
import { join } from 'node:path'
import sharp from 'sharp'
import { makeAutomationError, summarizeAutomationError } from '../../../src/sandbox/types/automationError'
import type { AutomationErrorCode } from '../../../src/sandbox/types/automationError'
import { runRemotePostProcessingJob } from '../remotePostProcessingClient'
import type { RemotePostProcessingImage, RemotePostProcessingOperation, RemotePostProcessingResult } from '../remotePostProcessingClient'
import type { SandboxPostProcessingAdapterResult, SandboxPostProcessingScriptContext } from './contracts'
import { copyDirFlat, outputInvalid, outputMissing } from './scriptSubprocess'

export type PostProcessingBackend =
  | { kind: 'local' }
  | { kind: 'remote'; baseUrl: string; token: string }
  | { kind: 'invalid'; reason: string }

// Images per remote job: the service accepts at most 200.
export const REMOTE_POSTPROCESSING_CHUNK_SIZE = 200

export function resolvePostProcessingBackend(env: NodeJS.ProcessEnv = process.env): PostProcessingBackend {
  const backend = env.WPA_SANDBOX_POSTPROCESSING_BACKEND ?? 'local'
  if (backend === 'local') return { kind: 'local' }
  if (backend !== 'remote') return { kind: 'invalid', reason: 'WPA_SANDBOX_POSTPROCESSING_BACKEND must be local or remote.' }
  const baseUrl = (env.WPA_POSTPROCESSING_SERVICE_URL?.trim() || env.WPA_PREPROCESSING_SERVICE_URL?.trim())
  const token = env.WPA_POSTPROCESSING_SERVICE_TOKEN?.trim()
  if (!baseUrl || !token) {
    return {
      kind: 'invalid',
      reason: 'Remote post-processing requires WPA_POSTPROCESSING_SERVICE_TOKEN and a service URL (WPA_POSTPROCESSING_SERVICE_URL, or WPA_PREPROCESSING_SERVICE_URL when both APIs share one service).',
    }
  }
  return { kind: 'remote', baseUrl, token }
}

function failure(scriptId: string, code: AutomationErrorCode, technicalMessage: string): SandboxPostProcessingAdapterResult {
  const error = makeAutomationError(code, { stageDetail: scriptId, technicalMessage })
  return { ok: false, error: summarizeAutomationError(error), failure: error }
}

export function invalidBackendFailure(scriptId: string, reason: string): SandboxPostProcessingAdapterResult {
  const error = makeAutomationError('CONFIGURATION_INVALID', { stageDetail: scriptId, detail: reason, technicalMessage: reason })
  return { ok: false, error: summarizeAutomationError(error), failure: error }
}

// Runs one operation over `images` in chunks of at most 200 and maps every
// transport, contract and per-image failure to a structured adapter result.
// Any image that does not complete fails the step, exactly like a local
// script that exits non-zero when one file fails.
async function runRemoteStep(
  scriptId: string,
  backend: { baseUrl: string; token: string },
  context: SandboxPostProcessingScriptContext,
  operation: RemotePostProcessingOperation,
  params: Record<string, unknown>,
  images: RemotePostProcessingImage[],
  destinationFor: (inputName: string) => string,
  run: typeof runRemotePostProcessingJob,
): Promise<SandboxPostProcessingAdapterResult | null> {
  for (let start = 0; start < images.length; start += REMOTE_POSTPROCESSING_CHUNK_SIZE) {
    const chunk = images.slice(start, start + REMOTE_POSTPROCESSING_CHUNK_SIZE)
    const result: RemotePostProcessingResult = await run({ baseUrl: backend.baseUrl, token: backend.token }, {
      operation,
      params,
      images: chunk,
      outputDir: context.outputDir,
      batchId: context.batchId,
      destinationFor: inputName => destinationFor(inputName),
      isCancelled: context.isCancelled,
    })
    if (result.cancelled) {
      return { ok: false, cancelled: true, error: `${scriptId} was cancelled.` }
    }
    if (!result.ok) {
      const code: AutomationErrorCode =
        result.phase === 'submission' ? 'POSTPROCESSING_REMOTE_START_FAILED'
        : result.phase === 'retrieval' ? 'POSTPROCESSING_OUTPUT_INVALID'
        : 'POSTPROCESSING_REMOTE_FAILED'
      return failure(scriptId, code, result.error ?? 'Remote post-processing failed.')
    }
    // compress and pad never skip, so `skipped` here would be unexpected and
    // fails the step like any other non-completed image.
    const bad = result.images.filter(image => image.status !== 'completed')
    if (bad.length) {
      const detail = bad.map(image => `${image.inputName}: ${image.status}${image.error ? ` (${image.error})` : ''}`).join('\n')
      return failure(scriptId, 'POSTPROCESSING_REMOTE_FAILED', `Remote job ${result.jobId ?? ''} did not complete every image:\n${detail}`)
    }
  }
  return null
}

const isPng = (name: string) => name.toLowerCase().endsWith('.png') && !name.startsWith('.')

// compressorNew, remotely: the same input selection as the local runner
// (every non-hidden .png in inputDir) and the same output names in outputDir.
export async function runRemoteCompressorNew(
  context: SandboxPostProcessingScriptContext,
  backend: { baseUrl: string; token: string },
  run: typeof runRemotePostProcessingJob = runRemotePostProcessingJob,
): Promise<SandboxPostProcessingAdapterResult> {
  const files = (await readdir(context.inputDir, { withFileTypes: true })).filter(entry => entry.isFile() && isPng(entry.name)).map(entry => entry.name).sort()
  if (!files.length) return outputMissing('compressorNew', 'No PNG images found in the input directory.')
  const images = files.map(name => ({ inputName: name, filePath: join(context.inputDir, name) }))
  const failed = await runRemoteStep('compressorNew', backend, context, 'compress', {}, images, name => join(context.outputDir, name), run)
  if (failed) return failed
  return { ok: true, outputDir: context.outputDir, artifact: { kind: 'images', dir: context.outputDir } }
}

// imageResizeNew's pairing/planning rule, unchanged from
// postProcessing/imageResizeNew/runner.py: for each SKU with both a
// ;frontImage (A) and a ;frontFullImage (B), only B is ever changed, and only
// when A is taller: B gets (heightA - heightB) transparent rows at the bottom.
export async function planImageResizePadding(dir: string): Promise<{ file: string; top: number; bottom: number }[]> {
  const pairs = new Map<string, { a?: string; b?: string }>()
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const name = entry.name
    if (!entry.isFile() || name.startsWith('.') || !name.includes(';')) continue
    const separator = name.indexOf(';')
    const sku = name.slice(0, separator)
    const tag = name.slice(separator + 1)
    const pair = pairs.get(sku) ?? {}
    if (tag.startsWith('frontImage')) pair.a = name
    else if (tag.startsWith('frontFullImage')) pair.b = name
    pairs.set(sku, pair)
  }
  const plan: { file: string; top: number; bottom: number }[] = []
  for (const { a, b } of pairs.values()) {
    if (!a || !b) continue
    const [heightA, heightB] = await Promise.all([a, b].map(async name => (await sharp(join(dir, name)).metadata()).height ?? 0))
    if (heightA > heightB) plan.push({ file: b, top: 0, bottom: heightA - heightB })
  }
  return plan.sort((x, y) => x.file.localeCompare(y.file))
}

export async function runRemoteImageResizeNew(
  context: SandboxPostProcessingScriptContext,
  backend: { baseUrl: string; token: string },
  run: typeof runRemotePostProcessingJob = runRemotePostProcessingJob,
): Promise<SandboxPostProcessingAdapterResult> {
  const copied = await copyDirFlat(context.inputDir, context.outputDir)
  if (copied === 0) return outputMissing('imageResizeNew', 'No input images were found to process.')
  const plan = await planImageResizePadding(context.outputDir)
  if (plan.length) {
    const images = plan.map(item => ({ inputName: item.file, filePath: join(context.outputDir, item.file), params: { top: item.top, bottom: item.bottom } }))
    // The padded result replaces the copied ;frontFullImage under its own name.
    const failed = await runRemoteStep('imageResizeNew', backend, context, 'pad', {}, images, name => join(context.outputDir, name), run)
    if (failed) return failed
    for (const item of plan) {
      const meta = await sharp(join(context.outputDir, item.file)).metadata().catch(() => null)
      if (!meta?.height) return outputInvalid('imageResizeNew', `${item.file} could not be read after padding.`)
    }
  }
  return { ok: true, outputDir: context.outputDir, artifact: { kind: 'images', dir: context.outputDir } }
}
