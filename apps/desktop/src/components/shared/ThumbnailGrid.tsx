import { useEffect, useRef, useState, type UIEvent } from 'react'
import { Images } from 'lucide-react'
import { ThumbnailCell, type ThumbnailStatus } from './ThumbnailCell'
import { EmptyState } from '../ui/EmptyState'
import { useThumbnailCache } from '../../hooks/useThumbnailCache'
import { joinPath, toFileUrl } from '../../lib/paths'
import styles from './ThumbnailGrid.module.css'

// The minimal shape this component actually needs — name and status are the
// only fields ever read (src is computed here from inputDir + name). Any
// job's image-state type structurally satisfies this without importing it,
// so the same grid serves Preprocessing's and Ring & Bracelet's contexts.
export interface ThumbnailGridImage {
  name: string
  status: ThumbnailStatus
  // Surfaces an already-existing per-image review flag (Phase 10F) — e.g.
  // Ring & Bracelet's shank-mask detected===false — as a generic grid badge.
  // Not a new signal: callers derive this from whatever confidence/review
  // state their own stage already tracks; stages with no such concept (Watch,
  // Preprocessing) simply never set it.
  lowConfidence?: boolean
  // Manual QA review flag (Phase 11.5E) — a human-set decision, distinct
  // from lowConfidence's algorithm-derived one; the two can both apply to
  // the same image and render as separate badges.
  needsFixing?: boolean
}

// Fullscreen review (Phase 10F) prev/next navigation — every ThumbnailGrid
// caller already owns both the ordered image array and the current
// selection (that's exactly what's passed in as props here), so computing
// "the next/previous name" from that same state is all a fullscreen viewer
// needs; no separate index state was introduced anywhere for this.
export function findAdjacentImage(
  images: { name: string }[],
  currentName: string | null,
  direction: 1 | -1
): string | null {
  if (images.length === 0) return null
  const index = currentName ? images.findIndex(img => img.name === currentName) : -1
  if (index === -1) return images[0].name
  const nextIndex = index + direction
  if (nextIndex < 0 || nextIndex >= images.length) return null
  return images[nextIndex].name
}

interface ThumbnailGridProps {
  images: ThumbnailGridImage[]
  // Every existing caller passes a shared directory all `images[].name`
  // live in. Optional (default '') since Phase 15.6's Sandbox Final Review
  // instead supplies getSourcePath below (its review items span several
  // different directories, one per product).
  inputDir?: string
  // Overrides the default joinPath(inputDir, name) source-path computation
  // — omitted by every existing caller (unchanged behavior).
  getSourcePath?: (image: ThumbnailGridImage) => string
  selectedImage: string | null
  onSelect: (name: string) => void
  // Multi-select (Phase 15.6) — both omitted by every existing caller,
  // which renders no checkboxes and behaves exactly as before.
  checkedNames?: Set<string>
  onToggleCheck?: (name: string) => void
}

const MIN_CELL_SIZE = 108
const MAX_CELL_SIZE = 144
const GAP = 8
const BUFFER_ROWS = 3

export function calculateThumbnailGridLayout(containerWidth: number) {
  const width = Number.isFinite(containerWidth) && containerWidth > 0 ? containerWidth : MIN_CELL_SIZE
  const columns = Math.max(1, Math.floor((width + GAP) / (MIN_CELL_SIZE + GAP)))
  const cellSize = Math.min(MAX_CELL_SIZE, Math.max(MIN_CELL_SIZE, (width - GAP * (columns - 1)) / columns))
  return { columns, cellSize, rowHeight: cellSize + GAP, gap: GAP }
}

// Hand-rolled row-windowed virtualization — no thumbnail generation/caching
// (explicit Phase 9 decision: file:// + virtualization + lazy loading first,
// a thumbnailer only if profiling later shows it's needed). Renders every
// image's raw source file directly; only the visible row range (plus a
// buffer) is ever mounted, so a 500–3000 image batch never taxes the DOM.
// Column count and row placement are recomputed from the container's actual
// size via ResizeObserver, mirroring the pattern already established by
// AnnotationCanvas for responsive layout.
export function ThumbnailGrid({
  images,
  inputDir = '',
  getSourcePath,
  selectedImage,
  onSelect,
  checkedNames,
  onToggleCheck,
}: ThumbnailGridProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const [containerWidth, setContainerWidth] = useState(0)
  const [containerHeight, setContainerHeight] = useState(0)
  const [scrollTop, setScrollTop] = useState(0)
  const getThumbSrc = useThumbnailCache()

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const obs = new ResizeObserver(entries => {
      const rect = entries[0]?.contentRect
      if (!rect) return
      setContainerWidth(rect.width)
      setContainerHeight(rect.height)
    })
    obs.observe(el)
    return () => obs.disconnect()
  }, [])

  const rafRef = useRef<number | null>(null)
  function handleScroll(e: UIEvent<HTMLDivElement>) {
    const top = e.currentTarget.scrollTop
    if (rafRef.current !== null) return
    rafRef.current = requestAnimationFrame(() => {
      rafRef.current = null
      setScrollTop(top)
    })
  }

  const { columns, cellSize, rowHeight } = calculateThumbnailGridLayout(containerWidth)
  const totalRows = Math.ceil(images.length / columns)
  const totalHeight = totalRows * rowHeight

  const firstVisibleRow = Math.max(0, Math.floor(scrollTop / rowHeight) - BUFFER_ROWS)
  const lastVisibleRow = Math.min(
    totalRows,
    Math.ceil((scrollTop + containerHeight) / rowHeight) + BUFFER_ROWS
  )
  const startIndex = firstVisibleRow * columns
  const endIndex = Math.min(images.length, lastVisibleRow * columns)
  const visible = images.slice(startIndex, endIndex)

  if (images.length === 0) {
    return (
      <div className={styles.empty}>
        <EmptyState icon={Images} message="No images here yet." />
      </div>
    )
  }

  return (
    <div ref={containerRef} className={styles.grid} onScroll={handleScroll}>
      <div className={styles.spacer} style={{ height: totalHeight }}>
        {visible.map((img, i) => {
          const index = startIndex + i
          const row = Math.floor(index / columns)
          const col = index % columns
          const sourcePath = getSourcePath ? getSourcePath(img) : joinPath(inputDir, img.name)
          return (
            <ThumbnailCell
              key={img.name}
              name={img.name}
              status={img.status}
              lowConfidence={img.lowConfidence}
              needsFixing={img.needsFixing}
              src={getThumbSrc(sourcePath, toFileUrl(sourcePath))}
              selected={img.name === selectedImage}
              onClick={() => onSelect(img.name)}
              checked={checkedNames?.has(img.name)}
              onToggleCheck={onToggleCheck ? () => onToggleCheck(img.name) : undefined}
              style={{
                top: row * rowHeight,
                left: col * (cellSize + GAP),
                width: cellSize,
                height: cellSize,
              }}
            />
          )
        })}
      </div>
    </div>
  )
}
