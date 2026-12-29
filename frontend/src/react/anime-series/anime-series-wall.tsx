import { useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { shellNavigate } from '@peach/history';
import { apiGet } from '../../api';
import { currentLibraryId } from '../../core/library-scope';
import { t } from '../../i18n';
import { fetchLibraries, LIBRARIES_QUERY_KEY, onLibraries, publishedLibraries, totalSeriesCount, type LibraryRow } from '../../library-catalog';
import { queryClient } from '../query';
import { Icon } from '../settings-panel/icon';
import './anime-series-wall.css';

export interface AnimeSeriesSummary {
  series_key: string;
  series_title: string;
  original_title: string;
  library_id?: string;
  library_name?: string;
  total_episodes: number;
  main_episodes: number;
  watched_count: number;
  season_count: number;
  first_asset_id: number;
  poster_asset_id: number;
  poster_version?: string;
  next_up_asset_id: number;
  next_up_label: string;
}

export interface AnimeSeriesListResponse {
  series: AnimeSeriesSummary[];
}

export type SeriesWatchStatus = 'watching' | 'unwatched' | 'completed';
export type SeriesStatusFilter = 'all' | SeriesWatchStatus;

// i18n-exempt: 匹配用户自定义媒体库名称的动画关键词
const ANIME_LIBRARY_NAME_RE = /动画|动漫|番剧|番组|二次元|anime|bangumi/i;

/** 按媒体库名称区分动画库与非动画影视库的剧集横幅文案。 */
export function seriesBannerCopy(libraryName: string, seriesCount: number): {
  isAnime: boolean;
  summary: string;
  action: string;
  fullText: string;
} {
  const isAnime = ANIME_LIBRARY_NAME_RE.test(libraryName || '');
  const summary = isAnime
    ? t('catalog:shows.bannerAnimeSummary', { count: seriesCount })
    : t('catalog:shows.bannerDramaSummary', { count: seriesCount });
  const action = isAnime
    ? t('catalog:shows.bannerAnimeAction')
    : t('catalog:shows.bannerDramaAction');
  return { isAnime, summary, action, fullText: `${summary} · ${action} →` };
}

/** 计算单部番组/剧集的观看状态。 */
export function seriesWatchStatus(series: Pick<AnimeSeriesSummary, 'watched_count' | 'main_episodes'>): SeriesWatchStatus {
  const watched = Number(series.watched_count) || 0;
  const main = Number(series.main_episodes) || 0;
  if (main > 0 && watched >= main) return 'completed';
  if (watched > 0) return 'watching';
  return 'unwatched';
}

export function animeSeriesListKey(library: string) {
  return ['anime-series-list', library] as const;
}

export function fetchAnimeSeriesList(library: string, signal?: AbortSignal): Promise<AnimeSeriesListResponse> {
  // 显式传 `library=` 时跳过 `libraryScopedPath` 自动补库，确保专属剧集页能拿到全库合集。
  const qs = `?library=${encodeURIComponent(library)}`;
  return apiGet<AnimeSeriesListResponse>(`/api/anime/series${qs}`, signal);
}

export function fetchAllAnimeSeries(signal?: AbortSignal): Promise<AnimeSeriesListResponse> {
  return fetchAnimeSeriesList('', signal);
}

/** 判定在当前已知媒体库元信息下是否需要请求 `/api/anime/series`。
 *  当指定了 `library` 且尚未拿到 `/api/libraries` 列表时暂缓请求，等库清单落定后再按 `series_count > 0` 决定，
 *  避免直达 `/shows?library=<零剧集库>` 时提前发一次多余查询。 */
export function shouldFetchShows(library: string, libraries: readonly LibraryRow[] | null): boolean {
  if (!libraries) return !library;
  if (library) {
    const target = libraries.find(row => row.id === library);
    if (!target) return false;
    return (Number(target.series_count) || 0) > 0;
  }
  return totalSeriesCount(libraries) > 0;
}

export async function prefetchShows(signal: AbortSignal, library = ''): Promise<void> {
  if (!shouldFetchShows(library, publishedLibraries())) return;
  await queryClient.prefetchQuery({
    queryKey: animeSeriesListKey(''),
    queryFn: () => fetchAllAnimeSeries(signal),
    staleTime: 60_000,
  });
}

function seriesPosterSrc(series: AnimeSeriesSummary): string {
  const base = `/poster?id=${series.poster_asset_id}&c=4`;
  return series.poster_version ? `${base}&v=${encodeURIComponent(series.poster_version)}` : base;
}

function SeriesPosterCard({
  series,
  showLibraryBadge,
  onOpen,
}: {
  series: AnimeSeriesSummary;
  showLibraryBadge?: boolean;
  onOpen(assetId: number): void;
}) {
  const spCount = Math.max(0, series.total_episodes - series.main_episodes);
  const pct = series.main_episodes > 0
    ? Math.min(100, Math.round((series.watched_count / series.main_episodes) * 100))
    : 0;
  const status = seriesWatchStatus(series);
  const actionLabel = status === 'completed'
    ? t('catalog:shows.statusCompleted')
    : series.next_up_label
      ? (status === 'watching'
        ? t('catalog:shows.continueWatching', { label: series.next_up_label })
        : t('catalog:shows.startWatching', { label: series.next_up_label }))
      : '';
  const badgeLabel = series.season_count > 1
    ? t('catalog:shows.seasonEpisodes', { seasons: series.season_count, episodes: series.main_episodes })
    : t('catalog:shows.episodesOnly', { episodes: series.main_episodes, count: series.main_episodes });
  return (
    <button
      type="button"
      data-anime-wall-card=""
      data-series-key={series.series_key}
      data-series-status={status}
      title={`${series.series_title}${series.original_title ? ` · ${series.original_title}` : ''}`}
      onClick={() => onOpen(series.next_up_asset_id || series.first_asset_id)}
    >
      <div data-anime-wall-poster="">
        <img
          src={seriesPosterSrc(series)}
          alt={series.series_title}
          loading="lazy"
          decoding="async"
        />
        <span data-anime-wall-badge="">{badgeLabel}</span>
        {showLibraryBadge && series.library_name ? (
          <span data-anime-wall-lib="">{series.library_name}</span>
        ) : null}
        {actionLabel ? (
          <span data-anime-wall-next="" data-completed={status === 'completed' ? '' : undefined}>{actionLabel}</span>
        ) : null}
        {pct > 0 ? (
          <span data-anime-wall-bar="">
            <span style={{ width: `${pct}%` }} />
          </span>
        ) : null}
      </div>
      <div data-anime-wall-info="">
        <div data-anime-wall-name="">{series.series_title}</div>
        <div data-anime-wall-sub="">
          {t('catalog:shows.watchedProgress', { watched: series.watched_count, total: series.main_episodes })}
          {spCount > 0 ? t('catalog:shows.extrasSuffix', { count: spCount }) : ''}
        </div>
      </div>
    </button>
  );
}

/** 单媒体库首页顶部的轻量剧集/番组入口条：零额外请求，点击一键切入对应库筛选好的纯净合集视图。 */
export function LibrarySeriesBanner({
  library,
  onOpen,
}: {
  library: LibraryRow;
  onOpen(libraryId: string): void;
}) {
  const count = Number(library.series_count) || 0;
  if (count <= 0) return null;
  const copy = seriesBannerCopy(library.name, count);
  return (
    <div data-library-series-banner="">
      <button
        type="button"
        data-library-series-banner-btn=""
        onClick={() => onOpen(library.id)}
      >
        <span data-library-series-banner-left="">
          <Icon name="file-stack" />
          <span data-library-series-banner-text="">{copy.summary}</span>
        </span>
        <span data-library-series-banner-cta="">{copy.action} →</span>
      </button>
    </div>
  );
}

function statusOptions(): readonly { key: SeriesStatusFilter; label: string }[] {
  return [
    { key: 'all', label: t('catalog:shows.statusAll') },
    { key: 'watching', label: t('catalog:shows.statusWatching') },
    { key: 'unwatched', label: t('catalog:shows.statusUnwatched') },
    { key: 'completed', label: t('catalog:shows.statusCompleted') },
  ];
}

/** 纯净的专属番组 / 剧集合集视图（`/shows`）：默认全展开海报墙，顶部提供所属媒体库与观看状态筛选。 */
export function ShowsPage({
  initialLibrary = '',
  openItem,
}: {
  initialLibrary?: string;
  openItem(assetId: number): void;
}) {
  const [selectedLib, setSelectedLib] = useState(initialLibrary);
  const [statusFilter, setStatusFilter] = useState<SeriesStatusFilter>('all');
  const [libraries, setLibraries] = useState<readonly LibraryRow[] | null>(() => publishedLibraries());

  useEffect(() => {
    setSelectedLib(initialLibrary);
  }, [initialLibrary]);

  useEffect(() => {
    setLibraries(publishedLibraries());
    return onLibraries(rows => setLibraries(rows));
  }, []);

  const librariesQuery = useQuery({
    queryKey: LIBRARIES_QUERY_KEY,
    queryFn: ({ signal }) => fetchLibraries(signal),
    staleTime: 60_000,
    enabled: libraries === null,
  });

  const matchedLibrary = selectedLib && libraries
    ? libraries.find(row => row.id === selectedLib) ?? null
    : null;
  const waitingLibraries = Boolean(selectedLib && libraries === null && !librariesQuery.isError);
  const unknownLibrary = Boolean(selectedLib && libraries !== null && matchedLibrary === null);
  const zeroSeriesLibrary = Boolean(selectedLib && matchedLibrary !== null && (Number(matchedLibrary.series_count) || 0) <= 0);
  const fetchEnabled = shouldFetchShows(selectedLib, libraries);

  const query = useQuery({
    queryKey: animeSeriesListKey(''),
    queryFn: ({ signal }) => fetchAllAnimeSeries(signal),
    staleTime: 60_000,
    enabled: fetchEnabled,
  });

  const allSeries = fetchEnabled ? (query.data?.series || []) : [];

  const libraryTabs = useMemo(() => {
    const counts = new Map<string, { id: string; name: string; count: number }>();
    for (const item of allSeries) {
      const id = item.library_id || '';
      if (!id) continue;
      const existing = counts.get(id);
      if (existing) existing.count += 1;
      else counts.set(id, { id, name: item.library_name || id, count: 1 });
    }
    const ordered: { id: string; name: string; count: number }[] = [];
    if (libraries?.length) {
      for (const lib of libraries) {
        const hit = counts.get(lib.id);
        if (hit) {
          ordered.push({ id: lib.id, name: lib.name || hit.name, count: hit.count });
          counts.delete(lib.id);
        }
      }
    }
    for (const rest of counts.values()) ordered.push(rest);
    return [{ id: '', name: t('catalog:shows.all'), count: allSeries.length }, ...ordered];
  }, [allSeries, libraries]);

  const effectiveLib = unknownLibrary || zeroSeriesLibrary ? selectedLib : selectedLib;

  const libFiltered = useMemo(
    () => (effectiveLib ? allSeries.filter(item => item.library_id === effectiveLib) : allSeries),
    [allSeries, effectiveLib],
  );

  const statusCounts = useMemo(() => {
    const counts: Record<SeriesStatusFilter, number> = { all: libFiltered.length, watching: 0, unwatched: 0, completed: 0 };
    for (const item of libFiltered) counts[seriesWatchStatus(item)] += 1;
    return counts;
  }, [libFiltered]);

  const visible = useMemo(
    () => (statusFilter === 'all' ? libFiltered : libFiltered.filter(item => seriesWatchStatus(item) === statusFilter)),
    [libFiltered, statusFilter],
  );

  const totalEpisodes = visible.reduce((sum, item) => sum + item.total_episodes, 0);
  const canViewAllLibraries = Boolean(selectedLib && (libraries === null || totalSeriesCount(libraries) > 0));

  const chooseLibrary = (libId: string) => {
    setSelectedLib(libId);
    const nextPath = libId ? `/shows?library=${encodeURIComponent(libId)}` : '/shows';
    if (typeof location !== 'undefined' && `${location.pathname}${location.search}` !== nextPath) {
      shellNavigate(nextPath);
    }
  };

  return (
    <section data-shows-page="" aria-label={t('catalog:shows.ariaLabel')}>
      <header data-shows-header="">
        <div data-shows-title-row="">
          <h2 data-shows-title="">{t('catalog:shows.title')}</h2>
          <span data-anime-wall-meta="">
            {t('catalog:shows.metaSummary', { shows: visible.length, episodes: totalEpisodes })}
          </span>
        </div>

        <div data-shows-controls="">
          {libraryTabs.length > 1 ? (
            <div data-shows-lib-tabs="" role="tablist" aria-label={t('catalog:shows.filterByLibrary')}>
              {libraryTabs.map(tab => (
                <button
                  key={tab.id || '__all__'}
                  type="button"
                  role="tab"
                  data-shows-tab=""
                  data-library-tab={tab.id}
                  aria-selected={effectiveLib === tab.id}
                  onClick={() => chooseLibrary(tab.id)}
                >
                  <span>{tab.name}</span>
                  <span data-shows-tab-count="">({tab.count})</span>
                </button>
              ))}
            </div>
          ) : null}

          <div data-shows-status-tabs="" role="group" aria-label={t('catalog:shows.filterByStatus')}>
            {statusOptions().map(option => (
              <button
                key={option.key}
                type="button"
                data-shows-status-pill=""
                data-status={option.key}
                aria-pressed={statusFilter === option.key}
                onClick={() => setStatusFilter(option.key)}
              >
                <span>{option.label}</span>
                {statusCounts[option.key] > 0 ? (
                  <span data-shows-tab-count="">{statusCounts[option.key]}</span>
                ) : null}
              </button>
            ))}
          </div>
        </div>
      </header>

      {waitingLibraries ? (
        <div data-shows-empty="">{t('catalog:shows.loading')}</div>
      ) : selectedLib && libraries === null && librariesQuery.isError ? (
        <div data-shows-empty="">
          <p>{t('catalog:shows.loadFailed')}</p>
          <button type="button" data-anime-wall-btn="" onClick={() => void librariesQuery.refetch()}>
            {t('catalog:shows.retry')}
          </button>
        </div>
      ) : unknownLibrary ? (
        <div data-shows-empty="" data-shows-unknown-library="">
          <p>{t('catalog:shows.unknownLibrary')}</p>
          {canViewAllLibraries ? (
            <button type="button" data-anime-wall-btn="" onClick={() => chooseLibrary('')}>
              {t('catalog:shows.viewAllLibraries')}
            </button>
          ) : null}
        </div>
      ) : zeroSeriesLibrary ? (
        <div data-shows-empty="" data-shows-zero-library="">
          <p>{t('catalog:shows.emptyLibrary')}</p>
          {canViewAllLibraries ? (
            <button type="button" data-anime-wall-btn="" onClick={() => chooseLibrary('')}>
              {t('catalog:shows.viewAllLibraries')}
            </button>
          ) : null}
        </div>
      ) : fetchEnabled && query.isPending ? (
        <div data-shows-empty="">{t('catalog:shows.loading')}</div>
      ) : fetchEnabled && query.isError ? (
        <div data-shows-empty="">
          <p>{t('catalog:shows.loadFailed')}</p>
          <button type="button" data-anime-wall-btn="" onClick={() => void query.refetch()}>
            {t('catalog:shows.retry')}
          </button>
        </div>
      ) : !visible.length ? (
        <div data-shows-empty="">
          <p>
            {allSeries.length
              ? t('catalog:shows.emptyFiltered')
              : selectedLib
                ? t('catalog:shows.emptyLibrary')
                : t('catalog:shows.emptyAll')}
          </p>
          {statusFilter !== 'all' ? (
            <button type="button" data-anime-wall-btn="" onClick={() => setStatusFilter('all')}>
              {t('catalog:shows.viewAllStatus')}
            </button>
          ) : canViewAllLibraries ? (
            <button type="button" data-anime-wall-btn="" onClick={() => chooseLibrary('')}>
              {t('catalog:shows.viewAllLibraries')}
            </button>
          ) : null}
        </div>
      ) : (
        <div data-anime-wall-grid="" data-shows-grid="">
          {visible.map(series => (
            <SeriesPosterCard
              key={series.series_key}
              series={series}
              showLibraryBadge={!effectiveLib && libraryTabs.length > 2}
              onOpen={openItem}
            />
          ))}
        </div>
      )}
    </section>
  );
}

/** 独立可复用的紧凑合集墙组件（保留供按需嵌入使用）。 */
export function AnimeSeriesWall({
  library,
  defaultExpanded = false,
  onOpenSeries,
}: {
  library?: string;
  defaultExpanded?: boolean;
  onOpenSeries(assetId: number, autoplay?: boolean): void;
}) {
  const activeLib = library ?? currentLibraryId();
  const [expanded, setExpanded] = useState(defaultExpanded);
  const [collapsed, setCollapsed] = useState(false);

  const query = useQuery({
    queryKey: animeSeriesListKey(activeLib),
    queryFn: ({ signal }) => fetchAnimeSeriesList(activeLib, signal),
    staleTime: 60_000,
  });

  const list = query.data?.series || [];
  if (!list.length) return null;

  const visible = expanded ? list : list.slice(0, 8);
  const totalEpisodes = list.reduce((sum, item) => sum + item.total_episodes, 0);

  return (
    <section data-anime-series-wall="" aria-label={t('catalog:shows.wallTitle')}>
      <div data-anime-wall-head="">
        <div data-anime-wall-title-wrap="">
          <h3 data-anime-wall-title="">{t('catalog:shows.wallTitle')}</h3>
          <span data-anime-wall-meta="">
            {t('catalog:shows.metaSummary', { shows: list.length, episodes: totalEpisodes })}
          </span>
        </div>
        <div data-anime-wall-actions="">
          {list.length > 8 && !collapsed ? (
            <button
              type="button"
              data-anime-wall-btn=""
              onClick={() => setExpanded(v => !v)}
            >
              {expanded ? t('catalog:shows.collapsePart') : t('catalog:shows.expandAll', { count: list.length })}
            </button>
          ) : null}
          <button
            type="button"
            data-anime-wall-btn=""
            aria-expanded={!collapsed}
            onClick={() => setCollapsed(v => !v)}
          >
            {collapsed ? t('catalog:shows.expandWall') : t('catalog:shows.collapseWall')}
          </button>
        </div>
      </div>

      {!collapsed ? (
        <div data-anime-wall-grid="">
          {visible.map(series => (
            <SeriesPosterCard
              key={series.series_key}
              series={series}
              onOpen={id => onOpenSeries(id, false)}
            />
          ))}
        </div>
      ) : null}
    </section>
  );
}
