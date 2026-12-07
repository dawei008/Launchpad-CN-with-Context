import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { Icon } from "../../../components/Icon";
import type { OverviewInfo } from "../../../lib/api";
import { useFeatures } from "../../../lib/capabilities";
import { serviceDetailText } from "../../../lib/service-detail";
import { Alert, Card, Spin } from "../../ui";
import { services } from "./common";

/** The data semantics row: answered = ready, not answered = something to look at;
 *  `signin` = it answered that it does not accept this person's sign-in. */
const DATA_STATE = { loading: "idle", ready: "ok", failed: "warn", signin: "warn" } as const;

/**
 * 平台服务状态 — the service-health panel, one row per AgentCore service,
 * and one for the data semantics service (COA) for whoever has that centre: `data` is how
 * the workbench's one request to it went (`home/dataOverview.ts`) — `ready` means it
 * answered this person just now; `null` leaves the row out.
 */
export function ServiceHealth({
  info,
  error,
  onRetry,
  activeAgents,
  data = null,
}: {
  info: OverviewInfo | null;
  error: string | null;
  onRetry: () => void;
  activeAgents: number | null;
  data?: "loading" | "ready" | "failed" | "signin" | null;
}) {
  const { t } = useTranslation();
  const { features } = useFeatures();
  // a feature-gated row (policy) waits for the server's answer instead of flashing in
  const rows = services().filter((s) => !s.feature || features?.has(s.feature) === true);
  return (
    <Card
      title={t("v2.home.health.title")}
      sub={t(data === null ? "v2.home.health.sub" : "v2.home.health.subWithData")}
      testId="v2-home-health"
    >
      {/* never answered: every row would otherwise claim "not created yet" */}
      {info === null && error ? (
        <Alert tone="error">
          {error}{" "}
          <button type="button" className="v2-link" onClick={onRetry}>
            {t("v2.common.retry")}
          </button>
        </Alert>
      ) : info === null ? (
        <Spin />
      ) : (
        <ul className="v2-home-health">
          {rows.map(({ id, kind, to }) => {
            const ready = id === "runtime" ? (activeAgents ?? 0) > 0 : Boolean(info.services[id]);
            const detail = id === "runtime" ? "" : serviceDetailText(t, id, info.service_detail, info.eval_scope);
            const state = ready ? "ok" : kind === "usage" ? "idle" : "warn";
            const text =
              id === "runtime" && ready
                ? t("v2.home.health.activeCount", { count: activeAgents ?? 0 })
                : ready
                  ? t("v2.home.health.ready")
                  : kind === "usage"
                    ? t(`v2.home.health.creates.${id}`)
                    : t("v2.home.health.pending");
            return (
              <li key={id} data-testid={`v2-health-${id}`}>
                <Link to={to}>
                  <span className={`dot ${state}`} aria-hidden="true" />
                  <span className="name">{t(`overview.health.${id}`)}</span>
                  <span className={`state ${state}`} title={detail || undefined}>
                    {text}
                  </span>
                  <Icon name="angle-right" size={14} />
                </Link>
              </li>
            );
          })}
          {data !== null && (
            <li data-testid="v2-health-data" data-state={data}>
              <Link to="/namespaces" data-testid="v2-health-data-link">
                <span className={`dot ${DATA_STATE[data]}`} aria-hidden="true" />
                <span className="name">{t("v2.home.health.dataName")}</span>
                <span className={`state ${DATA_STATE[data]}`} title={t(`v2.home.health.dataHint.${data}`)}>
                  {t(`v2.home.health.data.${data}`)}
                </span>
                <Icon name="angle-right" size={14} />
              </Link>
            </li>
          )}
        </ul>
      )}
    </Card>
  );
}
