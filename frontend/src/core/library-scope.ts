const LIBRARY_KEY = 'peach.library';
const LIBRARY_LABEL_KEY = 'peach.library-label';
const LIBRARY_SEEDS_KEY = 'peach.library-seeds.v1';

const libraryListeners = new Set<() => void>();
const portraitListeners = new Set<() => void>();
const fallbackSeeds = new Map<string, string>();
const portraitKnown = new Map<string, boolean>();
let portraitGeneration = 0;

function notifyLibraryListeners(): void {
  for (const listener of [...libraryListeners]) listener();
}

function notifyPortraitListeners(): void {
  for (const listener of [...portraitListeners]) listener();
}

/** 当前会话选中的媒体库 ID，空串代表全部媒体库。 */
export function currentLibraryId(): string {
  try {
    return typeof sessionStorage !== 'undefined' ? (sessionStorage.getItem(LIBRARY_KEY) || '') : '';
  } catch {
    return '';
  }
}

/** 当前会话选中的媒体库展示名。 */
export function currentLibraryLabel(): string {
  try {
    return typeof sessionStorage !== 'undefined' ? (sessionStorage.getItem(LIBRARY_LABEL_KEY) || '') : '';
  } catch {
    return '';
  }
}

/** 订阅媒体库切换，供 React `useSyncExternalStore` 与壳状态同步使用。 */
export function subscribeLibrary(listener: () => void): () => void {
  libraryListeners.add(listener);
  return () => { libraryListeners.delete(listener) };
}

/** 站内更新当前媒体库并写入 `sessionStorage`，返回媒体库 ID 是否发生变化。 */
export function setCurrentLibrary(id: string, label?: string): boolean {
  const nextId = String(id || '');
  const prevId = currentLibraryId();
  const prevLabel = currentLibraryLabel();
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.setItem(LIBRARY_KEY, nextId);
      if (label !== undefined) sessionStorage.setItem(LIBRARY_LABEL_KEY, label);
    }
  } catch { /* 存储不可用时仅在内存内通知订阅者 */ }
  const changed = nextId !== prevId;
  if (changed || (label !== undefined && label !== prevLabel)) notifyLibraryListeners();
  return changed;
}

function readStoredSeeds(): Record<string, string> | null {
  try {
    if (typeof sessionStorage === 'undefined') return null;
    const raw = sessionStorage.getItem(LIBRARY_SEEDS_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed as Record<string, string> : {};
  } catch {
    return null;
  }
}

function writeStoredSeeds(seeds: Record<string, string>): void {
  try {
    if (typeof sessionStorage !== 'undefined') sessionStorage.setItem(LIBRARY_SEEDS_KEY, JSON.stringify(seeds));
  } catch { /* ignore */ }
}

/** 读取指定媒体库在当前会话内的稳定默认种子；不存在时按 `generate` 生成并持久化。 */
export function librarySeed(libraryId: string = currentLibraryId(), generate: () => string): string {
  const key = libraryId || '__all__';
  const stored = readStoredSeeds();
  if (stored) {
    if (stored[key]) return stored[key]!;
    const next = generate();
    stored[key] = next;
    writeStoredSeeds(stored);
    return next;
  }
  const existing = fallbackSeeds.get(key);
  if (existing) return existing;
  const next = generate();
  fallbackSeeds.set(key, next);
  return next;
}

/** 显式重掷指定媒体库的会话种子（仅在用户主动「换一批」或刷新种子时调用）。 */
export function rollLibrarySeed(libraryId: string = currentLibraryId(), generate: () => string): string {
  const key = libraryId || '__all__';
  const next = generate();
  const stored = readStoredSeeds();
  if (stored) {
    stored[key] = next;
    writeStoredSeeds(stored);
  } else {
    fallbackSeeds.set(key, next);
  }
  return next;
}

function portraitScopeKey(libraryId: string, loc = '', thumb = ''): string {
  return `${libraryId || '__all__'}\0${loc || ''}\0${thumb || ''}`;
}

/** 查询当前媒体库在指定来源/预览筛选口径下是否已知包含竖屏视频；`undefined` 表示尚未获知。 */
export function libraryHasPortrait(
  libraryId: string = currentLibraryId(),
  loc = '',
  thumb = '',
): boolean | undefined {
  return portraitKnown.get(portraitScopeKey(libraryId, loc, thumb));
}

/** 记录指定媒体库在指定基础口径下是否包含竖屏视频（来自无窄化筛选 `/api/facets` 或首次空竖屏响应）。 */
export function setLibraryPortraitKnown(
  libraryId: string,
  hasPortrait: boolean,
  loc = '',
  thumb = '',
): void {
  portraitKnown.set(portraitScopeKey(libraryId, loc, thumb), hasPortrait);
}

/** 竖屏可用性缓存代次，目录失效时递增以通知挂着的竖屏带重置 `exhausted`。 */
export function portraitCacheVersion(): number {
  return portraitGeneration;
}

export function subscribePortraitCache(listener: () => void): () => void {
  portraitListeners.add(listener);
  return () => { portraitListeners.delete(listener) };
}

/** 写操作或缓存失效后清空竖屏可用性缓存并递增代次。 */
export function clearLibraryPortraitCache(): void {
  portraitKnown.clear();
  portraitGeneration += 1;
  notifyPortraitListeners();
}

/** 目录、顶部条、名册、文件夹、统计与番组查询共用当前媒体库；显式查询范围优先。 */
export function libraryScopedPath(path: string): string {
  if (!/^\/api\/(items|facets|tops|index|folders|stats|search\/recommendations|anime\/series)([?#]|$)/.test(path)) return path;
  const fragment = path.indexOf('#');
  const address = fragment < 0 ? path : path.slice(0, fragment);
  const suffix = fragment < 0 ? '' : path.slice(fragment);
  const query = address.indexOf('?');
  if (new URLSearchParams(query < 0 ? '' : address.slice(query + 1)).has('library')) return path;
  const library = currentLibraryId();
  if (!library) return path;
  const separator = query < 0 ? '?' : address.endsWith('?') || address.endsWith('&') ? '' : '&';
  return `${address}${separator}library=${encodeURIComponent(library)}${suffix}`;
}
