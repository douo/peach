/* 多季番剧选集面板：季切换、集数卡片/进度条、已看标记、Next Up 续播与自动连播开关。 */
import { useEffect, useMemo, useState } from 'react';
import { fmtDur } from '@peach/legacy/core';

import { apiGet } from '../../api';
import { t } from '../../i18n';
import './anime-episodes.css';

export interface AnimeEpisodeRow {
  asset_id: number;
  season_number: number;
  episode_number: number | null;
  label: string;
  title: string;
  kind: string;
  filename: string;
  duration: number | null;
  width: number | null;
  height: number | null;
  size: number | null;
  play_count: number;
  watched: boolean;
  progress: number;
  current: boolean;
}

export interface AnimeSeasonGroup {
  season_number: number;
  title: string;
  episodes: AnimeEpisodeRow[];
}

export interface AnimeEpisodesPayload {
  is_series: boolean;
  series_key?: string;
  series_title?: string;
  original_title?: string;
  current_asset_id?: number;
  current_season?: number;
  total_episodes?: number;
  main_episodes?: number;
  watched_count?: number;
  prev_episode?: AnimeEpisodeRow | null;
  next_episode?: AnimeEpisodeRow | null;
  next_up?: AnimeEpisodeRow | null;
  seasons?: AnimeSeasonGroup[];
}

const AUTOPLAY_STORAGE_KEY = 'peach.anime.autoplay-next.v1';

export function readAnimeAutoplay(): boolean {
  try {
    const raw = localStorage.getItem(AUTOPLAY_STORAGE_KEY);
    return raw === null ? true : raw === '1';
  } catch {
    return true;
  }
}

export function writeAnimeAutoplay(enabled: boolean): void {
  try {
    localStorage.setItem(AUTOPLAY_STORAGE_KEY, enabled ? '1' : '0');
  } catch { /* ignore */ }
}

export const animeEpisodesKey = (assetId: number) => ['anime-episodes', assetId] as const;

export function fetchAnimeEpisodes(assetId: number, signal?: AbortSignal): Promise<AnimeEpisodesPayload> {
  return apiGet<AnimeEpisodesPayload>(`/api/assets/${assetId}/anime-episodes`, signal);
}

export function AnimeEpisodesPanel({
  data,
  autoplayNext,
  onToggleAutoplay,
  onSelectEpisode,
}: {
  data: AnimeEpisodesPayload;
  autoplayNext: boolean;
  onToggleAutoplay(enabled: boolean): void;
  onSelectEpisode(assetId: number, autoplay?: boolean): void;
}) {
  const seasons = data.seasons || [];
  const defaultSeason = data.current_season ?? seasons[0]?.season_number ?? 1;
  const [selectedSeason, setSelectedSeason] = useState<number>(defaultSeason);

  useEffect(() => {
    setSelectedSeason(data.current_season ?? seasons[0]?.season_number ?? 1);
  }, [data.current_asset_id, data.current_season]);

  const activeSeason = useMemo(
    () => seasons.find((s) => s.season_number === selectedSeason) || seasons[0],
    [seasons, selectedSeason],
  );

  if (!data.is_series || !seasons.length || !activeSeason) return null;

  const quickTarget = data.next_episode || (data.next_up && data.next_up.asset_id !== data.current_asset_id ? data.next_up : null);
  const quickLabel = data.next_episode
    ? t('catalog:animeEpisodes.nextEpisode', { label: data.next_episode.label })
    : quickTarget
      ? t('catalog:animeEpisodes.resumeEpisode', { label: quickTarget.label })
      : '';

  return (
    <section className="peach-anime-episodes" data-anime-episodes="" aria-label={t('catalog:animeEpisodes.panelLabel')}>
      <div className="peach-anime-episodes-head">
        <div className="peach-anime-episodes-heading">
          <h4 className="peach-anime-episodes-title">{data.series_title}</h4>
          <span className="peach-anime-episodes-stats mono">
            {data.main_episodes
              ? t('catalog:animeEpisodes.mainProgress', { watched: data.watched_count ?? 0, total: data.main_episodes })
              : t('catalog:animeEpisodes.totalEpisodes', { count: data.total_episodes ?? 0 })}
            {seasons.length > 1 ? t('catalog:animeEpisodes.seasonGroupsSuffix', { count: seasons.length }) : ''}
          </span>
        </div>
        <div className="peach-anime-episodes-actions">
          {data.prev_episode ? (
            <button
              type="button"
              className="peach-anime-nav-btn"
              data-anime-prev=""
              onClick={() => onSelectEpisode(data.prev_episode!.asset_id, true)}
            >
              {t('catalog:animeEpisodes.prevEpisode')}
            </button>
          ) : null}
          {quickTarget ? (
            <button
              type="button"
              className="peach-anime-nav-btn peach-anime-nav-primary"
              data-anime-next=""
              onClick={() => onSelectEpisode(quickTarget.asset_id, true)}
            >
              {quickLabel}
            </button>
          ) : null}
          <label className="peach-anime-autoplay-toggle">
            <input
              type="checkbox"
              checked={autoplayNext}
              onChange={(event) => onToggleAutoplay(event.target.checked)}
            />
            <span>{t('catalog:animeEpisodes.autoplayNext')}</span>
          </label>
        </div>
      </div>

      {seasons.length > 1 ? (
        <div className="peach-anime-season-tabs" role="tablist" aria-label={t('catalog:animeEpisodes.seasonSelect')}>
          {seasons.map((season) => {
            const active = season.season_number === activeSeason.season_number;
            const watchedInSeason = season.episodes.filter((ep) => ep.watched).length;
            return (
              <button
                key={season.season_number}
                type="button"
                role="tab"
                aria-selected={active}
                className="peach-anime-season-tab"
                data-season-tab={season.season_number}
                data-active={active ? '' : undefined}
                onClick={() => setSelectedSeason(season.season_number)}
              >
                <span>{season.title}</span>
                <small className="mono">{watchedInSeason > 0 ? `${watchedInSeason}/` : ''}{season.episodes.length}</small>
              </button>
            );
          })}
        </div>
      ) : null}

      <div className="peach-anime-episode-grid" role="list">
        {activeSeason.episodes.map((ep) => {
          const pct = Math.round(Math.max(0, Math.min(1, ep.progress || 0)) * 100);
          return (
            <button
              key={ep.asset_id}
              type="button"
              role="listitem"
              className="peach-anime-ep-card"
              data-anime-ep={ep.asset_id}
              data-current={ep.current ? '' : undefined}
              data-watched={ep.watched ? '' : undefined}
              aria-current={ep.current ? 'true' : undefined}
              title={ep.filename}
              onClick={() => {
                if (!ep.current) onSelectEpisode(ep.asset_id, true);
              }}
            >
              <span className="peach-anime-ep-top">
                <span className="peach-anime-ep-badge mono">{ep.label}</span>
                {ep.watched
                  ? <span className="peach-anime-ep-watched" title={t('catalog:animeEpisodes.watched')}>{t('catalog:animeEpisodes.watched')}</span>
                  : null}
                {ep.duration && ep.duration > 0 ? (
                  <span className="peach-anime-ep-dur mono">{fmtDur(ep.duration)}</span>
                ) : null}
              </span>
              <span className="peach-anime-ep-title">{ep.title}</span>
              {pct > 0 ? (
                <span className="peach-anime-ep-bar" aria-hidden="true">
                  <i style={{ width: `${pct}%` }} />
                </span>
              ) : null}
            </button>
          );
        })}
      </div>
    </section>
  );
}
