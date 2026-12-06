import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { mkdir, copyFile } from 'node:fs/promises';
const require = createRequire(import.meta.url);
const vadEntry = require.resolve('@ricky0123/vad-web');
const vad = dirname(vadEntry);
const ort = dirname(createRequire(vadEntry).resolve('onnxruntime-web/wasm'));
const output = resolve(import.meta.dirname, '../public/voice-assets');
await mkdir(output, { recursive: true });
for (const [base, files] of [
  [vad, ['vad.worklet.bundle.min.js', 'silero_vad_v5.onnx']],
  [ort, ['ort-wasm-simd-threaded.mjs', 'ort-wasm-simd-threaded.wasm']],
]) {
  for (const file of files) await copyFile(resolve(base, file), resolve(output, file));
}
