import { app, ipcMain } from 'electron'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import { mkdir, readdir, stat, writeFile } from 'node:fs/promises'
import { createSubprocessRunner } from '../services/subprocessRunner'
import { logger } from '../logger'
import type { StageImageRecord } from '../../src/types/batch'
import type { GemstoneStartPayload, GemstoneStartResult, GemstoneValidatePayload } from '../../src/types/ipc'

type RunnerPayload = GemstoneStartPayload & { itemsFilePath?: string }

function runnerPath(): string {
  return join(app.getAppPath(), '..', '..', 'postProcessing', 'gemstone', 'runner.py')
}

function buildArgs(path: string, payload: RunnerPayload): string[] {
  const args = [path, '--input-dir', payload.inputDir, '--output-dir', payload.outputDir,
    '--workspace-dir', payload.workspaceDir ?? join(payload.outputDir, '.gemstone-workspace', payload.batchId ?? randomUUID())]
  if (payload.resumeFromStage) args.push('--resume-from-stage', payload.resumeFromStage)
  if (payload.itemsFilePath) args.push('--items-file', payload.itemsFilePath)
  else if (payload.metadataFilePath) args.push('--metadata-file', payload.metadataFilePath)
  return args
}

export const gemstoneRunner = createSubprocessRunner<RunnerPayload>({
  label: 'gemstone',
  stageType: 'editing',
  eventChannel: 'gemstone:event',
  doneChannel: 'gemstone:done',
  alreadyRunningError: 'A Gemstone Editing job is already running',
  noPythonError: 'No suitable Python interpreter found.',
  runnerLabel: 'Gemstone runner',
  getRunnerPath: runnerPath,
  buildArgs,
  buildStageConfig: payload => ({ product: 'gemstone', metadataPath: payload.metadataFilePath ?? null }),
  mapCompleteEvent: (event): Omit<StageImageRecord, 'name'> => {
    const compare = typeof event['compare'] === 'string' ? event['compare'] : undefined
    const frontImage = typeof event['frontImage'] === 'string' ? event['frontImage'] : undefined
    const initialTrim = typeof event['initial_trim'] === 'string' ? event['initial_trim'] : undefined
    const correctedImage = typeof event['correctedImage'] === 'string' ? event['correctedImage'] : undefined
    const reviewReason = typeof event['review_reason'] === 'string' ? event['review_reason'] : undefined
    const technicalMessage = typeof event['technical_message'] === 'string' ? event['technical_message'] : undefined
    return {
      status: 'completed',
      outputPath: compare ?? initialTrim ?? null,
      assets: {
        ...(compare ? { compare } : {}),
        ...(frontImage ? { frontImage } : {}),
        ...(initialTrim ? { initialTrim } : {}),
        ...(correctedImage ? { correctedImage } : {}),
      },
      ...(event['needs_fixing'] === true ? { needsFixing: true, reviewStage: 'tilt_correction', reviewReason } : {}),
      ...(technicalMessage ? { technicalMessage } : {}),
      ...(event['needs_fixing'] === true ? { errorCode: 'GEMSTONE_TILT_REVIEW', failedStage: 'tilt_correction' } : {}),
      error: reviewReason ?? null,
      durationMs: typeof event['duration_ms'] === 'number' ? event['duration_ms'] : null,
    }
  },
})

async function writeItemsSidecar(items: NonNullable<GemstoneStartPayload['items']>): Promise<string> {
  const dir = join(app.getPath('temp'), 'wpa-gemstone-items')
  await mkdir(dir, { recursive: true })
  const file = join(dir, `${randomUUID()}.json`)
  const rows: Record<string, object> = {}
  for (const item of items) rows[item.sku] = {
    ...(item.displaySku ? { displaySku: item.displaySku } : {}),
    widthMm: item.widthMm, heightMm: item.heightMm, shape: item.shape,
    ...(item.stockCode ? { stockCode: item.stockCode } : {}),
    ...(item.stockItemId ? { stockItemId: item.stockItemId } : {}),
  }
  await writeFile(file, JSON.stringify(rows), 'utf-8')
  return file
}

// Common Legacy/Sandbox entry point. Sandbox has already-normalized metadata
// and passes it as `items`; Legacy passes the source metadata sheet. Both
// reach the same subprocess and Python algorithm implementation.
export async function startGemstoneJob(payload: GemstoneStartPayload): Promise<GemstoneStartResult> {
  try {
    const itemsFilePath = payload.items ? await writeItemsSidecar(payload.items) : undefined
    if (!itemsFilePath && !payload.metadataFilePath) return { ok: false, error: 'Select a Gemstone metadata sheet with SKU, Width, Height, and Shape.' }
    if (payload.metadataFilePath) await stat(payload.metadataFilePath)
    return gemstoneRunner.start({ ...payload, itemsFilePath })
  } catch (err) {
    logger.error('gemstone:start — failed to prepare metadata', err)
    return { ok: false, error: err instanceof Error ? err.message : String(err) }
  }
}

export function registerGemstoneHandlers(): void {
  ipcMain.handle('gemstone:start', async (_event, payload: GemstoneStartPayload) => startGemstoneJob(payload))
  ipcMain.handle('gemstone:cancel', async (_event, payload: { jobId: string }) => gemstoneRunner.cancel(payload.jobId))
  ipcMain.handle('gemstone:validate-input', async (_event, payload: GemstoneValidatePayload) => {
    const errors: string[] = []
    let imageCount: number | undefined
    try {
      const info = await stat(payload.inputDir)
      if (!info.isDirectory()) errors.push('Input path is not a folder.')
      else {
        const files = await readdir(payload.inputDir)
        imageCount = files.filter(name => /\.(png|jpe?g|webp)$/i.test(name) && !name.startsWith('.')).length
        if (imageCount === 0) errors.push('Input folder contains no supported images.')
      }
    } catch {
      errors.push('Input folder does not exist or cannot be read.')
    }
    return { ok: errors.length === 0, errors, imageCount }
  })
}
