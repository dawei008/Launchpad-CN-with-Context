// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { OwnGrantsFixture } from "@components/OwnGrants";
import type { GrantSummary } from "@coa/control-plane-client";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { readFileSync } from "node:fs";
import path from "node:path";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import unverifiedTable from "../unverified-options.json";
import { CATALOGUES } from "../i18n/appMessages";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import {
  ConnectSource,
  validateCrossAccountRoleArn as validateRoleArn,
} from "./ConnectSource";
// The shim defined by the vi.mock factory below, so `instanceof` inside the page
// sees the same class a real service error would present.
import { ControlPlaneServiceServiceException } from "@coa/control-plane-client";

// Wizard tests drive Cloudscape through userEvent and run near vitest's 5s default under CI load.
vi.setConfig({ testTimeout: 15000 });

const NS_ID = "550e8400-e29b-41d4-a716-446655440000";

const mockCreate = vi.fn();
const mockCreateAsync = vi.fn();
// The upload-URL request is the first network call on the document-upload path.
// No URLs, so the PUT loop is skipped and the create call runs next.
const UPLOAD_URLS_OK = {
  uploadId: "11111111-1111-4111-8111-111111111111",
  s3Prefix: "s3://bucket/prefix",
  uploadUrls: [],
};
const mockUploadUrls = vi.fn();

// Matches the server-side derivation: `{resource-prefix}{namespaceId}`.
const DERIVED_EXTERNAL_ID = "coa-dev-550e8400-e29b-41d4-a716-446655440000";
const DERIVED_RESOURCE_PREFIX = "coa-dev-";

// Overridable per test: loading, no ExternalId, or one that does not end with the
// namespace id.
let namespaceExternalId: string | undefined = DERIVED_EXTERNAL_ID;
let namespaceIsLoading = false;
// A failed GET is a different state from a namespace that carries no ExternalId.
let namespaceIsError = false;

function resetNamespaceQuery() {
  namespaceExternalId = DERIVED_EXTERNAL_ID;
  namespaceIsLoading = false;
  namespaceIsError = false;
}

let createSourceError: Error | null = null;

vi.mock("@api-hooks", () => ({
  useCreateSource: ({
    onSuccess,
  }: {
    onSuccess?: (result: { body: { sourceId: string } }) => void;
  } = {}) => ({
    mutate: (args: unknown) => {
      mockCreate(args);
      onSuccess?.({ body: { sourceId: "src-new" } });
    },
    mutateAsync: async (args: unknown) => {
      // Awaited so a test can reject it, the way a failing create does.
      await mockCreateAsync(args);
      return { body: { sourceId: "src-new" } };
    },
    isPending: false,
    error: createSourceError,
  }),
  useGetSourceUploadUrls: () => ({
    mutateAsync: (args: unknown) => mockUploadUrls(args),
    isPending: false,
  }),
  // The cross-account External ID is derived server-side and read from the
  // namespace detail — the page never accepts one as input.
  useGetNamespace: () => ({
    data: { namespace: { datasourceExternalId: namespaceExternalId } },
    isLoading: namespaceIsLoading,
    isError: namespaceIsError,
    error: null,
  }),
}));

// Shim only what the page imports from the client.
vi.mock("@coa/control-plane-client", () => ({
  SourceType: { DATABASE: "DATABASE", DOCUMENTS: "DOCUMENTS" },
  SparqlStore: { NEPTUNE: "neptune" },
  ControlPlaneServiceServiceException: class extends Error {
    constructor(msg = "ControlPlaneServiceServiceException") {
      super(msg);
      this.name = "ControlPlaneServiceServiceException";
    }
  },
}));

// Partial mock: the upload constraints are stubbed to keep this suite independent
// of the real MIME list.
vi.mock("@coa/shared", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@coa/shared")>()),
  SUPPORTED_UPLOAD_CONTENT_TYPES: new Set<string>([
    "application/pdf",
    "text/plain",
  ]),
  MAX_UPLOAD_FILES: 100,
}));

vi.mock("@utils/helpers", () => ({
  S3_ARN_RE: /^arn:aws:s3:::[a-z0-9.-]+$/,
  validateS3Prefix: () => null,
}));

// LocaleProvider sits at the app root in production and supplies the wizard's
// and file upload's built-in Cloudscape strings ("Next", "Choose file", …).
// The signed-in person's own grants: not known unless a test says what they hold.
let ownGrants: GrantSummary[] | undefined;

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <LocaleProvider>
    <QueryClientProvider client={new QueryClient()}>
      <OwnGrantsFixture grants={ownGrants}>
        <MemoryRouter initialEntries={[`/namespaces/${NS_ID}/sources/connect`]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/sources/connect"
              element={children}
            />
            <Route
              path="/namespaces/:namespaceId/sources/:sourceId"
              element={<div>SOURCE_DETAIL</div>}
            />
            <Route
              path="/namespaces/:namespaceId/sources"
              element={<div>SOURCE_LIST</div>}
            />
          </Routes>
        </MemoryRouter>
      </OwnGrantsFixture>
    </QueryClientProvider>
  </LocaleProvider>
);

const user = userEvent.setup({ delay: null });

// The mock state above is module-level, so an override would leak into later tests.
afterEach(() => {
  resetNamespaceQuery();
  createSourceError = null;
});

beforeEach(() => {
  mockUploadUrls.mockReset().mockResolvedValue(UPLOAD_URLS_OK);
});

/** The options of the open engine picker, as the reader sees them. */
function engineOptions(): { label: string; description: string | undefined }[] {
  return createWrapper()
    .findSelect()!
    .findDropdown()
    .findOptions()
    .map((option) => ({
      label: option.findLabel().getElement().textContent ?? "",
      description:
        option.findDescription()?.getElement().textContent ?? undefined,
    }));
}

/** An engine's name without the mark an unverified one carries. */
const engineName = (label: string) => label.replace(" (not verified)", "");

/** Click the wizard's "Next" button. Cloudscape renders it with that label. */
async function clickNext() {
  await user.click(screen.getByRole("button", { name: /^next$/i }));
}

/** Walk the Glue wizard from step 1 → step 3 (enrichment) with valid inputs. */
async function navigateToEnrichmentStep() {
  await clickNext();
  await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
  await user.type(screen.getByPlaceholderText("123456789012"), "123456789012");
  await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
  await clickNext();
}

/** Select the Documents tile, name the source, and attach one file.
 *
 *  Cloudscape's file input mirrors its value prop onto the native control by
 *  assigning `input.files`, and happy-dom exposes that property with a getter
 *  only. Redefining it as writable is what lets the control take a file;
 *  `user.upload` installs a getter of its own and hits the same wall.
 */
async function fillDocumentUploadStep() {
  await user.click(screen.getByLabelText("Documents"));
  await clickNext();
  await user.type(screen.getByPlaceholderText("e.g. product-docs"), "my-docs");
  const input = screen.getByLabelText(/Choose files/);
  Object.defineProperty(input, "files", {
    configurable: true,
    writable: true,
    value: [new File(["hello"], "doc.txt", { type: "text/plain" })],
  });
  fireEvent.change(input);
}

describe("ConnectSource — metadata enrichment toggle", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("renders the AI metadata enrichment toggle in the enrichment step", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();

    expect(
      screen.getByText(/Enable AI metadata enrichment/i),
    ).toBeInTheDocument();
  });

  it("submits metadataEnrichmentEnabled=true when the toggle is left on", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();
    // Step 3 — leave the toggle in its default (on) state, advance to review.
    await clickNext();
    // Step 4 — submit. The Wizard's submit button uses i18nStrings text.
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.databaseSource.metadataEnrichmentEnabled).toBe(true);
  });

  it("submits metadataEnrichmentEnabled=false after toggling the switch off", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();

    // Cloudscape Toggle exposes a checkbox-role input under the hood; clicking
    // the visible label flips it.
    await user.click(screen.getByText(/Enable AI metadata enrichment/i));

    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.databaseSource.metadataEnrichmentEnabled).toBe(false);
  });

  it("review step reflects the toggle state in the enrichment summary", async () => {
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();
    await user.click(screen.getByText(/Enable AI metadata enrichment/i));
    await clickNext();

    // Review step renders a "Metadata enrichment" KeyValuePair whose value
    // is "Disabled" when the toggle is off.
    expect(screen.getByText("Metadata enrichment")).toBeInTheDocument();
    expect(screen.getByText("Disabled")).toBeInTheDocument();
  });
});

describe("ConnectSource — advanced configuration", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("renders required field indicators on JDBC form", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    expect(
      screen.getByText("Source name", { exact: false }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Database engine", { exact: false }),
    ).toBeInTheDocument();
    expect(screen.getByText("Host", { exact: false })).toBeInTheDocument();
  });

  it("renders advanced configuration section for JDBC with new filter fields", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    const advancedSection = screen.getByText("Advanced configuration");
    expect(advancedSection).toBeInTheDocument();

    await user.click(advancedSection);

    expect(screen.getByText("Schema exclude filter")).toBeInTheDocument();
    expect(screen.getByText("Table exclude filter")).toBeInTheDocument();
  });

  it("submits schemaExcludeFilter and tableExcludeFilter for JDBC when provided", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    await user.type(screen.getByPlaceholderText("My JDBC Database"), "test-db");
    await user.click(screen.getByText("Select an engine"));
    await user.click(screen.getAllByText("PostgreSQL")[0]);
    await user.type(screen.getByPlaceholderText("db.example.com"), "localhost");
    await user.type(screen.getByPlaceholderText("my_database"), "testdb");
    await user.type(
      screen.getByPlaceholderText("arn:aws-cn:secretsmanager:..."),
      "arn:aws:secretsmanager:us-east-1:123456789012:secret:db",
    );

    await user.click(screen.getByText("Advanced configuration"));

    await user.type(
      screen.getByPlaceholderText("temp_*|staging_*"),
      "temp_*|test_*",
    );
    await user.type(
      screen.getByPlaceholderText("tmp_*|staging_*"),
      "tmp_*|scratch_*",
    );

    await clickNext(); // → enrichment
    await clickNext(); // → review
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.jdbcConfiguration;
    expect(cfg.schemaExcludeFilter).toBe("temp_*|test_*");
    expect(cfg.tableExcludeFilter).toBe("tmp_*|scratch_*");
  });

  it("renders tableExcludeFilter for Glue in advanced config", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();

    await user.type(screen.getByPlaceholderText("My Glue Database"), "test-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "testdb");

    await user.click(screen.getByText("Advanced configuration"));

    expect(screen.getByText("Table exclude filter")).toBeInTheDocument();
  });

  it("submits tableExcludeFilter for Glue when provided", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "test-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "testdb");

    await user.click(screen.getByText("Advanced configuration"));
    await user.type(
      screen.getByPlaceholderText("tmp_*|staging_*"),
      "tmp_*|backup_*",
    );

    await clickNext(); // → enrichment
    await clickNext(); // → review
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.tableExcludeFilter).toBe("tmp_*|backup_*");
  });

  // Only engines the API accepts are on the form: it refuses Oracle and
  // Snowflake.
  it("offers PostgreSQL, MySQL, Redshift and SQL Server, and neither Oracle nor Snowflake", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();
    await user.click(screen.getByText("Select an engine"));

    expect(engineOptions().map((option) => engineName(option.label))).toEqual([
      "PostgreSQL",
      "MySQL",
      "Redshift",
      "SQL Server",
    ]);
    expect(screen.queryByText(/Oracle/)).toBeNull();
    expect(screen.queryByText(/Snowflake/)).toBeNull();
  });

  it("names no engine in the JDBC source description that the picker does not offer", () => {
    render(<ConnectSource />, { wrapper });

    const description = screen.getByText(/Supported engines:/).textContent;
    expect(description?.replaceAll(" (not verified)", "")).toContain(
      "PostgreSQL, MySQL, Redshift, SQL Server.",
    );
    expect(description).not.toMatch(/Oracle|Snowflake/);
  });

  it("has no warehouse or role field, and sends neither", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();
    await user.type(screen.getByPlaceholderText("My JDBC Database"), "my-db");
    await user.click(screen.getByText("Select an engine"));
    await user.click(screen.getByText("Redshift"));
    await user.type(
      screen.getByPlaceholderText("db.example.com"),
      "h.internal",
    );
    await user.type(screen.getByPlaceholderText("my_database"), "dev");
    await user.type(
      screen.getByPlaceholderText("arn:aws-cn:secretsmanager:..."),
      "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:s",
    );
    await user.click(screen.getByText("Advanced configuration"));
    expect(screen.queryByText("Warehouse")).toBeNull();
    expect(screen.queryByText("Role")).toBeNull();
    expect(screen.queryByPlaceholderText("COMPUTE_WH")).toBeNull();

    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.jdbcConfiguration;
    expect(cfg.engine).toBe("REDSHIFT");
    expect("warehouse" in cfg).toBe(false);
    expect("role" in cfg).toBe(false);
  });
});

describe("ConnectSource — cross-account IAM role validation", () => {
  const validateCrossAccountRoleArn = (arn: string) =>
    validateRoleArn(arn, (message) => message);

  it("accepts empty role ARN (optional field)", () => {
    expect(validateCrossAccountRoleArn("")).toBeUndefined();
    expect(validateCrossAccountRoleArn("   ")).toBeUndefined();
  });

  it("accepts valid role ARN with datasource-access pattern", () => {
    expect(
      validateCrossAccountRoleArn(
        "arn:aws:iam::123456789012:role/coa-dev-datasource-access-acme",
      ),
    ).toBeUndefined();
    expect(
      validateCrossAccountRoleArn(
        "arn:aws:iam::222222222222:role/coa-dev-datasource-access-glue-catalog",
      ),
    ).toBeUndefined();
  });

  it("accepts a China-partition role ARN and rejects an unknown partition", () => {
    expect(
      validateCrossAccountRoleArn(
        "arn:aws-cn:iam::123456789012:role/coa-dev-datasource-access-acme",
      ),
    ).toBeUndefined();
    expect(
      validateCrossAccountRoleArn(
        "arn:aws-xx:iam::123456789012:role/coa-dev-datasource-access-acme",
      ),
    ).toBeDefined();
  });

  it("rejects role ARN missing datasource-access infix", () => {
    const error = validateCrossAccountRoleArn(
      "arn:aws:iam::123456789012:role/coa-dev-my-role",
    );
    expect(error).toBe(
      "Role ARN must match pattern: arn:aws-cn:iam::ACCOUNT:role/{prefix}-datasource-access-*",
    );
  });

  it("rejects role ARN with datasource-access but no prefix", () => {
    const error = validateCrossAccountRoleArn(
      "arn:aws:iam::123456789012:role/datasource-access-acme",
    );
    expect(error).toBe(
      "Role ARN must match pattern: arn:aws-cn:iam::ACCOUNT:role/{prefix}-datasource-access-*",
    );
  });

  it("rejects role ARN with datasource-access but no suffix", () => {
    const error = validateCrossAccountRoleArn(
      "arn:aws:iam::123456789012:role/coa-dev-datasource-access-",
    );
    expect(error).toBe(
      "Role ARN must match pattern: arn:aws-cn:iam::ACCOUNT:role/{prefix}-datasource-access-*",
    );
  });

  it("rejects invalid account number", () => {
    const error = validateCrossAccountRoleArn(
      "arn:aws:iam::12345:role/coa-dev-datasource-access-acme",
    );
    expect(error).toBe(
      "Role ARN must match pattern: arn:aws-cn:iam::ACCOUNT:role/{prefix}-datasource-access-*",
    );
  });
});

describe("ConnectSource — cross-account IAM role", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("submits the Glue cross-account role ARN and never sends an external ID", async () => {
    render(<ConnectSource />, { wrapper });

    // Step 1 — Glue is the default tile.
    await clickNext();
    // Step 2 — required fields + cross-account fields.
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await user.type(
      screen.getByPlaceholderText(
        "arn:aws-cn:iam::222222222222:role/coa-dev-datasource-access-acme",
      ),
      "arn:aws:iam::222222222222:role/coa-dev-datasource-access-acme",
    );
    await clickNext(); // → enrichment step
    await clickNext(); // → review step
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.crossAccountRoleArn).toBe(
      "arn:aws:iam::222222222222:role/coa-dev-datasource-access-acme",
    );
    // A caller-supplied ExternalId would defeat the namespace binding, so the
    // form has no such input and the payload must never carry one.
    expect(cfg.externalId).toBeUndefined();
  });

  it("shows the namespace-derived External ID for the role's trust policy", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(screen.getByText(DERIVED_EXTERNAL_ID)).toBeInTheDocument();
    // It is displayed, never entered — an input would hand the caller back
    // control of the value that binds the assume to this namespace.
    expect(
      screen.queryByPlaceholderText("optional-external-id"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByDisplayValue(DERIVED_EXTERNAL_ID),
    ).not.toBeInTheDocument();
  });

  it("blocks navigation to next step when Glue cross-account role ARN is invalid", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    // Type an invalid role ARN (missing datasource-access infix)
    await user.type(
      screen.getByPlaceholderText(
        "arn:aws-cn:iam::222222222222:role/coa-dev-datasource-access-acme",
      ),
      "arn:aws:iam::222222222222:role/coa-dev-my-role",
    );
    await clickNext();

    expect(
      screen.getByText(/Role ARN must match pattern/i),
    ).toBeInTheDocument();
    // Still on step 2 — enrichment toggle not visible (only appears on enrichment step)
    expect(
      screen.queryByText(/Enable AI metadata enrichment/i),
    ).not.toBeInTheDocument();
  });

  it("blocks navigation to next step when JDBC cross-account role ARN is invalid", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();
    await user.type(screen.getByPlaceholderText("My JDBC Database"), "test-db");
    await user.click(screen.getByText("Select an engine"));
    await user.click(screen.getAllByText("PostgreSQL")[0]);
    await user.type(screen.getByPlaceholderText("db.example.com"), "localhost");
    await user.type(screen.getByPlaceholderText("my_database"), "testdb");
    await user.type(
      screen.getByPlaceholderText("arn:aws-cn:secretsmanager:..."),
      "arn:aws:secretsmanager:us-east-1:123456789012:secret:db",
    );

    await user.click(screen.getByText("Advanced configuration"));

    // Type an invalid role ARN (no prefix before datasource-access)
    await user.type(
      screen.getByPlaceholderText(
        "arn:aws-cn:iam::222222222222:role/coa-dev-datasource-access-acme",
      ),
      "arn:aws:iam::222222222222:role/datasource-access-acme",
    );
    await clickNext();

    expect(
      screen.getByText(/Role ARN must match pattern/i),
    ).toBeInTheDocument();
    // Still on step 2 — enrichment toggle not visible (only appears on enrichment step)
    expect(
      screen.queryByText(/Enable AI metadata enrichment/i),
    ).not.toBeInTheDocument();
  });

  it("omits cross-account fields from the Glue payload when left blank", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect(cfg.crossAccountRoleArn).toBeUndefined();
    expect(cfg.externalId).toBeUndefined();
  });
});

// A Glue source run on Redshift Serverless registers and scans in
// cn-northwest-1 and answers no question. The form offers one way to query a
// Glue source, so it offers no choice.
describe("ConnectSource — a Glue source is queried through Athena", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("offers no execution engine and no Redshift workgroup", async () => {
    render(<ConnectSource />, { wrapper });
    await clickNext();
    await user.click(screen.getByText("Advanced configuration"));

    // The advanced section is where they would be; its other fields are there.
    expect(screen.getByText("Table exclude filter")).toBeInTheDocument();
    expect(screen.queryByText("Execution engine")).toBeNull();
    expect(screen.queryByText(/Redshift/)).toBeNull();
    expect(screen.queryByText(/workgroup/i)).toBeNull();
    expect(screen.queryByPlaceholderText("my-workgroup")).toBeNull();
  });

  it("sends neither executionEngine nor redshiftWorkgroup, and sends the nested catalog name", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    await user.type(screen.getByPlaceholderText("My Glue Database"), "my-db");
    await user.type(
      screen.getByPlaceholderText("123456789012"),
      "123456789012",
    );
    await user.type(screen.getByPlaceholderText("my_glue_db"), "my_db");
    await user.type(
      screen.getByPlaceholderText("my_federated_catalog"),
      "fedcat",
    );
    await clickNext();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.glueConfiguration;
    expect("executionEngine" in cfg).toBe(false);
    expect("redshiftWorkgroup" in cfg).toBe(false);
    expect(cfg.athenaDataCatalogName).toBe("fedcat");
  });

  // After "Next" on an empty form of one kind, going back and choosing another
  // kind opens that kind's form with no field marked "required" yet.
  it("opens the form of another kind without the previous kind's errors", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();
    // Next on the empty Glue form: its required fields are marked.
    await clickNext();
    expect(screen.getByText("Catalog ID is required.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /previous/i }));
    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    // The JDBC form is new to the reader: nothing was left empty by them yet.
    expect(screen.queryByText("Host is required.")).toBeNull();
    expect(screen.queryByText("Name is required.")).toBeNull();
    expect(screen.queryByText("Fix the errors above.")).toBeNull();

    // And it still validates when they try to go on.
    await clickNext();
    expect(screen.getByText("Host is required.")).toBeInTheDocument();
  });
});

// An option nobody verified against a real instance stays selectable and
// says so. Which options those are is `unverified-options.json` and nothing else,
// so these tests read the table instead of naming its entries: deleting an entry
// (SQL Server, once it is verified on a real instance) changes no test here.
// ConnectSource.unverified-table.test.tsx renders the form over another table.
describe("ConnectSource — options marked “not verified”", () => {
  const ENGINE_NOTE =
    "This engine has not been verified against a real instance.";
  const FIELD_NOTE =
    "This setting has not been verified in a real environment.";
  const listed = new Set(unverifiedTable.options.map((option) => option.id));
  /** A name as the form shows it for the option `id`. */
  const shown = (name: string, id: string) =>
    listed.has(id) ? `${name} (not verified)` : name;
  const noteCount = (...ids: string[]) =>
    ids.filter((id) => listed.has(id)).length;
  const ENGINES = [
    ["PostgreSQL", "POSTGRESQL"],
    ["MySQL", "MYSQL"],
    ["Redshift", "REDSHIFT"],
    ["SQL Server", "SQLSERVER"],
  ] as const;

  it("marks the engines the table lists, each with the sentence under it, and no other", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();
    await user.click(screen.getByText("Select an engine"));

    expect(engineOptions()).toEqual(
      ENGINES.map(([name, value]) => ({
        label: shown(name, `jdbc.engine.${value}`),
        description: listed.has(`jdbc.engine.${value}`)
          ? ENGINE_NOTE
          : undefined,
      })),
    );
  });

  it("names the engines in the source-type description as the picker does", () => {
    render(<ConnectSource />, { wrapper });
    const names = ENGINES.map(([name, value]) =>
      shown(name, `jdbc.engine.${value}`),
    );
    expect(screen.getByText(/Supported engines:/).textContent).toContain(
      `Supported engines: ${names.join(", ")}.`,
    );
  });

  it("marks the nested catalog name and the cross-account role of a Glue source when listed", async () => {
    render(<ConnectSource />, { wrapper });
    await clickNext();
    await user.click(screen.getByText("Advanced configuration"));

    expect(
      screen.getByText(
        shown("Athena DataCatalog name", "glue.athenaDataCatalogName"),
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        shown("Cross-account role ARN", "glue.crossAccountRoleArn"),
      ),
    ).toBeInTheDocument();
    expect(screen.queryAllByText(FIELD_NOTE)).toHaveLength(
      noteCount("glue.athenaDataCatalogName", "glue.crossAccountRoleArn"),
    );
    // The fields next to them were verified and carry no mark.
    expect(screen.getByText("Table filter")).toBeInTheDocument();
    expect(screen.getByText("Table exclude filter")).toBeInTheDocument();
    // Marked or not, the field is not disabled.
    expect(screen.getByPlaceholderText("my_federated_catalog")).toBeEnabled();
  });

  it("marks the cross-account role of a JDBC source when listed", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();
    await user.click(screen.getByText("Advanced configuration"));

    expect(
      screen.getByText(
        shown("Cross-account role ARN", "jdbc.crossAccountRoleArn"),
      ),
    ).toBeInTheDocument();
    expect(screen.queryAllByText(FIELD_NOTE)).toHaveLength(
      noteCount("jdbc.crossAccountRoleArn"),
    );
  });

  it("marks the cross-account role of an S3 document source when listed", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("Documents"));
    await clickNext();
    await user.click(screen.getByRole("tab", { name: /S3/ }));

    expect(
      screen.getByText(shown("Role ARN", "documents.crossAccountRoleArn")),
    ).toBeInTheDocument();
    expect(screen.queryAllByText(FIELD_NOTE)).toHaveLength(
      noteCount("documents.crossAccountRoleArn"),
    );
  });

  it("names only options the form has", () => {
    const known = new Set([
      ...ENGINES.map(([, value]) => `jdbc.engine.${value}`),
      "glue.athenaDataCatalogName",
      "glue.crossAccountRoleArn",
      "jdbc.crossAccountRoleArn",
      "documents.crossAccountRoleArn",
    ]);
    expect([...listed].filter((id) => !known.has(id))).toEqual([]);
  });
});

// What the form says about each kind of source is how the engines behave on a
// real instance.
describe("ConnectSource — what the form says about each kind of source", () => {
  it("describes a Glue source by what was verified: S3 tables, Iceberg tables and views", () => {
    render(<ConnectSource />, { wrapper });

    expect(
      screen.getByText(
        /tables on S3, Iceberg tables and views, queried through Amazon Athena\./,
      ),
    ).toBeInTheDocument();
    // Neither is a verified source: DynamoDB, and JDBC sources federated in Glue.
    expect(screen.queryByText(/DynamoDB/)).toBeNull();
    expect(screen.queryByText(/federated/i)).toBeNull();
  });

  it("says which account the catalog ID is, and which tag the Glue database needs", async () => {
    render(<ConnectSource />, { wrapper });
    await clickNext();

    expect(
      screen.getByText(
        /12-digit ID of the AWS account that holds the Glue Data Catalog/,
      ),
    ).toBeInTheDocument();
    const tag = screen.getByText(/Tag the database <prefix>:namespace/);
    expect(tag.textContent).toContain(`this data domain's ID (${NS_ID})`);
    expect(tag.textContent).toContain("the refusal gives the command to run");
  });

  it("gives the Glue table filter an example that matches what it says", async () => {
    render(<ConnectSource />, { wrapper });
    await clickNext();
    await user.click(screen.getByText("Advanced configuration"));

    const hint = screen.getByText(/Passed to Glue as its own table-name/);
    // Measured on a real catalog holding `orders` and `orders_iceberg`.
    expect(hint.textContent).toContain(
      "orders* matches orders and orders_iceberg, while orders.* matches orders_iceberg and not orders",
    );
    expect(hint.textContent).toContain(
      "neither as a regular expression nor as a glob",
    );
    // The exclude filter is a glob and still says so.
    expect(
      screen.getByText(/Applied after the include filter/),
    ).toBeInTheDocument();
  });

  it("tells a JDBC source's secret, host and schema filter what they need", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    const secret = screen.getByText(/Tag the secret <prefix>:namespace/);
    expect(secret.textContent).toContain(
      "JSON with the keys username and password",
    );
    expect(secret.textContent).toContain(NS_ID);
    expect(secret.textContent).toContain("Use a login that can only read.");
    expect(
      screen.getByText(
        /security group must allow that range in on the port below/,
      ),
    ).toBeInTheDocument();

    await user.click(screen.getByText("Advanced configuration"));
    const schemas = screen.getByText(/to include specific schemas/);
    expect(schemas.textContent).toContain(
      "Left empty, every schema is scanned.",
    );
    // The rule for a name in two schemas (measured on a real PostgreSQL with
    // two schemas): a bare name reads the one approved table, for a person with a
    // restriction too; approved in two schemas, it is a 400 for everyone.
    expect(schemas.textContent).toContain(
      "Once two or more schemas are scanned, a table name written without its schema reads the one approved table of that name, for everyone. If tables of the same name are approved in two or more schemas, that name is refused for everyone until it is written as schema.table.",
    );
    // Nothing sends a steward to approve the same name in every schema: that is
    // what makes the name a 400.
    expect(schemas.textContent).not.toMatch(/approved in every schema/);
    expect(schemas.textContent).not.toMatch(/restricts tables or columns/);
  });

  it("says the same about a second schema in Chinese", () => {
    const said =
      CATALOGUES["zh-CN"][
        "Optional glob(s) (* ? [seq]) to include specific schemas. Separate multiple with | or ,. Left empty, every schema is scanned. Once two or more schemas are scanned, a table name written without its schema reads the one approved table of that name, for everyone. If tables of the same name are approved in two or more schemas, that name is refused for everyone until it is written as schema.table."
      ];
    expect(said).toContain(
      "扫描了两个以上 Schema 之后，不带 Schema 的表名读的是批准过的那一张，对所有人都一样。同名的表在两个以上 Schema 里都批准了，这个名字对所有人都被拒绝，要写成 schema.表。",
    );
    expect(said).not.toMatch(/每个 Schema 里都批准/);
  });

  it("says which tag an S3 document bucket needs", async () => {
    render(<ConnectSource />, { wrapper });
    await user.click(screen.getByLabelText("Documents"));
    await clickNext();
    await user.click(screen.getByRole("tab", { name: /S3/ }));

    const tag = screen.getByText(/Tag the bucket <prefix>:namespace/);
    expect(tag.textContent).toContain(`this data domain's ID (${NS_ID})`);
    expect(tag.textContent).toContain("names the exact key and value");
  });
});

describe("ConnectSource — server-formatted registration errors", () => {
  // Shaped like a real wiring verdict: the two causes STS cannot distinguish, and
  // the exact sts:ExternalId value to paste.
  const ASSUME_DENIED_MESSAGE = [
    "crossAccountRoleArn could not be assumed by sts:AssumeRole (AccessDenied). STS returns the same AccessDenied for two different causes and cannot distinguish them, so check BOTH:",
    "  1. the trust policy's Principal must name this deployment's SOURCES-API role, which is the caller of this check.",
    `  2. the trust policy must carry Condition StringEquals sts:ExternalId = "${DERIVED_EXTERNAL_ID}".`,
    "Do NOT drop the ExternalId condition to get past this.",
  ].join("\n");

  it("renders the error's newlines as written instead of one run-on line", async () => {
    createSourceError = new Error(ASSUME_DENIED_MESSAGE);
    render(<ConnectSource />, { wrapper });

    await navigateToEnrichmentStep();
    await clickNext(); // → review, where the create error surfaces

    const message = screen.getByText(/could not be assumed by sts:AssumeRole/);
    expect(message.textContent).toBe(ASSUME_DENIED_MESSAGE);
    // Collapsed onto one line, the customer cannot tell which cause applies.
    expect(message).toHaveClass("coa-preserve-newlines");
  });

  it("backs the class with a newline-preserving rule", () => {
    // Vitest runs with `css: false`, so there is no computed style and no bundled
    // text — read the stylesheet directly, from the package root.
    const css = readFileSync(
      path.join(process.cwd(), "src/coa/pages/pages.css"),
      "utf8",
    );
    expect(css).toMatch(
      /\.coa-preserve-newlines\s*\{[^}]*white-space:\s*pre-wrap/,
    );
  });
});

describe("ConnectSource — document upload failures", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("reports a service exception from the upload-URL request", async () => {
    // Nothing else can report it: the page reads only mutateAsync and isPending
    // from that mutation, so its error state is never rendered.
    mockUploadUrls.mockRejectedValue(
      new ControlPlaneServiceServiceException(
        "Upload quota exceeded for this namespace.",
      ),
    );
    render(<ConnectSource />, { wrapper });

    await fillDocumentUploadStep();
    await clickNext(); // → review (documents skip the enrichment step)
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(
      await screen.findByText("Upload quota exceeded for this namespace."),
    ).toBeInTheDocument();
    expect(screen.getByText("Upload failed")).toBeInTheDocument();
    expect(mockCreateAsync).not.toHaveBeenCalled();
  });

  it("leaves a failed create to the mutation's alert and adds no second one", async () => {
    const failure = new ControlPlaneServiceServiceException(
      "A source named my-docs already exists.",
    );
    mockCreateAsync.mockRejectedValue(failure);
    // react-query records a rejected mutateAsync on the mutation's error state,
    // which is what feeds the "Failed to connect source" alert.
    createSourceError = failure;
    render(<ConnectSource />, { wrapper });

    await fillDocumentUploadStep();
    await clickNext();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    expect(mockCreateAsync).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByText("A source named my-docs already exists."),
    ).toBeInTheDocument();
    expect(screen.getByText("Failed to connect source")).toBeInTheDocument();
    // Two alerts carrying the same sentence read as two separate failures.
    expect(screen.queryByText("Upload failed")).toBeNull();
  });
});

describe("ConnectSource — document chunk size", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  /** Fill the upload step and open the collapsed "Advanced options" section. */
  async function openAdvancedOptions() {
    await fillDocumentUploadStep();
    await user.click(screen.getByText("Advanced options"));
  }

  async function submitDocuments() {
    await clickNext(); // → review (documents skip the enrichment step)
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));
  }

  function submittedExtractionConfig(): Record<string, unknown> {
    expect(mockCreateAsync).toHaveBeenCalledTimes(1);
    return mockCreateAsync.mock.calls[0][0].body.documentSource
      .extractionConfig;
  }

  it("sends no chunk fields when the default is left alone", async () => {
    render(<ConnectSource />, { wrapper });

    await fillDocumentUploadStep();
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg).not.toHaveProperty("chunkSize");
    expect(cfg).not.toHaveProperty("chunkOverlap");
  });

  it("sends 1024 and no overlap for the large preset", async () => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(
      screen.getByText("Large, for tabular or CJK text (1024 tokens)"),
    );
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg.chunkSize).toBe(1024);
    expect(cfg).not.toHaveProperty("chunkOverlap");
  });

  it("sends the custom size and overlap as numbers", async () => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(screen.getByText("Custom"));
    await user.type(screen.getByPlaceholderText("1024"), "2048");
    await user.type(screen.getByPlaceholderText("25"), "100");
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg.chunkSize).toBe(2048);
    expect(cfg.chunkOverlap).toBe(100);
  });

  it("leaves the overlap out when the custom overlap is empty", async () => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(screen.getByText("Custom"));
    await user.type(screen.getByPlaceholderText("1024"), "512");
    await submitDocuments();

    const cfg = submittedExtractionConfig();
    expect(cfg.chunkSize).toBe(512);
    expect(cfg).not.toHaveProperty("chunkOverlap");
  });

  it.each([
    ["an empty size", "", "", "Enter a whole number from 1 to 4096."],
    [
      "a size above the range",
      "5000",
      "",
      "Enter a whole number from 1 to 4096.",
    ],
    ["a decimal size", "10.5", "", "Enter a whole number from 1 to 4096."],
    // 0 means "use the toolkit default" in the model, so accepting it here
    // would silently give 256-token chunks to a user who chose Custom.
    ["a zero size", "0", "", "Enter a whole number from 1 to 4096."],
    ["an exponent size", "1e3", "", "Enter a whole number from 1 to 4096."],
    ["a negative size", "-1", "", "Enter a whole number from 1 to 4096."],
    [
      "a zero overlap",
      "1024",
      "0",
      "Enter a whole number from 1 to 512, or leave it empty.",
    ],
    [
      "a non-numeric overlap",
      "1024",
      "abc",
      "Enter a whole number from 1 to 512, or leave it empty.",
    ],
    [
      "a size not above the default overlap",
      "20",
      "",
      "Must be larger than the overlap (25 tokens).",
    ],
    [
      "a size not above its own overlap",
      "100",
      "100",
      "Must be larger than the overlap (100 tokens).",
    ],
    [
      "an overlap above the range",
      "1024",
      "600",
      "Enter a whole number from 1 to 512, or leave it empty.",
    ],
  ])("blocks submit for %s", async (_case, size, overlap, message) => {
    render(<ConnectSource />, { wrapper });

    await openAdvancedOptions();
    await user.click(screen.getByText("Default (256 tokens)"));
    await user.click(screen.getByText("Custom"));
    if (size) await user.type(screen.getByPlaceholderText("1024"), size);
    if (overlap) await user.type(screen.getByPlaceholderText("25"), overlap);
    await clickNext();

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(mockCreateAsync).not.toHaveBeenCalled();
    expect(mockUploadUrls).not.toHaveBeenCalled();
  });

  // Leaving Custom must drop what was typed there: an invalid leftover must not
  // block submit, and a valid one must not be sent under another option.
  it.each([
    [
      "Large",
      "Large, for tabular or CJK text (1024 tokens)",
      { chunkSize: 1024 },
    ],
    ["Default", "Default (256 tokens)", {}],
  ])(
    "drops the custom values after switching back to %s",
    async (_case, optionLabel, expected) => {
      render(<ConnectSource />, { wrapper });

      await openAdvancedOptions();
      await user.click(screen.getByText("Default (256 tokens)"));
      await user.click(screen.getByText("Custom"));
      await user.type(screen.getByPlaceholderText("1024"), "5000");
      await user.type(screen.getByPlaceholderText("25"), "100");
      await user.click(screen.getByText("Custom"));
      await user.click(screen.getByText(optionLabel));
      await submitDocuments();

      const cfg = submittedExtractionConfig();
      expect(cfg).not.toHaveProperty("chunkOverlap");
      if ("chunkSize" in expected) {
        expect(cfg.chunkSize).toBe(expected.chunkSize);
      } else {
        expect(cfg).not.toHaveProperty("chunkSize");
      }
    },
  );
});

describe("ConnectSource — reserved role-name prefix in help text", () => {
  it("names the deployment's derived prefix on the Glue form", async () => {
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(
      screen.getByText(
        new RegExp(
          `Its name must start with '${DERIVED_RESOURCE_PREFIX}datasource-access-'`,
        ),
      ),
    ).toBeInTheDocument();
    // The form's own role check is shape-only, so a Glue steward who copies a
    // literal template fails at first scan, not here.
    expect(screen.queryByText(/\{prefix\}/)).toBeNull();
  });

  it("names the deployment's derived prefix on the JDBC form", async () => {
    render(<ConnectSource />, { wrapper });

    await user.click(screen.getByLabelText("JDBC database"));
    await clickNext();

    expect(
      screen.getByText(
        new RegExp(
          `Its name must start with '${DERIVED_RESOURCE_PREFIX}datasource-access-'`,
        ),
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\{prefix\}/)).toBeNull();
  });

  it("falls back to prose, not a literal template, when no prefix can be derived", async () => {
    namespaceExternalId = undefined;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(
      screen.getByText(
        /this deployment's resource prefix followed by 'datasource-access-'/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\{prefix\}/)).toBeNull();
  });

  it("falls back to prose rather than mis-slicing an External ID that is not {prefix}{namespaceId}", async () => {
    // Not the documented derivation, so slicing a prefix out of it would name a
    // string this deployment never uses.
    namespaceExternalId = "coa-dev-some-other-namespace";
    render(<ConnectSource />, { wrapper });

    await clickNext();

    // The form states the rule as prose rather than quoting a prefix sliced out of
    // a value it could not verify. Naming one would send the steward to rename a
    // role after the wrong string.
    expect(
      screen.getByText(
        /this deployment's resource prefix followed by 'datasource-access-'/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Its name must start with '/)).toBeNull();
  });
});

describe("ConnectSource — External ID unavailable state", () => {
  it("reports a failed namespace load as a field error", async () => {
    namespaceExternalId = undefined;
    namespaceIsError = true;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    // errorText renders into an assertive live region, so the state reaches a
    // screen reader even though nothing in the field is focusable.
    expect(
      screen.getByText(
        "Unavailable — the namespace could not be loaded. Reload the page to retrieve it.",
      ),
    ).toBeInTheDocument();
  });

  it("distinguishes a namespace that loaded but carries no External ID", async () => {
    namespaceExternalId = undefined;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    // The request succeeded, so reloading changes nothing.
    expect(screen.getByText(/carries no External ID/)).toBeInTheDocument();
    expect(screen.queryByText(/Reload the page/)).toBeNull();
  });

  it("shows a loading placeholder, not an error, while the namespace is in flight", async () => {
    namespaceExternalId = undefined;
    namespaceIsLoading = true;
    render(<ConnectSource />, { wrapper });

    await clickNext();

    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByText(/Unavailable/)).toBeNull();
  });
});

const SPARQL_ENDPOINT_PLACEHOLDER =
  "my-graph.cluster-xxxx.cn-northwest-1.neptune.amazonaws.com.cn";

async function fillSparqlStep(
  endpoint = "db.cluster-abc.us-east-1.neptune.amazonaws.com",
) {
  await user.click(screen.getByLabelText("Graph database (SPARQL)"));
  await clickNext();
  await user.type(
    screen.getByPlaceholderText("support-graph"),
    "support-graph",
  );
  await user.type(
    screen.getByPlaceholderText(SPARQL_ENDPOINT_PLACEHOLDER),
    endpoint,
  );
}

async function submitFromReview() {
  await clickNext(); // → review (no enrichment step for a graph source)
  await user.click(screen.getByRole("button", { name: /^connect source$/i }));
}

const BASE_RUNTIME_CONFIG: RuntimeContext = {
  region: "us-east-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
};

function wrapperWithRuntimeConfig(ctx: RuntimeContext) {
  return ({ children }: { children: React.ReactNode }) => (
    <RuntimeConfigContext.Provider value={ctx}>
      {wrapper({ children })}
    </RuntimeConfigContext.Provider>
  );
}

const graphOnWrapper = wrapperWithRuntimeConfig({
  ...BASE_RUNTIME_CONFIG,
  graphSourcesEnabled: true,
});

describe("ConnectSource — graph sources switch", () => {
  it("hides the graph tile when there is no runtime config", () => {
    render(<ConnectSource />, { wrapper });
    expect(screen.getByLabelText("Glue database")).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Graph database (SPARQL)"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/queried natively with SPARQL/)).toBeNull();
  });

  it("hides the graph tile when graphSourcesEnabled is false", () => {
    render(<ConnectSource />, {
      wrapper: wrapperWithRuntimeConfig({
        ...BASE_RUNTIME_CONFIG,
        graphSourcesEnabled: false,
      }),
    });
    expect(
      screen.queryByLabelText("Graph database (SPARQL)"),
    ).not.toBeInTheDocument();
  });

  it("shows the graph tile when graphSourcesEnabled is true", () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    expect(
      screen.getByLabelText("Graph database (SPARQL)"),
    ).toBeInTheDocument();
  });
});

describe("ConnectSource — RDF_SPARQL graph source", () => {
  beforeEach(() => {
    mockCreate.mockReset();
    mockCreateAsync.mockReset();
  });

  it("offers the graph source as a step-1 source kind", () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    expect(
      screen.getByText(/queried natively with SPARQL/),
    ).toBeInTheDocument();
  });

  it("goes straight to review — a graph source is not enriched", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await fillSparqlStep();
    await clickNext();
    expect(
      screen.queryByText(/Enable AI metadata enrichment/i),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^connect source$/i }),
    ).toBeInTheDocument();
    expect(screen.getByText(/coa_import:dataSourceName/)).toBeInTheDocument();
  });

  it("submits only sparqlConfiguration with the API field names", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await fillSparqlStep();
    await submitFromReview();

    expect(mockCreate).toHaveBeenCalledTimes(1);
    const body = mockCreate.mock.calls[0][0].body;
    expect(body.sourceType).toBe("DATABASE");
    const { databaseSource } = body;
    expect(databaseSource.name).toBe("support-graph");
    expect(databaseSource.sparqlConfiguration).toEqual({
      store: "neptune",
      dataEndpoint: "db.cluster-abc.us-east-1.neptune.amazonaws.com",
      port: 8182,
      region: undefined,
      dataNamedGraph: undefined,
    });
    expect(databaseSource.glueConfiguration).toBeUndefined();
    expect(databaseSource.jdbcConfiguration).toBeUndefined();
    expect(databaseSource.metadataEnrichmentEnabled).toBeUndefined();
  });

  it("sends the optional region and named graph when given", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await fillSparqlStep();
    await user.type(screen.getByPlaceholderText("cn-northwest-1"), "eu-west-1");
    await user.type(
      screen.getByPlaceholderText("https://example.com/graphs/support"),
      "https://coa.example.com/graphs/support",
    );
    await submitFromReview();
    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.sparqlConfiguration;
    expect(cfg.region).toBe("eu-west-1");
    expect(cfg.dataNamedGraph).toBe("https://coa.example.com/graphs/support");
  });

  it("omits the port when it is cleared, so the server default applies", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await fillSparqlStep();
    await user.clear(screen.getByPlaceholderText("8182"));
    await submitFromReview();
    expect(
      mockCreate.mock.calls[0][0].body.databaseSource.sparqlConfiguration.port,
    ).toBeUndefined();
  });

  it("warns that only port 8182 is reachable", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await user.click(screen.getByLabelText("Graph database (SPARQL)"));
    await clickNext();
    expect(screen.getByText(/allow only port 8182/)).toBeInTheDocument();
  });

  it("shows authentication as read-only SigV4 / IAM", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await user.click(screen.getByLabelText("Graph database (SPARQL)"));
    await clickNext();
    expect(screen.getByDisplayValue("SigV4 / IAM")).toHaveAttribute("readonly");
  });

  it("blocks Next without an endpoint", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await user.click(screen.getByLabelText("Graph database (SPARQL)"));
    await clickNext();
    await user.type(
      screen.getByPlaceholderText("support-graph"),
      "support-graph",
    );
    await clickNext();
    expect(
      screen.getByText("SPARQL endpoint is required."),
    ).toBeInTheDocument();
    expect(mockCreate).not.toHaveBeenCalled();
  });

  it("rejects an endpoint that is not a host or https URL", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await fillSparqlStep("http://db.example.com");
    await clickNext();
    expect(screen.getByText(/Must be a host/)).toBeInTheDocument();
  });

  it("rejects a named graph that could break out of an IRI", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await fillSparqlStep();
    await user.type(
      screen.getByPlaceholderText("https://example.com/graphs/support"),
      "https://x/a>b",
    );
    await clickNext();
    expect(
      screen.getByText(/Must be an absolute http\(s\) IRI/),
    ).toBeInTheDocument();
  });

  it("rejects an out-of-range port", async () => {
    render(<ConnectSource />, { wrapper: graphOnWrapper });
    await fillSparqlStep();
    const port = screen.getByPlaceholderText("8182");
    await user.clear(port);
    await user.type(port, "70000");
    await clickNext();
    expect(screen.getByText(/between 1 and 65535/)).toBeInTheDocument();
  });
});

describe("ConnectSource — Chinese document configuration", () => {
  beforeEach(() => {
    window.localStorage.setItem("console.language", "zh-CN");
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("localizes the entity classes and topics section", async () => {
    render(<ConnectSource />, { wrapper });

    await waitFor(() => {
      expect(screen.getAllByText("选择数据源类型").length).toBeGreaterThan(0);
    });
    await user.click(screen.getByLabelText("文档"));
    await user.click(screen.getByRole("button", { name: "下一步" }));

    expect(await screen.findByText("实体类和主题（可选）")).toBeInTheDocument();
    // The name placeholder keeps its ASCII example behind a Chinese lead-in.
    expect(
      screen.getAllByPlaceholderText("例如：product-docs").length,
    ).toBeGreaterThan(0);
    expect(screen.queryByPlaceholderText("e.g. product-docs")).toBeNull();
    expect(screen.getByText("实体类")).toBeInTheDocument();
    expect(screen.getByText("主题")).toBeInTheDocument();
    expect(
      screen.queryByText("Entity classes and topics (optional)"),
    ).not.toBeInTheDocument();
  });

  it("localizes the chunk size control", async () => {
    render(<ConnectSource />, { wrapper });

    await waitFor(() => {
      expect(screen.getAllByText("选择数据源类型").length).toBeGreaterThan(0);
    });
    await user.click(screen.getByLabelText("文档"));
    await user.click(screen.getByRole("button", { name: "下一步" }));
    await user.click(await screen.findByText("高级选项"));

    expect(screen.getByText("分块大小")).toBeInTheDocument();
    await user.click(screen.getByText("默认（256 个 token）"));
    expect(
      screen.getByText("大，适合表格或 CJK 文本（1024 个 token）"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Default (256 tokens)")).not.toBeInTheDocument();
  });
});

describe("ConnectSource opened by somebody whose role does not manage sources", () => {
  afterEach(() => {
    ownGrants = undefined;
    window.localStorage.removeItem("console.language");
  });

  it("says a platform viewer cannot connect a source and leads back to the list, with no form", async () => {
    window.localStorage.setItem("console.language", "en");
    ownGrants = [{ grantId: "own", role: "platform-viewer" }] as GrantSummary[];
    render(<ConnectSource />, { wrapper });
    const notice = screen.getByTestId("action-not-in-role");
    expect(notice).toHaveTextContent("You cannot connect a source");
    expect(notice).toHaveTextContent(
      "Your role in this namespace does not include managing its data sources. If you need to, ask the namespace's owner.",
    );
    expect(screen.queryAllByRole("textbox")).toHaveLength(0);
    expect(
      screen.queryByRole("button", { name: /Next|Connect source/ }),
    ).toBeNull();
    const back = screen.getByRole("link", { name: "Back to sources" });
    expect(back).toHaveAttribute("href", `/namespaces/${NS_ID}/sources`);
    await user.click(back);
    expect(await screen.findByText("SOURCE_LIST")).toBeInTheDocument();
  });

  it("says it in Chinese", () => {
    window.localStorage.setItem("console.language", "zh-CN");
    ownGrants = [{ grantId: "own", role: "platform-viewer" }] as GrantSummary[];
    render(<ConnectSource />, { wrapper });
    expect(screen.getByTestId("action-not-in-role")).toHaveTextContent(
      "你不能连接数据源你在这个数据域里的角色不能管理它的数据源。需要的话，请联系数据域的所有者。返回数据源列表",
    );
  });

  it("is the form for a data steward of the namespace", () => {
    window.localStorage.setItem("console.language", "en");
    ownGrants = [
      { grantId: "own", role: "data-steward", namespaceId: NS_ID },
    ] as GrantSummary[];
    render(<ConnectSource />, { wrapper });
    expect(screen.queryByTestId("action-not-in-role")).toBeNull();
    expect(
      screen.getAllByRole("button", { name: /Next/ }).length,
    ).toBeGreaterThan(0);
  });
});
