import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

vi.mock('../apps/desktop/src/components/shell/NowRunningTile', () => ({
  NowRunningTile: () => null,
}))

import { Sidebar } from '../apps/desktop/src/components/shell/Sidebar'

describe('Legacy Editing sidebar products', () => {
  it('exposes Gemstones as an enabled Editing destination and selects it for the Gemstone workflow', () => {
    const html = renderToStaticMarkup(createElement(Sidebar, {
      view: 'editing',
      editingProduct: 'gemstone',
      onNavigate: () => {},
      preprocessBatch: null,
      editingBatch: null,
      onOpenBatch: () => {},
    }))

    expect(html).toMatch(/<button[^>]*aria-current="page"[^>]*title="Gemstones"[^>]*>/)
    expect(html).toContain('>Gemstones</span>')
    expect(html).not.toMatch(/<button[^>]*disabled=""[^>]*title="Gemstones"/)
  })
})
