// Real compressorNew adapter (Phase 15.7) — compulsory for every product
// type. See postProcessing/compressorNew/runner.py. PNG is the only output.
// Batch/directory-level: one subprocess call compresses every PNG in
// inputDir into outputDir.
//
// Locally and remotely the encoder is the same: the runner uses the
// service's png_compressor.py, whose Node helper calls sharp (BSD-licensed
// libimagequant). The helper needs a Node.js binary; unless
// WPA_POSTPROCESSING_NODE is set, this passes the app's own executable with
// ELECTRON_RUN_AS_NODE=1 (plain Node outside Electron), so neither PATH nor
// a separate Node install matters, and sharp is the desktop's own dependency.
import { dirHasFiles, guarded, outputMissing, postProcessingScriptPath, runPostProcessingScript, scriptFailure } from './scriptSubprocess'
import type { SandboxPostProcessingAdapter } from './contracts'
import { invalidBackendFailure, resolvePostProcessingBackend, runRemoteCompressorNew } from './remotePostProcessing'
import { pngHelperNodeEnv } from './pngCompressorRuntime'

// The run preflight probes this same Node and helper (pngCompressorRuntime.ts).
export { pngHelperNodeEnv }

export const compressorNewAdapter: SandboxPostProcessingAdapter = {
  scriptId: 'compressorNew',
  concurrency: 'batch-global',
  run: context => guarded('compressorNew', async () => {
    // Opt-in remote execution (WPA_SANDBOX_POSTPROCESSING_BACKEND=remote);
    // the local path below is unchanged and remains the default.
    const backend = resolvePostProcessingBackend()
    if (backend.kind === 'invalid') return invalidBackendFailure('compressorNew', backend.reason)
    if (backend.kind === 'remote') return runRemoteCompressorNew(context, backend)
    const result = await runPostProcessingScript(postProcessingScriptPath('compressorNew'), [
      '--input-dir', context.inputDir,
      '--output-dir', context.outputDir,
    ], pngHelperNodeEnv())
    if (!result.ok) return scriptFailure('compressorNew', result)
    if (!(await dirHasFiles(context.outputDir))) return outputMissing('compressorNew', 'The script reported success but produced no output files.')
    return { ok: true, outputDir: context.outputDir, artifact: { kind: 'images', dir: context.outputDir } }
  }),
}
