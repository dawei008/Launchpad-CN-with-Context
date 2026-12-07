import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import type { DataDomain } from "../../../coa-shell/data-overview";
import { fmtTime } from "../../format";
import { Alert, Button, Card, type Column, Table, Tag, type TagTone } from "../../ui";
import { dataEntries, type DataPanel } from "./dataOverview";

/** COA's lifecycle states of a data domain, in the data pages' own words. */
const STATUS_TONE: Record<string, TagTone> = { ACTIVE: "green", ARCHIVED: "gray", DELETING: "orange", DELETE_FAILED: "red" };

/** How many domains the card lists: the ones changed last. */
const SHOWN = 5;

/**
 * 数据语义 — the data semantics centre on the workbench: its four pages, and the data
 * domains the signed-in person may see (name, state, data sources, last change). Rendered
 * only for somebody who has the centre (`useDataPanel`); when COA does not answer, the
 * card says so and offers to ask again, and the four entries stay.
 */
export function DataSemantics({ panel }: { panel: Exclude<DataPanel, { state: "off" }> }) {
  const { t } = useTranslation();
  const domains = panel.state === "ready" ? panel.overview.domains : [];
  const columns: Column<DataDomain>[] = [
    {
      key: "name",
      title: t("v2.home.data.colDomain"),
      render: (domain) => (
        <>
          <Link to={`/namespaces/${encodeURIComponent(domain.id)}`} className="v2-link" data-testid="v2-home-data-domain">
            <span className="ellipsis" style={{ maxWidth: 320 }} title={domain.displayName ?? domain.name}>
              {domain.displayName ?? domain.name}
            </span>
          </Link>
          {domain.displayName && <span className="sub mono">{domain.name}</span>}
        </>
      ),
    },
    {
      key: "status",
      title: t("v2.home.data.colStatus"),
      render: (domain) => (
        <Tag dot tone={STATUS_TONE[domain.status] ?? "gray"}>
          {t(`v2.home.data.status.${domain.status}`, { defaultValue: domain.status })}
        </Tag>
      ),
    },
    {
      key: "sources",
      title: t("v2.home.data.colSources"),
      className: "nowrap",
      render: (domain) => (domain.sourceCount === null ? "—" : domain.sourceCount),
    },
    { key: "updated", title: t("v2.home.data.colUpdated"), className: "nowrap", render: (domain) => fmtTime(domain.updatedAt) },
  ];
  return (
    <Card title={t("v2.home.data.title")} sub={t("v2.home.data.sub")} flush testId="v2-home-data">
      <div className="v2-home-data-entries">
        {dataEntries().map((entry) => (
          <Link key={entry.to} to={entry.to} className="v2-flow-step" data-testid={`v2-home-data-entry-${entry.key}`}>
            <span className="t">{t(entry.labelKey)}</span>
            <span className="d">{t(`v2.home.data.entry.${entry.key}`)}</span>
          </Link>
        ))}
      </div>
      {panel.state === "failed" ? (
        <div className="v2-home-data-notice">
          <Alert
            tone="warn"
            testId="v2-home-data-unavailable"
            action={
              <Button size="sm" onClick={panel.reload} testId="v2-home-data-retry">
                {t("v2.common.retry")}
              </Button>
            }
          >
            {panel.failure === "sign_in"
              ? t("v2.home.data.signInAgain")
              : t("v2.home.data.unavailable", {
                  reason: t(`v2.home.data.failure.${panel.failure}`, { status: panel.status ?? "" }),
                })}
          </Alert>
        </div>
      ) : (
        <div className="v2-home-data-list">
          <Table
            columns={columns}
            rows={domains.slice(0, SHOWN)}
            rowKey={(domain) => domain.id}
            loading={panel.state === "loading"}
            empty={t("v2.home.data.empty")}
          />
          {domains.length > SHOWN && (
            <p className="v2-muted v2-home-data-more" data-testid="v2-home-data-more">
              {t("v2.home.data.more", { shown: SHOWN, count: domains.length })}{" "}
              <Link to="/namespaces" className="v2-link" data-testid="v2-home-data-all">
                {t("v2.home.data.all")}
              </Link>
            </p>
          )}
        </div>
      )}
    </Card>
  );
}
