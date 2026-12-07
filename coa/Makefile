.PHONY: cn-lint cn-dockerfile-sources cn-synth cn-cfn-lint cn-entry-image-check setup generate format lint test test-unit build deploy deploy-serve destroy gc-assets preflight vkg-dev version-check

# smithy-generate.sh needs pnpm, and setup-dev.sh needs the members it generates,
# so setup first installs the pnpm version .mise.toml pins when pnpm is missing.
setup:
	./scripts/install-pnpm.sh
	./scripts/smithy-generate.sh
	./scripts/setup-dev.sh

generate:
	./scripts/smithy-generate.sh

format:
	uv run ruff format .
	uv run ruff check --fix .
	pnpm nx run-many -t format

## The version is the VERSION file one level up, shared with Launchpad. The
## package manifests here hold copies of it: bump VERSION and run
## `tools/release/version.py sync` there — never edit a package's version by hand.
## Fail if any copy has drifted from VERSION (runs as part of lint).
version-check:
	@python3 ../tools/release/version.py check

lint: version-check cn-lint cn-dockerfile-sources
	pnpm nx run-many -t lint

## Partition lint: fail on a hard-coded partition ARN prefix or service DNS suffix anywhere in the
## tree outside the partition helpers and scripts/cn_lint_allowlist.txt.
## See docs/cn/interfaces/partition.md.
cn-lint:
	./scripts/cn_lint.sh

## Image Dockerfiles fetch only through their build arguments (a mirror can then stand in
## for every public source): fail on a fixed download address, a package index on a command
## line, a base image outside public.ecr.aws or a command that fetches by itself.
## See docs/cn/interfaces/dev-setup.md §6.3.
cn-dockerfile-sources:
	./scripts/cn_dockerfile_sources.py

## Credentialless whole-app synth for one region, verified to be for that region's
## partition (the CDK CLI overwrites CDK_DEFAULT_REGION with the region it resolves
## itself, so setting that variable alone does not choose the region).
## The app has no default deployment, so the synth gates name the one they synthesize,
## the way the deploy targets do: SCL_PREFIX=<prefix> and ENV=<env> on the command line.
##   SCL_PREFIX=<prefix> make cn-synth ENV=<env>     # cn-northwest-1, default switches
##   SCL_PREFIX=<prefix> make cn-synth ENV=<env> REGION=cn-north-1
##   SCL_PREFIX=<prefix> make cn-synth ENV=<env> CONTEXT="neptune_instance_class=db.t4g.medium"   # extra CDK context, space-separated
##   SCL_PREFIX=<prefix> make cn-synth ENV=<env> OUT=/tmp/cn-out
SYNTH_NAMES = resource_prefix=$(SCL_PREFIX) env=$(DEPLOY_ENV)
cn-synth:
	./scripts/cn-synth.sh $(if $(OUT),-o $(OUT)) $(or $(REGION),cn-northwest-1) $(SYNTH_NAMES) $(CONTEXT)

## cfn-lint over one region's synthesized templates, against that region's resource
## specification (a service the region lacks is an error a synth alone accepts).
##   SCL_PREFIX=<prefix> make cn-cfn-lint ENV=<env>  # synthesize cn-northwest-1, then lint
##   SCL_PREFIX=<prefix> make cn-cfn-lint ENV=<env> REGION=cn-north-1
##   make cn-cfn-lint OUT=/tmp/cn-out                # lint an existing synth output
cn-cfn-lint:
	./scripts/cn-cfn-lint.sh $(if $(OUT),-d $(OUT)) $(or $(REGION),cn-northwest-1) $(SYNTH_NAMES) $(CONTEXT)

## The gate, besides the unit tests:
##   make cn-lint
##   SCL_PREFIX=<prefix> make cn-synth ENV=<env>     # cn-northwest-1, default switches
##   SCL_PREFIX=<prefix> make cn-cfn-lint ENV=<env>
##   flock /tmp/coa-cn-gate.lock make cn-entry-image-check     # builds and runs the entry image

## The entry image as its task runs it: read-only root, the task's user, and the task
## volume with the ownership Fargate gives it (root 0755 unless the image declares the
## mount path). Fails if the entry cannot write its site mirror; a root-owned control
## must fail. Needs docker; network for the build only. See entry/scripts/check_image_filesystem.sh.
cn-entry-image-check:
	./entry/scripts/check_image_filesystem.sh

test: test-unit

## Per-package unit tests (Nx) plus the repo-level suite in tests/unit, which
## covers cross-package concerns (version sync, NOTICE generation, the deploy
## scripts) and belongs to no single Nx project.
test-unit:
	pnpm nx run-many -t test
	../tools/check/via-heavy-run.sh uv run pytest tests/unit -q

coverage:
	@python3 scripts/coverage-summary.py

build: notice
	pnpm nx run-many -t build

## Regenerate the root NOTICE (third-party attribution) from the
## resolved environment. Run as part of `make build`; commit the result if it
## changes so the checked-in NOTICE stays current with the dependency set.
notice:
	uv run python -m scripts.supply_chain.cli notice

## The targets below act on ONE deployment, and it is always named: ENV=<env> on the
## command line and SCL_PREFIX=<prefix> in the environment. Neither has a default, and
## the scripts refuse a frozen live environment (platform/guard/frozen-environments.json).
## The deploy targets also need SCL_EXPECT_COMMIT=<full commit id>: the checkout must be
## a clean one of that commit (scripts/lib/deploy_target.py).
##   SCL_PREFIX=<prefix> make preflight ENV=<env>
##   SCL_PREFIX=<prefix> SCL_EXPECT_COMMIT=<commit id> make deploy ENV=<env>
## ENV counts only when given on the command line: an ENV exported in the shell for some
## other purpose is not a choice of deployment.
DEPLOY_ENV = $(if $(findstring command line,$(origin ENV)),$(ENV),)
preflight:
	./scripts/preflight-deploy.sh "$(DEPLOY_ENV)"

## Full deploy: the platform stacks.
deploy:
	./scripts/deploy.sh "$(DEPLOY_ENV)"

deploy-serve:
	./scripts/deploy-serve.sh "$(DEPLOY_ENV)"

## Tear down all stacks of the named deployment. Deletes AgentCore Runtimes, deletes VKG's ECS services and
## Cloud Map services,
## runs `cdk destroy` on every stack but network (re-running it past a runtime security group
## AgentCore's ENIs still hold and a refilled access-log bucket), then finishes the network
## stack. AgentCore releases its ENIs up to 8 h after the Runtimes
## are deleted; until then the VPC, its subnets and two security groups stay,
## and scripts/destroy.sh exits 3 (make reports it as 2) — re-run it later.
## Optional env vars: SCL_DESTROY_YES=1 to
## skip the confirmation prompt (e.g. in CI), SCL_DESTROY_CONCURRENCY (4), and the wait
## budgets SCL_ENI_WAIT_MAX_SECONDS (0), SCL_ECS_WAIT_MAX_SECONDS (300),
## SCL_DOMAIN_WAIT_MAX_SECONDS (300), SCL_CLOUDMAP_WAIT_MAX_SECONDS (180),
## SCL_INSPECT_DELETE_WAIT_MAX_SECONDS (1800).
destroy:
	@python3 scripts/lib/deploy_target.py target --tool "make destroy" --prefix="$(SCL_PREFIX)" --env="$(DEPLOY_ENV)"
	make generate
	pnpm install --frozen-lockfile
	./scripts/destroy.sh "$(DEPLOY_ENV)"

## Prune stale images from the shared CDK bootstrap image repository with `cdk gc`
## (see infra/README.md). Read-only by default; GC_ACTION=full tags unreferenced
## images, and deletes those unreferenced for GC_ROLLBACK_BUFFER_DAYS (default 30).
gc-assets:
	./scripts/gc-cdk-assets.sh

vkg-dev:
	docker build -t vkg-local packages/vkg/
	docker run --rm -p 8080:8080 -e ONTOLOGY_BUCKET=local -e NAMESPACE=default -e VERSION=latest vkg-local
