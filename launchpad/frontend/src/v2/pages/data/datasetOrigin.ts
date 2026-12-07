import type { V2Dataset } from "../../../lib/api";

export const DATASET_ORIGINS = ["trace", "upload", "plan", "manual"] as const;

/** Where the items came from: observed trajectories ("trace"), a JSONL file the server
 *  recorded as such ("upload"), a generated evaluation plan ("plan" — its items carry the
 *  plan's provenance), else written by hand in the console ("manual"). */
export function datasetOrigin(ds: V2Dataset): (typeof DATASET_ORIGINS)[number] {
  const meta = (i: V2Dataset["items"][number]) => (i.metadata ?? {}) as { source?: string; launchpad_assets?: unknown };
  if (ds.items.some((i) => meta(i).source === "trace")) return "trace";
  if (ds.origin === "upload") return "upload";
  if (ds.items.some((i) => !!meta(i).launchpad_assets)) return "plan";
  return "manual";
}
