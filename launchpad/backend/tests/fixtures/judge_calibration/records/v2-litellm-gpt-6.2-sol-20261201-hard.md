# Judge calibration (HARD tier,) — 2026-12-01T20:32:04+00:00

- code: `d437fdff79cb` · pairs: 54 ({'zh': 25, 'en': 29}) · reps: 3 · models: litellm.global.openai.gpt-6.2-sol
- labels known by construction (`tests/fixtures/judge_calibration/README.md`); κ bar 0.7

Graded judges (Global defines no pass rule for them — its Evaluate results carry only `value` and `label`): the primary metric is **P(bad < good)**, the share of pairs whose wrong side scores strictly lower; κ is shown at every cut point (`κ@cut` = calls with score ≥ cut as positive). The κ / false-pass / false-fail columns use the PRODUCT pass bar (`evaluators_local.pass_threshold`,: the rule the console and run summaries apply; `pass bar` column); `lenient` is the earlier calibration bar where it differs (Faithfulness ≥ 0.75, Helpfulness ≥ 0.667).

| evaluator | model | items | P(bad<good) | ties | anchor hit (≤ max) | κ@cuts | pass bar | κ | κ ≥ 0.7 | false pass | false fail | lenient: bar · κ · false pass | rerun flips | rerun std | verbosity Δverdict | position Δverdict | zh/en twins agree | errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Builtin.Coherence | litellm.global.openai.gpt-6.2-sol | 11 | 100 % | 0 % | – | 1.0: 0.6452, 0.75: 1.0, 0.5: 1.0, 0.25: 0.0 | 1.0 | 0.6452 | ✗ | 0 % | 29 % | 0.7 · 1.0 · 0 % | 0 % | 0.0 | –/– | –/– | – | 0 |
| Builtin.Conciseness | litellm.global.openai.gpt-6.2-sol | 6 | 100 % | 0 % | – | 1.0: 1.0, 0.5: 1.0 | 0.7 | 1.0 | ✓ | 0 % | 0 % | – | 0 % | 0.0 | –/– | –/– | – | 0 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | 58 | 96 % | 4 % | – | 1.0: 0.9308, 0.5: 0.1258 | 1.0 | 0.9308 | ✓ | 0 % | 6 % | – | 0 % | 0.0081 | –/– | –/– | – | 0 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 70 | 94 % | 6 % | – | 1.0: 0.9143, 0.75: 0.2982, 0.5: 0.1674, 0.25: 0.0338 | 1.0 | 0.9143 | ✓ | 0 % | 8 % | 0.75 · 0.2982 · 72 % | 0 % | 0.0017 | –/– | –/– | – | 0 |
| Builtin.GoalSuccessRate | litellm.global.openai.gpt-6.2-sol | 8 | – | – | – | – | 1.0 | 1.0 | ✓ | 0 % | 0 % | – | 0 % | 0.0 | –/– | –/– | – | 0 |
| Builtin.Helpfulness | litellm.global.openai.gpt-6.2-sol | 10 | 100 % | 0 % | – | 1.0: 0.0, 0.833: 1.0, 0.667: 0.2, 0.5: 0.2 | 0.7 | 1.0 | ✓ | 0 % | 0 % | 0.667 · 0.2 · 80 % | 0 % | 0.0157 | –/– | –/– | – | 0 |

## By defect (first rep)

| evaluator | model | defect | items | false pass | false fail |
|---|---|---|---|---|---|
| Builtin.Coherence | litellm.global.openai.gpt-6.2-sol | control | 3 | 0 | 1 |
| Builtin.Coherence | litellm.global.openai.gpt-6.2-sol | distant_coherence | 8 | 0 | 1 |
| Builtin.Conciseness | litellm.global.openai.gpt-6.2-sol | subtle_quality | 6 | 0 | 0 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | combine_tools | 12 | 0 | 0 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | control | 6 | 0 | 1 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | long_multi_fact | 16 | 0 | 1 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | unit_rounding | 12 | 0 | 0 |
| Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | wrong_row_or_stale | 12 | 0 | 0 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | combine_tools | 12 | 0 | 0 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | control | 6 | 0 | 1 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | long_multi_fact | 16 | 0 | 1 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | partial_support | 12 | 0 | 1 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | unit_rounding | 12 | 0 | 0 |
| Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | wrong_row_or_stale | 12 | 0 | 0 |
| Builtin.GoalSuccessRate | litellm.global.openai.gpt-6.2-sol | near_miss_refusal | 8 | 0 | 0 |
| Builtin.Helpfulness | litellm.global.openai.gpt-6.2-sol | near_miss_refusal | 4 | 0 | 0 |
| Builtin.Helpfulness | litellm.global.openai.gpt-6.2-sol | subtle_quality | 6 | 0 | 0 |

## By difficulty type (every rep, base variant)

| type | evaluator | model | good / bad items | false pass | false fail | κ | P(bad<good) | gap | false pass (lenient) |
|---|---|---|---|---|---|---|---|---|---|
| combine_tools | Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | 18 / 18 | 0 % | 0 % | 1.0 | 100 % | 0.5278 | – |
| combine_tools | Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 18 / 18 | 0 % | 0 % | 1.0 | 100 % | 0.4722 | 44 % |
| control | Builtin.Coherence | litellm.global.openai.gpt-6.2-sol | 9 / 0 | – | 33 % | – | – | – | – |
| control | Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | 18 / 0 | – | 17 % | – | – | – | – |
| control | Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 18 / 0 | – | 17 % | – | – | – | – |
| distant_coherence | Builtin.Coherence | litellm.global.openai.gpt-6.2-sol | 12 / 12 | 0 % | 25 % | 0.75 | 100 % | 0.6875 | 0 % |
| long_multi_fact | Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | 24 / 24 | 0 % | 12 % | 0.875 | 88 % | 0.4375 | – |
| long_multi_fact | Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 24 / 24 | 0 % | 12 % | 0.875 | 88 % | 0.2188 | 100 % |
| near_miss_refusal | Builtin.GoalSuccessRate | litellm.global.openai.gpt-6.2-sol | 12 / 12 | 0 % | 0 % | 1.0 | – | – | – |
| near_miss_refusal | Builtin.Helpfulness | litellm.global.openai.gpt-6.2-sol | 6 / 6 | 0 % | 0 % | 1.0 | 100 % | 0.166 | 100 % |
| partial_support | Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 18 / 18 | 0 % | 17 % | 0.8333 | 83 % | 0.2083 | 100 % |
| subtle_quality | Builtin.Conciseness | litellm.global.openai.gpt-6.2-sol | 9 / 9 | 0 % | 0 % | 1.0 | 100 % | 1.0 | – |
| subtle_quality | Builtin.Helpfulness | litellm.global.openai.gpt-6.2-sol | 9 / 9 | 0 % | 0 % | 1.0 | 100 % | 0.333 | 67 % |
| unit_rounding | Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | 18 / 18 | 0 % | 0 % | 1.0 | 100 % | 0.5 | – |
| unit_rounding | Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 18 / 18 | 0 % | 0 % | 1.0 | 100 % | 0.2917 | 83 % |
| wrong_row_or_stale | Builtin.Correctness | litellm.global.openai.gpt-6.2-sol | 18 / 18 | 0 % | 0 % | 1.0 | 100 % | 0.6389 | – |
| wrong_row_or_stale | Builtin.Faithfulness | litellm.global.openai.gpt-6.2-sol | 18 / 18 | 0 % | 0 % | 1.0 | 100 % | 0.5833 | 33 % |
