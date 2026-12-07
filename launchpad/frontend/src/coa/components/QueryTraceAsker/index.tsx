// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Who asked a stored query, for the list's "Asked by" column and the detail
 * page's summary.
 *
 * A person is shown by the label serve stored (the e-mail when the token had
 * one). A query that came through a service identity's MCP runtime
 * (`entry: "mcp-service"`) is filed under the signed-in user it was made for,
 * or, when it was made for nobody, under that one identity. The identity is
 * shown by the name the deployment gave it when the record has one, and as
 * "Service identity" otherwise (a bare subject id says nothing); its id
 * follows in a secondary monospace style either way.
 */
import React from "react";
import Box from "@cloudscape-design/components/box";
import type { QueryTraceSummary } from "@app-types";
import { personLabel } from "@utils/person";
import { useAppI18n } from "../../i18n/LocaleProvider";

type Asker = Pick<QueryTraceSummary, "entry" | "principal" | "principalLabel">;

/**
 * The name the deployment gave the service identity (for example
 * "launchpad"), which serve stores as `principalLabel`. A service principal
 * the deployment has no name for keeps its subject id as the label, and
 * a record stored without the name has no label at all; neither
 * is a name.
 */
function serviceIdentityName(asker: Asker): string | undefined {
  const label = asker.principalLabel;
  return label && label !== asker.principal ? label : undefined;
}

/**
 * Whether the label of an `mcp-service` record is a person's. Serve stores a
 * person's e-mail there; a service identity's label is the deployment's name
 * for it (a lower-case letter, then letters and digits) or its subject id,
 * neither of which can hold an "@".
 */
function isPersonLabel(label: string | undefined): label is string {
  return label !== undefined && label.includes("@");
}

export interface AskerDisplay {
  /** The text a reader identifies the asker by. */
  name: string;
  /** The subject id, when it is not already the name. */
  id?: string;
  /** The asker is a service identity, not a person. */
  service: boolean;
}

/** What to show for an asker; `serviceLabel` is the localized "Service identity". */
export function askerDisplay(asker: Asker, serviceLabel: string): AskerDisplay {
  const id = asker.principal ?? asker.principalLabel;
  if (asker.entry === "mcp-service" && !isPersonLabel(asker.principalLabel)) {
    return {
      name: serviceIdentityName(asker) ?? serviceLabel,
      id,
      service: true,
    };
  }
  const name = personLabel(asker.principalLabel ?? asker.principal) || "—";
  return {
    name,
    id:
      asker.principal && asker.principal !== name ? asker.principal : undefined,
    service: false,
  };
}

export const QueryTraceAsker: React.FC<{ asker: Asker }> = ({ asker }) => {
  const { t } = useAppI18n();
  const shown = askerDisplay(asker, t("Service identity"));
  if (!shown.service) {
    // A person: the label alone; the subject id stays available as a tooltip.
    return <span title={shown.id}>{shown.name}</span>;
  }
  return (
    <span data-testid="query-trace-service-asker" title={shown.id}>
      {shown.name}
      {shown.id && (
        <>
          {" "}
          <Box
            variant="span"
            fontSize="body-s"
            color="text-body-secondary"
            data-testid="query-trace-asker-id"
          >
            <span className="coa-asker-id">{shown.id}</span>
          </Box>
        </>
      )}
    </span>
  );
};
