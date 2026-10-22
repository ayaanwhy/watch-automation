import { useState } from 'react'
import { useGemstoneJob } from '../../context/GemstoneJobContext'
import { PreprocessingProgress } from '../PreprocessingProgress'
import { ThumbnailGrid } from '../shared/ThumbnailGrid'
import { RingBraceletImagePreviewPanel } from '../ringBracelet/RingBraceletImagePreviewPanel'
import styles from '../shared/RunWorkspace.module.css'
import localStyles from './GemstoneRunWorkspace.module.css'

export function GemstoneRunWorkspace({ inputDir }: { inputDir: string }) {
  const job = useGemstoneJob()
  const [selected, setSelected] = useState<string | null>(null)
  const current = selected ?? job.progress.currentImage
  const image = job.images.find(item => item.name === current) ?? null
  const stageLabels: Record<string, string> = {
    initial_trim: 'Initial Trim', tilt_correction: 'Tilt Correction',
    post_correction_trim: 'Post-Correction Trim', compare_generation: 'Compare Generation',
    front_image_generation: 'Front Image Generation',
  }
  const stageOrder = Object.keys(stageLabels)
  const thumbnailImages = job.images.map(item => ({ ...item, frontFullImage: item.compare, detected: null, lowConfidence: false, needsFixing: item.needsFixing }))
  return (
    <div className={styles.workspace}>
      <div className={styles.previewArea}><RingBraceletImagePreviewPanel image={image ? { ...image, frontFullImage: image.compare, detected: null } : null} inputDir={inputDir} /></div>
      <div className={styles.sidebar}>
        <PreprocessingProgress progress={job.progress} cancelPhase={job.cancelPhase} startedAt={job.startedAt} onCancel={job.cancel} />
        {image && <ol className={localStyles.stageChain} aria-label="Gemstone Editing stages">
          {stageOrder.map(stage => {
            const status = image.stageStatuses[stage] ?? 'pending'
            const marker = status === 'done' ? '✓' : status === 'running' ? '→' : status === 'failed' ? '✕' : '○'
            return <li key={stage} data-status={status}><span aria-hidden="true">{marker}</span>{stageLabels[stage]}</li>
          })}
        </ol>}
        {image?.needsFixing && <p role="status">Needs Manual Review — {image.reviewReason}</p>}
        <div className={styles.gridArea}>
          <ThumbnailGrid images={thumbnailImages} inputDir={inputDir} selectedImage={current} onSelect={setSelected} />
        </div>
      </div>
    </div>
  )
}
