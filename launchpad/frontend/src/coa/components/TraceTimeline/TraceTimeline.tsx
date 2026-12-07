// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Timeline of a stored query trace: one bar per step on a shared time axis.
 *
 * It is a table. Every step is a row that states its name, status, start and
 * length in text; the bars repeat those numbers as a picture and are hidden
 * from assistive technology. The members of a parallel group share one track,
 * so their bars overlap in time the way the work did.
 */
import React from "react";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import type { QueryTraceStep } from "@app-types";
import {
  localizeTraceStatus,
  localizeTraceStep,
  mapTraceStatus,
} from "@components/Chat/step-labels";
import {
  computeTimelineLayout,
  formatMs,
  type TimelineBar,
} from "@utils/trace-timeline";
import { queryStatusLabel, queryStatusType } from "@utils/query-trace-labels";
import { useAppI18n, type AppTranslate } from "../../i18n/LocaleProvider";
import "./trace-timeline.css";

export interface TraceTimelineProps {
  steps: readonly QueryTraceStep[];
  totalMs: number;
  mode?: string;
  answeredBy?: string;
}

/** Height of a track, and of the band the bars are drawn in, in pixels. */
const TRACK_PX = 20;
const BAND_PX = 12;

function barLabel(bar: TimelineBar, t: AppTranslate): string {
  return bar.marker
    ? t("Query ended without an answer")
    : localizeTraceStep(t, bar.step);
}

function barStatus(bar: TimelineBar, t: AppTranslate): string {
  // The closing marker carries the record's status, not a step status.
  return bar.marker
    ? queryStatusLabel(bar.status, t)
    : localizeTraceStatus(t, bar.status);
}

/**
 * One row's track. A step draws its own bar. The step that names a parallel
 * group draws the group's span as an outline with every member inside it, one
 * thin lane each, so the overlap is visible on a single row.
 */
function Track({
  bar,
  members,
  locale,
  t,
}: {
  bar: TimelineBar;
  members: readonly TimelineBar[];
  locale: string;
  t: AppTranslate;
}) {
  const lane = members.length > 0 ? BAND_PX / members.length : BAND_PX;
  const top = (TRACK_PX - BAND_PX) / 2;
  const mark = (
    b: TimelineBar,
    style: React.CSSProperties,
    outline: boolean,
    testId: string,
  ) => (
    <span
      key={testId}
      className="coa-timeline-bar"
      data-testid={testId}
      data-tone={b.tone}
      data-answering={b.answering ? "true" : undefined}
      data-marker={b.marker ? "true" : undefined}
      data-group-parent={outline ? "true" : undefined}
      title={`${barLabel(b, t)} — ${barStatus(b, t)} — ${formatMs(b.startMs, locale)} → ${formatMs(b.endMs, locale)}`}
      style={{
        left: `${b.leftPct}%`,
        width: b.marker ? undefined : `${b.widthPct}%`,
        ...style,
      }}
    />
  );
  return (
    <div
      className="coa-timeline-track"
      style={{ height: TRACK_PX }}
      aria-hidden="true"
    >
      {mark(
        bar,
        members.length > 0
          ? { top: top - 2, height: BAND_PX + 4 }
          : { top, height: BAND_PX },
        members.length > 0,
        `timeline-bar-${bar.index}`,
      )}
      {members.map((m, i) =>
        mark(
          m,
          { top: top + i * lane, height: Math.max(2, lane - 1) },
          false,
          `timeline-member-${bar.index}-${m.index}`,
        ),
      )}
    </div>
  );
}

export const TraceTimeline: React.FC<TraceTimelineProps> = ({
  steps,
  totalMs,
  mode,
  answeredBy,
}) => {
  const { t, locale } = useAppI18n();
  const layout = computeTimelineLayout({ steps, totalMs, mode, answeredBy });

  if (steps.length === 0) {
    return (
      <Box color="text-body-secondary">
        {t("No steps were recorded for this query.")}
      </Box>
    );
  }

  const hasAnswering = layout.rows.some((r) => r.bars.some((b) => b.answering));

  return (
    <div className="coa-timeline-root">
      {layout.timing === "estimated" && (
        <Box
          variant="p"
          color="text-body-secondary"
          data-testid="timeline-estimated-note"
        >
          {t(
            "This record has no recorded step times. Positions are estimated by adding the step durations up in order, so gaps between steps are not shown.",
          )}
        </Box>
      )}
      {layout.timing === "recorded-order" && (
        <Box
          variant="p"
          color="text-body-secondary"
          data-testid="timeline-order-note"
        >
          {t(
            "Deep Reasoning steps report the time since the query started, so each bar runs from the previous recorded step to the moment this step was recorded.",
          )}
        </Box>
      )}
      {answeredBy === "deep-reasoning" && (
        <Box
          variant="p"
          color="text-body-secondary"
          data-testid="timeline-deep-reasoning-note"
        >
          {t(
            "The answer came from Deep Reasoning as a whole, so no single step is marked as the answering tier.",
          )}
        </Box>
      )}
      <ul className="coa-timeline-legend" aria-hidden="true">
        <li>
          <span className="coa-timeline-bar" data-tone="ok" />
          {t("Step")}
        </li>
        <li>
          <span className="coa-timeline-bar" data-tone="problem" />
          {t("Failed or denied")}
        </li>
        <li>
          <span className="coa-timeline-bar" data-tone="warning" />
          {t("Timed out or degraded")}
        </li>
        <li>
          <span className="coa-timeline-bar" data-tone="neutral" />
          {t("Skipped")}
        </li>
        {hasAnswering && (
          <li>
            <span
              className="coa-timeline-bar"
              data-tone="ok"
              data-answering="true"
            />
            {t("Answering tier")}
          </li>
        )}
      </ul>
      <div
        className="coa-timeline"
        role="region"
        aria-label={t("Step timeline")}
        tabIndex={0}
      >
        <table>
          <thead>
            <tr>
              <th scope="col">{t("Step")}</th>
              <th scope="col">{t("Status")}</th>
              <th scope="col" className="coa-timeline-num">
                {t("Start")}
              </th>
              <th scope="col" className="coa-timeline-num">
                {t("End")}
              </th>
              <th scope="col" className="coa-timeline-track-cell">
                <div className="coa-timeline-axis">
                  <span>{formatMs(0, locale)}</span>
                  <span>{formatMs(layout.axisMs, locale)}</span>
                </div>
              </th>
            </tr>
          </thead>
          <tbody>
            {layout.rows.flatMap((row) =>
              row.bars.map((bar) => {
                const members =
                  bar.groupParent && row.parallelGroup
                    ? row.bars.filter((b) => !b.groupParent)
                    : [];
                return (
                  <tr key={bar.index} data-testid={`timeline-row-${bar.index}`}>
                    <th
                      scope="row"
                      className={
                        row.parallelGroup && !bar.groupParent
                          ? "coa-timeline-child"
                          : undefined
                      }
                    >
                      {barLabel(bar, t)}{" "}
                      {bar.answering && (
                        <Badge color="blue">{t("Answering tier")}</Badge>
                      )}{" "}
                      {members.length > 0 && (
                        <Badge color="grey">{t("Parallel")}</Badge>
                      )}
                    </th>
                    <td>
                      <StatusIndicator
                        type={
                          bar.marker
                            ? queryStatusType(bar.status)
                            : mapTraceStatus(bar.status)
                        }
                      >
                        {barStatus(bar, t)}
                      </StatusIndicator>
                    </td>
                    <td className="coa-timeline-num">
                      {formatMs(bar.startMs, locale)}
                    </td>
                    <td className="coa-timeline-num">
                      {formatMs(bar.endMs, locale)}
                    </td>
                    <td className="coa-timeline-track-cell">
                      <Track
                        bar={bar}
                        members={members}
                        locale={locale}
                        t={t}
                      />
                    </td>
                  </tr>
                );
              }),
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
