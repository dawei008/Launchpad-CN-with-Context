// @vitest-environment jsdom
import i18next from "i18next";
import { beforeAll, describe, expect, it } from "vitest";

import type { ScorecardRun } from "../lib/api";
import en from "../locales/en/common.json";
import zhCN from "../locales/zh-CN/common.json";
import { failureHint } from "./pages/tasks/scorecardAttention";
import { RUN_FAILURE_CODES, runFailureText } from "./runFailure";

/** the 需要关注 panel, the task detail and the run tables do not show a run's `error`
 *  in English ("job <id> lost after attempt 3 (evaluating 3/10)"): the payload
 *  names the reason (`error_code` + `error_params`) and the console words it in both
 *  languages, the raw text kept for the tooltip. */

beforeAll(async () => {
  await i18next.init({
    lng: "zh-CN", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zhCN } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});

const zh = () => i18next.getFixedT("zh-CN");
const enT = () => i18next.getFixedT("en");
const PARAMS = { job_id: "j1", attempt: 3, progress: "evaluating 3/10", minutes: 30, total: 36, count: 26,
  unit: "evaluator_records", first_error: "E: m", first_class: "failed_turn", code: "run.no_sessions",
  message: "none", type: "TimeoutError", failure_class: "timeout" };

describe("run failure copy", () => {
  it("words every code in both languages", () => {
    for (const code of RUN_FAILURE_CODES) {
      for (const t of [enT(), zh()]) {
        const text = runFailureText({ error: "raw", error_code: code, error_params: PARAMS }, t);
        expect(text, code).toBeTruthy();
        expect(text, code).not.toMatch(/runFailure|unitCoverage|\{\{/);
      }
    }
  });

  it("reads the live examples in Chinese", () => {
    expect(runFailureText({ error: "job 9e80f30c69c5 lost after attempt 3 (evaluating 3/10)", error_code: "job_lost",
      error_params: { job_id: "9e80f30c69c5", attempt: 3, progress: "evaluating 3/10" } }, zh()))
      .toBe("评估任务 9e80f30c69c5 在第 3 次尝试后失联（evaluating 3/10）");
    expect(runFailureText({ error: "stopped by operator", error_code: "stopped_by_operator", error_params: {} }, zh()))
      .toBe("已被操作员停止");
    expect(runFailureText({ error: "26 of 36 …", error_code: "some_records_errored", error_params: { count: 26,
      total: 36, unit: "evaluator_records", first_error: "span_status_error: turn t not scored",
      first_class: "failed_turn" } }, zh()))
      .toBe("26/36 条评估器记录出错 · 首个错误（失败的轮次）：span_status_error: turn t not scored");
  });

  it("falls back to the raw text on an older payload, an unknown code or no known shape", () => {
    expect(runFailureText({ error: "old text" }, zh())).toBe("old text");
    expect(runFailureText({ error: "x", error_code: "brand_new", error_params: {} }, zh())).toBe("x");
    expect(runFailureText({ error: "x", error_code: null }, zh())).toBe("x");
    expect(runFailureText({ error: null }, zh())).toBeNull();
    expect(runFailureText(undefined, zh())).toBeNull();
  });

  it("gives the attention panel the worded, clipped first line", () => {
    const run = { error: "job 9e80f30c69c5 lost after attempt 3 (evaluating 3/10)", error_code: "job_lost",
      error_params: { job_id: "9e80f30c69c5", attempt: 3, progress: "evaluating 3/10" } } as unknown as ScorecardRun;
    expect(failureHint(run, zh())).toBe("评估任务 9e80f30c69c5 在第 3 次尝试后失联（evaluating 3/10）");
    expect(failureHint({ error: null } as unknown as ScorecardRun, zh())).toBe("");
  });
});

/** A run whose initiator was disabled half-way is
 *  `failed` with `evaluation.replay_initiator_inactive` as its reason
 *  (`backend/tests/policy_principal/test_replay_cut_short.py` drives the run); the console
 *  says it in its own language instead of "platform error <code>: <English>". */
describe("a replay cut short because its initiator may not act any more", () => {
  const run = {
    error: "evaluation.replay_initiator_inactive: the replay stopped before it finished — the person who started it may not act any more",
    error_code: "app_error",
    error_params: { code: "evaluation.replay_initiator_inactive", message: "the replay stopped before it finished — the person who started it may not act any more" },
  };

  it("is worded in both languages, without the code or the English text", () => {
    const chinese = runFailureText(run, zh());
    expect(chinese).toBe(zhCN.runFailure.app.replay_initiator_inactive);
    expect(chinese).toContain("发起这次运行的人已不能在这个环境里操作");
    expect(chinese).toContain("运行在中途停下了");
    expect(chinese).not.toMatch(/the replay|平台错误/);
    expect(runFailureText(run, enT())).toBe(en.runFailure.app.replay_initiator_inactive);
  });

  it("leaves every other platform code as it was", () => {
    const other = { error: "run.no_sessions: none", error_code: "app_error", error_params: { code: "run.no_sessions", message: "none" } };
    expect(runFailureText(other, zh())).toBe("平台错误 run.no_sessions：none");
  });
});
