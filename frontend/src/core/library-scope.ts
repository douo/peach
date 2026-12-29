/** 当前会话选中的媒体库 ID，空串代表全部媒体库。 */
export function currentLibraryId(): string {
  try {
    return typeof sessionStorage !== 'undefined' ? (sessionStorage.getItem('peach.library') || '') : '';
  } catch {
    return '';
  }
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
