import { describe, expect, it } from 'vitest'
import { calculateThumbnailGridLayout } from '../apps/desktop/src/components/shared/ThumbnailGrid'

describe('ThumbnailGrid responsive layout', () => {
  it('shows multiple consistently sized cells in a normal desktop results panel', () => {
    const layout = calculateThumbnailGridLayout(344)

    expect(layout.columns).toBe(3)
    expect(layout.cellSize).toBeGreaterThanOrEqual(108)
    expect(layout.cellSize).toBeLessThanOrEqual(144)
    expect(layout.rowHeight).toBe(layout.cellSize + layout.gap)
  })

  it('adds columns as more horizontal space is available', () => {
    const narrow = calculateThumbnailGridLayout(224)
    const wide = calculateThumbnailGridLayout(500)

    expect(narrow.columns).toBe(2)
    expect(wide.columns).toBeGreaterThan(narrow.columns)
    expect(wide.columns).toBe(4)
    expect(wide.cellSize).toBeGreaterThanOrEqual(108)
    expect(wide.cellSize).toBeLessThanOrEqual(144)
  })
})
