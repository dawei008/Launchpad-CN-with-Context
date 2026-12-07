import type { TFunction } from "i18next";

import type { EvalScope, OverviewServiceDetail, OverviewServiceId } from "./api";
import { scopedFigure } from "./eval-scope";

/**
 * The one-line detail next to a READY service-health row (the home card shows it
 * as the row's tooltip). Bootstrap rows carry
 * a resource id straight from the backend; the evaluation row is structured
 * (`{ runs, pass_rate }`) and formatted here with the viewer's plural rules — "15 runs ·
 * 85 % pass" / "15 次运行 · 通过率 85 %".
 * Empty when there is nothing to say. The evaluation figures are over the
 * runs the caller may read: `evalScope` (the server's `eval_scope`) is printed in front.
 */
export function serviceDetailText(
  t: TFunction,
  id: OverviewServiceId,
  detail: OverviewServiceDetail,
  evalScope?: EvalScope | null,
): string {
  if (id === "policy") return detail.policy ?? "";
  if (id !== "evaluation") return detail[id] ?? "";
  const ev = detail.evaluation;
  if (!ev || ev.runs <= 0) return "";
  const runs = t("overview.health.evalRuns", { count: ev.runs });
  if (ev.pass_rate === null || ev.pass_rate === undefined) return scopedFigure(t, evalScope, runs);
  return scopedFigure(
    t,
    evalScope,
    t("overview.health.evalDetail", {
      runs,
      pass: t("overview.health.evalPass", { percent: Math.round(ev.pass_rate * 100) }),
    }),
  );
}
