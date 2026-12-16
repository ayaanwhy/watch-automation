// Gemstone pipeline, end to end with REAL execution: Editing produces the
// trimmed/tilt-corrected pool, then independent compare and front-image
// branches; compressorNew follows, and Final Review maps ;compare to ;frontImage.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mkdtemp, rm, mkdir, writeFile, readdir, readFile, stat, symlink } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import sharp from 'sharp'
import * as XLSX from 'xlsx'

const execFileAsync = promisify(execFile)

let scratchDir: string
const REAL_APP_PATH = join(__dirname, '..', 'apps', 'desktop')

vi.mock('electron', () => ({
  app: { getPath: () => scratchDir, getAppPath: () => REAL_APP_PATH },
  ipcMain: { handle: () => {} },
  BrowserWindow: { getAllWindows: () => [] },
}))

// Opaque ellipse (bw x bh) centred on a larger TRANSPARENT canvas, so the
// forced Gemstone trim has real work to do and the trimmed size is known.
async function gemImage(path: string, bw: number, bh: number, pad = 40) {
  const w = bw + pad * 2, h = bh + pad * 2
  const buf = Buffer.alloc(w * h * 4)
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const d = Math.hypot((x - w / 2) / (bw / 2), (y - h / 2) / (bh / 2))
    const i = (y * w + x) * 4
    buf[i] = 90; buf[i + 1] = 30; buf[i + 2] = 200; buf[i + 3] = d <= 1 ? 255 : 0
  }
  await sharp(buf, { raw: { width: w, height: h, channels: 4 } }).png().toFile(path)
}

async function asymmetricGemImage(path: string, width: number, height: number) {
  const points = width > height
    ? `5,${height / 2} ${width * 0.28},4 ${width * 0.76},${height * 0.12} ${width - 4},${height * 0.42} ${width * 0.68},${height - 4} ${width * 0.16},${height * 0.86}`
    : `${width / 2},5 ${width - 4},${height * 0.28} ${width * 0.86},${height * 0.76} ${width * 0.58},${height - 4} 4,${height * 0.68} ${width * 0.14},${height * 0.16}`
  const marker = width > height
    ? `<circle cx="${width * 0.18}" cy="${height * 0.25}" r="5" fill="#ff0000"/>`
    : `<circle cx="${width * 0.72}" cy="${height * 0.18}" r="5" fill="#ff0000"/>`
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}"><polygon points="${points}" fill="#281bd0"/>${marker}</svg>`
  await sharp(Buffer.from(svg)).png().toFile(path)
}

async function waitTerminal(engine: any, id: string, extra: (s: any) => boolean = () => true) {
  const start = Date.now()
  while (Date.now() - start < 90000) {
    const s = await engine.getJobState(id)
    if (s && ['completed', 'partially_completed', 'failed', 'cancelled'].includes(s.status) && extra(s)) return s
    await new Promise(r => setTimeout(r, 50))
  }
  throw new Error('timed out')
}

describe('Gemstone pipeline', () => {
  beforeEach(async () => {
    scratchDir = await mkdtemp(join(tmpdir(), 'wpa-gemstone-'))
    await mkdir(join(scratchDir, 'fx'), { recursive: true })
    vi.resetModules()
  })
  afterEach(async () => {
    vi.restoreAllMocks()
    await rm(scratchDir, { recursive: true, force: true })
  })

  it('uses Stock Item ID as the image key for inventory workbooks without a SKU column', async () => {
    const inputDir = join(scratchDir, 'inventory-input')
    const outputDir = join(scratchDir, 'inventory-output')
    const workspaceDir = join(scratchDir, 'inventory-workspace')
    await mkdir(inputDir, { recursive: true })
    await gemImage(join(inputDir, 'STOCK-ITEM-42.png'), 80, 40)

    const workbook = XLSX.utils.book_new()
    const sheet = XLSX.utils.aoa_to_sheet([
      ['Stock Item ID', 'Stock Code', 'Gem Type', 'Size', 'Shape', 'Width', 'Height', 'Depth', 'Images'],
      ['STOCK-ITEM-42', 'CODE-42', 'Gemstone', '4x8', 'Round', 8, 4, 2, ''],
    ])
    XLSX.utils.book_append_sheet(workbook, sheet, 'Sheet1')
    const metadataPath = join(scratchDir, 'inventory.xlsx')
    await writeFile(metadataPath, XLSX.write(workbook, { type: 'buffer', bookType: 'xlsx' }) as Buffer)

    const { resolvePreprocessingPython } = await import('../apps/desktop/electron/services/pythonResolver')
    const python = await resolvePreprocessingPython()
    expect(python).toBeTruthy()
    const runner = join(REAL_APP_PATH, '..', '..', 'postProcessing', 'gemstone', 'runner.py')
    const { stdout } = await execFileAsync(python!, [
      runner,
      '--input-dir', inputDir,
      '--output-dir', outputDir,
      '--workspace-dir', workspaceDir,
      '--metadata-file', metadataPath,
    ], { cwd: REAL_APP_PATH, maxBuffer: 1024 * 1024 })
    const events = stdout.trim().split('\n').map(line => JSON.parse(line))

    expect(events.find(event => event.type === 'start').images).toEqual(['STOCK-ITEM-42.png'])
    expect(events.find(event => event.type === 'complete')).toMatchObject({
      image: 'STOCK-ITEM-42.png',
      status: 'completed',
      compare: join(outputDir, 'STOCK-ITEM-42;compare.png'),
      frontImage: join(outputDir, 'STOCK-ITEM-42;frontImage.png'),
    })
    expect(events.at(-1)).toMatchObject({ type: 'done', succeeded: 1, failed: 0, needs_fixing: 0 })
    const front = await sharp(join(outputDir, 'STOCK-ITEM-42;frontImage.png')).metadata()
    expect(front.width).toBe(2000)
    expect(front.height).toBeGreaterThan(1000) // landscape source is rotated upright before physical scaling
  }, 120000)

  it(
    'INPUT -> preprocessing -> five Gemstone Editing substages -> independent compare/frontImage branches -> Final Review selects frontImage and compare',
    async () => {
      const p = (n: string) => join(scratchDir, 'fx', n)
      await gemImage(p('ok.png'), 200, 100)      // landscape stone
      await gemImage(p('pear.png'), 200, 100)    // landscape image, Pear shape
      await gemImage(p('noshape.png'), 120, 120)
      await gemImage(p('baddim.png'), 120, 120)
      await gemImage(p('tiny.png'), 10, 10, 0)   // eligible, but below tiltCorrection's contour area threshold
      const batch = {
        id: 'gem-batch', name: 'Gems', productTypes: ['gemstone'], imageCount: 5,
        images: [
          { sku: 'G-OK', imagePath: p('ok.png'), productType: 'gemstone', widthMm: 8, heightMm: 4, shape: 'Round' },
          { sku: 'G-PEAR', imagePath: p('pear.png'), productType: 'gemstone', widthMm: 6, heightMm: 9, shape: 'Pear Brilliant', stockCode: 'G-PEAR' },
          { sku: 'G-NOSHAPE', imagePath: p('noshape.png'), productType: 'gemstone', widthMm: 5, heightMm: 5 },
          { sku: 'G-BADDIM', imagePath: p('baddim.png'), productType: 'gemstone', widthMm: -2, heightMm: 5, shape: 'Round' },
          { sku: 'G-TINY', imagePath: p('tiny.png'), productType: 'gemstone', widthMm: 5, heightMm: 7, shape: 'Pear', stockItemId: 'G-TINY' },
        ],
      } as any

      const { automationEngine } = await import('../apps/desktop/electron/sandbox/engine/automationEngine')
      const { createInitialUniversalConfig } = await import('../apps/desktop/src/sandbox/types/sandboxUniversalConfig')
      const config = createInitialUniversalConfig(batch)
      config.preprocessing.operation = 'none' // no upscale/bg-removal: preprocessing output is the (padded) source

      const submitted = await automationEngine.submitJob(batch, config)
      expect(submitted.ok).toBe(true)
      const run = await waitTerminal(automationEngine, submitted.runId!)

      expect(run.status).toBe('partially_completed')
      const items = Object.fromEntries(run.items.map((i: any) => [i.sku, i]))
      // Missing Shape / invalid dimensions: precise, actionable, non-retryable, and never guessed around.
      expect(items['G-NOSHAPE']).toMatchObject({ status: 'failed', failure: { code: 'MISSING_GEMSTONE_SHAPE', retryable: false, stage: 'input' } })
      expect(items['G-NOSHAPE'].failure.action).toMatch(/Shape/)
      expect(items['G-BADDIM']).toMatchObject({ status: 'failed', failure: { code: 'INVALID_GEMSTONE_DIMENSIONS', retryable: false } })
      expect(items['G-TINY']).toMatchObject({ status: 'failed', failure: { code: 'GEMSTONE_TILT_REVIEW', retryable: true, stage: 'editing' } })
      expect(items['G-TINY'].failure.stageDetail).toBe('tilt_correction')
      expect(items['G-TINY'].stages.map((s: any) => s.status)).toEqual(['done', 'failed', 'pending', 'pending', 'pending', 'pending'])
      for (const sku of ['G-OK', 'G-PEAR']) {
        expect(items[sku].status).toBe('completed')
        expect(items[sku].stages.map((s: any) => [s.label, s.status])).toEqual([
          ['Initial Trim', 'done'], ['Tilt Correction', 'done'], ['Post-Correction Trim', 'done'],
          ['Compare Generation', 'done'], ['Front Image Generation', 'done'], ['compressorNew', 'done'],
        ])
      }

      const pipeline = run.pipelines[0]
      expect(pipeline.status).toBe('completed')
      const finalDir = pipeline.postProcessingOutputDir as string
      expect(existsSync(finalDir)).toBe(true)
      // Only valid stones have artifacts; BOTH ;compare and ;frontImage exist for each.
      expect((await readdir(finalDir)).sort()).toEqual(['G-OK;compare.png', 'G-OK;frontImage.png', 'G-PEAR;compare.png', 'G-PEAR;frontImage.png'])

      const ws = join(scratchDir, 'sandbox-runs', run.id, 'workspace', 'gemstone')
      const editingOut = join(ws, 'editing-output')

      // Preprocessing produced the Editing input: the (padded, untrimmed) source canvas.
      const pre = await sharp(join(ws, 'preprocessed', 'G-OK.png')).metadata()
      expect(pre.width).toBe(280)
      expect(pre.height).toBe(180)
      // Editing consumed it and saved the TRIMMED image as ;compare (bounding box ≈ the stone).
      const compare = await sharp(join(editingOut, 'G-OK;compare.png')).metadata()
      expect(Math.abs(compare.width! - 200)).toBeLessThanOrEqual(3)
      expect(Math.abs(compare.height! - 100)).toBeLessThanOrEqual(3)
      // Editing owns both branches; the corrected pool is an independent source for both.
      expect((await readdir(editingOut)).filter(name => !name.startsWith('.')).sort()).toEqual([
        'G-OK;compare.png', 'G-OK;frontImage.png', 'G-PEAR;compare.png', 'G-PEAR;frontImage.png',
      ])
      const pool = join(editingOut, '.gemstone-workspace', 'corrected-pool', 'G-OK.png')
      expect(existsSync(pool)).toBe(true)
      const initial = join(editingOut, '.gemstone-workspace', 'initial-trim', 'G-OK.png')
      const correctedPixels = await sharp(pool).ensureAlpha().raw().toBuffer()
      const initialPixels = await sharp(initial).ensureAlpha().raw().toBuffer()
      expect(correctedPixels.equals(initialPixels)).toBe(true) // ineligible Round passed through before the mandatory second trim
      expect(existsSync(join(editingOut, 'G-TINY;compare.png'))).toBe(false)
      expect(existsSync(join(editingOut, 'G-TINY;frontImage.png'))).toBe(false)

      // ;frontImage is an independent, genuinely transformed file (2000px canvas @ 100px/mm).
      const front = await sharp(join(finalDir, 'G-OK;frontImage.png')).metadata()
      expect(front.width).toBe(2000)
      expect(front.width).not.toBe(compare.width)
      const pear = await sharp(join(finalDir, 'G-PEAR;frontImage.png')).metadata()
      expect(pear.width).toBe(2000)
      const pearPool = await sharp(join(editingOut, '.gemstone-workspace', 'corrected-pool', 'G-PEAR.png')).metadata()
      const pearContent = await sharp(join(finalDir, 'G-PEAR;frontImage.png')).ensureAlpha().raw().toBuffer({ resolveWithObject: true })
      let pearMinX = pearContent.info.width, pearMinY = pearContent.info.height, pearMaxX = -1, pearMaxY = -1
      for (let y = 0; y < pearContent.info.height; y++) for (let x = 0; x < pearContent.info.width; x++) {
        if (pearContent.data[(y * pearContent.info.width + x) * pearContent.info.channels + 3] > 0) {
          pearMinX = Math.min(pearMinX, x); pearMinY = Math.min(pearMinY, y)
          pearMaxX = Math.max(pearMaxX, x); pearMaxY = Math.max(pearMaxY, y)
        }
      }
      expect(pearMaxY - pearMinY).toBeGreaterThan(pearMaxX - pearMinX) // tilt correction may already have made the Pear portrait
      // The compare in the final dir is still the trimmed reference size, not the canvas.
      const finalCompare = await sharp(join(finalDir, 'G-OK;compare.png')).metadata()
      expect(finalCompare.width).toBe(compare.width)
      expect(finalCompare.height).toBe(compare.height)
      // The stone is centred horizontally on the transparent canvas.
      const { data, info } = await sharp(join(finalDir, 'G-OK;frontImage.png')).ensureAlpha().raw().toBuffer({ resolveWithObject: true })
      const midRow = Math.floor(info.height / 2)
      let first = -1, lastX = -1, minX = info.width, minY = info.height, maxX = -1, maxY = -1
      for (let y = 0; y < info.height; y++) for (let x = 0; x < info.width; x++) {
        if (data[(y * info.width + x) * 4 + 3] > 0) {
          minX = Math.min(minX, x); minY = Math.min(minY, y)
          maxX = Math.max(maxX, x); maxY = Math.max(maxY, y)
          if (y === midRow) { if (first < 0) first = x; lastX = x }
        }
      }
      expect(maxY - minY).toBeGreaterThan(maxX - minX) // verify gemstone content is vertical, not just the canvas
      expect(Math.abs(first + lastX - (info.width - 1))).toBeLessThanOrEqual(24)

      // Final Review: the FINAL artifact is ;frontImage; ;compare is the before/reference — never shown as the final output.
      const { sandboxApiClient } = await import('../apps/desktop/electron/sandbox/sandboxApiClient')
      vi.spyOn(sandboxApiClient, 'getTemporaryBatchDetail').mockResolvedValue(batch)
      const { getSandboxReviewItems, approveSandboxItems } = await import('../apps/desktop/electron/sandbox/sandboxReviewService')
      const { isItemReviewable } = await import('../apps/desktop/src/sandbox/lib/sandboxReviewData')
      const review = (await getSandboxReviewItems(run.id))!
      const reviewOk = review.find(r => r.sku === 'G-OK')!
      expect(reviewOk.outputPath).toBe(join(finalDir, 'G-OK;frontImage.png'))
      expect(reviewOk.compareOutputPath).toBe(join(finalDir, 'G-OK;compare.png'))
      expect(reviewOk.outputPath).not.toBe(reviewOk.compareOutputPath)
      expect(reviewOk.measurement).toMatchObject({ kind: 'gemstone', shape: 'Round', widthMm: 8, heightMm: 4 })
      expect(isItemReviewable(reviewOk)).toBe(true)
      for (const sku of ['G-NOSHAPE', 'G-BADDIM']) expect(isItemReviewable(review.find(r => r.sku === sku)!)).toBe(false)
      const refused = await approveSandboxItems(run.id, [{ productType: 'gemstone', sku: 'G-NOSHAPE' }])
      expect(refused.ok).toBe(false)
    },
    120000,
  )

  it('Retry Image resumes an eligible tilt failure at Tilt Correction, reuses Initial Trim, and clears the review failure on success', async () => {
    const source = join(scratchDir, 'fx', 'retry-tiny.png')
    await gemImage(source, 10, 10, 0)
    const batch = {
      id: 'gem-tilt-retry', name: 'Tilt retry', productTypes: ['gemstone'], imageCount: 1,
      images: [{ sku: 'G-TILT-RETRY', imagePath: source, productType: 'gemstone', widthMm: 6, heightMm: 8, shape: 'Pear', stockCode: 'G-TILT-RETRY' }],
    } as any
    const { automationEngine } = await import('../apps/desktop/electron/sandbox/engine/automationEngine')
    const { createInitialUniversalConfig } = await import('../apps/desktop/src/sandbox/types/sandboxUniversalConfig')
    const config = createInitialUniversalConfig(batch)
    config.preprocessing.operation = 'none'
    const submitted = await automationEngine.submitJob(batch, config)
    expect(submitted.ok).toBe(true)
    const failed = await waitTerminal(automationEngine, submitted.runId!)
    expect(failed.items[0]).toMatchObject({ status: 'failed', failure: { code: 'GEMSTONE_TILT_REVIEW', stageDetail: 'tilt_correction' } })
    const runDir = join(scratchDir, 'sandbox-runs', failed.id)
    const editingOut = join(runDir, 'workspace', 'gemstone', 'editing-output')
    expect(existsSync(join(editingOut, 'G-TILT-RETRY;compare.png'))).toBe(false)
    expect(existsSync(join(editingOut, 'G-TILT-RETRY;frontImage.png'))).toBe(false)

    // Represent a corrected initial-trim artifact. Retry must reuse this
    // successful upstream stage and rerun from the failed tilt stage.
    const initialTrim = join(editingOut, '.gemstone-workspace', 'initial-trim', 'G-TILT-RETRY.png')
    await gemImage(initialTrim, 120, 80, 0)
    const correctedInput = await readFile(initialTrim)
    expect((await automationEngine.retryImage(failed.id, 'gemstone', 'G-TILT-RETRY')).ok).toBe(true)
    const retried = await waitTerminal(automationEngine, failed.id, (state: any) => state.items[0].status === 'completed')
    expect(retried.items[0]).toMatchObject({ status: 'completed', attempt: 2, failure: null })
    expect(retried.items[0].history[0]).toMatchObject({ attempt: 1, restartedFrom: 'editing', failure: { code: 'GEMSTONE_TILT_REVIEW' } })
    expect((await readFile(initialTrim)).equals(correctedInput)).toBe(true)
    expect(retried.items[0].stages.filter((s: any) => s.phase === 'editing').map((s: any) => s.status)).toEqual(['done', 'done', 'done', 'done', 'done'])
    expect(existsSync(join(editingOut, 'G-TILT-RETRY;compare.png'))).toBe(true)
    expect(existsSync(join(editingOut, 'G-TILT-RETRY;frontImage.png'))).toBe(true)
  }, 120000)

  it('headless stage retries reuse successful Tilt/Compare work and both branches consume the same corrected pool', async () => {
    const { resolvePreprocessingPython } = await import('../apps/desktop/electron/services/pythonResolver')
    const python = await resolvePreprocessingPython()
    expect(python).toBeTruthy()
    const harness = join(scratchDir, 'gemstone_retry_harness.py')
    const runner = join(REAL_APP_PATH, '..', '..', 'postProcessing', 'gemstone', 'runner.py')
    const source = `
import importlib.util, json, shutil, sys
from pathlib import Path
from PIL import Image, ImageDraw
root = Path(${JSON.stringify(join(REAL_APP_PATH, '..', '..'))}).resolve()
sys.path.insert(0, str(root))
spec = importlib.util.spec_from_file_location('gemstone_pipeline', ${JSON.stringify(runner)})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
from postProcessing.rotateGems.runner import orientation_action, process_one as rotate_one
base = Path(__file__).parent / 'harness'
source = base / 'source.png'
source.parent.mkdir(parents=True, exist_ok=True)
im = Image.new('RGBA', (150, 100), (0, 0, 0, 0))
ImageDraw.Draw(im).ellipse((30, 20, 120, 80), fill=(40, 80, 160, 255))
im.save(source)
assert orientation_action(120, 60, 5, 9) == 'rotate_ccw'
assert orientation_action(120, 60, 9, 5) == 'none'
rotated = base / 'rotate.png'
assert rotate_one(source, rotated, 5, 9) == 'rotate_ccw'
assert Image.open(rotated).size == (100, 150)  # 90° CCW, no measurement scaling
counts = {'tilt': 0, 'compare': 0, 'front': 0, 'branches': []}
class Tilt:
  def process_image(self, inp, out):
    counts['tilt'] += 1
    shutil.copyfile(inp, out)
    return True
mod.load_tilt_algorithm = lambda: Tilt()
def compare(inp, out, width, height):
  counts['compare'] += 1
  counts['branches'].append(str(inp))
  shutil.copyfile(inp, out)
  if counts.get('fail_compare'): raise RuntimeError('forced compare failure')
def front(inp, out, width, height, shape):
  counts['front'] += 1
  counts['branches'].append(str(inp))
  if counts.get('fail_front'): raise RuntimeError('forced front failure')
  with Image.open(inp) as image: image.save(out, format='PNG')
mod.rotate_gems, mod.resize_gems = compare, front
row = {'widthMm': 8, 'heightMm': 5, 'shape': 'Pear', 'stockCode': 'G-1'}

# A front-image failure followed by Retry Image must reuse successful Tilt
# and Compare artifacts and rerun only the front-image branch.
out1, ws1 = base / 'front-output', base / 'front-workspace'
counts['fail_front'] = True
assert mod.process_item('G-1', source, row, out1, ws1) is False
pool1 = ws1 / 'corrected-pool' / 'G-1.png'
assert pool1.is_file() and (out1 / 'G-1;compare.png').is_file()
counts['fail_front'] = False
assert mod.process_item('G-1', source, row, out1, ws1, resume_from_stage='front_image_generation') is True
assert counts['tilt'] == 1 and counts['compare'] == 1 and counts['front'] == 2
assert counts['branches'][0] == counts['branches'][1] == str(pool1)

# A compare failure followed by Retry Image reuses Tilt but retries compare
# and then runs the independently sourced front-image branch.
out2, ws2 = base / 'compare-output', base / 'compare-workspace'
counts.update({'tilt': 0, 'compare': 0, 'front': 0, 'branches': [], 'fail_compare': True})
assert mod.process_item('G-1', source, row, out2, ws2) is False
counts['fail_compare'] = False
assert mod.process_item('G-1', source, row, out2, ws2, resume_from_stage='compare_generation') is True
pool2 = ws2 / 'corrected-pool' / 'G-1.png'
assert counts['tilt'] == 1 and counts['compare'] == 2 and counts['front'] == 1
assert counts['branches'][-2] == counts['branches'][-1] == str(pool2)
print(json.dumps({'front_retry': counts['front'], 'tilt_reuse': True, 'compare_reuse': True, 'canonical_sources': [str(pool1), str(pool2)]}))
`
    await writeFile(harness, source, 'utf-8')
    const result = await execFileAsync(python!, [harness], { cwd: REAL_APP_PATH, maxBuffer: 1024 * 1024 })
    const summary = JSON.parse(result.stdout.trim().split('\n').at(-1)!)
    expect(summary).toMatchObject({ tilt_reuse: true, compare_reuse: true })
    expect(summary.canonical_sources).toHaveLength(2)
  }, 120000)

  it('saves vertical front-image content for Pear, Trapezoid, Heart and ordinary shapes from either starting orientation', async () => {
    const { resolvePreprocessingPython } = await import('../apps/desktop/electron/services/pythonResolver')
    const python = await resolvePreprocessingPython()
    expect(python).toBeTruthy()
    const inputDir = join(scratchDir, 'orientation-input')
    const outputDir = join(scratchDir, 'orientation-output')
    const workspaceDir = join(scratchDir, 'orientation-workspace')
    await mkdir(inputDir, { recursive: true })
    const shapes = ['Pear', 'Trapezoid', 'Heart Brilliant', 'Round']
    const skus: string[] = []
    const items: Record<string, object> = {}
    for (const shape of shapes) {
      for (const [orientation, width, height] of [['landscape', 144, 72], ['portrait', 72, 144]] as const) {
        const sku = `${shape.replaceAll(' ', '-')}-${orientation}`
        skus.push(sku)
        items[sku] = { widthMm: 9, heightMm: 5, shape }
        await asymmetricGemImage(join(inputDir, `${sku}.png`), width, height)
      }
    }
    const itemsPath = join(scratchDir, 'orientation-items.json')
    await writeFile(itemsPath, JSON.stringify(items), 'utf-8')
    const runner = join(REAL_APP_PATH, '..', '..', 'postProcessing', 'gemstone', 'runner.py')
    const { stdout } = await execFileAsync(python!, [
      runner, '--input-dir', inputDir, '--output-dir', outputDir,
      '--workspace-dir', workspaceDir, '--items-file', itemsPath,
    ], { cwd: REAL_APP_PATH, maxBuffer: 1024 * 1024 })
    const events = stdout.trim().split('\n').map(line => JSON.parse(line))
    expect(events.at(-1)).toMatchObject({ type: 'done', succeeded: 8, failed: 0, needs_fixing: 0 })

    const bounds = async (path: string) => {
      const { data, info } = await sharp(path).ensureAlpha().raw().toBuffer({ resolveWithObject: true })
      let left = info.width, top = info.height, right = -1, bottom = -1
      for (let y = 0; y < info.height; y++) for (let x = 0; x < info.width; x++) {
        if (data[(y * info.width + x) * info.channels + 3] > 0) {
          left = Math.min(left, x); top = Math.min(top, y)
          right = Math.max(right, x); bottom = Math.max(bottom, y)
        }
      }
      return { width: right - left + 1, height: bottom - top + 1 }
    }

    for (const sku of skus) {
      // Initial/tilt/post-trim checkpoints preserve the starting aspect; the
      // tilt stage is ineligible without Stock Code/Stock Item ID metadata.
      const checkpoint = join(workspaceDir, 'corrected-pool', `${sku}.png`)
      const corrected = await sharp(checkpoint).metadata()
      const startsLandscape = sku.endsWith('landscape')
      expect(corrected.width! > corrected.height!).toBe(startsLandscape)

      // Compare remains Width/Height-driven (9 x 5 => landscape), independent
      // of the canonical pool and front-image's vertical silhouette rule.
      const compare = await sharp(join(outputDir, `${sku};compare.png`)).metadata()
      expect(compare.width).toBeGreaterThan(compare.height!)

      // Assert the actual nontransparent gemstone content, not the 2000px
      // canvas, is portrait for both source orientations and every shape.
      const content = await bounds(join(outputDir, `${sku};frontImage.png`))
      expect(content.height).toBeGreaterThan(content.width)
    }
  }, 120000)

  it(
    'a failure at compressorNew leaves both Editing branches intact, and retrying post-processing reuses them — preprocessing and Editing are not rerun',
    async () => {
      const p = (n: string) => join(scratchDir, 'fx', n)
      await gemImage(p('a.png'), 160, 100)
      const batch = {
        id: 'gem-retry', name: 'Gems', productTypes: ['gemstone'], imageCount: 1,
        images: [{ sku: 'G-A', imagePath: p('a.png'), productType: 'gemstone', widthMm: 8, heightMm: 5, shape: 'Round' }],
      } as any

      // A project root whose compressorNew exits non-zero; Gemstone Editing uses the shared real runner.
      const realRoot = join(REAL_APP_PATH, '..', '..')
      const fakeRoot = join(scratchDir, 'fake-root')
      await mkdir(join(fakeRoot, 'postProcessing', 'compressorNew'), { recursive: true })
      for (const d of await readdir(join(realRoot, 'postProcessing'))) {
        if (d !== 'compressorNew') await symlink(join(realRoot, 'postProcessing', d), join(fakeRoot, 'postProcessing', d))
      }
      await writeFile(join(fakeRoot, 'postProcessing', 'compressorNew', 'runner.py'), 'import sys\nsys.stderr.write("boom")\nsys.exit(3)\n')
      // The real PNG helper, so the run preflight's compressor check passes.
      await symlink(join(realRoot, 'preprocessing'), join(fakeRoot, 'preprocessing'))
      const { configureEngineRuntime } = await import('../apps/desktop/electron/sandbox/engine/runtime')
      configureEngineRuntime({ projectRoot: () => fakeRoot })

      const { automationEngine } = await import('../apps/desktop/electron/sandbox/engine/automationEngine')
      const { createInitialUniversalConfig } = await import('../apps/desktop/src/sandbox/types/sandboxUniversalConfig')
      const config = createInitialUniversalConfig(batch)
      config.preprocessing.operation = 'none'
      const submitted = await automationEngine.submitJob(batch, config)
      expect(submitted.ok).toBe(true)
      const failedRun = await waitTerminal(automationEngine, submitted.runId!)
      const failedItem = failedRun.items[0]
      expect(failedItem).toMatchObject({ status: 'failed', failure: { code: 'POSTPROCESSING_NONZERO_EXIT', stageDetail: 'compressorNew', retryable: true } })

      // Both Gemstone assets survived the failure in Editing's output.
      const runDir = join(scratchDir, 'sandbox-runs', failedRun.id)
      const editingCompare = join(runDir, 'workspace', 'gemstone', 'editing-output', 'G-A;compare.png')
      expect(existsSync(editingCompare)).toBe(true)
      const compareBefore = await readFile(editingCompare)
      const preprocessedMtime = (await stat(join(runDir, 'workspace', 'gemstone', 'preprocessed', 'G-A.png'))).mtimeMs

      // Fix the script (restore the real root) and retry that one image.
      configureEngineRuntime({ projectRoot: () => realRoot })
      const retry = await automationEngine.retryImage(failedRun.id, 'gemstone', 'G-A')
      expect(retry.ok).toBe(true)
      const done = await waitTerminal(automationEngine, failedRun.id, (s: any) => s.items[0].status === 'completed')
      expect(done.items[0]).toMatchObject({ status: 'completed', attempt: 2 })
      expect(done.items[0].history).toHaveLength(1)
      expect(done.items[0].history[0]).toMatchObject({ attempt: 1, restartedFrom: 'post_processing', failure: { code: 'POSTPROCESSING_NONZERO_EXIT' } })

      // Both artifacts now exist in final review; compare is the reference.
      const finalDir = done.pipelines[0].postProcessingOutputDir as string
      expect((await readdir(finalDir)).sort()).toEqual(['G-A;compare.png', 'G-A;frontImage.png'])
      expect((await readFile(editingCompare)).equals(compareBefore)).toBe(true)
      expect((await stat(join(runDir, 'workspace', 'gemstone', 'preprocessed', 'G-A.png'))).mtimeMs).toBe(preprocessedMtime)
      // The retry workspace holds only post-processing work — no preprocessing/editing directories were recreated.
      const retryDirs = await readdir(join(runDir, 'retry'))
      expect(retryDirs).toHaveLength(1)
      const retryWs = join(runDir, 'retry', retryDirs[0])
      const retryLayout = await readdir(retryWs, { recursive: true } as any)
      expect(retryLayout.some(f => String(f).includes('preprocessed'))).toBe(false)
      const front = await sharp(join(finalDir, 'G-A;frontImage.png')).metadata()
      expect(front.width).toBe(2000)
    },
    120000,
  )

  describe('resizeGems adapter — real subprocess, real output verification', () => {
    async function runAdapter(input: string, rows: Record<string, any>, root?: string) {
      const { resizeGemsAdapter } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/resizeGemsAdapter')
      const { normalizeSandboxProductItem } = await import('../apps/desktop/src/sandbox/lib/normalizeSandboxProductData')
      if (root) (await import('../apps/desktop/electron/sandbox/engine/runtime')).configureEngineRuntime({ projectRoot: () => root })
      const items = Object.entries(rows).map(([sku, r]) => normalizeSandboxProductItem({ sku, imagePath: '/x.png', productType: 'gemstone', ...r }))
      return resizeGemsAdapter.run({ runId: 'r', productType: 'gemstone', scriptId: 'resizeGems', inputDir: input, outputDir: join(scratchDir, 'out'), batchId: 'b', items })
    }

    it('front-image generation makes landscape content vertical and preserves Pear Height-based scaling', async () => {
      const dir = join(scratchDir, 'in')
      await mkdir(dir)
      await gemImage(join(dir, 'PEAR;compare.png'), 200, 100, 0)
      await gemImage(join(dir, 'CHECK;compare.png'), 200, 100, 0)   // landscape px
      await gemImage(join(dir, 'PLAIN;compare.png'), 200, 100, 0)   // landscape px, metadata says landscape
      const result = await runAdapter(dir, {
        PEAR: { widthMm: 6, heightMm: 9, shape: 'Pear' },
        CHECK: { widthMm: 6, heightMm: 9, shape: 'Round' },
        PLAIN: { widthMm: 9, heightMm: 6, shape: 'Round' },
      })
      expect(result.ok).toBe(true)
      const dims = async (n: string) => { const m = await sharp(join(scratchDir, 'out', `${n};frontImage.png`)).metadata(); return [m.width, m.height] }
      expect(await dims('PEAR')).toEqual([2000, 1800])   // rotated 100x200, width from Height 9mm
      expect(await dims('CHECK')).toEqual([2000, 1200])  // rotated 100x200, width 6mm -> scale 6
      expect(await dims('PLAIN')).toEqual([2000, 1800])  // rotated upright: 100x200 -> width 9mm=900 -> h 1800
      // The compare is copied through byte-for-byte; the input is never modified.
      for (const n of ['PEAR', 'CHECK', 'PLAIN']) {
        expect((await readFile(join(scratchDir, 'out', `${n};compare.png`))).equals(await readFile(join(dir, `${n};compare.png`)))).toBe(true)
      }
    })

    it('never trusts the exit code alone: a script that claims success but wrote nothing is POSTPROCESSING_OUTPUT_MISSING, a non-image frontImage is OUTPUT_INVALID', async () => {
      const fakeRoot = join(scratchDir, 'fake-root')
      await mkdir(join(fakeRoot, 'postProcessing', 'resizeGems'), { recursive: true })
      const script = join(fakeRoot, 'postProcessing', 'resizeGems', 'runner.py')
      const claim = `import json;print('RESULT_JSON:'+json.dumps({'ok':True,'processed':[{'sku':'G1'}]}))`
      await writeFile(script, claim)
      const input = join(scratchDir, 'in2'); await mkdir(input)
      await gemImage(join(input, 'G1;compare.png'), 60, 60, 0)
      const missing = await runAdapter(input, { G1: { widthMm: 5, heightMm: 5, shape: 'Round' } }, fakeRoot)
      expect(missing).toMatchObject({ ok: false, failure: { code: 'POSTPROCESSING_OUTPUT_MISSING', stageDetail: 'resizeGems', retryable: true } })

      await writeFile(script, `import json,os,sys,shutil\nout=sys.argv[sys.argv.index('--output-dir')+1]\nos.makedirs(out,exist_ok=True)\nshutil.copyfile(os.path.join(sys.argv[sys.argv.index('--input-dir')+1],'G1;compare.png'),os.path.join(out,'G1;compare.png'));open(os.path.join(out,'G1;frontImage.png'),'w').write('not an image')\nprint('RESULT_JSON:'+json.dumps({'ok':True,'processed':[{'sku':'G1'}]}))`)
      const invalid = await runAdapter(input, { G1: { widthMm: 5, heightMm: 5, shape: 'Round' } }, fakeRoot)
      expect(invalid).toMatchObject({ ok: false, failure: { code: 'POSTPROCESSING_OUTPUT_INVALID' } })
    })

    it('with no item carrying width, height AND Shape, resizeGems reports the capability as unavailable rather than running', async () => {
      const dir = join(scratchDir, 'in3'); await mkdir(dir)
      const result = await runAdapter(dir, { G1: { widthMm: 5, heightMm: 5 } })
      expect(result).toMatchObject({ ok: false, unavailable: true, failure: { code: 'POSTPROCESSING_CAPABILITY_UNAVAILABLE' } })
    })

    it('a script that processes nothing (no matching image) fails as a non-zero exit, not a silent success', async () => {
      const dir = join(scratchDir, 'in4'); await mkdir(dir)
      await gemImage(join(dir, 'OTHER.png'), 60, 60, 0) // not a ;compare — must be ignored
      const result = await runAdapter(dir, { G1: { widthMm: 5, heightMm: 5, shape: 'Round' } })
      expect(result).toMatchObject({ ok: false, failure: { code: 'POSTPROCESSING_NONZERO_EXIT' } })
    })
  })
})
