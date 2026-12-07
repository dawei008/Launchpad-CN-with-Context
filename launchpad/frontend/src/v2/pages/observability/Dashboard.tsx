import { useTranslation } from "react-i18next";

import { Icon } from "../../../components/Icon";
import { api, type ObsDashboard, type V2Range } from "../../../lib/api";
import { fmtBucket, fmtCompact } from "./format";
import { fmtDuration, fmtNumber, rangeLabel } from "../../format";
import { cacheHint, tokenSplit } from "../../judgeTokens";
import { useLoad } from "../../hooks";
import { Alert, Card, Kpi, LinkButton, Spin } from "../../ui";
import { useReportCache } from "./common";

function Legend({ items }: { items: { color: string; label: string }[] }) {
  return (
    <div className="v2-observability-legend">
      {items.map((item) => (
        <span key={item.label}>
          <i style={{ background: item.color }} />
          {item.label}
        </span>
      ))}
    </div>
  );
}

function Empty({ text }: { text: string }) {
  return <div className="v2-observability-empty">{text}</div>;
}

function TrafficChart({ data }: { data: ObsDashboard }) {
  const { t } = useTranslation();
  const series = data.series;
  const max = Math.max(1, ...series.map((b) => b.traces));
  const longRange = data.range === "7d";
  return (
    <Card title={t("v2.observability.chart.traffic")} sub={t("v2.observability.chart.trafficSub")} testId="v2-obs-traffic">
      {series.length === 0 ? (
        <Empty text={t("v2.observability.chart.noData")} />
      ) : (
        <>
          <div className="v2-observability-bars">
            {series.map((b) => (
              <div
                key={b.bucket}
                className="b"
                style={{ height: `${Math.max(2, (b.traces / max) * 100)}%` }}
                title={t("v2.observability.chart.bucketTip", {
                  bucket: fmtBucket(b.bucket, longRange),
                  traces: b.traces,
                  errors: b.errors,
                })}
              >
                {b.errors > 0 && <div className="e" style={{ height: `${(b.errors / b.traces) * 100}%` }} />}
              </div>
            ))}
          </div>
          <div className="v2-observability-axis">
            <span>{fmtBucket(series[0].bucket, longRange)}</span>
            {series.length > 2 && <span>{fmtBucket(series[Math.floor(series.length / 2)].bucket, longRange)}</span>}
            <span>{t("v2.observability.chart.now")}</span>
          </div>
          <Legend
            items={[
              { color: "var(--v2-series-1)", label: t("v2.observability.chart.traces") },
              { color: "var(--v2-danger)", label: t("v2.observability.chart.errors") },
            ]}
          />
        </>
      )}
    </Card>
  );
}

function LatencyChart({ data }: { data: ObsDashboard }) {
  const { t } = useTranslation();
  const series = data.series;
  const max = Math.max(1, ...series.map((b) => b.p95_ms));
  const W = 560;
  const TOP = 12;
  const BASE = 132;
  const x = (i: number) => (series.length > 1 ? (i / (series.length - 1)) * W : W / 2);
  const y = (v: number) => BASE - (v / max) * (BASE - TOP);
  const points = (pick: (b: ObsDashboard["series"][number]) => number) =>
    series.map((b, i) => `${x(i).toFixed(1)},${y(pick(b)).toFixed(1)}`).join(" ");
  return (
    <Card title={t("v2.observability.chart.latency")} sub={t("v2.observability.chart.latencySub")} testId="v2-obs-latency">
      {series.length === 0 ? (
        <Empty text={t("v2.observability.chart.noData")} />
      ) : (
        <>
          <svg className="v2-observability-line" viewBox={`0 0 ${W} ${BASE + 8}`} preserveAspectRatio="none" aria-hidden="true">
            <line x1="0" y1={BASE} x2={W} y2={BASE} className="axis" />
            <line x1="0" y1={(BASE + TOP) / 2} x2={W} y2={(BASE + TOP) / 2} className="grid" />
            <line x1="0" y1={TOP} x2={W} y2={TOP} className="grid" />
            <polyline fill="none" stroke="var(--v2-series-2)" strokeWidth="2" vectorEffect="non-scaling-stroke" points={points((b) => b.p95_ms)} />
            <polyline fill="none" stroke="var(--v2-series-1)" strokeWidth="2" vectorEffect="non-scaling-stroke" points={points((b) => b.p50_ms)} />
          </svg>
          <div className="v2-observability-axis">
            <span>{t("v2.observability.chart.peak", { v: fmtDuration(max) })}</span>
            <span>{t("v2.observability.chart.now")}</span>
          </div>
          <Legend
            items={[
              { color: "var(--v2-series-1)", label: `P50 · ${fmtDuration(data.tiles.latency.p50_ms)}` },
              { color: "var(--v2-series-2)", label: `P95 · ${fmtDuration(data.tiles.latency.p95_ms)}` },
            ]}
          />
        </>
      )}
    </Card>
  );
}

function TokensByModel({ data }: { data: ObsDashboard }) {
  const { t } = useTranslation();
  const rows = data.tokens_by_model;
  const grand = Math.max(1, ...rows.map((r) => r.total));

  return (
    <Card title={t("v2.observability.chart.tokens")} sub={t("v2.observability.chart.tokensSub")} testId="v2-obs-tokens">
      {rows.length === 0 ? (
        <Empty text={t("v2.observability.chart.noTokens")} />
      ) : (
        <>
          {rows.map((r) => {
            // the input bar is the whole prompt (cache reads / writes included)
            const split = tokenSplit(r);
            const hint = cacheHint(t, split, fmtNumber);
            return (
              <div className="v2-observability-hbar" key={r.model}>
                <div className="l">
                  <span title={r.model}>{r.model}</span>
                  <b>{fmtCompact(r.total)}</b>
                </div>
                <div className="track" title={[t("v2.observability.chart.inOut", { input: fmtNumber(split.prompt), output: fmtNumber(split.output) }), hint].filter(Boolean).join("\n")}>
                  <div className="seg" style={{ width: `${(split.prompt / grand) * 100}%`, background: "var(--v2-series-1)" }} />
                  <div className="seg" style={{ width: `${(split.output / grand) * 100}%`, background: "var(--v2-series-2)" }} />
                </div>
              </div>
            );
          })}
          <Legend
            items={[
              { color: "var(--v2-series-1)", label: t("v2.observability.chart.input") },
              { color: "var(--v2-series-2)", label: t("v2.observability.chart.output") },
            ]}
          />
        </>
      )}
    </Card>
  );
}

function TopTools({ data }: { data: ObsDashboard }) {
  const { t } = useTranslation();
  const rows = data.top_tools;
  const max = Math.max(1, ...rows.map((r) => r.calls));
  return (
    <Card title={t("v2.observability.chart.tools")} sub={t("v2.observability.chart.toolsSub")} testId="v2-obs-tools">
      {rows.length === 0 ? (
        <Empty text={t("v2.observability.chart.noTools")} />
      ) : (
        <>
          {rows.slice(0, 8).map((r) => (
            <div className="v2-observability-hbar" key={r.tool}>
              <div className="l">
                <span title={r.tool}>{r.tool}</span>
                <b>
                  {t("v2.observability.chart.calls", { count: r.calls })}
                  {r.success_rate != null && ` · ${r.success_rate}%`}
                </b>
              </div>
              <div className="track">
                <div className="seg" style={{ width: `${((r.calls - r.errors) / max) * 100}%`, background: "var(--v2-success)" }} />
                {r.errors > 0 && <div className="seg" style={{ width: `${(r.errors / max) * 100}%`, background: "var(--v2-danger)" }} />}
              </div>
            </div>
          ))}
          <Legend
            items={[
              { color: "var(--v2-success)", label: t("v2.observability.chart.success") },
              { color: "var(--v2-danger)", label: t("v2.observability.chart.failed") },
            ]}
          />
        </>
      )}
    </Card>
  );
}

export function Dashboard({
  range,
  force,
  onCacheHint,
}: {
  range: V2Range;
  force: number;
  onCacheHint: (hint: string | null) => void;
}) {
  const { t } = useTranslation();
  const { data, loading, error, reload } = useLoad(() => api.obsDashboard(range, force > 0), `obs-dash:${range}:${force}`);
  useReportCache(data?.cache.age_seconds, data, loading, onCacheHint);

  if (error && !data) {
    return (
      <Alert tone="error" action={<LinkButton onClick={reload}>{t("v2.common.retry")}</LinkButton>}>
        {t("obs.loadFailed", { msg: error })}
      </Alert>
    );
  }
  if (!data) return <Spin />;

  const { tiles, scope } = data;
  const errPct = (tiles.error_rate * 100).toFixed(1);
  // a new range or a refresh is on its way: the figures on screen are the previous answer's
  const stale = loading;
  return (
    <>
      {error && <Alert tone="error">{t("obs.loadFailed", { msg: error })}</Alert>}
      <p className="sub v2-observability-scope" data-testid="v2-obs-scope" data-viewer={scope.viewer}>
        {t(scope.viewer === "admin" ? "v2.observability.dash.scopeAdmin" : "v2.observability.dash.scopeMember")}
        {scope.system_traces > 0 && ` ${t("v2.observability.dash.systemLeftOut", { count: scope.system_traces })}`}
        {/* a member is not told when other people's calls fill the lists' windows — the
            sizes are stated instead, always */}
        {scope.viewer !== "admin" && scope.trace_limit != null && scope.session_limit != null &&
          ` ${t("v2.observability.dash.window", { traces: scope.trace_limit, sessions: scope.session_limit })}`}
      </p>
      {scope.truncated && (
        <Alert tone="warn">
          <span data-testid="v2-obs-truncated">
            {t("v2.observability.dash.truncated", { traces: scope.trace_limit, sessions: scope.session_limit })}
          </span>
        </Alert>
      )}
      {stale && (
        <div className="v2-spin v2-observability-loading" role="status" data-testid="v2-obs-loading">
          <Icon name="loading" size={16} />
          {t("v2.observability.dash.loading", { range: rangeLabel(t, range) })}
        </div>
      )}
      <div className={stale ? "v2-observability-body stale" : "v2-observability-body"} aria-busy={stale} data-testid="v2-obs-body">
      <div className="v2-kpis">
        <Kpi
          label={t("v2.observability.kpi.traces")}
          value={fmtNumber(tiles.traces.total)}
          sub={t("v2.observability.kpi.tracesSub", { ok: tiles.traces.ok, error: tiles.traces.error })}
          testId="v2-obs-kpi-traces"
        />
        <Kpi
          label={t("v2.observability.kpi.sessions")}
          value={fmtNumber(tiles.sessions.total)}
          sub={t("v2.observability.kpi.agentsActive", { count: tiles.sessions.agents })}
          testId="v2-obs-kpi-sessions"
        />
        <Kpi
          label={t("v2.observability.kpi.errorRate")}
          value={`${errPct}%`}
          tone={tiles.error_rate > 0.05 ? "bad" : undefined}
          sub={t("v2.observability.kpi.errorOf", { errors: tiles.traces.error, total: tiles.traces.total })}
          testId="v2-obs-kpi-error-rate"
        />
        <Kpi
          label={t("v2.observability.kpi.latency")}
          value={
            <>
              {fmtDuration(tiles.latency.p50_ms)}
              <small className="v2-observability-unit"> / {fmtDuration(tiles.latency.p95_ms)}</small>
            </>
          }
          sub={t("v2.observability.kpi.latencySub")}
        />
        <Kpi
          label={t("v2.observability.kpi.tokens")}
          value={fmtCompact(tiles.tokens.total)}
          sub={
            <span title={cacheHint(t, tokenSplit(tiles.tokens), fmtNumber)} data-testid="v2-obs-tokens-sub">
              {t("v2.observability.kpi.tokensSub", {
                input: fmtCompact(tokenSplit(tiles.tokens).prompt),
                output: fmtCompact(tiles.tokens.output),
              })}
            </span>
          }
        />
      </div>
      <div className="v2-grid-2 v2-observability-charts">
        <TrafficChart data={data} />
        <LatencyChart data={data} />
      </div>
      <div className="v2-grid-2 v2-observability-charts">
        <TokensByModel data={data} />
        <TopTools data={data} />
      </div>
      </div>
      <Card title={t("v2.observability.dash.defsTitle")} testId="v2-obs-definitions">
        <ul className="v2-observability-defs">
          {(["defTraces", "defSessions", "defErrors", "defTools", "defLatency", "defTokens"] as const).map((key) => (
            <li key={key}>{t(`v2.observability.dash.${key}`)}</li>
          ))}
        </ul>
      </Card>
    </>
  );
}
