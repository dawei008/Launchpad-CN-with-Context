import { describe, expect, it } from "vitest";

import { featureForPath } from "../lib/capabilities";
import { V2_NAV } from "../v2/nav";
import { isCoaPath } from "./paths";

describe("isCoaPath", () => {
  it("is true on COA's pages and their sub-pages", () => {
    for (const path of [
      "/namespaces",
      "/namespaces/ns-1/sources",
      "/namespaces/ns-1/ontology/graph",
      "/playground",
      "/playground/trace/s/r",
      "/mcp",
      "/query-history/ns-1/req-1",
    ]) {
      expect(isCoaPath(path), path).toBe(true);
    }
  });

  it("is false on Launchpad's pages, including ones that share a prefix's first letters", () => {
    // /identity and /profile are not data pages: what they show is part of console pages
    // (Users, "My access") and their addresses redirect
    for (const path of ["/", "/v2", "/v2/agents", "/agents/new", "/create/studio", "/profiles", "/mcp-servers", "/v2/memory", "/identity", "/profile", "/v2/my-access"]) {
      expect(isCoaPath(path), path).toBe(false);
    }
  });

  it("names no path a Launchpad feature gate or another side-bar entry already owns", () => {
    const coaEntries = V2_NAV.flatMap((group) => group.items).filter((item) => isCoaPath(item.to));
    expect(coaEntries.map((item) => item.to)).toEqual(["/namespaces", "/playground", "/query-history", "/mcp"]);
    for (const path of ["/namespaces", "/playground", "/mcp", "/system-health", "/query-history"]) {
      // a gated Launchpad module would answer NotFound for a COA page of the same first segment
      expect(featureForPath(path), path).toBeNull();
    }
  });
});
