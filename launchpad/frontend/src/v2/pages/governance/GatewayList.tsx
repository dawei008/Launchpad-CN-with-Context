import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useSearchParams } from "react-router-dom";

import { useAuth } from "../../../auth/auth-context";
import { api, type GovernanceGatewaySummary, type GovernanceUnmanagedGateway } from "../../../lib/api";
import { governanceError } from "../../../lib/governance";
import { useLoad, usePaged } from "../../hooks";
import {
  Alert,
  Button,
  Card,
  type Column,
  Kpi,
  LinkButton,
  Pager,
  SearchInput,
  Table,
  Tag,
} from "../../ui";
import { StatusTag } from "./widgets";

/**
 * The environment's MCP gateways: the one it was set up with and the ones an administrator
 * adopted. The cloud account may hold others (other environments', other tools'): a member is
 * never shown them; an administrator is, in a section of its own, to adopt from.
 */
export function GatewayList() {
  const { t } = useTranslation();
  const { isAdmin } = useAuth();
  const [, setParams] = useSearchParams();
  const [force, setForce] = useState(0);
  // the first load may be served from the backend cache; REFRESH bypasses it
  const { data, loading, error, reload } = useLoad(
    () => api.listGovernanceGateways(force > 0).catch((err: unknown) => Promise.reject(new Error(governanceError(err)))),
    `gov-gateways:${force}`,
  );
  const [q, setQ] = useState("");

  const gateways = useMemo(() => data?.gateways ?? [], [data]);
  // the server sends these to an administrator only; the check here is for the layout
  const others = useMemo(() => (isAdmin ? data?.unmanaged_gateways ?? [] : []), [data, isAdmin]);
  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase();
    return gateways.filter((gateway) => !needle || `${gateway.name} ${gateway.id} ${gateway.description}`.toLowerCase().includes(needle));
  }, [gateways, q]);
  const paged = usePaged(rows, 12);

  const open = (gateway: { id: string }) => setParams({ view: "gateway", gateway: gateway.id });

  const columns: Column<GovernanceGatewaySummary>[] = [
    {
      key: "name",
      title: t("v2.governance.colGateway"),
      render: (gateway) => (
        <>
          <LinkButton onClick={() => open(gateway)} testId={`v2-governance-gw-${gateway.id}`}>
            <span className="ellipsis" style={{ maxWidth: 260 }} title={gateway.name}>
              {gateway.name}
            </span>
          </LinkButton>
          <span className="sub mono" title={gateway.arn}>
            ID: {gateway.id}
          </span>
        </>
      ),
    },
    {
      key: "status",
      title: t("v2.governance.colStatus"),
      render: (gateway) => (
        <>
          <StatusTag status={gateway.status} title={gateway.status_reasons.join("; ") || undefined} />
          <span className="sub mono" title={t("v2.governance.colAuthorizer")}>
            {gateway.authorizer_type}
          </span>
        </>
      ),
    },
    { key: "targets", title: t("v2.governance.colTargets"), className: "num", render: (gateway) => gateway.target_count },
    {
      key: "origin",
      title: t("v2.governance.colOrigin"),
      render: (gateway) => (
        <Tag tone={gateway.origin === "adopted" ? "blue" : "green"} dot>
          {t(gateway.origin === "adopted" ? "v2.governance.originAdopted" : "v2.governance.originEnvironment")}
        </Tag>
      ),
    },
    {
      key: "ops",
      title: t("v2.common.actions"),
      className: "right",
      render: (gateway) => (
        <div className="v2-actions">
          <LinkButton onClick={() => open(gateway)}>{t("v2.common.view")}</LinkButton>
        </div>
      ),
    },
  ];

  const otherColumns: Column<GovernanceUnmanagedGateway>[] = [
    {
      key: "name",
      title: t("v2.governance.colGateway"),
      render: (gateway) => (
        <>
          <span className="ellipsis" style={{ maxWidth: 260 }} title={gateway.name}>
            {gateway.name}
          </span>
          <span className="sub mono">ID: {gateway.id}</span>
        </>
      ),
    },
    { key: "status", title: t("v2.governance.colStatus"), render: (gateway) => <StatusTag status={gateway.status ?? ""} /> },
    {
      key: "ops",
      title: t("v2.common.actions"),
      className: "right",
      render: (gateway) => (
        <div className="v2-actions">
          <LinkButton onClick={() => open(gateway)} testId={`v2-governance-other-${gateway.id}`}>
            {t("v2.governance.reviewToAdopt")}
          </LinkButton>
        </div>
      ),
    },
  ];

  const source = [data?.account_id, data?.region].filter(Boolean).join(" / ");

  return (
    <>
      <div className="v2-kpis">
        <Kpi label={t("v2.governance.kpi.gateways")} value={data ? gateways.length : "—"} sub={source || undefined} />
      </div>
      <Card>
        <div className="v2-toolbar">
          <Button onClick={() => (force ? reload() : setForce(1))} testId="v2-governance-refresh">
            {t("v2.common.refresh")}
          </Button>
          <div className="end">
            <SearchInput value={q} onChange={setQ} placeholder={t("v2.governance.search")} />
            <span className="v2-count">{t("v2.common.total", { count: rows.length })}</span>
          </div>
        </div>
        <Table
          columns={columns}
          rows={paged.slice}
          rowKey={(gateway) => gateway.id}
          loading={loading}
          error={error}
          onRetry={reload}
          empty={gateways.length ? t("v2.governance.noMatch") : t("v2.governance.empty")}
          testId="v2-governance-gateways"
        />
        <Pager page={paged.page} pages={paged.pages} total={paged.total} onPage={paged.setPage} />
      </Card>
      {isAdmin && others.length > 0 && (
        <Card title={t("v2.governance.othersTitle")} sub={t("v2.governance.othersSub", { count: others.length })}>
          <Alert tone="warn">{t("v2.governance.othersNote")}</Alert>
          <Table
            columns={otherColumns}
            rows={others}
            rowKey={(gateway) => gateway.id}
            empty={t("v2.governance.empty")}
            testId="v2-governance-other-gateways"
          />
        </Card>
      )}
    </>
  );
}
