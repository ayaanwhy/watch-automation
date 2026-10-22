import { createJobContext } from './createJobContext'
import type { BaseImageState, CancelPhase, ProgressState } from './useSubprocessJob'
import type { GemstoneDonePayload, GemstoneStartPayload } from '../types/ipc'

export interface GemstoneImageState extends BaseImageState {
  compare: string | null
  frontImage: string | null
  needsFixing: boolean
  reviewReason: string | null
  reviewStage: string | null
  stage: string | null
  stageStatuses: Record<string, 'running' | 'done' | 'failed'>
}
interface GemstoneJobValue {
  phase: 'idle' | 'running' | 'done'
  progress: ProgressState
  images: GemstoneImageState[]
  startError: string | null
  fatalError: string | null
  cancelPhase: CancelPhase
  donePayload: GemstoneDonePayload | null
  startedAt: number | null
  activeBatchId: string | null
  start(payload: GemstoneStartPayload): Promise<void>
  cancel(): Promise<void>
  reset(): void
}

const gemstoneJob = createJobContext<GemstoneImageState, GemstoneStartPayload, GemstoneDonePayload, GemstoneJobValue>({
  hookErrorMessage: 'useGemstoneJob must be used within GemstoneJobProvider',
  eventChannel: 'gemstone:event',
  doneChannel: 'gemstone:done',
  jobConfig: {
    startInvoke: payload => window.api.invoke('gemstone:start', payload),
    cancelInvoke: jobId => window.api.invoke('gemstone:cancel', { jobId }),
    buildImage: name => ({ name, status: 'pending', error: null, durationMs: null, compare: null, frontImage: null, needsFixing: false, reviewReason: null, reviewStage: null, stage: null, stageStatuses: {} }),
    applyEvent: (event, { setImages }) => {
      const imageName = typeof event['image'] === 'string' ? event['image'] : null
      if (!imageName) return
      if (event['type'] === 'progress') {
        const stage = String(event['stage'] ?? '')
        const status = event['status'] === 'done' ? 'done' : 'running'
        setImages(prev => prev.map(image => image.name === imageName ? {
          ...image, status: 'processing', stage, stageStatuses: { ...image.stageStatuses, [stage]: status },
        } : image))
      } else if (event['type'] === 'complete') {
        const needsFixing = event['needs_fixing'] === true
        setImages(prev => prev.map(image => image.name === imageName ? {
          ...image,
          status: 'completed',
          compare: (event['compare'] as string) ?? (event['initial_trim'] as string) ?? null,
          frontImage: (event['frontImage'] as string) ?? null,
          needsFixing,
          reviewReason: (event['review_reason'] as string) ?? null,
          reviewStage: (event['review_stage'] as string) ?? null,
          error: needsFixing ? String(event['review_reason'] ?? 'Needs Manual Review') : null,
          durationMs: (event['duration_ms'] as number) ?? null,
          stage: needsFixing ? 'tilt_correction' : null,
          stageStatuses: needsFixing
            ? { ...image.stageStatuses, tilt_correction: 'failed' }
            : image.stageStatuses,
        } : image))
      } else if (event['type'] === 'error') {
        setImages(prev => prev.map(image => image.name === imageName ? {
          ...image,
          status: 'failed',
          error: String(event['error'] ?? 'Gemstone Editing failed.'),
          stage: String(event['stage'] ?? 'editing'),
          stageStatuses: { ...image.stageStatuses, [String(event['stage'] ?? 'editing')]: 'failed' },
        } : image))
      }
    },
  },
  buildValue: job => ({ ...job, start: async payload => { await job.start(payload) } }),
})

export const useGemstoneJob = gemstoneJob.useJob
export const GemstoneJobProvider = gemstoneJob.Provider
