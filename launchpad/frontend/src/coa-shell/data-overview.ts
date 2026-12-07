// What the workbench shows of the data semantics centre: the data domains the signed-in
// person may see. ONE request — the first page of the data-domain list, the request the
// shell's own check makes (`data-entitlement.ts`) — through the same seam, with a time
// limit. The list carries everything shown (name, status, number of data sources, last
// change); nothing is asked per domain, and nothing is counted from the query history,
// which COA serves one domain and one page at a time.
//
// The workbench calls this only for somebody the shell found entitled (`open`): a person
// without a grant, and the built-in administrator, are never asked for.
import { dataFetch } from "../coa/auth/session";
import { compareTimesDesc } from "../lib/timestamps";
import { apiBase } from "./data-entitlement";

export interface DataDomain {
  id: string;
  /** the machine name (lowercase, hyphens) */
  name: string;
  displayName: string | null;
  /** COA's lifecycle state: ACTIVE, ARCHIVED, DELETING, DELETE_FAILED */
  status: string;
  sourceCount: number | null;
  updatedAt: string | null;
}

export interface DataOverview {
  /** the first page, newest change first, without the ones already deleted */
  domains: DataDomain[];
  /** COA said there is a further page: the numbers are a lower bound */
  more: boolean;
}

/** Why the list could not be read: the answer took too long, was not a success, or never
 *  came — or COA did not accept this person's sign-in, also when the request was sent once
 *  more (`dataFetch`): nothing to wait for, the person signs out and in again. */
export type DataOverviewFailure = "timeout" | "status" | "network" | "sign_in";

export class DataOverviewError extends Error {
  constructor(
    readonly kind: DataOverviewFailure,
    readonly status?: number,
  ) {
    super(kind === "status" ? `HTTP ${status}` : kind);
    this.name = "DataOverviewError";
  }
}

/** How long the workbench waits for COA before it says so and offers to try again. */
export const DATA_OVERVIEW_TIMEOUT_MS = 8_000;

const text = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);

function domainOf(row: unknown): DataDomain | null {
  const fields = (row ?? {}) as Record<string, unknown>;
  const id = text(fields.namespaceId);
  const name = text(fields.name);
  if (id === null || name === null) return null;
  return {
    id,
    name,
    displayName: text(fields.displayName),
    status: text(fields.status) ?? "UNKNOWN",
    sourceCount: typeof fields.sourceCount === "number" ? fields.sourceCount : null,
    updatedAt: text(fields.updatedAt) ?? text(fields.createdAt),
  };
}

async function readList(signal: AbortSignal): Promise<DataOverview> {
  const base = await apiBase();
  if (base === null) throw new DataOverviewError("network");
  const response = await dataFetch(`${base}/namespaces`, { signal });
  if (!response.ok) {
    // Nobody reads this answer. Until its body is read or let go the browser counts the
    // request as still under way (the page never reaches a quiet network) and holds the stream.
    void response.body?.cancel().catch(() => undefined);
    if (response.status === 401) throw new DataOverviewError("sign_in");
    throw new DataOverviewError("status", response.status);
  }
  const body = (await response.json()) as { namespaces?: unknown; nextToken?: unknown } | null;
  const rows = Array.isArray(body?.namespaces) ? body.namespaces : [];
  const domains = rows
    .map(domainOf)
    .filter((domain): domain is DataDomain => domain !== null && domain.status !== "DELETED")
    .sort((a, b) => compareTimesDesc(a.updatedAt, b.updatedAt)); // by instant, not as text
  return { domains, more: text(body?.nextToken) !== null };
}

/**
 * The data domains for the workbench. Rejects with a `DataOverviewError` — never anything
 * else — when COA does not answer with the list within `timeoutMs`; `outer` (the page
 * going away) ends the request as well.
 */
export async function readDataOverview(
  outer?: AbortSignal,
  timeoutMs: number = DATA_OVERVIEW_TIMEOUT_MS,
): Promise<DataOverview> {
  const limit = new AbortController();
  const onOuterAbort = () => limit.abort();
  outer?.addEventListener("abort", onOuterAbort);
  let timer: ReturnType<typeof setTimeout> | undefined;
  // a race, not only an abort: the public configuration file is read before the request
  // the signal belongs to, and a host that never answers it must not hold the card either
  const tooLate = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      reject(new DataOverviewError("timeout"));
      limit.abort();
    }, timeoutMs);
  });
  try {
    return await Promise.race([readList(limit.signal), tooLate]);
  } catch (error) {
    throw error instanceof DataOverviewError ? error : new DataOverviewError("network");
  } finally {
    clearTimeout(timer);
    outer?.removeEventListener("abort", onOuterAbort);
  }
}
