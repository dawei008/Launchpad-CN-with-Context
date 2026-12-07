import type { EvalPlanResource } from "../../../lib/api";
import { asRecord } from "../../../lib/eval-plan";

/**
 * The V2 page of a dataset / evaluator an evaluation-asset operation created. The
 * server's `link` is a classic `/evaluation?view=datasets|evaluators` address,
 * so the V2 creation outcome builds its own link
 * from the same ids: the local dataset id, or the custom / `Builtin.*` evaluator id.
 */
export function evalResourceV2Link(res: EvalPlanResource): string | null {
  const result = asRecord(res.result);
  if (res.kind === "dataset" && result.dataset_id) {
    const params = { tab: "datasets", view: "dataset", id: String(result.dataset_id) };
    return `/v2/eval/data?${new URLSearchParams(params).toString()}`;
  }
  if ((res.kind === "evaluator" || res.kind === "existing") && result.evaluator_id) {
    const params = { view: "detail", id: String(result.evaluator_id) };
    return `/v2/eval/evaluators?${new URLSearchParams(params).toString()}`;
  }
  return null;
}
