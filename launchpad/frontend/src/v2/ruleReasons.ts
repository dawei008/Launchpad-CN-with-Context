import type { TFunction } from "i18next";

/**
 * The reasons the evaluation engine writes itself, without a judge, said in the console's
 * language. A built-in judge's reason is the model's own text and is shown as it came; a
 * few rows are decided by a rule, and their reason is a fixed English sentence of the
 * engine (`backend/app/services/strands_eval/evaluators.py`: an empty answer, the
 * tool-trajectory matchers). The sentence is the code: it is recognised here, so what an
 * older worker wrote and what is already stored read the same. Anything else — a judge's
 * words, a member's own evaluator — is returned untouched.
 *
 * `backend/tests/fixtures/rule_reasons.json` holds what the engine writes today
 * (`tests/evaluation/test_rule_reasons.py` keeps it so); `ruleReasons.test.ts` reads it.
 */
const FIXED: Readonly<Record<string, string>> = {
  "empty answer — the turn's final answer is empty; scored the bottom of the scale without a judge call (deterministic rule)":
    "emptyAnswerBottom",
  "empty answer — the turn's final answer is empty, so there is nothing for this judge to rate; not judged (deterministic rule)":
    "emptyAnswerNotJudged",
  "no expected trajectory on this scenario": "noExpectedTrajectory",
};

/** A stored reason that ends with a reference: an empty-answer sentence with a reference
 *  after the rule's name, "(deterministic rule, <reference>)". Read without it. */
const RULE_REFERENCE = /(\(deterministic rule), [^()]+\)$/;

const MODE = "(exact|in_order|any_order)";
const MATCHED = new RegExp(`^${MODE}: (\\d+)/(\\d+) expected tools matched; actual=(\\[.*\\]) expected=(\\[.*\\])$`, "s");
const NONE_EXPECTED = new RegExp(`^${MODE}: no tools expected; actual=(\\[.*\\])$`, "s");

/** A Python list of names as the engine prints it (`['a', 'b']`) → `a, b`; `[]` → "none". */
function names(t: TFunction, printed: string): string {
  const items = [...printed.matchAll(/'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"/g)].map((m) => m[1] ?? m[2]);
  if (items.length > 0) return items.join(", ");
  return printed.trim() === "[]" ? t("v2.ruleReason.none") : printed;
}

/** `text` as the console says it: a reason of the engine's own in the reader's language,
 *  any other text as it is. */
export function reasonText(t: TFunction, text: string): string;
export function reasonText(t: TFunction, text: string | null | undefined): string | null;
export function reasonText(t: TFunction, text: string | null | undefined): string | null {
  if (text == null) return null;
  const sentence = text.trim();
  const plain = sentence.replace(RULE_REFERENCE, "$1)");
  const fixed = Object.prototype.hasOwnProperty.call(FIXED, plain) ? FIXED[plain] : undefined;
  if (fixed) return t(`v2.ruleReason.${fixed}`);
  const matched = MATCHED.exec(sentence);
  if (matched) {
    return t("v2.ruleReason.trajectoryMatched", {
      mode: t(`v2.ruleReason.mode.${matched[1]}`),
      matched: matched[2],
      total: matched[3],
      actual: names(t, matched[4]),
      expected: names(t, matched[5]),
    });
  }
  const none = NONE_EXPECTED.exec(sentence);
  if (none) {
    return t("v2.ruleReason.trajectoryNoneExpected", {
      mode: t(`v2.ruleReason.mode.${none[1]}`),
      actual: names(t, none[2]),
    });
  }
  return text;
}
