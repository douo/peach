import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const outDir = resolve(root, '../web/vendor/jassub');
const jassubDist = resolve(root, 'node_modules/jassub/dist');

rmSync(outDir, { recursive: true, force: true });
mkdirSync(outDir, { recursive: true });

const rewriteVendorUrls = {
  name: 'rewrite-jassub-vendor-urls',
  transform(code, id) {
    if (!id.endsWith('/jassub/dist/jassub.js')) return null;
    return code
      .replace("new URL('./worker/worker.js', import.meta.url)", "new URL('/vendor/jassub/worker.js', globalThis.location?.href ?? 'http://localhost/')")
      .replace("new URL('./wasm/jassub-worker-modern.wasm', import.meta.url)", "new URL('/vendor/jassub/jassub-worker-modern.wasm', globalThis.location?.href ?? 'http://localhost/')")
      .replace("new URL('./wasm/jassub-worker.wasm', import.meta.url)", "new URL('/vendor/jassub/jassub-worker.wasm', globalThis.location?.href ?? 'http://localhost/')")
      .replace("new URL('./wasm/jassub-worker-modern.js', import.meta.url)", "new URL('/vendor/jassub/jassub-worker-modern.js', globalThis.location?.href ?? 'http://localhost/')")
      .replace("new URL('./wasm/jassub-worker.js', import.meta.url)", "new URL('/vendor/jassub/jassub-worker.js', globalThis.location?.href ?? 'http://localhost/')")
      .replace("new URL('./default.woff2', import.meta.url)", "new URL('/vendor/jassub/default.woff2', globalThis.location?.href ?? 'http://localhost/')");
  },
};

// 1. 打包主线程 ESM 入口（依赖 abslink + rvfc-polyfill 全部打平，静态资源指向 /vendor/jassub/）
await build({
  configFile: false,
  logLevel: 'warn',
  plugins: [rewriteVendorUrls],
  build: {
    outDir,
    emptyOutDir: false,
    target: 'es2022',
    minify: 'oxc',
    lib: {
      entry: resolve(jassubDist, 'jassub.js'),
      formats: ['es'],
      fileName: () => 'jassub.js',
    },
    rollupOptions: {
      output: { codeSplitting: false },
    },
  },
});

// 2. 打包 ESM WebWorker 入口（依赖 abslink + lfa-ponyfill + renderers 全部打平）
await build({
  configFile: false,
  logLevel: 'warn',
  build: {
    outDir,
    emptyOutDir: false,
    target: 'es2022',
    minify: 'oxc',
    lib: {
      entry: resolve(jassubDist, 'worker/worker.js'),
      formats: ['es'],
      fileName: () => 'worker.js',
    },
    rollupOptions: {
      output: { codeSplitting: false },
    },
  },
});

// 3. 复制 WASM 引擎、Emscripten 胶水、默认字体与许可证
for (const [src, dst] of [
  ['wasm/jassub-worker.js', 'jassub-worker.js'],
  ['wasm/jassub-worker.wasm', 'jassub-worker.wasm'],
  ['wasm/jassub-worker-modern.js', 'jassub-worker-modern.js'],
  ['wasm/jassub-worker-modern.wasm', 'jassub-worker-modern.wasm'],
  ['default.woff2', 'default.woff2'],
]) {
  cpSync(resolve(jassubDist, src), resolve(outDir, dst));
}
cpSync(resolve(root, 'node_modules/jassub/LICENSE'), resolve(outDir, 'LICENSE.txt'));

for (const file of ['jassub.js', 'worker.js']) {
  const code = readFileSync(resolve(outDir, file), 'utf8');
  if (/\bfrom\s*["'][^./]/.test(code)) {
    throw new Error(`Bare import remained in ${file}`);
  }
}

writeFileSync(
  resolve(outDir, 'ORIGIN.md'),
  '# JASSUB vendor assets\n\nBundled from npm package `jassub` via `frontend/scripts/build-jassub-vendor.mjs`.\n',
  'utf8',
);
console.log('Built web/vendor/jassub cleanly');
