// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { describe, it, expect, vi, afterEach } from "vitest";
import { downloadFileName, downloadTextFile, iriLastSegment } from "./download";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("downloadTextFile", () => {
  it("triggers an anchor click with the given download name and cleans up", () => {
    const createObjectURL = vi.fn().mockReturnValue("blob:mock");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", { ...URL, createObjectURL, revokeObjectURL });

    const anchor = document.createElement("a");
    const clickSpy = vi.spyOn(anchor, "click").mockImplementation(() => {});
    const createElement = vi
      .spyOn(document, "createElement")
      .mockReturnValue(anchor);

    downloadTextFile("policy.shapes.ttl", "@prefix sh: <> .");

    expect(createElement).toHaveBeenCalledWith("a");
    expect(anchor.download).toBe("policy.shapes.ttl");
    expect(anchor.href).toContain("blob:mock");
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    // Object URL is revoked after the click to avoid leaking blobs.
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:mock");
  });

  it("defaults to the turtle mime type and honors an override", () => {
    const blobs: Blob[] = [];
    const OriginalBlob = Blob;
    vi.stubGlobal(
      "Blob",
      class extends OriginalBlob {
        constructor(parts?: BlobPart[], options?: BlobPropertyBag) {
          super(parts, options);
          blobs.push(this);
        }
      },
    );
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: vi.fn().mockReturnValue("blob:mock"),
      revokeObjectURL: vi.fn(),
    });
    vi.spyOn(document, "createElement").mockReturnValue(
      Object.assign(document.createElement("a"), { click: () => {} }),
    );

    downloadTextFile("a.ttl", "x");
    downloadTextFile("b.json", "y", "application/json");

    expect(blobs[0].type).toBe("text/turtle");
    expect(blobs[1].type).toBe("application/json");
  });
});

describe("downloadFileName", () => {
  it.each([
    ["客服本体", "客服本体"],
    ["销售本体 v2：订单/退款", "销售本体_v2_订单_退款"],
    ["売上オントロジー", "売上オントロジー"],
    ["Ontologie des ventes (été)", "Ontologie_des_ventes__été_"],
  ])("keeps the letters and digits of any script: %s", (name, file) => {
    expect(downloadFileName(name, "ontology")).toBe(file);
  });

  it.each([
    ["My Policy Ontology", "My_Policy_Ontology"],
    ["claims-v2.1_final", "claims-v2.1_final"],
    ['a\\b/c:d*e?f"g<h>i|j', "a_b_c_d_e_f_g_h_i_j"],
  ])("writes a name in Latin letters as it always did: %s", (name, file) => {
    expect(downloadFileName(name, "ontology")).toBe(file);
  });

  it("writes every character a file name cannot hold as an underscore", () => {
    expect(downloadFileName("a\u0000b\nc\u200bd", "x")).toBe("a_b_c_d");
  });

  it("falls back when there is no name", () => {
    expect(downloadFileName("", "ontology")).toBe("ontology");
    expect(downloadFileName(undefined, "shapes")).toBe("shapes");
  });

  it("cuts a long name at 80 characters without splitting one", () => {
    const cut = downloadFileName("𠮷".repeat(100), "ontology");
    expect(Array.from(cut)).toHaveLength(80);
    expect(cut).toBe("𠮷".repeat(80));
  });
});

describe("iriLastSegment", () => {
  it.each([
    ["http://coa.example/namespace/ns-1/ontology/induced#", "induced"],
    ["https://schema.org/", "schema.org"],
    ["http://ex.org/onto#Claims", "Claims"],
    ["https://example.org/本体/客服", "客服"],
    ["urn:ontology:upload-1a2b3c4d", "upload-1a2b3c4d"],
    ["plain", "plain"],
    ["", ""],
  ])("%s gives %s", (iri, segment) => {
    expect(iriLastSegment(iri)).toBe(segment);
  });
});
