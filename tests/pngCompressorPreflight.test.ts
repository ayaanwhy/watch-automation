// Run preflight for the local compressorNew: the app's Node runtime must load
// sharp with the bundled BSD libimagequant 2.4.1, checked before a run
// starts (POSTPROCESSING_DEPENDENCY_MISSING), cached for the session on
// success, and never asked of runs or workflows that do not compress locally.
//
// Real probes: the real PNG helper under this process's Node (success), the
// real helper copied outside the repository so sharp cannot resolve (missing
// sharp), and small fake "node" executables for a wrong libimagequant and
// for counting probes.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { chmod, copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const REPO = join(__dirname, '..')
const REAL_APP_PATH = join(REPO, 'apps', 'desktop')
let scratchDir = tmpdir()
let appPath = REAL_APP_PATH

vi.mock('electron', () => ({ app: { getPath: () => scratchDir, getAppPath: () => appPath } }))

const ENV_KEYS = ['WPA_POSTPROCESSING_NODE', 'WPA_SANDBOX_POSTPROCESSING_BACKEND', 'WPA_POSTPROCESSING_SERVICE_URL', 'WPA_PREPROCESSING_SERVICE_URL', 'WPA_POSTPROCESSING_SERVICE_TOKEN'] as const
let savedEnv: Record<string, string | undefined> = {}

const batch = (productTypes: string[]) => ({
  id: 'b1', name: 'B', productTypes, imageCount: 1,
  images: productTypes.map((productType, i) => ({ sku: `S-${i}`, imagePath: join(REPO, 'sampledata', 'missing.png'), productType })),
})

// A stand-in for `node`: prints a version report for any arguments and logs
// each invocation to `log`.
async function fakeNode(name: string, report: object, log: string): Promise<string> {
  const path = join(scratchDir, name)
  await writeFile(path, `#!/bin/sh\necho probe >> '${log}'\necho '${JSON.stringify(report)}'\n`)
  await chmod(path, 0o755)
  return path
}

const probes = async (log: string) => (await readFile(log, 'utf-8').catch(() => '')).split('\n').filter(Boolean).length

async function preflight(productTypes: string[]) {
  const { runSandboxRunPreflight } = await import('../apps/desktop/electron/sandbox/sandboxPreflight')
  const { createInitialUniversalConfig } = await import('../apps/desktop/src/sandbox/types/sandboxUniversalConfig')
  const b = batch(productTypes)
  return runSandboxRunPreflight(b as any, createInitialUniversalConfig(b as any))
}

describe('compressorNew runtime preflight', () => {
  beforeEach(async () => {
    scratchDir = await mkdtemp(join(tmpdir(), 'wpa-png-preflight-'))
    appPath = REAL_APP_PATH
    savedEnv = Object.fromEntries(ENV_KEYS.map(k => [k, process.env[k]]))
    for (const k of ENV_KEYS) delete process.env[k]
    vi.resetModules()
  })

  afterEach(async () => {
    for (const k of ENV_KEYS) {
      if (savedEnv[k] === undefined) delete process.env[k]
      else process.env[k] = savedEnv[k]
    }
    await rm(scratchDir, { recursive: true, force: true })
  })

  it('succeeds with the app runtime: sharp loads and reports the bundled libimagequant 2.4.1', async () => {
    const { checkPngCompressorRuntime } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/pngCompressorRuntime')
    // No WPA_POSTPROCESSING_NODE: the app's own executable, run as Node — what the adapter passes the runner.
    const runtime = await checkPngCompressorRuntime(process.env, process.execPath)
    expect(runtime).toMatchObject({ ok: true, node: process.execPath, libimagequant: '2.4.1' })

    const report = await preflight(['ring'])
    const check = report.checks.find(c => c.id === 'compressorRuntime')!
    expect(check).toMatchObject({ status: 'ok' })
    expect(check.detail).toContain('libimagequant 2.4.1')
    expect(check.failureDetail).toBeUndefined()
  })

  it('missing sharp: fails preflight, and createJob refuses with POSTPROCESSING_DEPENDENCY_MISSING naming sharp and 2.4.1 — no job is created', async () => {
    // The real helper in a project root with no node_modules above it.
    const root = join(scratchDir, 'repo')
    await mkdir(join(root, 'preprocessing', 'service', 'png_compress'), { recursive: true })
    await mkdir(join(root, 'apps', 'desktop'), { recursive: true })
    await copyFile(join(REPO, 'preprocessing', 'service', 'png_compress', 'compress-png.mjs'), join(root, 'preprocessing', 'service', 'png_compress', 'compress-png.mjs'))
    appPath = join(root, 'apps', 'desktop')

    const report = await preflight(['ring'])
    const check = report.checks.find(c => c.id === 'compressorRuntime')!
    expect(check.status).toBe('fail')
    expect(check.failureDetail).toBe('sharp with bundled libimagequant 2.4.1')
    expect(check.detail).toContain('sharp could not be loaded')
    expect(report.overall).toBe('fail')

    const { automationEngine } = await import('../apps/desktop/electron/sandbox/engine/automationEngine')
    const { createInitialUniversalConfig } = await import('../apps/desktop/src/sandbox/types/sandboxUniversalConfig')
    const b = batch(['ring'])
    const created = await automationEngine.createJob(b as any, createInitialUniversalConfig(b as any))
    expect(created.ok).toBe(false)
    expect(created.failure).toMatchObject({ code: 'POSTPROCESSING_DEPENDENCY_MISSING', stageDetail: 'compressorNew', retryable: true })
    expect(created.failure!.message).toBe('compressorNew could not run: a required package is missing (sharp with bundled libimagequant 2.4.1).')
    expect(created.failure!.technicalMessage).toContain('sharp could not be loaded')
    expect(await automationEngine.listJobs()).toEqual([])
  }, 30_000)

  it('wrong libimagequant: fails naming the expected 2.4.1 and the version found', async () => {
    const log = join(scratchDir, 'probes.log')
    process.env.WPA_POSTPROCESSING_NODE = await fakeNode('node-gpl', { sharp: '0.34.0', libvips: '8.16.0', libimagequant: '2.15.1' }, log)
    const report = await preflight(['watch'])
    const check = report.checks.find(c => c.id === 'compressorRuntime')!
    expect(check.status).toBe('fail')
    expect(check.failureDetail).toBe('libimagequant 2.4.1 bundled with sharp (found 2.15.1)')
    expect(check.detail).toContain('only the BSD-2-Clause build 2.4.1 is allowed')

    const { automationEngine } = await import('../apps/desktop/electron/sandbox/engine/automationEngine')
    const { createInitialUniversalConfig } = await import('../apps/desktop/src/sandbox/types/sandboxUniversalConfig')
    const b = batch(['ring'])
    const created = await automationEngine.createJob(b as any, createInitialUniversalConfig(b as any))
    expect(created.failure).toMatchObject({ code: 'POSTPROCESSING_DEPENDENCY_MISSING', stageDetail: 'compressorNew' })
    expect(created.failure!.message).toBe('compressorNew could not run: a required package is missing (libimagequant 2.4.1 bundled with sharp (found 2.15.1)).')
  })

  it('no Node runtime at WPA_POSTPROCESSING_NODE: fails as a missing dependency, still naming sharp and 2.4.1', async () => {
    process.env.WPA_POSTPROCESSING_NODE = join(scratchDir, 'no-such-node')
    const { checkPngCompressorRuntime } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/pngCompressorRuntime')
    expect(await checkPngCompressorRuntime()).toMatchObject({
      ok: false,
      dependency: 'Node.js runtime to load sharp with bundled libimagequant 2.4.1',
      reason: expect.stringContaining('no-such-node'),
    })
  })

  it('caches a successful probe for the session (concurrent and repeated preflights probe once); a failure is re-checked', async () => {
    const goodLog = join(scratchDir, 'good.log')
    process.env.WPA_POSTPROCESSING_NODE = await fakeNode('node-good', { sharp: '0.33.5', libvips: '8.15.3', libimagequant: '2.4.1' }, goodLog)
    const { checkPngCompressorRuntime } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/pngCompressorRuntime')
    const results = await Promise.all([checkPngCompressorRuntime(), checkPngCompressorRuntime()])
    expect(results.every(r => r.ok)).toBe(true)
    await preflight(['ring', 'bracelet', 'earring'])
    await preflight(['watch'])
    expect(await probes(goodLog)).toBe(1)

    const badLog = join(scratchDir, 'bad.log')
    process.env.WPA_POSTPROCESSING_NODE = await fakeNode('node-bad', { sharp: '0.33.5', libvips: '8.15.3', libimagequant: null }, badLog)
    expect((await checkPngCompressorRuntime()).ok).toBe(false)
    expect((await checkPngCompressorRuntime()).ok).toBe(false)
    expect(await probes(badLog)).toBe(2)
  })

  it('does not affect runs or workflows that do not compress locally', async () => {
    const log = join(scratchDir, 'probes.log')
    process.env.WPA_POSTPROCESSING_NODE = await fakeNode('node-gpl', { sharp: '0.34.0', libvips: '8.16.0', libimagequant: '2.15.1' }, log)

    // Necklace has no available pipeline: nothing post-processes.
    expect((await preflight(['necklace'])).checks.map(c => c.id)).not.toContain('compressorRuntime')
    // Remote post-processing: compression runs on the service.
    process.env.WPA_SANDBOX_POSTPROCESSING_BACKEND = 'remote'
    process.env.WPA_POSTPROCESSING_SERVICE_URL = 'https://postprocessing.example.test'
    process.env.WPA_POSTPROCESSING_SERVICE_TOKEN = 'token'
    const remote = await preflight(['ring'])
    expect(remote.checks.map(c => c.id)).not.toContain('compressorRuntime')
    expect(remote.checks.find(c => c.id === 'remotePostProcessingConfig')?.status).toBe('ok')
    delete process.env.WPA_SANDBOX_POSTPROCESSING_BACKEND
    // The app-level Sandbox health report does not include it.
    const { runSandboxPreflight } = await import('../apps/desktop/electron/sandbox/sandboxPreflight')
    expect((await runSandboxPreflight()).checks.map(c => c.id)).not.toContain('compressorRuntime')
    expect(await probes(log)).toBe(0)

    // Preprocessing itself never consults it (only the run preflight and its
    // own module reference the probe).
    const { execFileSync } = await import('node:child_process')
    const users = execFileSync('grep', ['-rl', 'checkPngCompressorRuntime', join(REPO, 'apps', 'desktop', 'electron'), join(REPO, 'apps', 'desktop', 'src')], { encoding: 'utf-8' })
      .trim().split('\n').map(p => p.slice(REPO.length + 1)).sort()
    expect(users).toEqual([
      'apps/desktop/electron/sandbox/sandboxPostProcessing/pngCompressorRuntime.ts',
      'apps/desktop/electron/sandbox/sandboxPreflight.ts',
    ])
  })

  it('expects the same libimagequant version as the Python compressor', async () => {
    const { EXPECTED_LIBIMAGEQUANT } = await import('../apps/desktop/electron/sandbox/sandboxPostProcessing/pngCompressorRuntime')
    const python = await readFile(join(REPO, 'preprocessing', 'service', 'png_compressor.py'), 'utf-8')
    expect(python).toContain(`BSD_LIBIMAGEQUANT = "${EXPECTED_LIBIMAGEQUANT}"`)
  })
})
