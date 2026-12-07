"""The product names NO model provider. Every provider — in a real environment: the model
gateway — is data an administrator registers under Settings → Model Providers; none has
code, a seed row, a host-template parameter or a boot-path key of its own.

The direct path to a model API with a long-term key has no code and no name here either
(only the model gateway stays): the guard below keeps its name out of the product code, the
console, the host template, the scripts and the samples. AgentCore is NOT that path: the
platform runs on it, and its service names (`bedrock-agentcore`, the `bedrock_agentcore`
SDK, `BedrockAgentCoreApp` …) stay.

The Playwright specs (`tests/e2e`), the upstream architecture / lab guides and the other
documents under `docs` that the list below does not name are outside this guard.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIPPED_DIRS = {"node_modules", ".venv", "__pycache__", "cdk.out", "dist"}


def _text_files(root: Path):
    for path in root.rglob("*"):
        if path.is_file() and not SKIPPED_DIRS.intersection(path.parts):
            yield path


def test_no_provider_is_built_in():
    from app.schemas import model_catalog

    assert model_catalog.PROVIDER_KINDS == ("openai_compatible",)


# ── the direct model path is named nowhere in the product ───────────────────────────────
DIRECT = "bed" + "rock"  # spelled in two halves so this file passes its own check
# The AgentCore service and SDK names the platform runs on — not the direct path.
AGENTCORE_FORMS = re.compile(
    r"bedrock[-_]?agentcore|amazon bedrock agentcore|bedrockagentcore", re.IGNORECASE)
PRODUCT = (
    "backend/app", "backend/lambdas", "backend/scripts", "frontend/src", "infra/ec2",
    "infra/stacks", "infra/spoke", "scripts", "samples", "Makefile",
    "docs/cn/interfaces/model-credential.md", "docs/cn/interfaces/memory-runtime.md",
    "docs/cn/interfaces/kb-runtime.md", "docs/cn/interfaces/deploy.md",
    "docs/cn/interfaces/features.md", "docs/cn/interfaces/harness-template.md",
    "docs/cn/interfaces/gateway-iam.md", "docs/cn/interfaces/partition.md",
    "docs/cn/interfaces/observability.md", "docs/cn/interfaces/knowledge-backend.md",
    "docs/cn/interfaces/users-and-ownership.md", "docs/cn/distribution.md",
    "docs/setup.md", "docs/setup.zh-CN.md",
    "docs/teardown.md", "docs/teardown.zh-CN.md", "docs/identity.md",
    "docs/cross-account-workspaces.md", "README.md",
)
# Outside this guard, each for its own stated reason.
OUTSIDE = (
    # the data pages: COA's own product (its variable names are its own)
    "frontend/src/coa",
    # hermetic suites that live beside product code: recorded upstream error shapes keep the
    # name the upstream gave them
    "scripts/tests",
)
# Pinned dependency lists: a transitive package of the agent framework carries the word.
LOCK_SUFFIXES = (".lock", "package-lock.json")


def test_the_direct_model_path_is_named_nowhere_in_the_product():
    hits = []
    for relative in PRODUCT:
        root = ROOT / relative
        paths = [root] if root.is_file() else _text_files(root) if root.is_dir() else []
        for path in paths:
            rel = str(path.relative_to(ROOT))
            if rel.endswith(LOCK_SUFFIXES) or any(
                    rel == skip or rel.startswith(skip + "/") for skip in OUTSIDE):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue  # binary asset
            for number, line in enumerate(text.splitlines(), 1):
                if DIRECT in AGENTCORE_FORMS.sub("", line).lower():
                    hits.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert hits == [], "\n".join(hits)


def test_the_agentcore_names_are_not_mistaken_for_the_direct_path():
    for kept in ("bedrock-agentcore", "bedrock_agentcore.runtime", "BedrockAgentCoreApp",
                 "Amazon Bedrock AgentCore", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:x"):
        assert DIRECT not in AGENTCORE_FORMS.sub("", kept).lower(), kept
    for direct in ("BedrockModel", "bedrock-runtime", "Global Bedrock", "bedrock:InvokeModel",
                   "AWS_BEARER_TOKEN_BEDROCK", "model_direct_bedrock"):
        assert DIRECT in AGENTCORE_FORMS.sub("", direct).lower(), direct


