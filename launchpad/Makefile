.PHONY: adot-node-canary policy-engine policy-engine-artifact policy-engine-bench dev verify bootstrap backend frontend lint-cn contract graph-coverage graph-soak soak graph-faults eval-local judge-calibration judge-drift

dev:
	bash scripts/dev.sh

verify:
	bash scripts/verify.sh

# Policy engine (Rust): tests + local release build; the arm64 artifact for the hub host
policy-engine:
	cd policy-engine && cargo test --locked -q && cargo build --locked --release

policy-engine-artifact:
	bash policy-engine/packaging/build-artifact.sh

# decide latency per shard, stateless vs recorded.
# On the hub host: /opt/launchpad-policy-engine/bin/launchpad-policy-engine bench --dir /var/lib/launchpad-policy-engine
policy-engine-bench:
	cd policy-engine && cargo build --locked --release -q && ./target/release/launchpad-policy-engine bench --iterations 2000 --shards 2

# Needs LAUNCHPAD_ENV_NAME (a named environment; scripts/bootstrap.py refuses an empty or
# frozen one before any AWS call — an empty name is the frozen default environment).
bootstrap:
	cd backend && uv run python ../scripts/bootstrap.py

backend:
	cd backend && uv run uvicorn app.main:app --reload --port 8000

frontend:
	cd frontend && npm run dev

lint-cn:
	bash scripts/cn_lint.sh

# Every target below that starts pytest puts it through the queue script when HEAVY_RUN names
# one (a machine several worktrees share: the command runs under a memory cap) and runs it
# directly when it does not: $(VIA) waits for a slot (a suite), $(VIA) --now does not (one file).
VIA := $(CURDIR)/../tools/check/via-heavy-run.sh

# The property-based API contract run alone (it also runs inside `make verify`'s backend
# pytest step): hermetic, in-process, see docs/cn/interfaces/testing.md.
contract:
	cd backend && $(VIA) --now uv run pytest tests/contract/test_openapi_schemathesis.py -q --hypothesis-show-statistics

# Lifecycle-graph coverage (docs/cn/interfaces/testing.md §6.7): walks every
# prime path / edge pair of backend/tests/graph/graphs/*.yaml through the hermetic API executor
# (the same tests `make verify` runs) and writes the edges / prime paths covered per graph to
# the report file the recipe names (+ .json). Hermetic, no AWS. Set
# LAUNCHPAD_SOAK=1 to walk every edge pair (the soak twins) as well.
# The report also carries the loop-engine table (testing.md §6.8: random
# walks, neighbourhood paths, cross-graph walks) and the loop rounds, one line each (round ·
# method · findings · zero-yield streak /3; stop after three consecutive zero-yield rounds, a
# zero round switches method). It also runs the seeded fault walks (LAUNCHPAD_FAULT_WALKS=1) so
# the report counts them although `make verify` does not run them.
graph-coverage:
	cd backend && LAUNCHPAD_GRAPH_REPORT=$(CURDIR)/docs/cn/reports/graph-coverage.md LAUNCHPAD_FAULT_WALKS=1 \
		$(VIA) uv run pytest tests/graph -q -n auto -p no:cacheprovider

# The loop-engine soak (NOT in `make verify`; ~15–30 min on a 32-core host): every edge pair
# of every graph, 200 seeded random walks per graph, 60 cross-graph walks per pairing. A
# failure is a finding: shrink it (the walk runner prints the minimal sequence + repro-hash),
# register it and pin it — never weaken the oracle.
# `LAUNCHPAD_LOOP_ROUND=<n> make graph-soak` draws round n's FRESH seed window (walks
# [(n-1)·200, n·200), cross walks [(n-1)·60, n·60)) so a later round never replays an earlier one
# (testing.md §6.8); default 1.
graph-soak:
	cd backend && LAUNCHPAD_SOAK=1 LAUNCHPAD_LOOP_ROUND=$${LAUNCHPAD_LOOP_ROUND:-1} \
		$(VIA) uv run pytest tests/graph -q -n auto -p no:cacheprovider --durations=40

# The WHOLE soak (NOT in `make verify`; about 7,800 tests, 1.5–2 h at 6 workers):
# every `LAUNCHPAD_SOAK=1` variant of the backend, not only the graph ones —
# `tests/graph` (what `make graph-soak` runs), the model and property state machines
# (`tests/model`, `tests/property`) and the policy engine's resilience file. Run it once per
# release, before the release check: nothing else runs these
# variants. A failure is a finding — shrink, register, pin (as
# `graph-soak`). `SOAK_WORKERS=<n>` sets the worker count (default 6); `LAUNCHPAD_LOOP_ROUND`
# as for `graph-soak`. For the run to be complete the worktree needs the built policy engine
# (`make policy-engine`, else `test_engine_resilience.py` is skipped) and
# `frontend/node_modules` (else the console differential of `test_scorecard_properties.py`
# is skipped); put pytest's TMPDIR on a short path of the system disk.
# Two steps. The engine's latency budget (`test_decide_latency_budget`: decide p50 <= 10 ms,
# "on a quiet host") is a TIMING test: inside the parallel run it measures the other workers
# (p50 10.35 ms at 6 workers, 2.6 ms alone), so it is left out of step one and
# run on its own once the workers are gone. Same test, same budget.
SOAK_TIMING := tests/policy_principal/test_engine_resilience.py::test_decide_latency_budget
soak:
	cd backend && LAUNCHPAD_SOAK=1 LAUNCHPAD_LOOP_ROUND=$${LAUNCHPAD_LOOP_ROUND:-1} \
		$(VIA) uv run pytest tests/graph tests/model tests/property \
		tests/policy_principal/test_engine_resilience.py \
		--deselect $(SOAK_TIMING) \
		-q -n $${SOAK_WORKERS:-6} -p no:cacheprovider --durations=40
	cd backend && LAUNCHPAD_SOAK=1 $(VIA) --now uv run pytest $(SOAK_TIMING) -q -p no:cacheprovider

# The seeded fault walks (testing.md §6.9) at their fixed verify shape — 4 seeds per graph and
# the 6 cross fault walks — on demand (NOT in `make verify`: under the loop stop rule a
# method that yields nothing for consecutive rounds leaves the gate).
# `make verify` still runs every deterministic fault grid next to them: the refusal-seam axis,
# the workspace stage injection, the pinned regressions and the
# `test_graph_fault_probes_*` probes. `make graph-soak` runs the walks at full family breadth.
graph-faults:
	cd backend && LAUNCHPAD_FAULT_WALKS=1 \
		$(VIA) uv run pytest tests/graph/test_graph_fault_walks_*.py tests/graph/test_graph_fault_cross.py \
		tests/graph/test_fault_engine.py -q -n auto -p no:cacheprovider

# Local evaluation workbench (docs/cn/interfaces/evaluation-engine.md §26):
# replays an eval run's REAL CloudWatch records through THIS checkout's production evaluation
# code — M1 extraction vs the runtime origin logs; `--judge` adds the local judges (M2–M4
# against the run's recorded results). Read-only on AWS; records + reports in backend/.eval-cache/
# (gitignored). NOT part of `make verify`. HOST names the environment whose ledger and
# logs are read and is REQUIRED: there is no default host (the `default`
# environment is frozen and refused here). Examples:
#   make eval-local HOST=<env> RUN=<run id> [EVAL_ARGS="--judge --refresh"]
#   make eval-local HOST=<env> SESSIONS=<id>,<id> LOG_GROUP=/aws/bedrock-agentcore/runtimes/<rt>-DEFAULT
FROZEN_HOSTS = default
EVAL_HOST = $(if $(strip $(HOST)),$(if $(filter $(FROZEN_HOSTS),$(HOST)),$(error HOST=$(HOST) is a frozen environment: name the environment whose records to read),$(HOST)),$(error HOST is required, e.g. HOST=<env>: there is no default host))
EVAL_WB_ARGS = $(if $(RUN),--run $(RUN)) $(if $(SESSIONS),--sessions $(SESSIONS)) \
	$(if $(LOG_GROUP),--log-group $(LOG_GROUP)) --env $(EVAL_HOST) $(EVAL_ARGS)

eval-local:
	cd backend && uv run python scripts/eval_workbench.py $(EVAL_WB_ARGS)

# Judge drift watch (evaluation-engine.md §26.z). `judge-calibration` judges the
# full calibration set — the easy tier, then the hard tier — with the models
# JUDGES names (3 reps), records the summaries under
# backend/tests/fixtures/judge_calibration/records/<fingerprint>--<models>{,-hard}.{json,md} and enters them
# in backend/app/evaluation/judge_calibrations.json, the index of calibrated (judge prompts,
# model) pairs. The judge gate in `make verify` (tests/evaluation/test_judge_calibration_gate.py)
# asks for a calibration at the current fingerprint whenever a judge prompt changes, and for
# an acceptance in words of every result under the bar; the `judge` model role refuses a model
# without one until that is accepted. Commit the index with the record files. `judge-drift` is
# the daily mini-run (the mini-set, base variant, 1 rep) against the record of each model:
# exit 1 on drift. Both call the judges through the model gateway (the provider's key from CN
# SSM); neither is part of `make verify`. No judge model is built in: JUDGES names the
# registered model ids to judge with — the environment's `judge` role first, e.g.
# `make judge-calibration JUDGES=litellm.<model>`.
# The pair sets are not in the repository (they are built from recorded sessions): both
# targets read judge_calibration/pairs.json and hard_pairs.json under the directory
# LAUNCHPAD_EVAL_CORPUS_DIR names, and stop with a message without them.
JUDGES ?=
require-judges = $(if $(strip $(JUDGES)),,$(error set JUDGES=<registered model ids, comma separated>))
JUDGE_REGION = AWS_DEFAULT_REGION=$${AWS_DEFAULT_REGION:-cn-northwest-1}

judge-calibration:
	$(require-judges)
	cd backend && $(JUDGE_REGION) uv run python scripts/eval_workbench.py --offline --calibration \
		--calibration-models $(JUDGES) --reps 3 --concurrency 12 --calibration-record $(EVAL_ARGS)
	cd backend && $(JUDGE_REGION) uv run python scripts/eval_workbench.py --offline --calibration \
		--calibration-tier hard --calibration-models $(JUDGES) --reps 3 --concurrency 12 \
		--calibration-record $(EVAL_ARGS)

judge-drift:
	$(require-judges)
	cd backend && $(JUDGE_REGION) uv run python scripts/eval_workbench.py --offline --calibration \
		--calibration-mini --calibration-models $(JUDGES) --reps 1 --concurrency 12 $(EVAL_ARGS)

# The aws-cn trace hook for TypeScript agents against the NEWEST ADOT Node release
# (needs the npm registry; reports only, never bumps the pinned matrix). The pinned versions
# run in `make verify` (backend/app/deployer/adot_cn — `npm ci` there once).
adot-node-canary:
	bash scripts/adot_node_canary.sh
