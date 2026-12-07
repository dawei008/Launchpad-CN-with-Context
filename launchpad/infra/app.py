import os

import aws_cdk as cdk

from stacks.base_stack import LaunchpadBaseStack
from stacks.memory_domain_stack import DOMAIN_STACK_NAME, LaunchpadMemoryDomainStack
from stacks.memory_stack import LaunchpadMemoryStack
from stacks.naming import require_deployable_context, suffixed

app = cdk.App()
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION", "cn-northwest-1"),
)
# `-c env_name=<env>` is REQUIRED: every stack and physical resource name gets the `-<env>`
# suffix, the environment's own OpenSearch domain included. Without it the names would
# be the frozen default environment's — refused before any stack is constructed
# (stacks/naming.py::require_deployable_context).
env_name = require_deployable_context(app.node)
base = LaunchpadBaseStack(
    app,
    suffixed("launchpad-base", env_name),
    env=env,
    description="AgentCore Launchpad shared infrastructure",
)
# The environment's own OpenSearch domain: `launchpad-memory-domain-<env>`.
domain = LaunchpadMemoryDomainStack(
    app,
    suffixed(DOMAIN_STACK_NAME, env_name),
    env=env,
    description="AgentCore Launchpad OpenSearch domain for self-hosted Memory/KB",
)
memory = LaunchpadMemoryStack(
    app,
    suffixed("launchpad-memory", env_name),
    base=base,
    env=env,
    description="AgentCore Launchpad self-hosted Memory/KB substrate (per environment)",
)
# No CloudFormation export links the two (memory_stack.py resolves the endpoint from
# SSM), so the deploy order is stated explicitly: the domain's parameter must exist
# before the per-environment stack is created.
memory.add_dependency(domain)
app.synth()
