// Can the local compressorNew run? It compresses through the service's PNG
// helper (preprocessing/service/png_compress/compress-png.mjs, called by
// png_compressor.py), which needs a Node runtime that loads sharp with the
// BSD-2-Clause libimagequant 2.4.1 that sharp's prebuilt libvips bundles.
// This probes exactly what the run will use (the same Node binary and
// environment the adapter passes to the runner, the same helper file) once,
// at run preflight, so a missing dependency is reported before any
// processing starts instead of at the last stage of a long run.
//
// The check runs `compress-png.mjs --probe` and nothing else: it never
// compresses, never chooses another encoder, and the runner still refuses
// on its own (`require_bsd_quantiser`) if the environment changes later.
import { execFile } from 'node:child_process'
import { join } from 'node:path'
import { engineProjectRoot } from '../engine/runtime'

// Keep in step with BSD_LIBIMAGEQUANT in preprocessing/service/png_compressor.py
// (a test checks they match).
export const EXPECTED_LIBIMAGEQUANT = '2.4.1'
const PROBE_TIMEOUT_MS = 30_000

// The Node the local runner hands the PNG helper: WPA_POSTPROCESSING_NODE if
// set, otherwise this process's own executable (Electron) run as plain Node.
export function pngHelperNodeEnv(env: NodeJS.ProcessEnv = process.env, execPath: string = process.execPath): Record<string, string> {
  if (env['WPA_POSTPROCESSING_NODE']?.trim()) return {}
  return { WPA_POSTPROCESSING_NODE: execPath, ELECTRON_RUN_AS_NODE: '1' }
}

export const pngHelperPath = (): string => join(engineProjectRoot(), 'preprocessing', 'service', 'png_compress', 'compress-png.mjs')

export type PngCompressorRuntime =
  | { ok: true; node: string; sharp: string | null; libvips: string | null; libimagequant: string }
  // `dependency` names what is missing and the version expected; `reason`
  // is the technical cause.
  | { ok: false; node: string; dependency: string; reason: string }

function probe(node: string, helper: string, env: NodeJS.ProcessEnv): Promise<PngCompressorRuntime> {
  const sharpRequirement = `sharp with bundled libimagequant ${EXPECTED_LIBIMAGEQUANT}`
  return new Promise(resolve => {
    execFile(node, [helper, '--probe'], { env, timeout: PROBE_TIMEOUT_MS, maxBuffer: 1 << 20 }, (error, stdout, stderr) => {
      if (error) {
        const code = (error as NodeJS.ErrnoException).code
        if (code === 'ENOENT' || code === 'EACCES') {
          resolve({ ok: false, node, dependency: `Node.js runtime to load ${sharpRequirement}`, reason: `Node.js was not found or is not executable (${node}).` })
          return
        }
        const lastLine = String(stderr).trim().split('\n').pop() || error.message
        resolve({
          ok: false,
          node,
          dependency: sharpRequirement,
          reason: /Cannot find (package|module) 'sharp'/.test(String(stderr))
            ? `sharp could not be loaded by ${node} (run \`npm install\` in the repository).`
            : `The PNG helper probe failed: ${lastLine.slice(0, 300)}`,
        })
        return
      }
      let versions: { sharp?: string | null; libvips?: string | null; libimagequant?: string | null }
      try {
        versions = JSON.parse(String(stdout))
      } catch {
        resolve({ ok: false, node, dependency: sharpRequirement, reason: 'The PNG helper returned an unreadable version report.' })
        return
      }
      if (versions.libimagequant !== EXPECTED_LIBIMAGEQUANT) {
        resolve({
          ok: false,
          node,
          dependency: `libimagequant ${EXPECTED_LIBIMAGEQUANT} bundled with sharp (found ${versions.libimagequant ?? 'none'})`,
          reason: `sharp ${versions.sharp ?? '?'} reports libimagequant ${versions.libimagequant ?? 'none'}; only the BSD-2-Clause build ${EXPECTED_LIBIMAGEQUANT} is allowed.`,
        })
        return
      }
      resolve({ ok: true, node, sharp: versions.sharp ?? null, libvips: versions.libvips ?? null, libimagequant: versions.libimagequant })
    })
  })
}

// A successful probe is cached for the application session (per Node binary
// and helper). A failure is not, so a fixed install is picked up by the next
// preflight without restarting the app. Concurrent callers share one probe.
const cache = new Map<string, Promise<PngCompressorRuntime>>()

export function checkPngCompressorRuntime(env: NodeJS.ProcessEnv = process.env, execPath: string = process.execPath): Promise<PngCompressorRuntime> {
  const runEnv = { ...env, ...pngHelperNodeEnv(env, execPath) }
  const node = runEnv['WPA_POSTPROCESSING_NODE']!.trim()
  const helper = pngHelperPath()
  const key = `${node}\0${runEnv['ELECTRON_RUN_AS_NODE'] ?? ''}\0${helper}`
  const cached = cache.get(key)
  if (cached) return cached
  const pending = probe(node, helper, runEnv).then(outcome => {
    if (!outcome.ok) cache.delete(key)
    return outcome
  })
  cache.set(key, pending)
  return pending
}

export function resetPngCompressorRuntimeCache(): void {
  cache.clear()
}
