// Runtime-canary constants the canary pages share (`v2/pages/canary`): the evaluators
// the online evaluation configs score both arms with by default, and how many a canary
// may choose.

// What the online evaluation configs score both arms with when the operator doesn't
// touch the chips — mirrors `app.evaluation.online_evaluators.ONLINE_EVAL_DEFAULT`.
export const ONLINE_EVAL_DEFAULT = ["Builtin.GoalSuccessRate", "Builtin.Helpfulness"];
export const ONLINE_EVAL_MAX = 10; // CreateOnlineEvaluationConfig caps the list at 10
