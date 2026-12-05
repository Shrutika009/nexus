/// <reference types="vitest/config" />
import { createRequire } from 'node:module';
import path from 'node:path';

import react from '@vitejs/plugin-react';
import { defineConfig, normalizePath } from 'vite';
import { viteStaticCopy } from 'vite-plugin-static-copy';

// pdf.js needs its standard fonts, character maps and image decoders (wasm) at runtime. They are
// copied into the build and served from our own origin, so the
// Content-Security-Policy never has to allow a CDN.
const pdfjsDir = normalizePath(
  path.relative(
    process.cwd(),
    path.dirname(createRequire(import.meta.url).resolve('pdfjs-dist/package.json')),
  ),
);
// The plugin keeps source paths; strip "node_modules/pdfjs-dist" (however deep
// npm put it) so the files land at /pdfjs/standard_fonts and /pdfjs/cmaps.
const pdfjsAsset = (dir: string) => ({
  src: `${pdfjsDir}/${dir}`,
  dest: 'pdfjs',
  rename: { stripBase: pdfjsDir.split('/').length },
});

// `npm run dev` proxies the API, so the browser sees one origin (no CORS),
// exactly as it does behind nginx in the container.
const api = process.env.NEXUS_API_URL ?? 'http://127.0.0.1:8000';

export default defineConfig({
  plugins: [
    react(),
    viteStaticCopy({
      targets: [pdfjsAsset('standard_fonts'), pdfjsAsset('cmaps'), pdfjsAsset('wasm')],
    }),
  ],
  server: {
    port: 5173,
    proxy: { '/v1': { target: api, changeOrigin: false } },
  },
  build: { sourcemap: true },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.test.{ts,tsx}'],
    css: false,
  },
});
