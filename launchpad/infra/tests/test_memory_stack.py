"""The self-hosted Memory/KB substrate stacks: the shared
`launchpad-memory-domain` (OpenSearch domain + FGAC master, one per account+region) and
the per-environment `launchpad-memory[-env]` (queue, extractor Lambda, IAM)."""

import ast
import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from stacks import memory_stack
from stacks.base_stack import LaunchpadBaseStack
from stacks.memory_domain_stack import DOMAIN_STACK_NAME, LaunchpadMemoryDomainStack
from stacks.memory_stack import (
    DEFAULT_EXTRACT_MODEL_READ_TIMEOUT_SECONDS,
    LAMBDA_TIMEOUT_SECONDS,
    QUEUE_VISIBILITY_TIMEOUT_SECONDS,
    LaunchpadMemoryStack,
)
from stacks.naming import suffixed

ACCOUNT = "111111111111"


def test_extractor_transport_budget_fits_lambda_and_queue_visibility():
    """Cross-layer pin: increasing read budgets cannot leave CDK's deadline behind."""
    source = Path(__file__).resolve().parents[2] / "backend/lambdas/memory_extractor/handler.py"
    names = {"MODEL_CONNECT_TIMEOUT_S", "MODEL_READ_TIMEOUT_S", "MODEL_FINISH_RESERVE_S"}
    constants = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in names
    }
    assert constants["MODEL_READ_TIMEOUT_S"] == DEFAULT_EXTRACT_MODEL_READ_TIMEOUT_SECONDS
    assert 3 * (
        constants["MODEL_CONNECT_TIMEOUT_S"] + constants["MODEL_READ_TIMEOUT_S"]
    ) + constants["MODEL_FINISH_RESERVE_S"] <= LAMBDA_TIMEOUT_SECONDS
    assert LAMBDA_TIMEOUT_SECONDS == 480
    assert QUEUE_VISIBILITY_TIMEOUT_SECONDS == LAMBDA_TIMEOUT_SECONDS * 6


@pytest.mark.parametrize("seconds", [1, 90, 120])
def test_model_read_timeout_is_configurable_without_extending_lambda(seconds):
    template, _, _ = _synth({"extract_model_read_timeout_seconds": str(seconds)})
    template.has_resource_properties("AWS::Lambda::Function", {
        "Timeout": 480,
        "Environment": {"Variables": {
            "LAUNCHPAD_EXTRACT_MODEL_READ_TIMEOUT_SECONDS": str(float(seconds)),
        }},
    })
    template.has_resource_properties("AWS::SQS::Queue", {"VisibilityTimeout": 2880})


@pytest.mark.parametrize("value", ["0", "-1", "121", "nan", "inf", "bad"])
def test_model_read_timeout_rejects_invalid_or_unbudgeted_values(value):
    with pytest.raises(ValueError):
        _synth({"extract_model_read_timeout_seconds": value})


def _stacks(context=None, region="cn-northwest-1"):
    """The three stacks of a NAMED environment (`t1` unless the context names another):
    there is no unnamed one — `stacks/naming.py` refuses an empty environment name."""
    context = {"env_name": "t1", **(context or {})}
    env_name = context["env_name"]
    app = cdk.App(context=context)
    env = cdk.Environment(account=ACCOUNT, region=region)
    base = LaunchpadBaseStack(app, suffixed("launchpad-base", env_name), env=env)
    domain = LaunchpadMemoryDomainStack(
        app, suffixed(DOMAIN_STACK_NAME, env_name), env=env,
    )
    mem = LaunchpadMemoryStack(app, suffixed("launchpad-memory", env_name), base=base, env=env)
    mem.add_dependency(domain)
    return base, domain, mem


def _synth(context=None, region="cn-northwest-1"):
    """(per-env memory template, base template, domain template)."""
    base, domain, mem = _stacks(context, region)
    return Template.from_stack(mem), Template.from_stack(base), Template.from_stack(domain)


@pytest.fixture(scope="module")
def template():
    return _synth()[0]


@pytest.fixture(scope="module")
def domain_template():
    return _synth()[2]


@pytest.fixture(scope="module")
def env_template():
    """The memory stack of environment `t1`: its model credential names carry the
    environment name (`launchpad-*-t1`)."""
    return _synth({"env_name": "t1"})[0]


# ── the environment's domain stack ────────────────────────────────────────────


def test_domain_is_single_small_node_private_and_fgac(domain_template: Template):
    template = domain_template
    template.resource_count_is("AWS::OpenSearchService::Domain", 1)
    template.has_resource_properties(
        "AWS::OpenSearchService::Domain",
        {
            "DomainName": "lp-memory-cn-northwest-1-t1",
            "ClusterConfig": Match.object_like(
                {
                    "InstanceType": "t3.small.search",
                    "InstanceCount": 1,
                    "DedicatedMasterEnabled": False,
                    "ZoneAwarenessEnabled": False,
                }
            ),
            "EBSOptions": Match.object_like(
                {"EBSEnabled": True, "VolumeType": "gp3", "VolumeSize": 10}
            ),
            "EncryptionAtRestOptions": Match.object_like({"Enabled": True}),
            "NodeToNodeEncryptionOptions": {"Enabled": True},
            "DomainEndpointOptions": Match.object_like({"EnforceHTTPS": True}),
            "AdvancedSecurityOptions": Match.object_like(
                {
                    "Enabled": True,
                    "InternalUserDatabaseEnabled": False,
                    "MasterUserOptions": {"MasterUserARN": Match.any_value()},
                }
            ),
        },
    )
    (domain,) = template.find_resources("AWS::OpenSearchService::Domain").values()
    assert domain.get("UpdateReplacePolicy") == "Delete"
    assert domain.get("DeletionPolicy") == "Delete"
    # CDK's Domain.add_access_policies() applies the policy via a
    # Custom::OpenSearchAccessPolicy (an AwsCustomResource calling
    # UpdateDomainConfig) rather than a plain `AccessPolicies` CFN property —
    # inspect the literal JSON string parts of its "Create" call instead.
    (policy_cr,) = template.find_resources("Custom::OpenSearchAccessPolicy").values()
    # The policy document is doubly JSON-encoded (an AwsCustomResource SDK-call
    # payload whose "AccessPolicies" value is itself a JSON string), so every
    # quote inside it is backslash-escaped once.
    literal_parts = "".join(
        p for p in policy_cr["Properties"]["Create"]["Fn::Join"][1] if isinstance(p, str)
    )
    assert '\\"AWS\\":\\"*\\"' not in literal_parts
    assert '\\"Principal\\":\\"*\\"' not in literal_parts
    assert '\\"Action\\":\\"es:ESHttp*\\"' in literal_parts
    assert '\\"Effect\\":\\"Allow\\"' in literal_parts
    assert ":iam::111111111111:root" in literal_parts  # account root principal, never "*"


def test_admin_role_is_the_master_and_trusts_only_this_account(domain_template: Template):
    """The FGAC master is always the stack-owned admin role — there is no `memory_master_arn`
    context, since a master bound to one environment's ops role would leave the
    shared domain master-less when that environment is torn down."""
    template = domain_template
    template.has_resource_properties(
        "AWS::IAM::Role",
        Match.object_like({"RoleName": "launchpad-memory-admin-cn-northwest-1-t1"}),
    )
    (role,) = [
        r
        for r in template.find_resources("AWS::IAM::Role").values()
        if r["Properties"].get("RoleName") == "launchpad-memory-admin-cn-northwest-1-t1"
    ]
    assert ":iam::111111111111:root" in str(role["Properties"]["AssumeRolePolicyDocument"])
    (domain,) = template.find_resources("AWS::OpenSearchService::Domain").values()
    master = domain["Properties"]["AdvancedSecurityOptions"]["MasterUserOptions"]["MasterUserARN"]
    assert "Fn::GetAtt" in master and master["Fn::GetAtt"][1] == "Arn"
    assert master["Fn::GetAtt"][0].startswith("MemoryAdminRole")
    # a `memory_master_arn` context is not read: it changes nothing
    _, _, with_ctx = _synth({"memory_master_arn": "arn:aws-cn:iam::111111111111:role/ops"})
    assert with_ctx.to_json() == template.to_json()


def test_domain_stack_is_the_environments_own_and_has_no_exports():
    """Every name of the domain stack carries the environment name, so two environments
    never meet in one domain; and nothing is exported, so no CloudFormation import couples
    the memory stack to it."""
    _, t1_domain, _ = _stacks()
    _, e2_domain, _ = _stacks({"env_name": "e2"})
    assert t1_domain.stack_name == "launchpad-memory-domain-t1"
    assert e2_domain.stack_name == "launchpad-memory-domain-e2"
    body = Template.from_stack(t1_domain).to_json()
    assert not any("Export" in out for out in body.get("Outputs", {}).values())
    assert "Fn::ImportValue" not in json.dumps(body)
    names = {
        r["Properties"].get("DomainName") or r["Properties"].get("RoleName")
        for r in body["Resources"].values()
        if r["Type"] in ("AWS::OpenSearchService::Domain", "AWS::IAM::Role")
        and (r["Properties"].get("DomainName") or r["Properties"].get("RoleName"))
    }
    assert names == {"lp-memory-cn-northwest-1-t1", "launchpad-memory-admin-cn-northwest-1-t1"}


def test_two_environments_have_disjoint_domain_names_and_discovery():
    _, domain, memory = _stacks({"env_name": "e2"})
    dt, mt = Template.from_stack(domain), Template.from_stack(memory)
    dt.has_resource_properties("AWS::OpenSearchService::Domain", {
        "DomainName": "lp-memory-cn-northwest-1-e2",
    })
    dt.has_resource_properties("AWS::IAM::Role", {
        "RoleName": "launchpad-memory-admin-cn-northwest-1-e2",
    })
    parameters = dt.find_resources("AWS::SSM::Parameter").values()
    assert {r["Properties"]["Name"] for r in parameters} == {
        f"/launchpad/memory-domain/cn-northwest-1/e2/{key}"
        for key in ("endpoint", "arn", "admin-role-arn")
    }
    rendered = json.dumps(mt.to_json())
    assert "/launchpad/memory-domain/cn-northwest-1/e2/endpoint" in rendered
    assert "/launchpad/memory-domain/cn-northwest-1/endpoint" not in rendered
    assert "lp-memory-cn-northwest-1-e2" in rendered
    assert "launchpad-memory-admin-cn-northwest-1-e2" in rendered
    assert "-t1" not in rendered and "/t1/" not in rendered
    mt.resource_count_is("AWS::OpenSearchService::Domain", 0)


@pytest.mark.parametrize("context", [{"env_name": ""}, {"env_name": None}, {"env_name": "kb"}])
def test_no_domain_without_a_named_environment(context):
    """An empty name would be the domain without a suffix, which is no named environment's."""
    with pytest.raises(ValueError, match="env_name"):
        _stacks(context)


def test_a_domain_mode_context_key_changes_nothing():
    """`-c memory_domain_mode=…` is not read:
    whatever it says, the domain is the environment's own."""
    _, domain, _ = _stacks()
    for mode in ("shared", "dedicated"):
        _, with_mode, _ = _stacks({"memory_domain_mode": mode})
        assert with_mode.stack_name == "launchpad-memory-domain-t1"
        assert Template.from_stack(with_mode).to_json() == Template.from_stack(domain).to_json()


def test_domain_stack_publishes_endpoint_arn_and_admin_role_to_ssm(domain_template: Template):
    template = domain_template
    template.resource_count_is("AWS::SSM::Parameter", 3)
    params = {
        r["Properties"]["Name"]: r["Properties"]
        for r in template.find_resources("AWS::SSM::Parameter").values()
    }
    assert set(params) == {
        "/launchpad/memory-domain/cn-northwest-1/t1/endpoint",
        "/launchpad/memory-domain/cn-northwest-1/t1/arn",
        "/launchpad/memory-domain/cn-northwest-1/t1/admin-role-arn",
    }
    endpoint = params["/launchpad/memory-domain/cn-northwest-1/t1/endpoint"]["Value"]
    assert endpoint["Fn::GetAtt"][1] == "DomainEndpoint"
    for name in (
        "MemoryDomainEndpoint", "MemoryDomainArn", "MemoryDomainName", "MemoryAdminRoleArn",
    ):
        template.has_output(name, Match.any_value())


# ── the per-environment stack ─────────────────────────────────────────────────


def test_environment_stack_owns_no_domain_and_resolves_the_endpoint_from_ssm(template: Template):
    template.resource_count_is("AWS::OpenSearchService::Domain", 0)
    template.resource_count_is("Custom::OpenSearchAccessPolicy", 0)
    roles = {
        r["Properties"].get("RoleName") for r in template.find_resources("AWS::IAM::Role").values()
    }
    assert "launchpad-memory-admin-cn-northwest-1-t1" not in roles
    body = template.to_json()
    # CDK's own bootstrap-version check is an SSM parameter too; ours is the other one.
    ssm_params = [
        (name, p) for name, p in body["Parameters"].items()
        if p["Type"] == "AWS::SSM::Parameter::Value<String>"
        and p["Default"].startswith("/launchpad/")
    ]
    assert [p["Default"] for _, p in ssm_params] == [
        "/launchpad/memory-domain/cn-northwest-1/t1/endpoint"
    ]
    (param_name, _) = ssm_params[0]
    # the Lambda and the output both carry the resolved endpoint
    fn = next(iter(template.find_resources("AWS::Lambda::Function").values()))
    assert fn["Properties"]["Environment"]["Variables"]["LAUNCHPAD_MEMORY_OS_ENDPOINT"] == {
        "Ref": param_name
    }
    assert body["Outputs"]["MemoryDomainEndpoint"]["Value"] == {"Ref": param_name}
    # the base stack's exports are imported (memory deletes before base);
    # none of the domain stack's are — that order is the teardown script's job
    imports = {
        value["Fn::ImportValue"]
        for value in _walk(body)
        if isinstance(value, dict) and "Fn::ImportValue" in value
    }
    assert imports and all(name.startswith("launchpad-base-t1:") for name in imports), imports
    assert "launchpad-memory-domain" not in json.dumps(body)


def _walk(node):
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def test_environment_stack_builds_the_domain_and_admin_role_arns_from_their_names():
    tpl, base, _ = _synth()
    text = json.dumps(tpl.to_json()) + json.dumps(base.to_json())
    # partition-aware, region-pinned, this environment's (suffixed) names — never the
    # names without a suffix
    assert ":es:cn-northwest-1:111111111111:domain/lp-memory-cn-northwest-1-t1" in text
    assert 'domain/lp-memory-cn-northwest-1"' not in text
    assert "domain/lp-memory-cn-northwest-1/" not in text
    assert ":iam::111111111111:role/launchpad-memory-admin-cn-northwest-1-t1" in text
    body = tpl.to_json()
    assert body["Outputs"]["MemoryDomainName"]["Value"] == "lp-memory-cn-northwest-1-t1"
    admin = body["Outputs"]["MemoryAdminRoleArn"]["Value"]
    assert "launchpad-memory-admin-cn-northwest-1-t1" in json.dumps(admin)


def test_extractor_lambda_carries_its_environment_name():
    for env_name in ("t1", "e2"):
        tpl, _, _ = _synth({"env_name": env_name})
        fn = next(iter(tpl.find_resources("AWS::Lambda::Function").values()))
        assert fn["Properties"]["Environment"]["Variables"]["LAUNCHPAD_ENV_NAME"] == env_name


def test_exec_role_gets_its_own_domain_grant_because_the_access_policy_cannot_name_it():
    """The shared domain's access policy lists only the admin role + account root;
    the per-environment exec role therefore needs an identity grant (FGAC still scopes
    it to the environment's indices)."""
    _, base, _ = _synth()
    statements = []
    for policy in base.find_resources("AWS::IAM::Policy").values():
        statements.extend(policy["Properties"]["PolicyDocument"]["Statement"])
    [stmt] = [s for s in statements if s.get("Sid") == "MemoryDomainReadWrite"]
    assert stmt["Action"] == ["es:ESHttpGet", "es:ESHttpPost", "es:ESHttpPut", "es:ESHttpHead"]
    assert "domain/lp-memory-cn-northwest-1-t1/*" in json.dumps(stmt["Resource"])


def test_queue_dlq_and_lambda(template: Template):
    template.resource_count_is("AWS::SQS::Queue", 2)
    template.has_resource_properties(
        "AWS::SQS::Queue",
        Match.object_like(
            {
                "QueueName": "launchpad-memory-extract-cn-northwest-1-t1",
                "VisibilityTimeout": 2880,  # 6x the bounded 480s Lambda timeout
                "RedrivePolicy": Match.object_like({"maxReceiveCount": 3}),
            }
        ),
    )
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Runtime": "python3.12",
                "Architectures": ["arm64"],
                "Handler": "handler.lambda_handler",
                "Timeout": 480,
                "MemorySize": 512,
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "LAUNCHPAD_ENV_NAME": "t1",
                            "LAUNCHPAD_MEMORY_OS_ENDPOINT": Match.any_value(),
                            "LAUNCHPAD_MEMORY_BUCKET": Match.any_value(),
                        }
                    )
                },
            }
        ),
    )
    template.has_resource_properties(
        "AWS::Lambda::EventSourceMapping",
        Match.object_like({"BatchSize": 1, "FunctionResponseTypes": ["ReportBatchItemFailures"]}),
    )
    # the extractor carries no model of its own: the chat and embedding models, their
    # endpoint and their credential provider arrive in each message's descriptors
    [function] = template.find_resources("AWS::Lambda::Function").values()
    variables = function["Properties"]["Environment"]["Variables"]
    for gone in ("LAUNCHPAD_MODEL_REGION", "LAUNCHPAD_MODEL_CREDENTIAL",
                 "LAUNCHPAD_EXTRACT_MODEL_ID", "LAUNCHPAD_EMBED_MODEL_ID"):
        assert gone not in variables, gone


def test_extractor_role_reads_the_identity_secret_and_prefixes_only(env_template: Template):
    text = str(env_template.find_resources("AWS::IAM::Policy"))
    assert "bedrock-agentcore:GetApiKeyCredentialProvider" in text
    assert "secretsmanager:GetSecretValue" in text
    # this environment's family — the provider of whichever row a message names
    assert "apikeycredentialprovider/launchpad-*-t1" in text
    assert "bedrock-agentcore-identity!default/apikey/launchpad-*-t1-*" in text
    assert "memory/*" in text and "kb/*" not in text
    assert "es:ESHttp" in text and "sqs:ReceiveMessage" in text
    # models are reached through the model gateway with a provider key, never an AWS
    # model API: the role holds no model-invocation action
    assert "bedrock:InvokeModel" not in text and "bedrock:Converse" not in text


def _extractor_statements(template: Template) -> list[dict]:
    """Every statement of every IAM policy in the memory stack, resolved to plain dicts."""
    out: list[dict] = []
    for policy in template.find_resources("AWS::IAM::Policy").values():
        out.extend(policy["Properties"]["PolicyDocument"]["Statement"])
    return out


def _resource_strings(statement: dict) -> list[str]:
    """Each Resource entry as its rendered string (Fn::Join pieces concatenated)."""
    raw = statement.get("Resource", [])
    entries = raw if isinstance(raw, list) else [raw]
    rendered = []
    for entry in entries:
        if isinstance(entry, dict) and "Fn::Join" in entry:
            sep, parts = entry["Fn::Join"]
            rendered.append(sep.join(p if isinstance(p, str) else "${token}" for p in parts))
        else:
            rendered.append(str(entry))
    return rendered


def test_the_extractor_reads_the_memory_and_who_may_send_and_writes_nothing_in_the_bucket(
    env_template: Template,
):
    """The function reads events under `memory/` and, beside it, the entries that say
    which role sends for which agent (`memory-senders/`, written by the hub: the backend's
    `services/memory_access.py`). It writes no object: an entry it could write would not be
    worth reading."""
    s3 = [s for s in _extractor_statements(env_template)
          if any(str(a).startswith("s3:") for a in (
              s["Action"] if isinstance(s["Action"], list) else [s["Action"]]))]
    assert s3
    # the key patterns under the bucket (the bucket itself is a token of the base stack)
    objects = sorted({r.split("${token}/", 1)[-1]
                      for s in s3 for r in _resource_strings(s) if r.endswith("/*")})
    assert objects == ["memory-senders/*", "memory/*"]
    for statement in s3:
        actions = statement["Action"] if isinstance(statement["Action"], list) else [
            statement["Action"]]
        assert all(a.startswith(("s3:GetObject", "s3:GetBucket", "s3:List")) for a in actions), (
            actions)


def test_extractor_may_read_the_credential_provider_at_the_token_vault_level(
        env_template: Template):
    # The service authorises GetApiKeyCredentialProvider on the
    # token VAULT ARN, not the provider ARN; without it every extractor invocation is denied
    # on `…:token-vault/default`. The vault-level resource must be present and the
    # statement must stay pinned to the one default vault (no `token-vault/*`,
    # never `*`).
    statements = _extractor_statements(env_template)
    [stmt] = [s for s in statements if s.get("Sid") == "ModelCredentialProvider"]
    assert stmt["Action"] == "bedrock-agentcore:GetApiKeyCredentialProvider"
    resources = _resource_strings(stmt)
    vault = [r for r in resources if r.endswith(":token-vault/default")]
    assert len(vault) == 1, resources
    assert vault[0].startswith("arn:${token}:bedrock-agentcore:cn-northwest-1:111111111111:")
    # the provider ARN is kept alongside (dual shape, same as the runtime role): this
    # environment's provider family, still under the one default vault — and no single
    # provider is named, because none is built in
    assert any(
        r.endswith(":token-vault/default/apikeycredentialprovider/launchpad-*-t1")
        for r in resources
    ), resources
    assert len(resources) == 2
    assert not any(r == "*" or "token-vault/*" in r for r in resources)


def test_extractor_grants_are_never_widened_to_star_or_secret_star(env_template: Template):
    # The vault resource is named exactly: it must not be reached by
    # widening either the Identity or the Secrets Manager grant.
    statements = _extractor_statements(env_template)
    assert any(s.get("Sid") == "ModelCredentialVaultSecret" for s in statements)
    for stmt in statements:
        actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
        resources = _resource_strings(stmt)
        if any(a.startswith("bedrock-agentcore:") for a in actions):
            assert "*" not in resources, stmt
            assert all("token-vault/default" in r for r in resources), resources
        if any(a.startswith("secretsmanager:") for a in actions):
            assert actions == ["secretsmanager:GetSecretValue"], actions
            # this environment's family — every resource stays under the
            # Identity API-key secret prefix and ends in the
            # environment name: the vault-level Identity grant above cannot tell environments
            # apart, so THIS statement is what keeps another environment's keys out of reach
            assert all(
                "secret:bedrock-agentcore-identity!default/apikey/launchpad-" in r
                and r.endswith("-t1-*") for r in resources
            ), resources
            assert any(r.endswith("apikey/launchpad-*-t1-*") for r in resources), resources
            assert not any(r.endswith("secret:*") or r == "*" for r in resources)


def test_model_credential_names_carry_the_environment_name():
    """The CDK copy of backend `app/core/model_credential_names.py`."""
    assert memory_stack.model_credential_family("v3") == "launchpad-*-v3"
    assert memory_stack.model_credential_family("") == ""
    assert not hasattr(memory_stack, "model_credential")  # no built-in provider to name
    assert not hasattr(memory_stack, "MODEL_CREDENTIAL")
    assert not hasattr(memory_stack, "MODEL_CREDENTIAL_FAMILY")


def test_the_extractor_of_a_named_environment_knows_its_environment(env_template: Template):
    env_template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like({"Environment": {"Variables": Match.object_like({
            "LAUNCHPAD_ENV_NAME": "t1",
        })}}),
    )


def test_no_grant_reaches_another_environments_model_credentials(env_template: Template):
    """`launchpad-modelgw` and `launchpad-*` (names without a suffix) are the keys of an
    environment whose stacks carry no suffix, `launchpad-*-p9` another named environment's."""
    for stmt in _extractor_statements(env_template):
        for resource in _resource_strings(stmt):
            if "apikeycredentialprovider/" not in resource and "/apikey/" not in resource:
                continue
            name = resource.rsplit("/", 1)[1]
            assert name not in ("launchpad-modelgw", "launchpad-*",
                                "launchpad-modelgw-*", "launchpad-*-*"), resource
            assert name.endswith("-t1") or name.endswith("-t1-*"), resource


def test_without_an_environment_name_there_is_no_extractor_at_all():
    """Never a fallback to the unsuffixed names: the stack does not synthesize without an
    environment name, so there is no extractor to hand a credential or a grant to."""
    app = cdk.App()
    env = cdk.Environment(account=ACCOUNT, region="cn-northwest-1")
    with pytest.raises(ValueError, match="env_name is required"):
        LaunchpadMemoryStack(app, "launchpad-memory", base=None, env=env)
    assert not [c for c in app.node.find_all() if isinstance(c, cdk.CfnResource)]


def test_lifecycle_rule_expires_memory_snapshots():
    _, base, _ = _synth()
    base.has_resource_properties(
        "AWS::S3::Bucket",
        Match.object_like(
            {
                "LifecycleConfiguration": {
                    "Rules": Match.array_with(
                        [
                            Match.object_like(
                                {
                                    "Prefix": "memory/",
                                    "ExpirationInDays": 90,
                                    "Status": "Enabled",
                                }
                            )
                        ]
                    )
                }
            }
        ),
    )


def test_outputs_exported(template: Template):
    for name in (
        "MemoryDomainEndpoint",
        "MemoryDomainArn",
        "MemoryDomainName",
        "MemoryQueueUrl",
        "MemoryQueueArn",
        "MemoryExtractorRoleArn",
        "MemoryExtractorFunctionName",
        "MemoryAdminRoleArn",
    ):
        template.has_output(name, Match.any_value())


@pytest.mark.parametrize("which", ["environment", "domain"])
def test_no_hardcoded_partition_in_synth(which, template: Template, domain_template: Template):
    text = str((template if which == "environment" else domain_template).to_json())
    # CDK's own AwsCustomResource provider framework (used internally by
    # Domain.add_access_policies() to call UpdateDomainConfig) hardcodes its
    # Lambda service principal as a plain string — the same partition-invariant
    # exemption test_stack.py already makes for lambda.amazonaws.com.
    residual = text.replace("amazonaws.com.cn", "").replace("lambda.amazonaws.com", "")
    assert "arn:aws:" not in text and ".amazonaws.com" not in residual


def test_extractor_logs_into_a_retention_bounded_group(template: Template):
    """The function logs into a named group with a retention, which goes with the stack."""
    groups = template.find_resources("AWS::Logs::LogGroup")
    assert len(groups) == 1
    (group,) = groups.values()
    assert group["Properties"]["RetentionInDays"] == 90
    assert "LogGroupName" not in group["Properties"]
    functions = template.find_resources("AWS::Lambda::Function")
    assert len(functions) == 1
    (fn,) = functions.values()
    assert fn["Properties"]["LoggingConfig"]["LogGroup"]["Ref"] in groups


def test_extractor_only_receives_from_its_queue(template: Template):
    """Since 1.0.10 the extractor sends nothing: the knowledge-base fan-out that sent one
    message per document onto its own queue is gone, and with it `sqs:SendMessage` and the
    queue URL."""
    fn = next(iter(template.find_resources("AWS::Lambda::Function").values()))
    assert "LAUNCHPAD_MEMORY_QUEUE_URL" not in fn["Properties"]["Environment"]["Variables"]
    actions = {
        action for stmt in _extractor_statements(template)
        for action in (stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]])
    }
    assert "sqs:SendMessage" not in actions and "sqs:ReceiveMessage" in actions
    # the queue's event source stays one message per invocation (one turn's work), capped
    # at 5 concurrent invocations by default (the single OpenSearch node, the account)
    template.has_resource_properties("AWS::Lambda::EventSourceMapping", Match.object_like(
        {"BatchSize": 1, "ScalingConfig": {"MaximumConcurrency": 5}}))


def test_extract_max_concurrency_is_a_context_knob_with_the_service_minimum():
    import pytest

    knob, _, _ = _synth({"extract_max_concurrency": "3"})
    knob.has_resource_properties("AWS::Lambda::EventSourceMapping", Match.object_like(
        {"ScalingConfig": {"MaximumConcurrency": 3}}))
    with pytest.raises(ValueError, match="extract_max_concurrency must be >= 2"):
        _synth({"extract_max_concurrency": "1"})
