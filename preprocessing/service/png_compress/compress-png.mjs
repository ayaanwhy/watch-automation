// sharp helper for the post-processing service: PNG palette compression (the
// `compress` operation) and exact-size resizing (the `fit_to_canvas` resize).
//
// Compression runs sharp's palette PNG path: libvips + the BSD-2-Clause
// libimagequant 2.4.1 fork that sharp's prebuilt libvips bundles (see README
// "PNG compression and licensing"). The Python service decodes the source itself and passes raw
// 8-bit RGBA, so every operation sees the same pixels.
//
//   node compress-png.mjs <width> <height> <effort 1-10> <quality 1-100>  < raw RGBA  > PNG
//   node compress-png.mjs --resize <inW> <inH> <outW> <outH>           < raw RGBA  > raw RGBA
//   node compress-png.mjs --probe                                       > {"sharp", "libvips", "libimagequant"}
//
// --resize is sharp's resize(outW, outH, { fit: 'fill' }) with its default
// lanczos3 kernel (premultiplied alpha), the call the Sandbox uses.
//
// Exit 0 with the output on stdout, or non-zero with one diagnostic line on stderr.
import sharp from 'sharp'

function fail(message, code = 1) {
  process.stderr.write(`${message}\n`)
  process.exitCode = code
}

class UsageError extends Error {}

async function readStdin(expected) {
  const chunks = []
  for await (const chunk of process.stdin) chunks.push(chunk)
  const input = Buffer.concat(chunks)
  if (input.length !== expected) throw new UsageError(`expected ${expected} bytes of RGBA, received ${input.length}`)
  return input
}

function configure() {
  // One libvips thread per call: the service's worker count is the CPU budget.
  sharp.concurrency(1)
  sharp.cache(false)
}

async function resize(args) {
  if (args.length !== 4 || !args.every(value => /^\d+$/.test(value))) {
    throw new UsageError('usage: compress-png.mjs --resize <inW> <inH> <outW> <outH>')
  }
  const [width, height, outWidth, outHeight] = args.map(Number)
  if (Math.min(width, height, outWidth, outHeight) < 1) throw new UsageError('all dimensions must be >= 1')
  const input = await readStdin(width * height * 4)
  configure()
  const output = await sharp(input, { raw: { width, height, channels: 4 }, limitInputPixels: false })
    .resize(outWidth, outHeight, { fit: 'fill', kernel: 'lanczos3' })
    .raw()
    .toBuffer()
  process.stdout.write(output)
}

async function main() {
  const args = process.argv.slice(2)
  if (args[0] === '--resize') return resize(args.slice(1))
  if (args[0] === '--probe') {
    process.stdout.write(JSON.stringify({
      sharp: sharp.versions.sharp ?? null,
      libvips: sharp.versions.vips ?? null,
      libimagequant: sharp.versions.imagequant ?? null,
    }))
    return
  }
  if (args.length !== 4 || !args.every(value => /^\d+$/.test(value))) {
    return fail('usage: compress-png.mjs <width> <height> <effort> <quality>', 2)
  }
  const [width, height, effort, quality] = args.map(Number)
  if (width < 1 || height < 1 || effort < 1 || effort > 10 || quality < 1 || quality > 100) {
    return fail('width/height must be >= 1, effort 1-10, quality 1-100', 2)
  }
  const input = await readStdin(width * height * 4)
  configure()
  const png = await sharp(input, { raw: { width, height, channels: 4 }, limitInputPixels: false })
    .png({ palette: true, quality, compressionLevel: 9, effort, dither: 1.0 })
    .toBuffer()
  process.stdout.write(png)
}

main().catch(error => {
  if (error instanceof UsageError) return fail(error.message, 2)
  fail(`sharp failed: ${error instanceof Error ? error.message : String(error)}`)
})
