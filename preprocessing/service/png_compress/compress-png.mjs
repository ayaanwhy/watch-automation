// PNG palette compression for the post-processing `compress` operation.
//
// Runs sharp's palette PNG path: libvips + the BSD-2-Clause libimagequant 2.4.1
// fork that sharp's prebuilt libvips bundles (see README "PNG compression and
// licensing"). The Python service decodes the source itself and passes raw
// 8-bit RGBA, so every operation sees the same pixels.
//
//   node compress-png.mjs <width> <height> <effort 1-10> <quality 1-100>  < raw RGBA  > PNG
//   node compress-png.mjs --probe                                       > {"sharp", "libvips", "libimagequant"}
//
// Exit 0 with the PNG on stdout, or non-zero with one diagnostic line on stderr.
import sharp from 'sharp'

function fail(message, code = 1) {
  process.stderr.write(`${message}\n`)
  process.exitCode = code
}

async function main() {
  const args = process.argv.slice(2)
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
  const chunks = []
  for await (const chunk of process.stdin) chunks.push(chunk)
  const input = Buffer.concat(chunks)
  if (input.length !== width * height * 4) {
    return fail(`expected ${width * height * 4} bytes of RGBA, received ${input.length}`, 2)
  }
  // One libvips thread per call: the service's worker count is the CPU budget.
  sharp.concurrency(1)
  sharp.cache(false)
  const png = await sharp(input, { raw: { width, height, channels: 4 }, limitInputPixels: false })
    .png({ palette: true, quality, compressionLevel: 9, effort, dither: 1.0 })
    .toBuffer()
  process.stdout.write(png)
}

main().catch(error => fail(`sharp failed: ${error instanceof Error ? error.message : String(error)}`))
