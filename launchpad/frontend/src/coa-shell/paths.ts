// The address prefixes of the data pages. They are
// COA's own paths, unchanged, so no page file needs a rewrite; none of them collides with a
// Launchpad route.
// Two of COA's addresses are not data pages: /identity
// and /profile are shown inside the console's Users page and "My access", and those
// addresses redirect there (App.tsx).
export const COA_PREFIXES = [
  "/namespaces",
  "/playground",
  "/mcp",
  "/system-health",
  "/query-history",
];

export function isCoaPath(pathname: string): boolean {
  return COA_PREFIXES.some((p) => pathname === p || pathname.startsWith(`${p}/`));
}
