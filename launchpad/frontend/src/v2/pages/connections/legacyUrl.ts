/**
 * `/v2/my-connections` is the Connections page's `?view=mine` tab.
 * A bookmark or a link that names it keeps working: the query string rides
 * along, `view` is forced to `mine`.
 */
export function legacyMyConnectionsToV2(search: string): string {
  const params = new URLSearchParams(search);
  params.set("view", "mine");
  return `/v2/connections?${params.toString()}`;
}
