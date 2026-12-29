/* MKV 内封 / 外挂 ASS/SSA 字幕无损特效渲染器（基于 /vendor/jassub/）。
 *
 * 与 Peach 现有 Video.js 字幕菜单（SubtitleControls）及记忆（SubtitleSession）共用同一条
 * TextTrack 状态：选中 ASS/SSA 轨时由 JASSUB 在视频画布上渲染 libass 特效与嵌入字体，
 * 同时通过 `data-jassub-active` 隐藏重复的 WebVTT 覆盖层；切到 SRT/VTT 或关闭字幕时
 * 自动销毁实例并交还原生字幕覆盖层。 */
import type { VjsPlayer } from './types';

export interface AssTrackMeta {
  id: string;
  rawSrc: string;
  fonts: string[];
  format: string;
}

interface JassubInstance {
  timeOffset: number;
  ready: Promise<unknown>;
  resize(force?: boolean, width?: number, height?: number): Promise<void>;
  setTrackByUrl?(url: string): Promise<void>;
  destroy(): Promise<void>;
}

type JassubConstructor = new (options: Record<string, unknown>) => JassubInstance;

const VENDOR_ROOT = '/vendor/jassub/';
const registry = new WeakMap<HTMLVideoElement, Map<string, AssTrackMeta>>();
let loader: Promise<JassubConstructor> | null = null;

function ensureJassub(): Promise<JassubConstructor> {
  loader ??= import(/* @vite-ignore */ `${VENDOR_ROOT}jassub.js`)
    .then((mod: { default: JassubConstructor }) => mod.default)
    .catch((error: unknown) => {
      loader = null;
      throw error;
    });
  return loader;
}

export function registerAssTrack(video: HTMLVideoElement, meta: AssTrackMeta): void {
  let map = registry.get(video);
  if (!map) {
    map = new Map();
    registry.set(video, map);
  }
  map.set(meta.id, meta);
}

export interface JassubOverlayHandle {
  sync(): void;
  dispose(): void;
}

export function mountJassubOverlay(
  player: VjsPlayer,
  video: HTMLVideoElement,
  signal: AbortSignal,
  getOffsetMs: (track: TextTrack) => number,
): JassubOverlayHandle {
  let instance: JassubInstance | null = null;
  let activeKey = '';
  let generation = 0;

  const root = () => player.el();

  const teardown = () => {
    activeKey = '';
    delete root().dataset.jassubActive;
    const current = instance;
    instance = null;
    if (current) {
      void current.destroy().catch(() => {});
    }
  };

  const findActiveAss = (): { track: TextTrack; meta: AssTrackMeta } | null => {
    const map = registry.get(video);
    if (!map || !map.size) return null;
    for (const track of video.textTracks) {
      if (track.mode === 'showing' && (track.kind === 'subtitles' || track.kind === 'captions')) {
        const meta = map.get(track.id);
        if (meta) return { track, meta };
      }
    }
    return null;
  };

  const sync = () => {
    if (signal.aborted || player.isDisposed()) {
      teardown();
      return;
    }
    const found = findActiveAss();
    if (!found) {
      teardown();
      return;
    }
    const { track, meta } = found;
    const offsetSeconds = -(getOffsetMs(track) / 1000);
    const key = `${meta.rawSrc}|${meta.fonts.join(',')}`;

    if (instance && activeKey === key) {
      instance.timeOffset = offsetSeconds;
      return;
    }

    const token = ++generation;
    teardown();
    activeKey = key;
    root().dataset.jassubActive = '';

    void (async () => {
      try {
        const JASSUB = await ensureJassub();
        if (signal.aborted || player.isDisposed() || token !== generation) return;
        const origin = globalThis.location?.origin ?? '';
        const absUrl = (path: string) => (origin ? new URL(path, origin).href : path);
        const fallbackFontUrl = absUrl(`${VENDOR_ROOT}cjk-fallback.otf`);
        const created = new JASSUB({
          video,
          subUrl: absUrl(meta.rawSrc),
          // 内嵌字体在前优先匹配；附带思源黑体 CJK 兜底字体，避免缺字体的 ASS 中文显示为豆腐块
          fonts: [...meta.fonts.map(absUrl), fallbackFontUrl],
          workerUrl: absUrl(`${VENDOR_ROOT}worker.js`),
          wasmUrl: absUrl(`${VENDOR_ROOT}jassub-worker.wasm`),
          modernWasmUrl: absUrl(`${VENDOR_ROOT}jassub-worker-modern.wasm`),
          wasmWorkerUrl: absUrl(`${VENDOR_ROOT}jassub-worker.js`),
          modernWasmWorkerUrl: absUrl(`${VENDOR_ROOT}jassub-worker-modern.js`),
          availableFonts: {
            'source han sans cn': fallbackFontUrl,
            'liberation sans': fallbackFontUrl,
          },
          defaultFont: 'source han sans cn',
          fallbackFont: 'source han sans cn',
          timeOffset: offsetSeconds,
          // 低内存设备控制 libass 缓存上限，保护浏览器渲染稳定
          libassMemoryLimit: 64,
        });
        if (signal.aborted || player.isDisposed() || token !== generation) {
          void created.destroy().catch(() => {});
          return;
        }
        instance = created;
        await created.ready;
        if (signal.aborted || player.isDisposed() || token !== generation) {
          if (instance === created) instance = null;
          void created.destroy().catch(() => {});
          return;
        }
        void created.resize(true).catch(() => {});
      } catch {
        // 浏览器缺少 OffscreenCanvas/WASM 或加载失败时，自动降级显示 WebVTT 覆盖层
        if (token === generation) {
          teardown();
        }
      }
    })();
  };

  const onResize = () => {
    if (instance) void instance.resize().catch(() => {});
  };

  video.textTracks.addEventListener('change', sync, { signal });
  video.textTracks.addEventListener('addtrack', sync, { signal });
  video.textTracks.addEventListener('removetrack', sync, { signal });
  video.addEventListener('loadedmetadata', onResize, { signal });
  video.addEventListener('resize', onResize, { signal });
  player.on('fullscreenchange', onResize);
  signal.addEventListener('abort', () => {
    generation++;
    teardown();
  }, { once: true });

  return {
    sync,
    dispose() {
      generation++;
      teardown();
    },
  };
}
