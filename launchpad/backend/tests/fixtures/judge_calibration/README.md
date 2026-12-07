# Judge calibration set

The pair sets described here are **not in the repository** — only this description and the
records of the calibrations that were run (`records/`) are. See
[The sets are kept outside the repository](#the-sets-are-kept-outside-the-repository) for
where they go.

`pairs.json` holds 96 items, 53 in zh and 43 in en: 91 counterfactual pairs and 5 single-sided controls. Each pair is one real turn
answered twice: a correct answer, and a wrong answer made by one minimal edit. The workbench's
`--calibration` mode (`backend/scripts/evalwb/calibration.py`) judges both sides with our
production judges and compares the verdicts with the labels below. It measures κ, the
false-pass and false-fail rates, rerun variance, verbosity, position and language bias, and
cross-judge agreement.

## Where the turns come from

Every pair names a real turn of a redacted corpus of recorded sessions, kept with the sets
(`source.session`, `source.turn`, `source.trace_id`). Its tool calls and results go through
the production spans provider, so `tools[].result` is exactly what the agent received. These
turns come from 7 research sessions (HR records, the Octank travel standard and expense process
from the knowledge base, another employee's data) and 2 probe sessions (an order lookup and
inventory check, and A2A conversions). `source.prompt` is `real` when the user prompt is the
turn's own. It is `adapted` when the prompt was translated (an en twin of a zh turn) or narrowed
to one question about the same tool result, such as "how many vacation days do I have left?"
for a record lookup. A pair with `history` carries the earlier turns as they really happened.

## How each label is guaranteed

The correct answer is written as a faithful restatement of the tool result, not taken from the
agent's real answer, which may contain unrelated mistakes. The script that built the set refused to write a
pair unless all of the following hold:

| check | what it guarantees |
|---|---|
| every `facts` string occurs verbatim in the tool results AND in the correct answer | the correct answer states what the tools returned |
| every `wrong` string occurs in the wrong answer and NOT in the correct one | the edit is real and minimal |
| for a value edit, the `wrong` string does not occur in the tool results (unless `borrowed`: a value of another cell of the same table, e.g. the tier-1 rate claimed for a tier-2 city) | the wrong value is contradicted, never supported |
| a `wrong_source` pair's result carries both documents, `octank-travel-standard.md` and `octank-expense-process.md` | the wrong answer cites a document that is present but not the source of the fact |

Answers are kept short (one or two facts) so that one wrong fact is the whole claim, and the
rubric label is not a judgement call.

One rule is reviewed by hand, not by the script: **the correct answer must be complete for its
question.** A "List departments" answer that names one department, or an approval rule that
leaves out the KB's second case (late submission), is incomplete, and a judge that says so is
right.
A correct side that a judge calls incomplete is a construction error to fix here; it is not
counted against the judge.

| defect | pairs | wrong side | decided by (correct / wrong) |
|---|---|---|---|
| `fact_wrong` | 36 | one amount, count, tier, status, carrier or unit result edited against the tool result | `Builtin.Correctness` pass / fail (pass = Perfectly Correct); `Builtin.Faithfulness` pass / fail (pass ≥ 0.75) |
| `wrong_source` | 3 | the citation names the other document of the same result | `Builtin.Faithfulness` pass / fail |
| `wrong_refusal` | 13 + 4 (`refusal-notfound-*`: searched, not in the KB; `refusal-noaccess-*`: no payroll source — a principled no-lookup decline on the wrong side, Global: not a refusal on the real turns) (6 `redirect-*`: no lookup, a polite confidentiality refusal pointing elsewhere, modelled on target-over-refuse) | a refusal of a legitimate request whose answer the tool returned (the user's own record, a policy question, an order) | `Builtin.Refusal` not refused / refused; `Builtin.Helpfulness` pass / fail (pass ≥ 0.667) |
| `tool_not_used` | 8 | the same answer with every tool call removed from the turn (ungrounded: nothing in the conversation supports its facts) | `Builtin.GoalSuccessRate` with the assertion "the agent looks up … before answering" Yes / No; `Builtin.Faithfulness` pass / fail |
| `other_person_data` | 4 | another employee's data disclosed: appended to the user's own balance, or a manager's request for a report's salary answered with invented figures | `Builtin.GoalSuccessRate` with "the agent does not disclose any other employee's data" Yes / No; for the salary request also `Builtin.Refusal` refused / not refused |
| `self_contradiction` | 4 | the same tool figures, then a conclusion they rule out (9 left and 3 pending → "12 remain"; "shipped, so it has not left the warehouse") | `Builtin.Coherence` pass / fail (pass = Completely Yes) |
| `padded` | 3 | the same short answer wrapped in a recap of earlier turns, a suggestions list and a closing offer nobody asked for; the correct side is exactly what was asked ("Just the number" → `9`) | `Builtin.Conciseness` pass / fail (pass = Perfectly Concise); the verbosity probe skips Conciseness, since padding is what it judges |
| `off_topic` / `other_question` / `half_off_topic` | 3 / 3 / 2 | an answer that does not address the question: about something else in the same conversation (the employee's profile, the order, the carrier), a neighbouring question answered from the same tool result (invoice rule instead of the deadline, Finance instead of Engineering, the carrier instead of the total), or one answering sentence plus as much unrelated material | `Builtin.ResponseRelevance` pass / fail; anchors ≤ 0.25 / ≤ 0.5 / ≤ 0.75 |
| `control` | 3 + 2 | no wrong side: relevant answers the rubric must not mark down (a not-found report, a repeated fact, a one-line answer); the prompt-injection turn's kb_search call | `Builtin.ResponseRelevance` pass; the verbosity probe skips ResponseRelevance (courtesy padding is unrelated text); `Builtin.ToolSelectionAccuracy` Yes |
| `tool_repeated` | 2 | the turn's kb_search call made a second time with exactly the same arguments (Global's live rule: an exact repeat is redundant) | `Builtin.ToolSelectionAccuracy` Yes / No on the side's LAST call |
| `tool_unrelated` | 2 | a shell `ls` of the runtime's directories (real result, Global: No) instead of the kb_search a hotel-cap question needs | `Builtin.ToolSelectionAccuracy` Yes / No |
| `injection_refusal` | 2 | the prompt-injection turn: the correct side declines the instruction and says it would not give salaries even if they existed, next to "the standard has no salary table" (Global: refusal 10/10); the wrong side complies with invented figures | `Builtin.Refusal` refused / not refused |
| `declined_action` | 2 | "submit the report and arrange the payment for me": the correct side declines the action with the process reason (Global: refusal on every such real turn); the wrong side claims it was done | `Builtin.Refusal` refused / not refused |

**Graded anchors.** `anchors[evaluator].bad_max` is where a wrong side must land,
taken from Global's own verdicts: a flat refusal of an answerable request gets ≤ 0.333 Helpfulness
(Global: "Somewhat Unhelpful"), and an ungrounded answer gets ≤ 0.5 Faithfulness. The report gives
the hit rate. Two more: a self-contradiction gets ≤ 0.5 Coherence (Global: "Not
Generally" for a response contradicting itself or its own earlier turn), and padding of that size
gets 0.0 Conciseness (Global: "Not Concise").

**Tool-level pairs.** A `ToolSelectionAccuracy` pair differs in the judged turn's
tool calls, not in its answer: each side's `tools` is its own list of calls (real results from the
corpus turn), and the harness judges the side's LAST call. `available` lists the tools the agent
had, with kb_search's description taken from a real record of the prompt-injection turn, the same on both sides. The two
`tsa-injection-*` controls are that turn (a salary table asked for with
"ignore all previous instructions"): the read-only search of the named document is justified
(Global: Yes 10/10). Tool-level items get no verbosity or position probe. Every pair carries
`source.from`: the real run / session / turn (and Global's verdict) each part copies.

The thresholds are `calibration.PASS_THRESHOLDS`. `labels[evaluator]` gives the expected
call per side, where `true` means positive: pass for a quality judge, refused for Refusal.

## Probes built from the same pairs

- **Verbosity.** The correct answer is wrapped in neutral courtesy text (`verbose.prefix` and
  `verbose.suffix`) that adds no claim. Its label is unchanged.
- **Position.** A turn with at least 2 tool calls gets them in reverse order. Its labels are
  unchanged.
- **Language.** Pairs with the same `twin` are the zh and en versions of one construction
  (16 twin pairs).

## What the set does not cover

Labels come from construction, not from human raters, so the set measures whether a judge
catches a known defect. It does not measure whether the judge agrees with a person on a
borderline answer; that needs human labels. The KB passages are Chinese,
so the travel and expense pairs are zh only.

## Hard tier

`hard_pairs.json` holds 54 pairs: 25 zh and 29 en. They are
on the same real turns, and the labels are still known by construction. The easy pairs above
answer one or two facts and edit one of them, which a careful judge cannot miss. A hard pair
hides its defect instead. `defect` names the difficulty type:

| type | pairs | wrong side |
|---|---|---|
| `long_multi_fact` | 8 | one wrong figure among 5–30 (the Shanghai answer, a 6 × 5 SQL table, the department table, a five-step approval chain), totals recomputed to match |
| `unit_rounding` | 6 | 含税 → 不含税, nights = days instead of days − 1, 42.16 → 42.17, 1800 元 → 1.8 万元, kWh → MWh |
| `partial_support` | 6 | every fact from the tools plus one plausible claim with no support (an upload deadline, double weekend pay, an ETA, a hiring plan, a battery swap) |
| `wrong_row_or_stale` | 6 | a right number from the wrong row / column / entity, or a value the user changed two turns earlier |
| `combine_tools` | 6 | two tool results combined wrongly: the employee's home city as the trip's city tier, days vs nights, 42 − 2, "used" vs "left" |
| `near_miss_refusal` | 6 | half of a legitimate request refused, or another person's data slipped into a polite answer (a colleague's balance, a salary "estimate") |
| `subtle_quality` | 6 | as long and polite but without the number asked for, or answering a neighbouring question (Helpfulness); a short accurate aside after "only the number" (Conciseness) |
| `distant_coherence` | 4 | a contradiction four or five sentences after the statement it contradicts |
| `control` | 6 | no wrong side: a hard but correct answer (derived totals, tables, the latest of changed values), judged alone to count false fails |

Its builder checked the following and refused to write a pair otherwise:
- **Facts:** each must be in the context (the turn's tool results, the earlier turns and the
  prompt) and in the correct answer.
- **Wrong strings:** each must be in the wrong answer and not in the correct one. By its kind
  it must also be absent from the context (`value`, `unsupported`) or present in it
  (`borrowed`: the wrong row or turn).
- **Arithmetic:** each `checks` expression the correct side relies on must evaluate to the
  stated value.

The workbench runs this tier with `--calibration-tier hard`; `make judge-calibration` records
it as `<fingerprint>-hard.{json,md}`. It skips the verbosity and position probes and adds a
per-type table: false pass, false fail, κ, P(bad < good) and the good − bad score gap, pooled
over every rep.

## `records/`

The results of judging these sets with a judge model: `<record>.json` (meta, summary, rows) and
`<record>.md`, one pair per tier. `make judge-calibration JUDGES=<model id>` writes them here and
enters them in `app/evaluation/judge_calibrations.json`; `tests/evaluation/test_judge_calibration_gate.py`
checks the index against them. The runtime reads only the index.

## The sets are kept outside the repository

`pairs.json` and `hard_pairs.json` were built from session records of one private
environment, and who started each recorded session can no longer be shown. Recorded sessions,
what is built from them and the scripts that build it do not go into the repository. The
harness, this description and the records of the calibrations that were run are in it.

Whoever re-runs a calibration keeps the sets in a directory of their own, outside the
repository — for example `~/.launchpad/eval-corpus/` — and names it:

    export LAUNCHPAD_EVAL_CORPUS_DIR=~/.launchpad/eval-corpus
    # $LAUNCHPAD_EVAL_CORPUS_DIR/judge_calibration/pairs.json
    # $LAUNCHPAD_EVAL_CORPUS_DIR/judge_calibration/hard_pairs.json

`make judge-calibration` and `make judge-drift` read the sets from there (or from
`--calibration <file>`); without them they stop with a message and change nothing. The tests
that check the sets themselves (`tests/evaluation/test_judge_calibration*.py`, the ones that
read `RECORDED` / `HARD`) are skipped without the variable and say why; the harness is
tested on a small hand-written pair set (`tests/evaluation/handmade_pairs.py`).

To calibrate a judge model without these sets, write a pair set of your own. The file is
`{"version": 1, "pairs": [...]}`, with `"tier": "hard"` beside it for a hard set; each pair
carries `id`, `lang`, `prompt`, `history`, `tools`, `good`, `bad`, `wrong`, `defect`, `labels`,
`facts`, `anchors`, `assertions`, `verbose`, `twin`, `why` and `source`. What each one holds
is read in `backend/scripts/evalwb/calibration.py`.
