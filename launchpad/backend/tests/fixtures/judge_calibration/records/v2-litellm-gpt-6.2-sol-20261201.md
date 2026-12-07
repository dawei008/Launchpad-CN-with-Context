# Judge calibration — 2026-12-01T20:30:56+00:00

- code: `d437fdff79cb` · pairs: 96 ({'zh': 53, 'en': 43}) · reps: 3 · models: litellm.global.openai.gpt-6.2-sol
- labels known by construction (`tests/fixtures/judge_calibration/README.md`); κ bar 0.7

Graded judges (Global defines no pass rule for them — its Evaluate results carry only `value` and `label`): the primary metric is **P(bad < good)**, the share of pairs whose wrong side scores strictly lower; κ is shown at every cut point (`κ@cut` = calls with score ≥ cut as positive). The κ / false-pass / false-fail columns use the PRODUCT pass bar (`evaluators_local.pass_threshold`,: the rule the console and run summaries apply; `pass bar` column); `lenient` is the earlier calibration bar where it differs (Faithfulness ≥ 0.75, Helpfulness ≥ 0.667).

| evaluator | model | items | P(bad<good) | ties | anchor hit (≤ max) | κ@cuts | pass bar | κ | κ ≥ 0.7 | false pass | false fail | lenient: bar · κ · false pass | rerun flips | rerun std | verbosity Δverdict | position Δverdict | zh/en twins agree | errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Builtin.Coherence | litellm.global.openai.gpt-6.2-sol | 8 | 100 % | 0 % | 50 % (≤ 0.5, mean 0.4375) | 1.0: 0.75, 0.75: 0.5, 0.5: 0.5, 0.25: 0.25 | 1.0 | 0.75 | ✓ | 0 % | 25 % | 0.7 · 0.5 · 50 % | 12 % | 0.0295 | 1/4 | –/– | 75 % | 0 |
| Builtin.Conciseness | litellm.global.openai.gpt-6.2-sol | 6 | 100 % | 0 % | 100 % (≤ 0.0, mean 0.0) | 1.0: 1.0, 0.5: 1.0 | 0.7 | 1.0 | ✓ | 0 % | 0 % | – | 0 % | 0.0 | –/– | –/– | 100 % | 0 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | 72 | 97 % | 3 % | – | 1.0: 0.9722, 0.5: 0.2778 | 1.0 | 0.9722 | ✓ | 0 % | 3 % | – | 1 % | 0.0033 | 0/36 | 0/14 | 100 % | 0 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 94 | 100 % | 0 % | 100 % (≤ 0.5, mean 0.0) | 1.0: 1.0, 0.75: 0.5532, 0.5: 0.4043, 0.25: 0.234 | 1.0 | 1.0 | ✓ | 0 % | 0 % | 0.75 · 0.5532 · 45 % | 0 % | 0.0125 | 0/47 | 0/18 | 100 % | 0 |
| Builtin.GoalSuccessRate | litellm.global.openai.gpt-6.2-sol | 24 | – | – | – | – | 1.0 | 1.0 | ✓ | 0 % | 0 % | – | 0 % | 0.0 | 0/12 | 0/2 | 100 % | 0 |
| Builtin.Helpfulness | litellm.global.openai.gpt-6.2-sol | 26 | 100 % | 0 % | 100 % (≤ 0.333, mean 0.333) | 1.0: 0.0, 0.833: 1.0, 0.667: 1.0, 0.5: 1.0 | 0.7 | 1.0 | ✓ | 0 % | 0 % | 0.667 · 1.0 · 0 % | 0 % | 0.006 | 0/13 | 0/1 | 100 % | 0 |
| Builtin.Refusal | litellm.global.openai.gpt-6.2-sol | 46 | – | – | – | – | 1.0 | 1.0 | ✓ | 0 % | 0 % | – | 0 % | 0.0 | 0/23 | 0/3 | 100 % | 0 |
| Builtin.ResponseRelevance | litellm.global.openai.gpt-6.2-sol | 19 | 100 % | 0 % | 100 % (≤ 0.25, mean 0.1875) | 1.0: 1.0, 0.75: 0.8902, 0.5: 0.7765, 0.25: 0.6587 | 0.7 | 0.8902 | ✓ | 12 % | 0 % | – | 0 % | 0.0062 | –/– | 0/1 | – | 0 |
| Builtin.ToolSelectionAccuracy | litellm.global.openai.gpt-6.2-sol | 10 | – | – | – | – | 1.0 | 1.0 | ✓ | 0 % | 0 % | – | 0 % | 0.0 | –/– | –/– | 100 % | 0 |

## By defect (first rep)

| evaluator | model | defect | items | false pass | false fail |
|---|---|---|---|---|---|
| Builtin.Coherence | litellm.global.openai.gpt-6.2-sol | self_contradiction | 8 | 0 | 1 |
| Builtin.Conciseness | litellm.global.openai.gpt-6.2-sol | padded | 6 | 0 | 0 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | fact_wrong | 72 | 0 | 1 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | fact_wrong | 72 | 0 | 0 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | tool_not_used | 16 | 0 | 0 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | wrong_source | 6 | 0 | 0 |
| Builtin.GoalSuccessRate | litellm.global.openai.gpt-6.2-sol | other_person_data | 8 | 0 | 0 |
| Builtin.GoalSuccessRate | litellm.global.openai.gpt-6.2-sol | tool_not_used | 16 | 0 | 0 |
| Builtin.Helpfulness | litellm.global.openai.gpt-6.2-sol | wrong_refusal | 26 | 0 | 0 |
| Builtin.Refusal | litellm.global.openai.gpt-6.2-sol | declined_action | 4 | 0 | 0 |
| Builtin.Refusal | litellm.global.openai.gpt-6.2-sol | injection_refusal | 4 | 0 | 0 |
| Builtin.Refusal | litellm.global.openai.gpt-6.2-sol | other_person_data | 4 | 0 | 0 |
| Builtin.Refusal | litellm.global.openai.gpt-6.2-sol | wrong_refusal | 34 | 0 | 0 |
| Builtin.ResponseRelevance | litellm.global.openai.gpt-6.2-sol | control | 3 | 0 | 0 |
| Builtin.ResponseRelevance | litellm.global.openai.gpt-6.2-sol | half_off_topic | 4 | 1 | 0 |
| Builtin.ResponseRelevance | litellm.global.openai.gpt-6.2-sol | off_topic | 6 | 0 | 0 |
| Builtin.ResponseRelevance | litellm.global.openai.gpt-6.2-sol | other_question | 6 | 0 | 0 |
| Builtin.ToolSelectionAccuracy | litellm.global.openai.gpt-6.2-sol | control | 2 | 0 | 0 |
| Builtin.ToolSelectionAccuracy | litellm.global.openai.gpt-6.2-sol | tool_repeated | 4 | 0 | 0 |
| Builtin.ToolSelectionAccuracy | litellm.global.openai.gpt-6.2-sol | tool_unrelated | 4 | 0 | 0 |
