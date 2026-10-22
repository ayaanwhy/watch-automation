import { useGemstoneJob } from '../../context/GemstoneJobContext'
import { useJobBatchSync } from './useJobBatchSync'
import type { BatchDetailRecord } from '../../types/batch'

export function GemstoneBatchSync({ onBatchUpdated }: { onBatchUpdated: (detail: BatchDetailRecord | null) => void }) {
  const job = useGemstoneJob()
  useJobBatchSync(job.phase, job.activeBatchId, onBatchUpdated)
  return null
}
