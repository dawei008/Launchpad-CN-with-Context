/**
 * `/agents/new` deep links in the V2 console. A link that carries a creation intent
 * — `method=zip_runtime|container|byoc|harness` (a V2 hand-off), `gateway=` or
 * `skill=` (Registry "use in a new agent") — lands on the native wizard with the
 * same prefill. A bare `/agents/new` is the classic page's system-presets surface
 * (install / repair / uninstall the platform presets), which has no V2 twin yet:
 * `null` ⇒ keep rendering the classic page.
 */
export function classicAgentNewToV2(search: string): string | null {
  const params = new URLSearchParams(search);
  const next = new URLSearchParams({ view: "new" });
  let intent = false;
  for (const key of ["method", "gateway", "skill"]) {
    const value = params.get(key);
    if (value) {
      next.set(key, value);
      intent = true;
    }
  }
  return intent ? `/v2/agents?${next.toString()}` : null;
}

/** Where editing an agent happens in V2: the native `?view=edit` re-publish wizard. A
 *  system preset has nothing to edit — that view sends it to `SYSTEM_AGENTS_PATH`. */
export function v2EditPath(agent: { id: string }): string {
  return `/v2/agents?view=edit&id=${encodeURIComponent(agent.id)}`;
}

/** The system-presets page (install / repair / uninstall), a classic page in the V2 shell. */
export const SYSTEM_AGENTS_PATH = "/agents/new";
