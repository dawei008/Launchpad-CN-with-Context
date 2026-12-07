// Types for scripts/icon-policy.mjs, so the vitest guard in src/components can import it
// under `strict` without `allowJs`.

/** lucide export → the registry meaning that replaces it */
export declare const LUCIDE_DRAWN_BY_CLOUDSCAPE: Record<string, string>;
export declare function deniedLucideNames(): Map<string, string[]>;
export declare function deniedLucideDrawings(): Set<unknown>;
export declare function iconImportRules(): unknown[];
