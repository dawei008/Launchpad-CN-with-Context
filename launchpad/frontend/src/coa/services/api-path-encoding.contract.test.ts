// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Which API paths the web app really sends when an identifier contains
 * reserved characters, recorded for the entry service.
 *
 * In a deployment without CloudFront every API call goes through the entry
 * under `/api/`. The entry decides on the raw path, so it has to accept what
 * this app produces: identifiers such as ontology IRIs travel as ONE
 * percent-encoded path segment (`encodeURIComponent` here, the same encoding
 * in the generated Smithy client). The paths below are produced by the app's
 * own request construction and compared with a file the entry's tests read
 * (`entry/tests/data/webapp_api_paths.json`).
 *
 * This is a SAMPLE, not an inventory: five service functions and nine generated
 * commands, chosen to cover each kind of identifier that can hold a reserved
 * character (ontology IRI, metric name, table id, principal id, foundational
 * key, proposal id). For these paths neither side can change alone; a new
 * route is covered only if it is added here. The entry's rule does not depend
 * on the list.
 *
 * To regenerate after an intended change: UPDATE_API_PATH_FIXTURE=1 npx vitest run --config vitest.coa.config.ts <this file>
 */

import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it, vi } from "vitest";
import {
  ControlPlaneServiceClient,
  DeleteMetricCommand,
  DownloadOntologyCommand,
  GetIngestStatusCommand,
  GetMetricCommand,
  GetOntologyCommand,
  GetSourceTableCommand,
  ListPrincipalGrantsCommand,
  LoadFoundationalOntologyCommand,
} from "@coa/control-plane-client";
import type { ApiClient } from "@components/ApiClientProvider";
import {
  downloadOntology,
  getOntologyIngestStatus,
  getProposal,
  loadFoundationalOntology,
  uploadOntologyFile,
} from "./ontology-engine";

const FIXTURE = resolve(
  __dirname,
  "../../../../../coa/entry/tests/data/webapp_api_paths.json",
);

const NAMESPACE = "3f0c2f6e-7c1e-4a53-9d55-2f1f0a8f9b11";
const IRI = "http://example.org/ontologies/sales#Order";
// An IRI that already contains a percent-escape, a semicolon and a query.
const AWKWARD_IRI = "https://example.org/onto;v=1/a%20b?x=1&y=2";
const METRIC = "gross margin/region (%)";
const TABLE = "sales.orders/2024";
const PRINCIPAL = "user:alice@example.com";
const FOUNDATIONAL_KEY = "schema.org/core";

type Sent = { method: string; path: string; from: string };

async function hand_written_service_calls(): Promise<Sent[]> {
  const sent: Sent[] = [];
  const record =
    (method: string) =>
    async <T>(path: string): Promise<T> => {
      sent.push({ method, path: `/api${path}`, from: "ontology-engine.ts" });
      return { uploadUrl: "https://s3.invalid/put", s3Key: "k" } as T;
    };
  const api: ApiClient = {
    get: record("GET"),
    post: record("POST"),
    put: record("PUT"),
    del: record("DELETE"),
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("", { status: 200 })),
  );
  try {
    for (const iri of [IRI, AWKWARD_IRI]) {
      await downloadOntology(api, NAMESPACE, iri).catch(() => undefined);
      await getOntologyIngestStatus(api, NAMESPACE, iri, "job-1").catch(
        () => undefined,
      );
      await uploadOntologyFile(
        api,
        NAMESPACE,
        iri,
        "Sales",
        new File(["@prefix : <#> ."], "sales.ttl"),
      ).catch(() => undefined);
    }
    await loadFoundationalOntology(api, NAMESPACE, FOUNDATIONAL_KEY).catch(
      () => undefined,
    );
    await getProposal(api, NAMESPACE, "proposal/1").catch(() => undefined);
  } finally {
    vi.unstubAllGlobals();
  }
  return sent;
}

async function generated_client_calls(): Promise<Sent[]> {
  const sent: Sent[] = [];
  const client = new ControlPlaneServiceClient({
    endpoint: "https://203.0.113.10:8443/api",
    token: async () => ({ token: "t" }),
    requestHandler: {
      handle: async (request: { method: string; path: string }) => {
        sent.push({
          method: request.method,
          path: request.path,
          from: "@coa/control-plane-client",
        });
        throw new Error("recorded");
      },
    } as never,
  });
  const commands = [
    new GetOntologyCommand({ namespaceId: NAMESPACE, ontologyId: IRI }),
    new DownloadOntologyCommand({ namespaceId: NAMESPACE, ontologyId: IRI }),
    new DownloadOntologyCommand({
      namespaceId: NAMESPACE,
      ontologyId: AWKWARD_IRI,
    }),
    new GetIngestStatusCommand({
      namespaceId: NAMESPACE,
      ontologyId: IRI,
      jobId: "job-1",
    }),
    new LoadFoundationalOntologyCommand({
      namespaceId: NAMESPACE,
      key: FOUNDATIONAL_KEY,
    }),
    new GetMetricCommand({ namespaceId: NAMESPACE, name: METRIC }),
    new DeleteMetricCommand({ namespaceId: NAMESPACE, name: METRIC }),
    new GetSourceTableCommand({
      namespaceId: NAMESPACE,
      sourceId: "src-1",
      tableId: TABLE,
    }),
    new ListPrincipalGrantsCommand({ principalId: PRINCIPAL }),
  ];
  for (const command of commands) {
    await client.send(command as never).catch(() => undefined);
  }
  return sent;
}

describe("API paths with reserved characters in an identifier", () => {
  it("are the ones recorded for the entry service", async () => {
    const sent = [
      ...(await hand_written_service_calls()),
      ...(await generated_client_calls()),
    ];
    const paths = sent.filter(({ path }) => /%[0-9A-Fa-f]{2}/.test(path));
    if (process.env.UPDATE_API_PATH_FIXTURE === "1") {
      writeFileSync(FIXTURE, `${JSON.stringify(paths, null, 2)}\n`);
    }
    expect(paths).toEqual(JSON.parse(readFileSync(FIXTURE, "utf8")));
  });

  it("carry an identifier as one segment: encoded slashes, never a raw one inside it", async () => {
    const paths = (await hand_written_service_calls()).map(({ path }) => path);
    const download = paths.find((path) => path.endsWith("/download"));
    expect(download).toBe(
      `/api/namespaces/${NAMESPACE}/ontologies/http%3A%2F%2Fexample.org%2Fontologies%2Fsales%23Order/download`,
    );
    // A percent sign in the identifier is itself encoded: %25 is ordinary data on these routes.
    expect(paths.some((path) => path.includes("a%2520b"))).toBe(true);
    expect(paths.some((path) => path.includes("onto%3Bv%3D1"))).toBe(true);
  });
});
