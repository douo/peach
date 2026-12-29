import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { apiGet } from '../../api';
import { currentLibraryId } from '../../core/library-scope';
import './anime-series-wall.css';

export interface AnimeSeriesSummary {
  series_key: string;
  series_title: string;
  original_title: string;
  total_episodes: number;
  main_episodes: number;
  watched_count: number;
  season_count: number;
  first_asset_id: number;
  poster_asset_id: number;
  next_up_asset_id: number;
  next_up_label: string;
}

export interface AnimeSeriesListResponse {
  series: AnimeSeriesSummary[];
}

export function animeSeriesListKey(library: string) {
  return ['anime-series-list', library] as const;
}

export function fetchAnimeSeriesList(library: string, signal?: AbortSignal): Promise<AnimeSeriesListResponse> {
  const qs = library ? `?library=${encodeURIComponent(library)}` : '';
  return apiGet<AnimeSeriesListResponse>(`/api/anime/series${qs}`, signal);
}

/** 番组合集海报墙：位于番剧/剧集媒体库顶部，或由侧栏「番组」一键展开聚焦，避免多季番组被平铺单集淹没。 */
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
    <section data-anime-series-wall="" aria-label="番组合集">
      <div data-anime-wall-head="">
        <div data-anime-wall-title-wrap="">
          <h3 data-anime-wall-title="">番组合集</h3>
          <span data-anime-wall-meta="">
            {list.length} 部 · {totalEpisodes} 集
          </span>
        </div>
        <div data-anime-wall-actions="">
          {list.length > 8 && !collapsed ? (
            <button
              type="button"
              data-anime-wall-btn=""
              onClick={() => setExpanded(v => !v)}
            >
              {expanded ? '收起部分' : `展开全部 (${list.length})`}
            </button>
          ) : null}
          <button
            type="button"
            data-anime-wall-btn=""
            aria-expanded={!collapsed}
            onClick={() => setCollapsed(v => !v)}
          >
            {collapsed ? '展开番组墙' : '折叠'}
          </button>
        </div>
      </div>

      {!collapsed ? (
        <div data-anime-wall-grid="">
          {visible.map(series => {
            const spCount = Math.max(0, series.total_episodes - series.main_episodes);
            const pct = series.main_episodes > 0
              ? Math.round((series.watched_count / series.main_episodes) * 100)
              : 0;
            return (
              <button
                key={series.series_key}
                type="button"
                data-anime-wall-card=""
                title={`${series.series_title}${series.original_title ? ` · ${series.original_title}` : ''}`}
                onClick={() => onOpenSeries(series.next_up_asset_id || series.first_asset_id, false)}
              >
                <div data-anime-wall-poster="">
                  <img
                    src={`/poster?id=${series.poster_asset_id}&c=4`}
                    alt={series.series_title}
                    loading="lazy"
                    decoding="async"
                  />
                  <span data-anime-wall-badge="">
                    {series.season_count > 1 ? `${series.season_count} 季 · ` : ''}
                    {series.main_episodes} 集
                  </span>
                  {series.next_up_label ? (
                    <span data-anime-wall-next="">续看 {series.next_up_label}</span>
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
                    已看 {series.watched_count}/{series.main_episodes} 集
                    {spCount > 0 ? ` · 含 ${spCount} 特典` : ''}
                  </div>
                </div>
              </button>
            );
          })}
        </div>
      ) : null}
    </section>
  );
}
