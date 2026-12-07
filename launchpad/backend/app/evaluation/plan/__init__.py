"""The "generate an evaluation plan" wizard of the Evaluation group.

Pick an Agent → a model drafts test scenarios and evaluator suggestions for it
(``generation``, ``prompts``, gated by ``source``) → the platform turns them into a
reviewed, versioned plan (``contract``) → the person edits and confirms it → one click
creates the dataset and the evaluators (``assets``; a code evaluator is a
``launchpad-evalfn-*`` Lambda running the reviewed static handler in ``lambda_runtime``).

Rows: ``models`` (``eval_plan_sources``, ``eval_asset_plans``, ``eval_asset_operations``).
Who may use a row: ``access``. Routes: ``routers`` (``/api/eval/plan-sources/**``).
"""
