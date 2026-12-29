/** 离线纯本地单机精简模式（服务端在 `PEACH_LOCAL_ONLY_UI=1` 时向 `<html>` 注入 `data-local-only-ui="1"`）。 */
export function isLocalOnlyUi(): boolean {
  if (typeof document === 'undefined') return false;
  return document.documentElement.dataset.localOnlyUi === '1';
}
