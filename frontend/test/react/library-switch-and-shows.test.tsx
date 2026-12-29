/* 媒体库软切换、稳定 seed、瀑布消除、离线模式、竖屏边界与独立番组/剧集视图的回归测试。 */
import { act } from 'react';
import { QueryClientProvider } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  clearLibraryPortraitCache, currentLibraryId, libraryHasPortrait, librarySeed,
  rollLibrarySeed, setCurrentLibrary, setLibraryPortraitKnown, subscribeLibrary,
} from '../../src/core/library-scope';
import {
  LIBRARIES_QUERY_KEY, publishLibraries, publishedLibraries, refreshLibraries, type LibraryRow,
} from '../../src/library-catalog';
import { createSettingsStore } from '../../src/settings-store';
import { sidebarFootSkeletonHtml } from '../../src/sidebar-skeleton';
import { LibraryMenu } from '../../src/react/sidebar/sidebar-chrome';
import { configureSidebar, SidebarSurface } from '../../src/react/sidebar/sidebar-island';
import type { SidebarChrome, SidebarHost } from '../../src/react/sidebar/sidebar-api';
import {
  LibrarySeriesBanner, ShowsPage, prefetchShows, seriesBannerCopy, seriesWatchStatus, shouldFetchShows, type AnimeSeriesSummary,
} from '../../src/react/anime-series/anime-series-wall';
import { posterCellUrl } from '../../src/card-art/markup';
import { CatalogGridPage } from '../../src/react/catalog-grid/catalog-grid-page';
import {
  MIN_FIRST_CATALOG_BATCH, applyPinnedLibrary, catalogParams, firstCatalogBatch, shortsParams,
} from '../../src/react/catalog-grid/catalog-grid';
import { libraryScopedPath } from '../../src/core/library-scope';
import type { CatalogGridProps, MediaCardActions, MediaCardHelpers, MediaCardLayout } from '../../src/react/catalog-grid/types';
import { fetchFeedNew, prefetchFeedNew } from '../../src/react/feed-new/feed-new';
import { isFeedNewPath } from '../../src/application/feed.js';
import { queryClient } from '../../src/react/query';
import { peachHistory } from '../../src/history';
import { rememberPageState, restoredPageState } from '../../src/history/page-navigation';
import { click, mountRoot, settle } from './render';

const SMALL: MediaCardLayout = { active: false, size: 'small', portrait: false, javImage: 'cover' };

const SAMPLE_LIBRARIES: LibraryRow[] = [
  { id: 'lib-anime', name: '二次元动画', icon: 'sparkles', series_count: 2 },
  { id: 'lib-drama', name: '常规剧集', icon: 'film', series_count: 1 },
  { id: 'lib-clips', name: '短视频库', icon: 'video', series_count: 0 },
];

const SAMPLE_SERIES: AnimeSeriesSummary[] = [
  {
    series_key: 'demo-anime-a',
    series_title: '示例番组甲',
    original_title: 'Sample Anime A',
    library_id: 'lib-anime',
    library_name: '二次元动画',
    total_episodes: 4,
    main_episodes: 4,
    watched_count: 2,
    season_count: 2,
    first_asset_id: 101,
    poster_asset_id: 101,
    poster_version: 'ver101',
    next_up_asset_id: 103,
    next_up_label: 'S02E01',
  },
  {
    series_key: 'demo-anime-b',
    series_title: '示例番组乙',
    original_title: 'Sample Anime B',
    library_id: 'lib-anime',
    library_name: '二次元动画',
    total_episodes: 3,
    main_episodes: 3,
    watched_count: 0,
    season_count: 1,
    first_asset_id: 102,
    poster_asset_id: 102,
    next_up_asset_id: 102,
    next_up_label: 'S01E01',
  },
  {
    series_key: 'demo-drama-c',
    series_title: '示例剧集丙',
    original_title: 'Sample Drama C',
    library_id: 'lib-drama',
    library_name: '常规剧集',
    total_episodes: 2,
    main_episodes: 2,
    watched_count: 2,
    season_count: 1,
    first_asset_id: 201,
    poster_asset_id: 201,
    next_up_asset_id: 201,
    next_up_label: '',
  },
];

function makeChrome(selectLibrary = vi.fn()): SidebarChrome {
  const foot = document.createElement('div');
  foot.className = 'board-sidebar-foot';
  foot.innerHTML = sidebarFootSkeletonHtml(false);
  const settings = document.createElement('button');
  settings.id = 'settingsBtn';
  foot.querySelector('[data-sidebar-foot-actions]')!.append(settings);
  const glowMenu = document.createElement('div');
  glowMenu.id = 'boardGlowMenu';
  glowMenu.hidden = true;
  const libraryMenu = document.createElement('div');
  libraryMenu.id = 'boardLibraryMenu';
  const brand = document.createElement('a');
  brand.innerHTML = '<span class="mark"></span><h1></h1>';
  document.body.append(foot, glowMenu, libraryMenu, brand);
  return {
    foot,
    settings,
    glowMenu,
    libraryMenu,
    brand,
    closeLibraryMenu: vi.fn(),
    selectLibrary,
    manageLibraries: vi.fn(),
    setTheme: vi.fn(),
  };
}

function makeCatalogProps(overrides: Partial<CatalogGridProps> = {}): CatalogGridProps {
  const helpers: MediaCardHelpers = {
    badgeHtml: () => '',
    titleHtml: (it) => String(it.name || it.id),
    displayName: (it) => String(it.name || it.id),
    tagLabel: (tag) => tag,
  };
  const actions: MediaCardActions = {
    open: vi.fn(), openResource: vi.fn(), openShort: vi.fn(), openShorts: vi.fn(),
    openMix: vi.fn(), openEntity: vi.fn(), openUnowned: vi.fn(), toggleTag: vi.fn(),
    toggleSelection: vi.fn(), watchLater: vi.fn(), rate: vi.fn(), resourceOperation: vi.fn(),
    mixRelated: vi.fn(async () => []), canFlip: () => false, openShows: vi.fn(),
  };
  return {
    mode: 'catalog',
    layout: SMALL,
    filters: { sort: 'seed', seed: 'stable-1', library: 'lib-clips', loc: 'local', thumb: '1' },
    batchSize: 60,
    revision: 1,
    selectMode: false,
    selected: new Set<number>(),
    seekSeconds: 0,
    excludeVertical: true,
    shorts: true,
    shortsLimit: 18,
    mix: false,
    wireDrag: vi.fn(),
    helpers,
    actions,
    skeletonHtml: () => '<div>loading</div>',
    canLoadMore: () => false,
    ...overrides,
  };
}

afterEach(() => {
  setCurrentLibrary('', '');
  sessionStorage.clear();
  clearLibraryPortraitCache();
  publishLibraries([]);
  queryClient.clear();
  delete document.documentElement.dataset.localOnlyUi;
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('媒体库软切换、并发乱序竞态与会话稳定 seed', () => {
  it('侧栏弹层将修改库状态全权交给 selectLibrary（避免提前写入导致 changed=false）', async () => {
    const seen: string[] = [];
    const unsubscribe = subscribeLibrary(() => seen.push(currentLibraryId()));
    expect(setCurrentLibrary('lib-anime', '二次元动画')).toBe(true);
    expect(setCurrentLibrary('lib-anime', '二次元动画')).toBe(false);
    expect(seen).toEqual(['lib-anime']);
    unsubscribe();

    const assign = vi.fn();
    vi.stubGlobal('location', { ...location, assign, reload: vi.fn() });
    vi.stubGlobal('fetch', vi.fn(async (url: string) => ({
      ok: true,
      status: 200,
      json: async () => (url.includes('/api/libraries') ? { libraries: SAMPLE_LIBRARIES } : {}),
    })));
    const observedChanged: boolean[] = [];
    const selectLibrary = vi.fn((id: string, name?: string) => {
      observedChanged.push(setCurrentLibrary(id, name || ''));
    });
    const chrome = makeChrome(selectLibrary);
    const store = createSettingsStore('test', { sidebarOrder: [] as string[] });
    const mounted = await mountRoot(<LibraryMenu chrome={chrome} store={store} />);
    await act(async () => { await settle() });

    const dramaBtn = chrome.libraryMenu.querySelector<HTMLElement>('[data-library="lib-drama"]')!;
    await click(dramaBtn);
    expect(selectLibrary).toHaveBeenCalledWith('lib-drama', '常规剧集');
    expect(observedChanged).toEqual([true]);
    expect(assign).not.toHaveBeenCalled();
    expect(chrome.closeLibraryMenu).toHaveBeenCalled();
    expect(chrome.brand.querySelector('h1')?.textContent).toBe('常规剧集');
    expect(dramaBtn.getAttribute('aria-pressed')).toBe('true');
    await mounted.unmount();
  });

  it('集成链路：真实侧栏点击 -> 真实 switchLibrary -> 乱序延迟响应 A/B -> 切至 C，最终 seed/loc/bars/scroll 全属 C', async () => {
    document.body.innerHTML = [
      '<aside id="drawer"><div id="drawerScroll"></div></aside>',
      '<div id="scrim"></div><button id="filterBtn"></button>',
      '<input id="q" value="old-query" />',
      '<div id="javLibraryHeader"></div>',
      '<div id="catalogPageHeading"><span data-page-title></span></div>',
      '<div id="listTitle"></div>',
      '<div id="catalogFilter"></div><div id="trashFilter"></div><div id="combo"></div>',
      '<div id="feedNew"></div><div id="count"></div><div id="grid"></div>',
      '<div id="stats" hidden></div><div id="index" hidden></div><div id="loadSentinel"></div>',
      '<button id="selectMode"></button><button id="density"></button>',
      '<div data-manage-header></div>',
    ].join('');

    const [catalogMod, prefMod, recMod, navMod, shellMod, layoutMod, entityMod, loadingMod] = await Promise.all([
      // @ts-expect-error untyped shell js module
      import('../../src/application/catalog.js'),
      // @ts-expect-error untyped shell js module
      import('../../src/application/preferences.js'),
      // @ts-expect-error untyped shell js module
      import('../../src/application/receipts.js'),
      // @ts-expect-error untyped shell js module
      import('../../src/application/navigation.js'),
      import('../../src/shell/index'),
      import('../../src/application/layout.js'),
      // @ts-expect-error untyped shell js module
      import('../../src/application/entity.js'),
      // @ts-expect-error untyped shell js module
      import('../../src/application/loading.js'),
    ]);
    const { switchLibrary, catalogState, catalogGridProps } = catalogMod;
    const { preferencesState } = prefMod;
    const { receiptsState } = recMod;
    const { navigationState } = navMod;
    const { writeShell } = shellMod;
    const currentState = () => shellMod.state as Record<string, string>;
    const { layoutState } = layoutMod as unknown as { layoutState: Record<string, unknown> };
    const { entityState } = entityMod;
    const { loadingState } = loadingMod;

    let rollCount = 0;
    receiptsState.rollSeed = () => `seed-${++rollCount}`;
    receiptsState.seededSample = (pool: unknown[], n: number) => pool.slice(0, n);
    preferencesState.sourceOnline = { local: true, '115': true };
    preferencesState.sourceOffline = () => false;
    preferencesState.appSettings = {
      defaultSort: 'seed', defaultSortDirection: 'desc', homePreviewOnly: false,
      homeTiers: true, homeShortsLimit: 18, batchSize: 60, groupCollapse: true,
      seekSeconds: 0, sidebarOrder: ['', 'performers'],
    };
    preferencesState.sidebarChrome = { closeLibraryMenu: vi.fn() };
    catalogState.barsRequestSeq = 0;
    catalogState.barsPendingSeq = 0;
    catalogState.barsRendered = '';
    catalogState.topsRendered = '';
    catalogState.catalogTagRows = [];
    catalogState.catalogViews = () => [];
    catalogState.TAGS_FIRST = 10;
    catalogState.tagList = () => [];
    catalogState.tagPressed = () => false;
    catalogState.catalogOnScreen = () => true;
    catalogState.COMBO_LABELS = { creator: 'c', studio: 's', owner: 'o' };
    catalogState.clearSearchField = vi.fn();
    catalogState.topsQueryParams = () => new URLSearchParams({
      n: '60', seed: currentState().seed || '', ...(currentLibraryId() ? { library: currentLibraryId() } : {}),
    });
    catalogState.gridHelpers = { badgeHtml: () => '', titleHtml: () => '', displayName: () => '', tagLabel: (x: string) => x };
    catalogState.gridActions = {};
    entityState.activeFilterState = () => currentState();
    entityState.entityPageCurrent = () => false;
    entityState.photos = { sync: vi.fn() };
    layoutState.MANAGE_SECTIONS = [];
    layoutState.DIRECT_MANAGE_NAV = {};
    layoutState.manageMenuSections = () => [];
    layoutState.manageHeaderRoot = () => document.querySelector('[data-manage-header]');
    loadingState.syncPageTitle = vi.fn();
    navigationState.surfacePath = () => '/';
    navigationState.routeMeta = () => null;
    navigationState.route = vi.fn((path: string, replace = false) => {
      catalogState.barsRequestSeq += 1;
      if (replace) peachHistory.replace(path);
      else peachHistory.push(path);
    });
    navigationState.surfaceRequests = new AbortController();

    // 预置上一库手动选择的窄化 loc='115' 与非按库分键的 stats 缓存
    writeShell({ state: { loc: '115', sort: 'seed', dir: 'desc', seed: 'old-seed', q: 'old-query', thumb: '0', tag: '' } });
    queryClient.setQueryData(['stats'], { stale: true });
    const scrollSpy = vi.spyOn(window, 'scrollTo').mockImplementation(() => {});

    // 构造延迟可控的 fetch，模拟切到 A、B 后乱序返回，最后停在 C
    type Pending = { lib: string; resolve: () => void };
    const pending: Pending[] = [];
    vi.stubGlobal('fetch', vi.fn((rawUrl: string) => {
      const url = new URL(String(rawUrl), 'http://peach.test');
      const lib = url.searchParams.get('library') || 'all';
      const payload = url.pathname === '/api/tops'
        ? { performers: [{ k: `Performer-${lib}`, n: 10 }], studios: [] }
        : { locations: [{ k: 'local', n: 5 }], orientations: [], tags: [], regions: [], years: [], creators: [], tech: [] };
      return new Promise((resolve) => {
        pending.push({
          lib,
          resolve: () => resolve({ ok: true, status: 200, json: async () => payload }),
        });
      });
    }));

    document.documentElement.dataset.localOnlyUi = '1';
    const store = createSettingsStore('test', { sidebarOrder: ['', 'performers'] });
    const drawer = document.getElementById('drawer')!;
    const scroll = document.getElementById('drawerScroll')!;
    const host: SidebarHost = {
      scroll, store, navCatalog: [['', 'Home', 'home'], ['performers', 'Performers', 'user']],
      navOn: () => false, navHref: () => '/', navTo: vi.fn(), navToTop: vi.fn(), openDrawer: vi.fn(),
      selectLibrary: (id, name) => switchLibrary(id, name),
      chrome: () => null, toggleChip: vi.fn(), setDuration: vi.fn(), openFollowTag: vi.fn(),
      selectFollowTag: vi.fn(), selectFollowProvider: vi.fn(), setFollowDuration: vi.fn(), attached: vi.fn(),
    };
    configureSidebar(host);
    publishLibraries(SAMPLE_LIBRARIES);
    const mounted = await mountRoot(<SidebarSurface />);

    const libBtn = (id: string) => mounted.host.querySelector<HTMLElement>(`[data-library-id="${id}"]`)!;
    await click(libBtn('lib-anime'));
    // 确认 changed=true 实际清掉了 stats 缓存，且重置了 loc（不再残留 '115'）
    expect(queryClient.getQueryData(['stats'])).toBeUndefined();
    expect(currentState().loc).toBe('local,115');
    expect(scrollSpy).toHaveBeenCalledWith(expect.objectContaining({ top: 0 }));

    await click(libBtn('lib-drama'));
    await click(libBtn('lib-clips'));
    expect(catalogState.reuseLibraryCacheSeq).toBe(peachHistory.navigation.seq);
    expect(catalogGridProps().restoreNavigation).toBe(true);
    // 消费一次后归零，不误用于后续无关请求
    expect(catalogGridProps().restoreNavigation).toBe(false);

    // 乱序放行：先到 C，再晚到 A 与 B
    for (const item of pending.filter(p => p.lib === 'lib-clips')) item.resolve();
    await act(async () => { await settle() });
    for (const item of pending.filter(p => p.lib !== 'lib-clips')) item.resolve();
    await act(async () => { await settle() });

    expect(currentLibraryId()).toBe('lib-clips');
    expect(currentState().seed).toBe(librarySeed('lib-clips', receiptsState.rollSeed));
    const renderedPerformers = (catalogState.catalogFilterProps?.tiers?.performers || []).map((p: { k: string }) => p.k);
    expect(renderedPerformers).toEqual(['Performer-lib-clips']);
    await mounted.unmount();
  });

  it('每个媒体库在当前会话保持稳定 seed，历史阅读快照按库隔离不跨库串读', () => {
    let seq = 100;
    const roll = () => `seed-${++seq}`;
    const seedA1 = librarySeed('lib-anime', roll);
    const seedB1 = librarySeed('lib-drama', roll);
    expect(librarySeed('lib-anime', roll)).toBe(seedA1);
    expect(librarySeed('lib-drama', roll)).toBe(seedB1);
    expect(rollLibrarySeed('lib-anime', roll)).toBe('seed-103');
    expect(librarySeed('lib-drama', roll)).toBe(seedB1);

    setCurrentLibrary('lib-anime', '二次元动画');
    peachHistory.push('/?from=a');
    rememberPageState('catalog', { seed: seedA1, _library: 'lib-anime' });
    setCurrentLibrary('lib-drama', '常规剧集');
    expect(restoredPageState('catalog')).toBeUndefined();
  });
});

describe('消除切库瀑布、竖屏带边界修复与离线模式', () => {
  it('firstCatalogBatch 强制不低于 MIN_FIRST_CATALOG_BATCH 且 catalogParams 携带当前库', () => {
    expect(MIN_FIRST_CATALOG_BATCH).toBeGreaterThanOrEqual(24);
    expect(firstCatalogBatch(60)).toBe(MIN_FIRST_CATALOG_BATCH);
    expect(firstCatalogBatch(12)).toBe(12);
    setCurrentLibrary('lib-drama', '常规剧集');
    expect(new URLSearchParams(catalogParams({ sort: 'seed' }, true)).get('library')).toBe('lib-drama');
  });

  it('竖屏带按 (library, loc, thumb) 隔离缓存，窄化筛选不污染全库缓存，失效后重置 exhausted 并排空在途新页', async () => {
    setCurrentLibrary('lib-clips', '短视频库');
    publishLibraries(SAMPLE_LIBRARIES);

    // 1) 不同 loc/thumb 口径互相隔离
    setLibraryPortraitKnown('lib-clips', false, 'local', '1');
    expect(libraryHasPortrait('lib-clips', 'local', '1')).toBe(false);
    expect(libraryHasPortrait('lib-clips', 'local', '0')).toBeUndefined();
    expect(libraryHasPortrait('lib-clips', '115', '1')).toBeUndefined();

    // 2) 带窄化 tag 筛选返回空竖屏时不污染基础库缓存
    clearLibraryPortraitCache();
    let portraitCalls = 0;
    let portraitRelease: (() => void) | null = null;
    const fetcher = vi.fn((url: string) => {
      if (url.includes('summary_only=1')) {
        return Promise.resolve({ ok: true, status: 200, json: async () => ({ total: 12, bytes: 100 }) });
      }
      if (url.includes('orient=portrait')) {
        portraitCalls += 1;
        if (portraitRelease === null && url.includes('tag=narrow')) {
          return Promise.resolve({ ok: true, status: 200, json: async () => ({ items: [], total: 0, has_more: false }) });
        }
        return new Promise((resolve) => {
          portraitRelease = () => resolve({ ok: true, status: 200, json: async () => ({ items: [], total: 0, has_more: false }) });
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          items: Array.from({ length: 12 }, (_, idx) => ({ id: idx + 1, name: `Video ${idx + 1}`, has_thumb: true })),
          total: 12,
          has_more: false,
        }),
      });
    });
    vi.stubGlobal('fetch', fetcher);

    const narrowed = await mountRoot(
      <QueryClientProvider client={queryClient}>
        <CatalogGridPage {...makeCatalogProps({ filters: { sort: 'seed', seed: 's1', library: 'lib-clips', loc: 'local', thumb: '1', tag: 'narrow' } })} />
      </QueryClientProvider>,
    );
    await act(async () => { await settle(); await new Promise(r => setTimeout(r, 20)) });
    expect(portraitCalls).toBe(1);
    expect(libraryHasPortrait('lib-clips', 'local', '1')).toBeUndefined();
    await narrowed.unmount();

    // 3) 基础无筛选返回空竖屏后标记 exhausted，clearLibraryPortraitCache 后重置并可重新触发请求
    queryClient.clear();
    portraitCalls = 0;
    const plainFetcher = vi.fn(async (url: string) => {
      if (url.includes('summary_only=1')) {
        return { ok: true, status: 200, json: async () => ({ total: 12, bytes: 100 }) };
      }
      if (url.includes('orient=portrait')) {
        portraitCalls += 1;
        return { ok: true, status: 200, json: async () => ({ items: [], total: 0, has_more: false }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          items: Array.from({ length: 12 }, (_, idx) => ({ id: idx + 1, name: `Video ${idx + 1}`, has_thumb: true })),
          total: 12,
          has_more: false,
        }),
      };
    });
    vi.stubGlobal('fetch', plainFetcher);
    const mounted = await mountRoot(
      <QueryClientProvider client={queryClient}>
        <CatalogGridPage {...makeCatalogProps()} />
      </QueryClientProvider>,
    );
    await act(async () => { await settle(); await new Promise(r => setTimeout(r, 20)) });
    expect(portraitCalls).toBe(1);
    expect(libraryHasPortrait('lib-clips', 'local', '1')).toBe(false);

    // 模拟目录失效清空竖屏缓存，挂着的网格应重置 exhausted 并发出重新检查
    await act(async () => { clearLibraryPortraitCache(); await settle(); await new Promise(r => setTimeout(r, 20)) });
    expect(portraitCalls).toBe(2);
    await mounted.unmount();
  });

  it('离线单机模式（localOnlyUi=1）跳过 /api/feeds/discoveries 请求', async () => {
    document.documentElement.dataset.localOnlyUi = '1';
    const fetcher = vi.fn();
    vi.stubGlobal('fetch', fetcher);
    expect(isFeedNewPath('/')).toBe(false);
    expect(await fetchFeedNew(null, () => '')).toEqual({ items: [], html: '', fetching: false, coverNetwork: 0 });
    await prefetchFeedNew({
      host: document.createElement('section'),
      revision: 0,
      helpers: { feedRowHtml: () => '', wireFeedRow: vi.fn() },
      actions: { settled: vi.fn() },
    });
    expect(fetcher).not.toHaveBeenCalled();
  });
});

describe('侧栏导航、轻量提示条、共享库刷新与纯净番组/剧集视图', () => {
  it('文案按库类型自然区分，单库首页仅在 series_count > 0 时渲染轻量入口', async () => {
    expect(seriesBannerCopy('二次元动画', 2).fullText).toBe('本库含 2 部多季番组 · 查看番组合集 →');
    expect(seriesBannerCopy('常规剧集', 1).fullText).toBe('本库含 1 部多集剧集 · 查看剧集合集 →');

    const onOpen = vi.fn();
    const mounted = await mountRoot(<LibrarySeriesBanner library={SAMPLE_LIBRARIES[0]!} onOpen={onOpen} />);
    const bannerBtn = mounted.host.querySelector<HTMLButtonElement>('[data-library-series-banner-btn]')!;
    expect(bannerBtn.textContent).toContain('本库含 2 部多季番组');
    expect(bannerBtn.textContent).toContain('查看番组合集');
    await click(bannerBtn);
    expect(onOpen).toHaveBeenCalledWith('lib-anime');
    await mounted.unmount();
  });

  it('侧栏移除伪「番组合集」按钮；仅当 series_count > 0 显示主导航 shows；refreshLibraries 动态刷新', async () => {
    document.documentElement.dataset.localOnlyUi = '1';
    const store = createSettingsStore('test', { sidebarOrder: ['', 'performers'] });
    const navTo = vi.fn();
    const selectLibrary = vi.fn((id: string, name?: string) => { setCurrentLibrary(id, name || '') });
    const drawer = document.createElement('aside');
    const scroll = document.createElement('div');
    drawer.append(scroll);
    document.body.append(drawer);
    const host: SidebarHost = {
      scroll, store, navCatalog: [['', '首页', 'home'], ['performers', '演员', 'user']],
      navOn: (key) => key === '', navHref: (key) => (key ? `/${key}` : '/'),
      navTo, navToTop: vi.fn(), openDrawer: vi.fn(), selectLibrary,
      chrome: () => null, toggleChip: vi.fn(), setDuration: vi.fn(), openFollowTag: vi.fn(),
      selectFollowTag: vi.fn(), selectFollowProvider: vi.fn(), setFollowDuration: vi.fn(), attached: vi.fn(),
    };
    configureSidebar(host);

    publishLibraries([{ id: 'lib-clips', name: '短视频库', icon: 'video', series_count: 0 }]);
    const mounted = await mountRoot(<SidebarSurface />);
    expect(mounted.host.querySelector('[data-sidebar-anime-wall]')).toBeNull();
    expect(mounted.host.querySelector('[data-nav="shows"]')).toBeNull();

    // 通过共享 refreshLibraries 刷新 /api/libraries 后，主导航动态出现 shows
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, status: 200, json: async () => ({ libraries: SAMPLE_LIBRARIES }),
    })));
    await act(async () => { await refreshLibraries() });
    expect(queryClient.getQueryData(LIBRARIES_QUERY_KEY)).toEqual(SAMPLE_LIBRARIES);
    expect(publishedLibraries()).toEqual(SAMPLE_LIBRARIES);
    const navKeys = [...mounted.host.querySelectorAll<HTMLElement>('[data-sidebar-nav] [data-nav]')]
      .map((el) => el.dataset.nav);
    expect(navKeys).toEqual(['', 'shows', 'performers']);
    await click(mounted.host.querySelector('[data-nav="shows"]'));
    expect(navTo).toHaveBeenCalledWith('shows');

    const libBtns = [...mounted.host.querySelectorAll<HTMLElement>('[data-sidebar-libraries] [data-sidebar-lib-item]')];
    expect(libBtns.map((el) => el.dataset.libraryId ?? '')).toEqual(['', 'lib-anime', 'lib-drama', 'lib-clips']);
    await click(libBtns[1]);
    expect(selectLibrary).toHaveBeenCalledWith('lib-anime', '二次元动画');
    expect(libBtns[1]?.getAttribute('aria-current')).toBe('page');
    await mounted.unmount();
  });

  it('ShowsPage 展示海报墙、版本化海报 URL、库 Tab、状态筛选、零剧集库与未知库 ID 显式守卫', async () => {
    expect(seriesWatchStatus(SAMPLE_SERIES[0]!)).toBe('watching');
    expect(seriesWatchStatus(SAMPLE_SERIES[1]!)).toBe('unwatched');
    expect(seriesWatchStatus(SAMPLE_SERIES[2]!)).toBe('completed');

    publishLibraries(SAMPLE_LIBRARIES);
    const fetcher = vi.fn(async (url: string) => {
      if (url.startsWith('/api/anime/series')) {
        return { ok: true, status: 200, json: async () => ({ series: SAMPLE_SERIES }) };
      }
      return { ok: true, status: 200, json: async () => ({ libraries: SAMPLE_LIBRARIES }) };
    });
    vi.stubGlobal('fetch', fetcher);

    // 1) 零剧集库：0 次请求 /api/anime/series 并展示显式空态
    await prefetchShows(new AbortController().signal, 'lib-clips');
    expect(fetcher).not.toHaveBeenCalled();
    const zeroMounted = await mountRoot(
      <QueryClientProvider client={queryClient}>
        <ShowsPage initialLibrary="lib-clips" openItem={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(zeroMounted.host.querySelector('[data-shows-zero-library]')).not.toBeNull();
    expect(fetcher).not.toHaveBeenCalled();
    await zeroMounted.unmount();

    // 2) 未知库 ID：0 次请求且展示明确未知库提示，不静默回退全库
    await prefetchShows(new AbortController().signal, 'nonexistent-lib');
    expect(fetcher).not.toHaveBeenCalled();
    const unknownMounted = await mountRoot(
      <QueryClientProvider client={queryClient}>
        <ShowsPage initialLibrary="nonexistent-lib" openItem={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(unknownMounted.host.querySelector('[data-shows-unknown-library]')).not.toBeNull();
    expect(fetcher).not.toHaveBeenCalled();
    await unknownMounted.unmount();

    // 3) 正常全部剧集视图：海报墙 + 版本化海报 URL + 库 Tab + 观看状态筛选 + 点击打开详情
    const openItem = vi.fn();
    const mounted = await mountRoot(
      <QueryClientProvider client={queryClient}>
        <ShowsPage openItem={openItem} />
      </QueryClientProvider>,
    );
    await act(async () => { await settle() });

    expect(mounted.host.querySelector('[data-shows-page]')).not.toBeNull();
    expect(mounted.host.querySelector('[data-media-grid]')).toBeNull();
    const allCards = () => [...mounted.host.querySelectorAll<HTMLElement>('[data-anime-wall-card]')];
    await vi.waitFor(() => { expect(allCards()).toHaveLength(3) });
    // 带 poster_version 的海报附带 &v= 供后端下发 immutable
    const firstPoster = allCards()[0]?.querySelector<HTMLImageElement>('img');
    expect(firstPoster?.getAttribute('src')).toBe('/poster?id=101&c=4&v=ver101');

    const libTabs = [...mounted.host.querySelectorAll<HTMLElement>('[data-library-tab]')];
    expect(libTabs.map((el) => el.dataset.libraryTab)).toEqual(['', 'lib-anime', 'lib-drama']);

    await click(libTabs[1]);
    expect(allCards().map((el) => el.dataset.seriesKey)).toEqual(['demo-anime-a', 'demo-anime-b']);

    await click(mounted.host.querySelector('[data-shows-status-pill][data-status="watching"]'));
    expect(allCards().map((el) => el.dataset.seriesKey)).toEqual(['demo-anime-a']);

    await click(mounted.host.querySelector('[data-shows-status-pill][data-status="unwatched"]'));
    expect(allCards().map((el) => el.dataset.seriesKey)).toEqual(['demo-anime-b']);

    await click(libTabs[0]);
    await click(mounted.host.querySelector('[data-shows-status-pill][data-status="completed"]'));
    expect(allCards().map((el) => el.dataset.seriesKey)).toEqual(['demo-drama-c']);

    await click(allCards()[0]);
    expect(openItem).toHaveBeenCalledWith(201);
    await mounted.unmount();
  });

  it('ShowsMatch 切库 Tab 时同步更新路由参数并结算同页导航锚定，支持前进后退切换 Tab', async () => {
    const [{ RouterRoot }, { prefetchManagedRoute }, { connectManagedRoutes, shellNavigate }, { writeShell }] = await Promise.all([
      import('../../src/react/router/router'),
      import('../../src/react/router/managed-routes'),
      import('../../src/history'),
      import('../../src/shell/index'),
    ]);
    const stats = document.createElement('section');
    stats.id = 'stats';
    document.body.append(stats);
    publishLibraries(SAMPLE_LIBRARIES);
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, status: 200, json: async () => ({ series: SAMPLE_SERIES }),
    })));
    connectManagedRoutes(Promise.resolve(prefetchManagedRoute));
    window.history.replaceState(null, '', '/shows');
    peachHistory.replace('/shows');
    writeShell({ pageOpens: 1 });
    const actions = {
      openItem: vi.fn(), openEntity: vi.fn(), openTag: vi.fn(), openTasteSignal: vi.fn(),
      navigate: vi.fn(), playSavedFilter: vi.fn(), openManage: vi.fn(), managePath: vi.fn(() => ''),
      openFollow: vi.fn(), receipt: vi.fn(), toast: vi.fn(), failure: vi.fn(),
      revealSource: vi.fn(async () => ''), reopenTutorial: vi.fn(async () => {}),
      routeReview: vi.fn(), routeFollowManage: vi.fn(), saveFollowPreference: vi.fn(),
      srcBadge: () => '', routeIndex: vi.fn(), savePeopleLayout: vi.fn(), exitSelectMode: vi.fn(),
      personAvatar: vi.fn(() => ({ html: '', face: '' })), authorAvatar: vi.fn(() => ''),
      showIndexTags: vi.fn(), openFollowAuthor: vi.fn(), openFollowTag: vi.fn(), openPlaylist: vi.fn(),
      canFlip: vi.fn(() => true), surfaceChanged: vi.fn(), clearSearch: vi.fn(), openImmerse: vi.fn(),
      openOverlay: vi.fn(), closeStage: vi.fn(), grid: {} as never,
    };
    const mounted = await mountRoot(<RouterRoot actions={actions} />);
    await vi.waitFor(() => {
      expect(stats.querySelectorAll('[data-anime-wall-card]')).toHaveLength(3);
    });
    // 点击「二次元动画」Tab 走 shellNavigate('/shows?library=lib-anime') 并结算导航
    await click(stats.querySelector('[data-library-tab="lib-anime"]'));
    await vi.waitFor(() => {
      expect([...stats.querySelectorAll<HTMLElement>('[data-anime-wall-card]')].map(el => el.dataset.seriesKey))
        .toEqual(['demo-anime-a', 'demo-anime-b']);
    });
    expect(location.search).toBe('?library=lib-anime');
    // 模拟浏览器回退到 `/shows`
    await act(async () => { shellNavigate('/shows') });
    await vi.waitFor(() => {
      expect(stats.querySelectorAll('[data-anime-wall-card]')).toHaveLength(3);
    });
    await mounted.unmount();
  });

  it('切库期间 pinned library 隔离旧 seed 与新库（含全部媒体库出站防注入），且版本化海报与直达零剧集 /shows 守卫生效', () => {
    setCurrentLibrary('lib-drama');
    // 即使全局 currentLibraryId() 已切到 lib-drama，pinned library 仍保持旧快照口径，绝不拼出混血查询
    expect(catalogParams({ seed: '11111', sort: 'seed' }, true, 'lib-anime'))
      .toContain('library=lib-anime');
    expect(catalogParams({ seed: '11111', sort: 'seed' }, true, ''))
      .not.toContain('library=');
    // 出站请求对全部媒体库（''）显式带 `library=`，阻止 libraryScopedPath 注入新会话库 ID
    const allLibQuery = new URLSearchParams(catalogParams({ seed: '11111', sort: 'seed' }, true, ''));
    applyPinnedLibrary(allLibQuery, '');
    expect(libraryScopedPath(`/api/items?${allLibQuery}`)).toContain('library=');
    expect(libraryScopedPath(`/api/items?${allLibQuery}`)).not.toContain('lib-drama');
    const allLibShorts = shortsParams({ seed: '11111', sort: 'seed' }, 0, 18, '');
    expect(libraryScopedPath(`/api/items?${allLibShorts}`)).not.toContain('lib-drama');
    // 海报版本化 URL
    expect(posterCellUrl({ id: 77, poster_version: 'abc123' })).toBe('/poster?id=77&c=4&v=abc123');
    expect(posterCellUrl({ id: 77 })).toBe('/poster?id=77&c=4');
    // 冷启动未拿到 libraries 列表前：指定 ?library= 时暂缓请求 /api/anime/series，全库 /shows 仍并行拉取
    expect(shouldFetchShows('lib-clips', null)).toBe(false);
    expect(shouldFetchShows('', null)).toBe(true);
    expect(shouldFetchShows('lib-anime', SAMPLE_LIBRARIES)).toBe(true);
    expect(shouldFetchShows('lib-clips', SAMPLE_LIBRARIES)).toBe(false);
  });
});
