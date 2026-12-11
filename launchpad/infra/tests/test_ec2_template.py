"""Static checks on the CN control-plane EC2 CloudFormation template and the host
bootstrap it hands off to.

Not CDK — this is plain CloudFormation YAML, so these tests use a small
multi-constructor YAML loader (the standard cfn-flip/cfn-lint trick: every `!Tag`
becomes `{"Fn::Tag": ...}` or `{"Ref": ...}`) instead of `aws_cdk.assertions`.

EC2 caps user data at 16384 bytes, so the first boot is split in two —
the template's UserData is a small STUB (`_user_data_text()`: awscli, bootstrap.env,
the code bundle, sparse checkout, `exec`) and `infra/ec2/bootstrap-host.sh` is the BODY
(`_script_text()`), run from the fresh checkout and fed by /etc/launchpad/bootstrap.env.
Assertions about the stub read the Fn::Sub string; assertions about the body read the
script; the two are tied together by the bootstrap.env key-parity test below.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml

TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "ec2" / "launchpad-cn-ec2.yaml"
SCRIPT_PATH = Path(__file__).resolve().parents[1] / "ec2" / "bootstrap-host.sh"
BOOTSTRAP_ENV = "/etc/launchpad/bootstrap.env"
BODY_ON_HOST = "/home/ubuntu/launchpad/infra/ec2/bootstrap-host.sh"
# The repository is launchpad-coa-cn; the host checks out its launchpad/ subdirectory there
# and /home/ubuntu/launchpad is a symlink to it.
REPO_ON_HOST = "/home/ubuntu/launchpad-coa-cn"
# where the first checkout's objects come from — what "the fetch" means in the order tests
FETCH = 'repo_git fetch -q "$BUNDLE" "$COMMIT"'
EC2_USER_DATA_LIMIT = 16384
USER_DATA_MARGIN = 512
# every substitution the first boot needs — the stub
# consumes each one (directly, or by writing it into bootstrap.env for the body)
EXPECTED_STUB_TOKENS = {
    "AWS::Region", "AWS::StackName", "UseTlsCookieFlag",
    "PipIndexUrl", "PipExtraIndexUrl", "CodeBuildPipIndexUrl", "CodeBuildPipFallbackIndexUrl",
    "NpmRegistry", "ConsolePort", "ConsoleTlsSecretName", "EnvName",
    "UnifiedSignInSecretName", "EntryCaCertificateParameter", "IdentityDirectoryFunctionName",
    "ConsolePasswordParameter",
    "CodeBucket", "GitCommit",
}


def _cfn_multi_constructor(loader: yaml.SafeLoader, tag_suffix: str, node):
    tag = "Ref" if tag_suffix == "Ref" else f"Fn::{tag_suffix}"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)
    return {tag: value}


#: the stack's own managed policies on the instance role, by logical id (the role's inline
#: policies may hold 10,240 characters in all, so the two parts about what the host MAKES
#: are managed policies; tests/test_host_role_escalation.py counts the three documents)
ROLE_MANAGED_POLICIES = ("HostRoleMakesRoles", "HostRoleRunsCode")


def _flat(statements: list) -> list[dict]:
    """Statements with the template's `!If` choices opened: both branches are listed (a
    test that needs one side renders the template instead)."""
    out = []
    for statement in statements:
        if isinstance(statement, dict) and set(statement) == {"Fn::If"}:
            out += [branch for branch in statement["Fn::If"][1:] if "Sid" in branch]
        else:
            out.append(statement)
    return out


def _role_statements(template: dict) -> list[dict]:
    """Every statement of the instance role the template itself writes: the inline policy
    `launchpad-bootstrap` and the two managed policies attached through
    `ManagedPolicyArns` — in that order."""
    resources = template["Resources"]
    role = resources["InstanceRole"]["Properties"]
    attached = [m["Ref"] for m in role["ManagedPolicyArns"] if set(m) == {"Ref"}]
    assert tuple(attached) == ROLE_MANAGED_POLICIES, attached
    documents = [p["PolicyDocument"] for p in role["Policies"]]
    documents += [resources[name]["Properties"]["PolicyDocument"] for name in attached]
    return [s for document in documents for s in _flat(document["Statement"])]


class _CfnLoader(yaml.SafeLoader):
    pass


_CfnLoader.add_multi_constructor("!", _cfn_multi_constructor)


def _load() -> dict:
    return yaml.load(TEMPLATE_PATH.read_text(encoding="utf-8"), Loader=_CfnLoader)


def _resources_of_type(template: dict, type_: str) -> list[dict]:
    return [r for r in template["Resources"].values() if r["Type"] == type_]


def _user_data_sub() -> tuple[str, dict]:
    """The Instance's `UserData: Fn::Base64: Fn::Sub: [text, {Var: ...}]` pair."""
    template = _load()
    [instance] = _resources_of_type(template, "AWS::EC2::Instance")
    text, variables = instance["Properties"]["UserData"]["Fn::Base64"]["Fn::Sub"]
    return text, variables


def _user_data_text() -> str:
    """The stub: the bash the instance actually boots with, before substitution."""
    return _user_data_sub()[0]


def _script_text() -> str:
    """The body: infra/ec2/bootstrap-host.sh, exec'd by the stub from the checkout."""
    return SCRIPT_PATH.read_text(encoding="utf-8")


def _both_texts() -> str:
    return _user_data_text() + "\n" + _script_text()


def _sub_tokens(text: str) -> set[str]:
    return set(re.findall(r"\$\{([^}!][^}]*)\}", text))


def _worst_case_value(name: str, template: dict, variables: dict) -> str:
    """The longest value a token can legally take: MaxLength / `{0,N}` of the
    AllowedPattern / the Number's MaxValue, else 128 characters (unconstrained)."""
    if name == "AWS::Region":
        return "x" * 128  # region names are short, but nothing in the template bounds them
    if name == "AWS::StackName":
        return "x" * 128  # CloudFormation's own stack-name limit
    if name in variables:
        return "false"  # UseTlsCookieFlag: "true" | "false"
    param = template["Parameters"][name]
    if param.get("Type") == "Number":
        return str(param.get("MaxValue", 10**8))
    if "MaxLength" in param:
        return "x" * int(param["MaxLength"])
    bounded = re.search(r"\{0,(\d+)\}\$$", param.get("AllowedPattern", ""))
    if bounded:
        return "x" * int(bounded.group(1))
    return "x" * 128


def _render_user_data(worst_case: bool) -> str:
    """Evaluate the Fn::Sub by hand: every `${Token}` -> its worst-case (or default)
    value, `${!Literal}` -> `${Literal}` (the Fn::Sub escape)."""
    template = _load()
    text, variables = _user_data_sub()
    for token in _sub_tokens(text):
        if worst_case:
            value = _worst_case_value(token, template, variables)
        elif token == "AWS::Region":
            value = "cn-northwest-1"
        elif token == "AWS::StackName":
            value = "launchpad-cn-ec2"
        elif token in variables:
            value = "false"
        else:
            value = str(template["Parameters"][token].get("Default", "x" * 32))
        text = text.replace(f"${{{token}}}", value)
    return text.replace("${!", "${")


def _bootstrap_env_block(stub: str) -> list[str]:
    """The lines between `{` and `} > /etc/launchpad/bootstrap.env` in the stub."""
    lines = stub.splitlines()
    close_idx = next(i for i, ln in enumerate(lines) if ln.strip() == f"}} > {BOOTSTRAP_ENV}")
    open_idx = max(i for i, ln in enumerate(lines) if ln.strip() == "{" and i < close_idx)
    return lines[open_idx + 1 : close_idx]


def _bootstrap_env_keys_written() -> set[str]:
    keys = set()
    for line in _bootstrap_env_block(_user_data_text()):
        m = re.match(r"\s*printf '(LAUNCHPAD_BOOT_[A-Z0-9_]+)=", line)
        assert m, f"unexpected line in the bootstrap.env block: {line!r}"
        keys.add(m.group(1))
    return keys


def _bootstrap_env_keys_declared() -> set[str]:
    """The body's contract block: one `: "${LAUNCHPAD_BOOT_X:?}"` (or `?`) per key."""
    return set(re.findall(r'^: "\$\{(LAUNCHPAD_BOOT_[A-Z0-9_]+):?[?=]', _script_text(), re.M))


def test_template_parses():
    template = _load()
    assert template["Resources"]
    assert set(template["Parameters"]) >= {
        "AllowedCidr", "InstanceType", "CodeBucket", "GitCommit",
        "PipIndexUrl", "NpmRegistry",
        "ConsolePasswordParameter", "TlsMode", "EnvName",
        "AmiId",
    }


def test_allowed_cidr_has_no_default():
    template = _load()
    assert "Default" not in template["Parameters"]["AllowedCidr"]


def test_allowed_cidr_pattern_rejects_slash_zero_and_overlong_prefixes():
    # A `[0-9]{1,2}` prefix group would
    # accept `/0` (whole IPv4 space) for any IP that isn't literally
    # 0.0.0.0, and nonsense like `/99`. The prefix group is
    # restricted to 1-32.
    template = _load()
    pattern = re.compile(template["Parameters"]["AllowedCidr"]["AllowedPattern"])
    assert not pattern.match("1.2.3.4/0")
    assert not pattern.match("0.0.0.0/0")
    assert not pattern.match("10.20.30.40/99")
    assert pattern.match("10.0.0.0/8")
    assert pattern.match("203.0.113.7/32")


def test_ssm_parameter_names_must_be_flat_no_leading_slash():
    # The IAM statement below builds its resource ARN as the literal
    # string "parameter/" immediately followed by the parameter's name. Per
    # AWS's own SSMParameterReadPolicy vs. SSMParameterWithSlashPrefixReadPolicy
    # SAM templates, that form is only correct for a name with no leading
    # slash — a hierarchical name would double the slash and not match the
    # real parameter ARN. The SSM-name parameter must reject one.
    template = _load()
    for name in ("ConsolePasswordParameter", "ModelKeyParameter"):
        pattern = re.compile(template["Parameters"][name]["AllowedPattern"])
        assert not pattern.match("/launchpad/leading-slash-name"), name
        assert pattern.match("launchpad-console-password-v3"), name


def test_the_model_key_parameter_is_optional_and_never_reaches_user_data():
    """An operator's own parameter with the model gateway's key: a name the role is given
    the read of. Empty by default, so a stack that never heard of it keeps its policies; and
    it is not passed through UserData, whose text every deployed host was started with (a
    change there restarts them at their next stack update) — the back end is told the name
    by its settings file (scripts/deploy_cn.py)."""
    template = _load()
    parameter = template["Parameters"]["ModelKeyParameter"]
    assert parameter["Default"] == "" and int(parameter["MaxLength"]) == 128
    assert "NoEcho" not in parameter
    pattern = re.compile(parameter["AllowedPattern"])
    assert pattern.match("") and pattern.match("litellm.master_key-1")
    for refused in ("a/b", "a*", "a b", "arn:aws-cn:ssm:cn-northwest-1:111122223333:parameter/k"):
        assert not pattern.match(refused), refused
    assert template["Conditions"]["HasModelKeyParameter"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "ModelKeyParameter"}, ""]}]}
    assert "ModelKeyParameter" not in _user_data_text()
    assert "MODEL_KEY" not in _script_text()
    # named in the role's policy twice — the read and its exemption from the denial — and
    # nowhere else in the template
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    assert text.count("${ModelKeyParameter}") == 2
    assert text.count("HasModelKeyParameter") == 3


def test_no_cloudfront_resource():
    template = _load()
    types = {r["Type"] for r in template["Resources"].values()}
    assert not any(t.startswith("AWS::CloudFront::") for t in types)


def test_security_group_ingress_only_from_allowed_cidr():
    template = _load()
    sg = template["Resources"]["ConsoleSecurityGroup"]
    ingress = sg["Properties"]["SecurityGroupIngress"]
    assert len(ingress) >= 1
    for rule in ingress:
        assert rule["CidrIp"] == {"Ref": "AllowedCidr"}
        assert rule["FromPort"] == {"Ref": "ConsolePort"}
        assert rule["ToPort"] == {"Ref": "ConsolePort"}


def test_the_interceptors_group_and_the_engine_rules_are_part_of_every_host_stack():
    """The interceptor's security group and the pair of rules between it and the host are
    there in every stack: no parameter or condition turns them off, and nothing about the
    network they sit in is this template's (tests/test_host_network.py)."""
    template = _load()
    res = template["Resources"]
    assert "PolicyInterceptorNetwork" not in template["Parameters"]
    assert "UsePolicyInterceptorNetwork" not in template["Conditions"]
    for name in ("PolicyInterceptorSecurityGroup", "PolicyInterceptorToEngineEgress",
                 "PolicyEngineFromInterceptorIngress"):
        assert "Condition" not in res[name], name
    for name in ("PolicySubnetIds", "PolicyInterceptorSecurityGroupId"):
        assert "Condition" not in template["Outputs"][name], name
    assert template["Outputs"]["PolicySubnetIds"]["Value"] == {"Ref": "PrivateSubnetIds"}
    assert template["Outputs"]["PolicyInterceptorSecurityGroupId"]["Value"] == {
        "Ref": "PolicyInterceptorSecurityGroup"}
    sg = res["PolicyInterceptorSecurityGroup"]["Properties"]
    assert "SecurityGroupIngress" not in sg
    ingress = res["PolicyEngineFromInterceptorIngress"]["Properties"]
    assert ingress["SourceSecurityGroupId"] == {"Ref": "PolicyInterceptorSecurityGroup"}
    assert (ingress["FromPort"], ingress["ToPort"]) == (7443, 7444)
    assert "CidrIp" not in ingress


def test_policy_principal_key_is_opt_in_retained_and_signs_for_the_hub_role_only():
    """The principal-token signing key behind PolicyPrincipalSigningKey (default
    "false" — an update with the defaults adds nothing); P-256 SIGN_VERIFY, retained on
    delete / replacement, 30-day window; only the ops role may kms:Sign (the account root
    administers the key without Sign); the alias carries the EnvName suffix."""
    template = _load()
    res = template["Resources"]
    assert template["Parameters"]["PolicyPrincipalSigningKey"]["Default"] == "false"
    key, alias = res["PolicyPrincipalKey"], res["PolicyPrincipalKeyAlias"]
    for item in (key, alias, template["Outputs"]["PolicyPrincipalKeyArn"]):
        assert item["Condition"] == "UsePolicyPrincipalKey"
    assert key["DeletionPolicy"] == key["UpdateReplacePolicy"] == "Retain"
    props = key["Properties"]
    assert (props["KeySpec"], props["KeyUsage"], props["PendingWindowInDays"]) == (
        "ECC_NIST_P256", "SIGN_VERIFY", 30)
    statements = {s["Sid"]: s for s in props["KeyPolicy"]["Statement"]}
    assert set(statements) == {"AccountAdministersTheKey", "HubSignsPrincipalTokens"}
    signers = [s for s in statements.values()
               if any(a in ("kms:*", "kms:Sign", "kms:Sign*") for a in s["Action"])]
    assert signers == [statements["HubSignsPrincipalTokens"]]
    admin = statements["AccountAdministersTheKey"]["Action"]
    assert not [a for a in admin if "*" in a]  # explicit actions only
    assert "kms:CreateGrant" not in admin and "kms:Sign" not in admin
    assert "kms:PutKeyPolicy" in admin  # the key stays manageable
    hub = statements["HubSignsPrincipalTokens"]
    assert hub["Principal"] == {"AWS": {"Fn::GetAtt": "InstanceRole.Arn"}}
    assert sorted(hub["Action"]) == ["kms:DescribeKey", "kms:GetPublicKey", "kms:Sign"]
    assert all(s["Effect"] == "Allow" for s in statements.values())
    assert alias["Properties"]["TargetKeyId"] == {"Ref": "PolicyPrincipalKey"}
    assert "alias/launchpad-principal" in json.dumps(alias["Properties"]["AliasName"])
    assert template["Outputs"]["PolicyPrincipalKeyArn"]["Value"] == {
        "Fn::GetAtt": "PolicyPrincipalKey.Arn"}


def test_policy_interceptor_lambda_grant_is_name_and_region_scoped():
    statements = {s["Sid"]: s for s in _ops_role_statements()}
    grant = statements["LambdaForPolicyInterceptor"]
    assert "lambda:InvokeFunction" not in grant["Action"]
    assert "lambda:DeleteFunction" not in grant["Action"]
    # this environment's function by name (and its versions) — not a prefix: updating a
    # function's code asks for no role, so `launchpad-policy-interceptor*` would be the
    # interceptor of every environment
    function = ("arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:"
                "launchpad-policy-interceptor-${EnvName}")
    assert grant["Resource"] == [{"Fn::Sub": function}, {"Fn::Sub": function + ":*"}]


def test_instance_has_an_egress_path_to_the_internet():
    # UserData needs outbound internet (apt/npm/pip mirrors, GitHub, SSM,
    # cfn-signal) to ever complete. This template has no NAT gateway (cost), so
    # the instance NIC must associate a public IP for outbound reachability —
    # or a future revision adds a NAT gateway / VPC endpoints instead. Inbound
    # exposure stays gated by the security group regardless (see the ingress
    # test above), so a public IP here does not by itself expose the host.
    template = _load()
    [instance] = _resources_of_type(template, "AWS::EC2::Instance")
    [nic] = instance["Properties"]["NetworkInterfaces"]
    has_public_ip = nic.get("AssociatePublicIpAddress") is True
    has_nat = bool(_resources_of_type(template, "AWS::EC2::NatGateway"))
    has_endpoints = bool(_resources_of_type(template, "AWS::EC2::VPCEndpoint"))
    assert has_public_ip or has_nat or has_endpoints


def test_no_hardcoded_arn_or_amazonaws_com_literal():
    # Mirrors scripts/cn_lint.sh's own patterns so this test matches its name:
    # a bare `arn:aws:` literal, or `.amazonaws.com` not immediately followed
    # by another `.` (i.e. not part of a longer, partition-tolerant hostname).
    amazonaws_com = re.compile(r"\.amazonaws\.com([^.]|$)")
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    for line in text.splitlines():
        if "cn-lint: allow" in line:
            continue
        assert "arn:aws:" not in line, f"literal partition ARN: {line!r}"
        assert not amazonaws_com.search(line), f"literal amazonaws.com hostname: {line!r}"


def test_user_data_writes_the_environment_file():
    # the body writes /etc/launchpad/env (secrets) under umask 077 and resets to 022 after
    text = _script_text()
    assert "/etc/launchpad/env" in text
    assert "EnvironmentFile=/etc/launchpad/env" in text
    assert "chmod 0600 /etc/launchpad/env" in text or "chmod 600 /etc/launchpad/env" in text
    lines = [ln.strip() for ln in text.splitlines()]
    env_close = lines.index("} > /etc/launchpad/env")
    assert lines.index("umask 077") < env_close < lines.index("umask 022")


def test_environment_file_and_its_directory_stay_root_owned():
    # The env file's secrets must stay readable only by root (and by systemd's own
    # EnvironmentFile= read, which always happens as PID 1/root regardless of
    # a unit's User=) — never widened to the `ubuntu` group/user, which would
    # let every other process running as `ubuntu` (npm/uv installs, cloned
    # code) read the raw key for the file's entire lifetime.
    text = _both_texts()
    install_lines = [
        line for line in text.splitlines() if "install -d" in line and "/etc/launchpad" in line
    ]
    assert len(install_lines) == 2, "one `install -d … /etc/launchpad` in the stub, one in the body"
    for line in install_lines:
        assert "-o root" in line
        assert "-g root" in line
        assert "ubuntu" not in line
    assert "chown root:root /etc/launchpad/env" in text
    assert "chown ubuntu" not in text
    # the stub's bootstrap.env (parameter values, no secrets) is root 0600 as well
    stub = _user_data_text()
    assert f"chmod 0600 {BOOTSTRAP_ENV}" in stub
    lines = [ln.strip() for ln in stub.splitlines()]
    assert lines.index("umask 077") < lines.index(f"}} > {BOOTSTRAP_ENV}")


def test_a_secret_is_never_passed_as_a_command_line_argument():
    # A secret may only ever be: read from SSM into its shell variable, printf'd into
    # the env file, or unset — never appear as an `env VAR=value` or `--
    # VAR=value`-style command-line argument (visible to any user who can
    # list processes via `ps`/`/proc/<pid>/cmdline`), and never read back out
    # via a bare `env`/`runuser -- env` invocation either.
    text = _both_texts()
    secret_vars = (
        "LAUNCHPAD_AUTH_PASSWORD",
        "CONSOLE_PASSWORD",
    )
    # `: "${LAUNCHPAD_BOOT_*_PARAMETER:?}"` is the body's contract check on the SSM
    # parameter *names* (a bash builtin no-op; the names are not secrets).
    allowed_prefixes = ("printf ", "unset ", "#", ': "${LAUNCHPAD_BOOT_') + tuple(
        f"{v}=" for v in secret_vars
    )
    for line in text.splitlines():
        # the LENGTH of the console password, tested by the `[` builtin (no process, no
        # argument list): the boot refuses a short one before writing anything
        line = line.replace('if [ "${#CONSOLE_PASSWORD}" -lt 20 ]; then', "if length-check; then")
        if not any(v in line for v in secret_vars):
            continue
        stripped = line.strip()
        assert stripped.startswith(allowed_prefixes), (
            f"secret variable referenced outside an allowed context: {line!r}"
        )
    # No model provider's key is on the boot path at all: nothing here reads, exports or
    # writes one (a provider's key is registered in the console, never baked into a host).
    assert not re.search(r"bedrock|_API_KEY\b|BEARER", text, re.I)


def test_env_sourcing_is_scoped_to_a_subshell():
    # HOME/PATH and every var sourced from /etc/launchpad/env
    # must not leak into the rest of
    # the bootstrap body (systemd/nginx setup, the health-check loop, signal_stack).
    # The `export HOME=...` through `runuser -u ubuntu -m -- bash -c '...'`
    # block must run inside a `( ... )` subshell, which scopes every export
    # and the `set -a` sourcing to just that one call.
    text = _script_text()
    lines = text.splitlines()
    source_idx = next(i for i, line in enumerate(lines) if line.strip() == ". /etc/launchpad/env")
    runuser_idx = next(i for i, line in enumerate(lines) if "runuser -u ubuntu -m --" in line)
    backend_unit_idx = next(
        i for i, line in enumerate(lines) if "launchpad-backend.service" in line
    )
    assert source_idx < runuser_idx < backend_unit_idx

    open_paren_idx = next(
        i for i, line in enumerate(lines) if line.strip() == "(" and i < source_idx
    )
    close_paren_idx = next(
        i
        for i, line in enumerate(lines)
        if line.strip() == ")" and runuser_idx < i < backend_unit_idx
    )
    assert open_paren_idx < source_idx
    assert runuser_idx < close_paren_idx < backend_unit_idx


def test_instance_role_is_never_an_administrator():
    """The one managed policy of the role is the SSM agent's, unconditionally, and no
    parameter of the template can attach another. No switch attaches the AWS-managed
    administrator policy, not even one that is off by default: a host that is an
    administrator makes every scoped statement, and the permissions boundary of the roles
    it makes, meaningless."""
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    assert role["Properties"]["ManagedPolicyArns"] == [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"},
        # the stack's own two, by reference: part of this role's scoped statements
        *({"Ref": name} for name in ROLE_MANAGED_POLICIES),
    ]
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    for gone in ("iam::aws:policy/AdministratorAccess", "PowerUserAccess", "IAMFullAccess",
                 "HubAdmin"):
        assert gone not in code, gone
    assert not [name for name in template["Parameters"] if "admin" in name.lower()]
    assert not [name for name in template["Conditions"] if "admin" in name.lower()]
    # and no other resource attaches a managed policy to the role: the stack's managed
    # policies are those two, unnamed (a rebuilt host stack makes its own), and attach
    # themselves to nothing
    managed = {name: r for name, r in template["Resources"].items()
               if r["Type"] == "AWS::IAM::ManagedPolicy"}
    assert tuple(managed) == ROLE_MANAGED_POLICIES
    for resource in managed.values():
        assert set(resource["Properties"]) == {"Description", "PolicyDocument"}
    for resource in _resources_of_type(template, "AWS::IAM::Policy"):
        assert set(resource["Properties"]) == {"PolicyName", "Roles", "PolicyDocument"}


def test_ami_resolves_via_the_public_canonical_ssm_parameter():
    # the template holds no lookup (a dynamic reference is re-resolved on every
    # update). scripts/deploy_cn.py reads the public parameter ONCE, when the host is
    # first created, and the template takes the literal — see the "Pin the AMI" section below.
    source = (Path(__file__).resolve().parents[2] / "scripts" / "deploy_cn_host_state.py")
    found = re.search(r'LATEST_AMI_PARAMETER = \(\s*"([^"]+)"\s*\)', source.read_text())
    assert found, "deploy_cn_host_state.py does not define LATEST_AMI_PARAMETER"
    name = found.group(1)
    assert "{{resolve:ssm:" + name + "}}" == LATEST_AMI_LOOKUP
    assert name.startswith("/aws/service/canonical/ubuntu/server/24.04/")
    assert "arm64" in name and name.endswith("/ami-id")


def test_outputs_include_private_ip_console_url_and_ssm_command():
    template = _load()
    assert {"PrivateIp", "ConsoleUrl", "SessionManagerCommand"} <= set(template["Outputs"])


def test_console_password_is_required_and_read_from_ssm_not_a_literal():
    # UserData sets LAUNCHPAD_RUN_MODE=prod, and
    # app.main._assert_production_is_authenticated refuses to build the app
    # at all when run_mode=="prod" and no password is configured — a crash
    # loop, not an open console. The console password must be read from SSM
    # at boot, never baked into the
    # template as a literal or NoEcho CFN parameter (Fn::Sub still bakes a
    # NoEcho value into the UserData text, which `describe-instance-
    # attribute --attribute userData` can read back).
    template = _load()
    assert "Default" not in template["Parameters"]["ConsolePasswordParameter"]
    assert "NoEcho" not in template["Parameters"]["ConsolePasswordParameter"]
    # the stub hands the body the SSM *name*; the body reads the value with the role
    stub = _user_data_text()
    assert (
        "printf 'LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER=%q\\n' \"${ConsolePasswordParameter}\""
    ) in stub
    text = _script_text()
    assert (
        'aws ssm get-parameter --name "$LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER" \\' in text
    )
    # the built-in administrator is `local-admin` (the backend's BUILTIN_ADMIN_USERNAME);
    # `admin` is the identity provider's first administrator and must stay free for it
    assert "printf 'LAUNCHPAD_AUTH_USERNAME=local-admin\\n'" in text
    assert "LAUNCHPAD_AUTH_USERNAME=admin" not in text
    backend_config = (TEMPLATE_PATH.parents[2] / "backend" / "app" / "core" / "config.py"
                      ).read_text()
    assert 'BUILTIN_ADMIN_USERNAME = "local-admin"' in backend_config
    assert 'printf \'LAUNCHPAD_AUTH_PASSWORD=%s\\n\' "$CONSOLE_PASSWORD"' in text


def test_iam_statement_covers_both_secret_parameters():
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    statements = _role_statements(template)
    [ssm_statement] = [s for s in statements if s["Action"] == "ssm:GetParameter"]
    resources = ssm_statement["Resource"]
    joined = str(resources)
    assert "ConsolePasswordParameter" in joined
    assert "ApiKeyParameter" not in joined  # no provider key parameter exists


def test_env_file_sets_uv_default_index_alongside_uv_index_url():
    # uv 0.9.10 deprecates UV_INDEX_URL in favor of UV_DEFAULT_INDEX —
    # base_stack.py and workspace_bootstrap.py emit both, and so must the
    # EC2 template's own env file.
    text = _script_text()
    assert "printf 'UV_INDEX_URL=%s\\n' \"$LAUNCHPAD_BOOT_PIP_INDEX_URL\"" in text
    assert "printf 'UV_DEFAULT_INDEX=%s\\n' \"$LAUNCHPAD_BOOT_PIP_INDEX_URL\"" in text


def test_env_file_pins_the_uv_and_npm_caches_under_the_checkout():
    # the owner-run first boot, the backend service (EnvironmentFile=) and
    # scripts/host-update.sh must share ONE owner-owned cache location that the ownership
    # check covers — data/ under the ubuntu-owned checkout — never ~/.cache/uv or ~/.npm,
    # which a root-run update pollutes with root-owned entries.
    text = _script_text()
    lines = [ln.strip() for ln in text.splitlines()]
    uv = "printf 'UV_CACHE_DIR=%s\\n' /home/ubuntu/launchpad/data/.uv-cache"
    npm = "printf 'npm_config_cache=%s\\n' /home/ubuntu/launchpad/data/.npm-cache"
    assert uv in lines and npm in lines
    # inside the single /etc/launchpad/env block, so `set -a` + `runuser -m` carry them
    # into the owner-run block and systemd into the service
    first_env_line = lines.index("printf 'LAUNCHPAD_RUN_MODE=prod\\n'")
    env_close = lines.index("} > /etc/launchpad/env")
    assert first_env_line < lines.index(uv) < env_close
    assert first_env_line < lines.index(npm) < env_close
    runuser_idx = next(i for i, ln in enumerate(lines) if ln.startswith("runuser -u ubuntu -m --"))
    assert env_close < lines.index(". /etc/launchpad/env") < runuser_idx
    host_update = (Path(__file__).resolve().parents[2] / "scripts" / "host-update.sh").read_text(
        encoding="utf-8"
    )
    assert 'export UV_CACHE_DIR="$ROOT/data/.uv-cache"' in host_update
    assert 'export npm_config_cache="$ROOT/data/.npm-cache"' in host_update


def test_ops_role_may_assume_cdk_bootstrap_roles():
    # `cdk deploy` under CDK v2's modern bootstrap first tries to
    # assume the bootstrap's cdk-<qualifier>-deploy-role-... (and the
    # file-publishing/lookup roles) so CloudFormation executes under
    # cdk-<qualifier>-cfn-exec-role-...; without sts:AssumeRole on those
    # roles the CLI silently falls back to this role's own credentials and
    # CloudFormation then needs every target-resource permission directly,
    # which this least-privilege role deliberately does not grant.
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    statements = _role_statements(template)
    [assume_statement] = [s for s in statements if s.get("Sid") == "CdkAssumeBootstrapRoles"]
    assert assume_statement["Action"] == "sts:AssumeRole"
    # by name, for the qualifier infra/ec2/cdk-cli.sh pins and this stack's region — never
    # role/cdk-* (tests/test_host_role_escalation.py has the rest)
    cdk_cli = (TEMPLATE_PATH.parent / "cdk-cli.sh").read_text(encoding="utf-8")
    [qualifier] = re.findall(r"^LAUNCHPAD_CDK_BOOTSTRAP_QUALIFIER=(\w+)$", cdk_cli, re.M)
    assert assume_statement["Resource"] == [
        {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
                    f"cdk-{qualifier}-{kind}-role-${{AWS::AccountId}}-${{AWS::Region}}"}
        for kind in ("deploy", "file-publishing", "image-publishing", "lookup")
    ]


def test_ops_role_may_send_to_the_memory_extraction_queue():
    # This host (running as this
    # role) is the SQS producer for `launchpad-memory-extract-<region>` —
    # it sends `memory_selfhosted.create_turn_event` messages itself. Without an
    # `sqs:*` action on the ops role that flow is denied
    # at runtime. Least privilege: sqs:SendMessage only, scoped
    # to the queue-name prefix (not the DLQ, not `*`).
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    statements = _role_statements(template)
    [queue_statement] = [s for s in statements if s.get("Sid") == "MemoryQueueSend"]
    assert queue_statement["Action"] == "sqs:SendMessage"
    resources = queue_statement["Resource"]
    joined = str(resources)
    assert "launchpad-memory-extract-*" in joined
    assert "${AWS::Partition}" in joined or "AWS::Partition" in joined
    assert "${AWS::Region}" in joined or "AWS::Region" in joined
    assert "${AWS::AccountId}" in joined or "AWS::AccountId" in joined
    assert resources != "*"


def test_env_file_sets_launchpad_cdk_context_without_a_master_arn():
    # the OpenSearch domain is the environment's own (CDK stack
    # launchpad-memory-domain-<EnvName>) and its FGAC master is that stack's own admin
    # role, which this host *assumes* (Sid MemoryAdminAssume). The domain stack reads no
    # `memory_master_arn=<ops role arn>` context, and none is in the env file.
    # `env_name=<EnvName>` rides the
    # variable (scripts/bootstrap.py splits on commas).
    text = _script_text()
    assert ("printf 'LAUNCHPAD_CDK_CONTEXT=env_name=%s,codebuild_pip_index_url=%s,"
            "codebuild_pip_fallback_index_url=%s\\n' \"$LAUNCHPAD_BOOT_ENV_NAME\" "
            "\"$LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL\" "
            "\"$LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL\"") in text
    both = _both_texts() + TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "memory_master_arn" not in both.replace("`memory_master_arn=", "")  # only the comment

    user_data_text, substitutions = _user_data_sub()
    # the ops-role ARN is not threaded into UserData at all
    assert "${OpsRoleArn}" not in user_data_text
    assert "OpsRoleArn" not in substitutions

    for line in both.splitlines():
        if "cn-lint: allow" in line:
            continue
        if "LAUNCHPAD_CDK_CONTEXT" in line:
            assert "arn:aws:" not in line


def test_ops_role_may_assume_its_own_environments_memory_admin_role_only():
    # every OpenSearch call of this host's backend runs as its domain's FGAC
    # master role launchpad-memory-admin-<region>-<env> (assumed via STS), so the ops
    # role needs sts:AssumeRole on exactly that role — by name, for this stack's
    # region and environment. Not the launchpad-memory-admin-* prefix:
    # the role trusts the whole account, so the prefix would let this host become ANOTHER
    # environment's OpenSearch administrator.
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    statements = _role_statements(template)
    [stmt] = [s for s in statements if s.get("Sid") == "MemoryAdminAssume"]
    assert stmt["Action"] == "sts:AssumeRole"
    resources = stmt["Resource"]
    assert resources == [{"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
                                     "launchpad-memory-admin-${AWS::Region}-${EnvName}"}]
    # the name the CDK stack gives the role, for the same region and environment
    from stacks.memory_domain_stack import admin_role_name

    rendered = (resources[0]["Fn::Sub"].rsplit(":role/", 1)[1]
                .replace("${AWS::Region}", "cn-northwest-1").replace("${EnvName}", "t1"))
    assert rendered == admin_role_name("cn-northwest-1", "t1")
    assert "*" not in rendered
    # every sts:AssumeRole grant on this role is a scoped prefix, never "*"
    for s in statements:
        actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        if "sts:AssumeRole" in actions:
            assert s["Resource"] != "*"
            assert all("role/" in str(r) for r in _as_list(s["Resource"]))


def test_env_name_kb_is_refused_by_a_template_rule():
    # the three layers share the AllowedPattern literal, which cannot express a
    # negative match, so the reserved name is refused by a Rule assertion instead.
    template = _load()
    rule = template["Rules"]["EnvNameIsNotReserved"]
    [assertion] = rule["Assertions"]
    assert assertion["Assert"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": "EnvName"}, "kb"]}]}


def test_no_dead_launchpad_auth_cookie_secure_env_var():
    # routers/auth.py::cookie_secure() is `auth_cookie_secure OR
    # run_mode=="prod"`, and this template always sets run_mode=prod, so a
    # LAUNCHPAD_AUTH_COOKIE_SECURE env line here would have zero effect on
    # actual behavior: the env file carries none, rather than misleading dead config.
    text = _both_texts() + TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "LAUNCHPAD_AUTH_COOKIE_SECURE" not in text
    # UseTlsCookieFlag itself is used — the stub writes it to bootstrap.env as
    # LAUNCHPAD_BOOT_TLS and the body gates the nginx self-signed cert /
    # listen-port branch and the public-origin scheme on it.
    assert "printf 'LAUNCHPAD_BOOT_TLS=%q\\n' \"${UseTlsCookieFlag}\"" in _user_data_text()
    assert _script_text().count('if [ "$LAUNCHPAD_BOOT_TLS" = "true" ]; then') == 2


def test_the_host_has_no_git_remote_and_no_key_for_one():
    # The code arrives as one object of the environment's artifact bucket. The host
    # clones nothing: no repository address, no deploy key and its parameter, no
    # host keys, no ssh — in the parameters, the conditions, the stub or the body.
    template = _load()
    for gone in ("GitRepoUrl", "GitRef", "GitDeployKeyParameter", "GitCloneTimeout"):
        assert gone not in template["Parameters"], gone
    assert "UseGitDeployKey" not in template["Conditions"]
    # (what the scripts do, not what their comments say about what they do not)
    text = "\n".join(line.split("#", 1)[0] for line in _both_texts().splitlines())
    for gone in ("github", "ssh", "id_ed25519", "known_hosts", "remote add", "DEPLOY_KEY",
                 "git clone", "ls-remote"):
        assert gone not in text.lower() if gone.islower() else gone not in text, gone


def test_the_code_is_named_by_a_bucket_and_a_full_commit_id():
    template = _load()
    params = template["Parameters"]
    for name in ("CodeBucket", "GitCommit"):
        # where the code comes from and which version a host runs is always an explicit
        # choice — no default can point a new stack at another environment's code
        assert "Default" not in params[name], name
    commit = re.compile(params["GitCommit"]["AllowedPattern"])
    assert commit.match("0123456789abcdef0123456789abcdef01234567")
    # the bundle's key is the commit id: a tag or a branch names no object in the bucket
    for bad in ("", "v1.0.8", "main", "0123456", "0123456789ABCDEF0123456789abcdef01234567",
                "0123456789abcdef0123456789abcdef01234567 ", "$(x)"):
        assert not commit.match(bad), bad
    bucket = re.compile(params["CodeBucket"]["AllowedPattern"])
    assert bucket.match("lpcoa-v4-artifacts-123456789012-cn-northwest-1")
    for bad in ("", "a", "Upper-case", "a/b", "s3://bucket", "bucket;rm", "-leading"):
        assert not bucket.match(bad), bad
    # the name is written into the role's policy, whose size IAM limits
    assert params["CodeBucket"]["MaxLength"] == 63
    description = params["GitCommit"]["Description"]
    assert "host-update.sh --ref" in description and "pinned" in description


def test_the_role_reads_the_code_buckets_bundles_and_no_parameter_by_condition():
    template = _load()
    statements = _role_statements(template)
    [bundles] = [s for s in statements if s.get("Sid") == "CodeBundles"]
    assert bundles["Effect"] == "Allow" and bundles["Action"] == "s3:GetObject"
    # one prefix of the one bucket: not the build inputs, not the host scripts beside it
    assert bundles["Resource"] == [
        {"Fn::Sub": "arn:${AWS::Partition}:s3:::${CodeBucket}/bundles/*"}
    ]
    # no boot-path parameter is granted by condition: there is no deploy key, and no model
    # provider has a parameter of its own (a provider's key is registered in the console
    # and read through the `launchpad-*-<EnvName>-api-key` pattern). The one resource
    # granted by condition is not read at boot: the operator's own parameter with the model
    # gateway's key, when the stack names one
    [ssm_statement] = [s for s in statements if s["Action"] == "ssm:GetParameter"]
    assert [r["Fn::If"][0] for r in ssm_statement["Resource"]
            if isinstance(r, dict) and "Fn::If" in r] == ["HasModelKeyParameter"]


def test_no_model_provider_has_a_boot_path_key_parameter():
    # Models are served by the model gateway, an OpenAI-compatible provider an
    # administrator registers in the console (its key lives in `launchpad-<name>-<EnvName>-api-key`,
    # written and read by the console host). The host template therefore carries NO
    # provider-key parameter, and the boot path writes no provider's key into
    # /etc/launchpad/env — nor a switch for calling a provider directly. (`ModelKeyParameter`
    # is not one: it names a parameter the role may read once an administrator points a
    # provider at it, and the boot path never reads it.)
    template = _load()
    assert not [name for name in template["Parameters"] if name.endswith("ApiKeyParameter")]
    assert [name for name in template["Parameters"] if "Key" in name
            and name not in ("PolicyPrincipalSigningKey",)] == ["ModelKeyParameter"]
    assert not [name for name in template["Conditions"] if name.endswith("Key")
                and name != "UsePolicyPrincipalKey"]
    text = _both_texts()
    assert not re.findall(r"LAUNCHPAD_BOOT_[A-Z_]*KEY_PARAMETER", text)
    assert not re.findall(r"LAUNCHPAD_[A-Z0-9_]+_API_KEY", text)
    assert "LAUNCHPAD_MODEL_DIRECT" not in text
    assert "bedrock" not in (str(template) + text).lower().replace("bedrock-agentcore", "")


def test_the_first_boot_takes_the_bundle_from_the_code_bucket_and_checks_it():
    # One object, copied with the instance role, compared with the checksum sent beside
    # it, and only then handed to git. A missing bundle or a wrong digest stops the stub
    # (and so fails the stack at once) before a repository exists.
    lines = [ln.strip() for ln in _user_data_text().splitlines()]
    order = [
        'COMMIT="${GitCommit}"',
        'SOURCE="s3://${CodeBucket}/bundles/$COMMIT.bundle"',
        'aws s3 cp --only-show-errors "$SOURCE" "$BUNDLE" \\',
        'aws s3 cp --only-show-errors "$SOURCE.sha256" "$BUNDLE.sha256"',
        """EXPECTED="$(awk 'NR == 1 {print $1}' "$BUNDLE.sha256")\"""",
        """ACTUAL="$(sha256sum "$BUNDLE" | cut -d' ' -f1)\"""",
        '[ -n "$EXPECTED" ] && [ "$ACTUAL" = "$EXPECTED" ] \\',
        "repo_git init -q -b main",
        FETCH,
        'repo_git -c advice.detachedHead=false checkout -q --detach "$COMMIT"',
        'rm -rf "$WORK"',
    ]
    at = [lines.index(line) for line in order]
    assert at == sorted(at), list(zip(order, at, strict=True))
    for stop in ('aws s3 cp --only-show-errors "$SOURCE" "$BUNDLE" \\',
                 '[ -n "$EXPECTED" ] && [ "$ACTUAL" = "$EXPECTED" ] \\'):
        following = lines[lines.index(stop) + 1]
        assert following.startswith("|| {") and following.endswith("exit 1; }"), following
    # the only thing the stub reads from S3 is that bundle, and it reads no parameter
    copies = [ln for ln in lines if ln.startswith("aws s3 ")]
    assert len(copies) == 2 and all('"$SOURCE' in ln for ln in copies)
    assert "ssm get-parameter" not in _user_data_text()


def test_umask_is_restored_to_022_after_bootstrap_env_before_the_checkout():
    # `umask 077` (set before bootstrap.env is written) must
    # not leak into the rest of boot — nginx (www-data) serves
    # /home/ubuntu/launchpad/frontend/dist, so the checkout and `npm run build` need
    # normal, world-readable+traversable permissions. (The body has its own
    # 077 -> /etc/launchpad/env -> 022 sequence, checked above.)
    lines = [ln.strip() for ln in _user_data_text().splitlines()]
    first_umask_idx = lines.index("umask 077")
    bootstrap_env_idx = lines.index(f"}} > {BOOTSTRAP_ENV}")
    reset_umask_idx = lines.index("umask 022")
    assert first_umask_idx < bootstrap_env_idx, "bootstrap.env must be created under umask 077"
    assert bootstrap_env_idx < reset_umask_idx < lines.index('WORK="$(mktemp -d)"')
    assert reset_umask_idx < lines.index(FETCH), "umask must be restored before the checkout"


def test_launchpad_checkout_dir_and_home_are_traversable_for_nginx():
    # nginx runs as www-data; Ubuntu 24.04's default /home/ubuntu (0750) and
    # a umask-077-created checkout dir would both 403 it regardless of file
    # permissions underneath. The stub creates the checkout dir;
    # the body widens /home/ubuntu right before it configures nginx.
    stub = _user_data_text()
    assert f"REPO={REPO_ON_HOST}\n" in stub
    assert 'install -d -m 0755 -o ubuntu -g ubuntu "$REPO"' in stub
    assert "chmod 0711 /home/ubuntu" in _script_text()


def test_nginx_root_serves_the_cloned_launchpad_checkout():
    # The site is rendered by infra/ec2/nginx-site.sh (tests/test_nginx_site.py);
    # the body hands it the checkout's dist as the root
    text = _script_text()
    # (the two arguments after the backend port: the default media root, and the COA entry
    # origin of the data pages — tests/test_data_pages.py)
    assert ('/home/ubuntu/launchpad/frontend/dist 8000 "" "$COA_ENTRY_ORIGIN" \\\n'
            "  >/etc/nginx/sites-available/launchpad") in text
    assert "root /home/ubuntu/launchpad/frontend/dist;" not in text  # no inline copy of the site


def test_python3_pip_is_in_the_apt_install_list():
    # Ubuntu 24.04 (noble) dropped the `awscli` apt package entirely
    # (confirmed on packages.ubuntu.com — jammy still ships 1.22.x in
    # universe, noble has no candidate at all), so the AWS CLI is installed
    # via pip instead; python3-pip must be in the stub's one apt transaction
    # (the stub installs only what the checkout + CLI need; the body installs the
    # rest of the toolchain once the checkout exists).
    text = _user_data_text()
    lines = text.splitlines()
    apt_idx = next(
        i for i, line in enumerate(lines) if line.strip().startswith("apt-get install -y")
    )
    # The install list spans a line continuation (`\`); gather it and the
    # immediately following continuation line(s).
    install_block = [lines[apt_idx]]
    i = apt_idx
    while install_block[-1].rstrip().endswith("\\"):
        i += 1
        install_block.append(lines[i])
    joined = " ".join(install_block)
    assert "python3-pip" in joined
    for pkg in ("git", "curl", "ca-certificates", "python3"):
        assert f" {pkg}" in joined, pkg
    # the body picks up the rest (nginx/build-essential/openssl/jq) itself
    body_apt = next(ln for ln in _script_text().splitlines() if ln.startswith("apt-get install -y"))
    assert "nginx" in body_apt and "build-essential" in body_apt


def test_awscli_never_downloaded_from_the_global_endpoint():
    # Global egress (including
    # awscli.amazonaws.com) is unreliable from China — the AWS CLI must come
    # from a China-reachable mirror (here: pip against PipIndexUrl), never
    # the official installer/zip endpoint.
    assert "awscli.amazonaws.com" not in _both_texts()
    assert "awscli.amazonaws.com" not in TEMPLATE_PATH.read_text(encoding="utf-8")


def test_awscli_installed_before_signal_stack_definition_and_first_aws_call():
    # Without it: "aws: command not found" on both the
    # secrets block and signal_stack
    # — the AMI ships no AWS CLI. The pip-based install (and its
    # command -v guard) must land before signal_stack is defined/trapped and
    # before every other `aws ` invocation in the script, since the EXIT trap
    # itself depends on `aws cloudformation signal-resource` working.
    text = _user_data_text()
    lines = text.splitlines()

    install_idx = next(
        i
        for i, line in enumerate(lines)
        if line.strip() == 'python3 -m pip install --break-system-packages --no-cache-dir \\'
    )
    guard_idx = next(
        i
        for i, line in enumerate(lines)
        if line.strip() == 'command -v aws >/dev/null || { echo "aws cli missing" >&2; exit 1; }'
    )
    signal_stack_def_idx = next(
        i for i, line in enumerate(lines) if line.strip() == "signal_stack() {"
    )
    trap_idx = next(i for i, line in enumerate(lines) if line.strip() == "trap on_exit EXIT")
    first_aws_call_idx = next(
        i
        for i, line in enumerate(lines)
        if re.search(r"\baws\s", line.strip()) and i > guard_idx
    )

    assert install_idx < guard_idx
    assert guard_idx < signal_stack_def_idx
    assert guard_idx < trap_idx
    assert guard_idx < first_aws_call_idx

    # the body inherits the CLI but re-guards, and its ERR trap follows its own
    # signal_stack definition
    body = [ln.strip() for ln in _script_text().splitlines()]
    body_guard = body.index('command -v aws >/dev/null || { echo "aws cli missing" >&2; exit 1; }')
    body_def = body.index("signal_stack() {")
    body_trap = body.index("trap 'signal_stack FAILURE || true' ERR")
    assert body_guard < body_def < body_trap


def test_awscli_pip_install_uses_the_china_mirror_not_a_literal_pypi_url():
    assert '--index-url "${PipIndexUrl}" awscli' in _user_data_text()
    assert "awscli" not in _script_text()  # the body never installs the CLI again
    # what the body does install with pip (uv) comes from the same mirror
    assert _script_text().count("pip install") == 1
    assert '--index-url "$LAUNCHPAD_BOOT_PIP_INDEX_URL" uv' in _script_text()


def test_command_v_aws_guard_fails_fast_if_pip_install_did_not_produce_a_binary():
    guard = 'command -v aws >/dev/null || { echo "aws cli missing" >&2; exit 1; }'
    assert guard in _user_data_text()
    assert guard in _script_text()


def test_region_is_exported_before_the_first_aws_cli_call():
    # awscli v1 (what pip installs) does
    # not derive the region from IMDS, so without it the first `aws ssm get-parameter`
    # fails with "You must specify a region". The script must export
    # AWS_DEFAULT_REGION from the pseudo parameter before any `aws ` call —
    # and the body, which may also be run by hand, re-exports it from
    # bootstrap.env before its own first call.
    def first_aws_call(lines: list[str]) -> int:
        return next(
            i
            for i, line in enumerate(lines)
            if re.search(r"\baws\s", line.strip()) and not line.strip().startswith("#")
        )

    stub_lines = _user_data_text().splitlines()
    export_idx = next(
        i
        for i, line in enumerate(stub_lines)
        if line.strip() == 'export AWS_DEFAULT_REGION="${AWS::Region}"'
    )
    assert export_idx < first_aws_call(stub_lines)

    body_lines = _script_text().splitlines()
    body_export_idx = next(
        i
        for i, line in enumerate(body_lines)
        if line.strip() == 'export AWS_DEFAULT_REGION="$LAUNCHPAD_BOOT_REGION"'
    )
    assert body_export_idx < first_aws_call(body_lines)
    # the region export must come from the pseudo parameter, not a literal
    assert not re.search(r'export AWS_DEFAULT_REGION="cn-', _both_texts())


def test_ops_role_may_create_identity_provider_secrets_only_under_the_reserved_prefix():
    # CreateApiKeyCredentialProvider -> AccessDenied
    # secretsmanager:CreateSecret. The grant must stay scoped to AgentCore
    # Identity's reserved secret prefix, never to secret:* .
    template = _load()
    statements = _role_statements(template)
    sm = [s for s in statements if s.get("Sid") == "IdentityCredentialProviderSecrets"]
    assert len(sm) == 1
    assert "secretsmanager:CreateSecret" in sm[0]["Action"]
    assert "secretsmanager:GetSecretValue" not in sm[0]["Action"]
    resources = sm[0]["Resource"]
    assert all("secret:bedrock-agentcore-identity!*" in str(r) for r in resources)
    for s in statements:
        if s.get("Sid") != "IdentityCredentialProviderSecrets":
            assert "secretsmanager" not in str(s.get("Action"))


def test_ops_role_holds_no_api_gateway_permission():
    """Nothing the host runs reads or manages API Gateway: the platform ships no REST API,
    so the ops role carries no `apigateway:*` action and names no API Gateway resource."""
    template = _load()
    statements = _role_statements(template)
    assert statements
    for s in statements:
        assert "apigateway" not in str(s.get("Action")).lower(), s.get("Sid")
        assert ":apigateway:" not in str(s.get("Resource")), s.get("Sid")
        assert "execute-api" not in str(s.get("Action")), s.get("Sid")


def test_ops_role_may_enable_transaction_search_including_application_signals_discovery():
    # UpdateTraceSegmentDestination -> AccessDenied
    # application-signals:StartDiscovery (plus the Application Signals SLR).
    template = _load()
    statements = _role_statements(template)
    obs = next(s for s in statements if s.get("Sid") == "ObservabilityForBootstrap")
    for action in (
        "xray:UpdateTraceSegmentDestination",
        "xray:UpdateIndexingRule",
        "application-signals:StartDiscovery",
    ):
        assert action in obs["Action"]
    slr = next(s for s in statements if s.get("Sid") == "ApplicationSignalsServiceLinkedRole")
    assert slr["Action"] == "iam:CreateServiceLinkedRole"
    assert all(
        "aws-service-role/application-signals.cloudwatch.amazonaws.com/" in str(r)
        for r in slr["Resource"]
    )
    ct = next(s for s in statements if s.get("Sid") == "ApplicationSignalsCloudTrailChannel")
    assert "cloudtrail:CreateServiceLinkedChannel" in ct["Action"]
    assert all("channel/aws-service-channel/" in str(r) for r in ct["Resource"])
    for s in statements:
        if s.get("Sid") != "ApplicationSignalsCloudTrailChannel":
            assert "cloudtrail" not in str(s.get("Action"))


def test_console_port_is_a_high_port_and_80_443_are_rejected():
    # China-partition public IPs do not accept inbound 80/443
    # without an ICP filing; the console must live on a high port.
    template = _load()
    port = template["Parameters"]["ConsolePort"]
    assert port["Default"] == 8443
    assert port["MinValue"] >= 1024
    rule = template["Rules"]["ConsolePortIsNotAnIcpGatedPort"]["Assertions"][0]
    assert "80" in str(rule["Assert"]) and "443" in str(rule["Assert"])
    assert "printf 'LAUNCHPAD_BOOT_CONSOLE_PORT=%q\\n' \"${ConsolePort}\"" in _user_data_text()
    text = _script_text()
    # The port reaches nginx through the shared renderer's second argument
    assert 'render_nginx_site "$LAUNCHPAD_BOOT_TLS" "$LAUNCHPAD_BOOT_CONSOLE_PORT"' in text
    site = (SCRIPT_PATH.parent / "nginx-site.sh").read_text(encoding="utf-8")
    assert 'listen_block="listen ${port} ssl default_server so_keepalive=' in site
    assert 'listen_block="listen ${port} default_server so_keepalive=' in site
    assert "listen 443" not in site + text and "listen 80" not in site + text
    url = template["Outputs"]["ConsoleUrl"]["Value"]
    assert ":${ConsolePort}" in str(url)


def test_the_checkout_is_sparse_and_every_git_command_runs_as_ubuntu():
    # The bundle carries the whole repository; the host materialises what it reads:
    # launchpad/ without its docs and e2e tests, and the root's VERSION.
    text = _user_data_text()
    lines = [ln.strip() for ln in text.splitlines()]
    assert ("repo_git sparse-checkout set --no-cone '/VERSION' '/launchpad/*' "
            "'!/launchpad/docs' '!/launchpad/tests'") in lines
    assert lines.index("repo_git init -q -b main") < lines.index(FETCH)
    assert 'as_ubuntu() { runuser -u ubuntu -- "$@"; }' in lines
    assert 'repo_git() { as_ubuntu git -C "$REPO" "$@"; }' in lines
    # every git command (not the log messages naming it) goes through repo_git, i.e. as_ubuntu
    git_cmds = [
        ln for ln in lines
        if re.search(r"\b(git|repo_git) (init|remote|clone|-C|-c|fetch|checkout|sparse|rev-parse)",
                     ln)
        and 'echo "' not in ln and not ln.startswith("repo_git()")
    ]
    as_ubuntu = ("repo_git ", '[ "$(repo_git ')
    assert git_cmds and all(ln.startswith(as_ubuntu) for ln in git_cmds), git_cmds
    # nothing here waits on a slow link: no retry loop, no time budget
    assert "for attempt" not in text and "timeout" not in text and "sleep" not in text


def test_first_checkout_pins_the_host_to_the_commit():
    # A detached checkout of the commit named: the host is pinned, and every later move is
    # `host-update.sh --ref`. The stub checks where it ended up before it goes on.
    stub = _user_data_text()
    lines = [ln.strip() for ln in stub.splitlines()]
    checkout = lines.index('repo_git -c advice.detachedHead=false checkout -q --detach "$COMMIT"')
    pinned = lines[checkout + 1]
    assert pinned.startswith('[ "$(repo_git rev-parse HEAD)" = "$COMMIT" ] ||')
    assert "exit 1" in pinned
    assert "--branch" not in stub


def test_the_first_boot_has_the_signal_window_to_itself():
    # The code is a copy inside the region (seconds), so the whole PT60M is the
    # bootstrap's; the stub's one remaining wait is the instance metadata service.
    template = _load()
    signal = template["Resources"]["Instance"]["CreationPolicy"]["ResourceSignal"]
    assert signal["Timeout"] == "PT60M"


def test_sparse_set_is_launchpad_only_and_excludes_its_docs_and_tests():
    # The repository is launchpad-coa-cn: the host materialises ONLY launchpad/, and of it
    # not docs/ and not tests/ (Playwright e2e, never run on the host) —
    # plus ONE file of the repository root, VERSION: the backend reads the
    # product version from it and does not start without it. Nothing else of the root, nothing
    # of coa/. backend, frontend, infra, scripts, samples, config and launchpad's root
    # files stay.
    stub = _user_data_text()
    [sparse] = [ln.strip() for ln in stub.splitlines() if "sparse-checkout" in ln]
    assert sparse.startswith("repo_git sparse-checkout set --no-cone ")
    patterns = re.findall(r"'([^']+)'", sparse)
    assert patterns == ["/VERSION", "/launchpad/*", "!/launchpad/docs", "!/launchpad/tests"]
    # ...which is where the backend looks for it: next to launchpad/, in the checkout
    version_py = (TEMPLATE_PATH.parents[2] / "backend" / "app" / "core" / "version.py").read_text()
    assert 'VERSION_FILE = REPO_ROOT.parent / "VERSION"' in version_py
    assert (TEMPLATE_PATH.parents[3] / "VERSION").is_file()
    # the excluded trees exist in this repository, so the patterns are not stale names
    launchpad_root = TEMPLATE_PATH.parents[2]
    for tree in ("docs", "tests"):
        assert (launchpad_root / tree).is_dir(), tree
    assert launchpad_root.name == "launchpad", "the patterns name this directory"
    # the included trees are the ones the body/host actually uses
    body = _script_text()
    for needed in ("/home/ubuntu/launchpad/backend", "/home/ubuntu/launchpad/frontend/dist",
                   "cd infra", "make bootstrap"):
        assert needed in body, needed


def test_the_launchpad_root_keeps_its_path_through_a_symlink():
    # /home/ubuntu/launchpad is written into the systemd unit, the nginx site, the env
    # file and the operator scripts. It stays the Launchpad root: a symlink to the
    # launchpad/ subdirectory of the checkout, made as ubuntu after the checkout succeeded
    # and before the body is looked up THROUGH it.
    stub = _user_data_text()
    lines = [ln.strip() for ln in stub.splitlines()]
    link = 'as_ubuntu ln -sfn "$REPO/launchpad" /home/ubuntu/launchpad'
    assert lines.index('rm -rf "$WORK"') < lines.index(link)
    assert lines.index(link) < lines.index(f"BODY={BODY_ON_HOST}")
    body = _script_text()
    assert REPO_ON_HOST not in body.replace("safe.directory " + REPO_ON_HOST, "").replace(
        "grep -qxF " + REPO_ON_HOST, "").replace(
        "into " + REPO_ON_HOST, ""), "the body knows the repository path only for safe.directory"
    # root reads the checkout's commit too (install_policy_host.sh, verify_deployment_host.py)
    # and git only trusts a repository by its TOP LEVEL, which the symlink's target is not
    assert f"git config --system --add safe.directory {REPO_ON_HOST}" in body


def test_creation_policy_allows_a_cold_environment():
    # a cold EnvName deployment (base + OpenSearch memory stack from
    # scratch) needs ~40 min; PT30M only fits the pre-provisioned path.
    template = _load()
    signal = template["Resources"]["Instance"]["CreationPolicy"]["ResourceSignal"]
    assert signal["Timeout"] == "PT60M"
# ── EnvName suffix for parallel environments ─────────────────────────────


def _resolve(value, env_name: str, region: str = "cn-northwest-1") -> str:
    """Evaluate the `!Sub [tmpl, {Var: !If [HasEnvName, !Sub "-${EnvName}", ""]}]`
    shape this template uses for every suffixed name, for one EnvName — a tiny
    two-branch evaluator, not a CloudFormation emulator."""
    if isinstance(value, str):
        return value.replace("${AWS::Region}", region)
    template, variables = value["Fn::Sub"]
    out = template.replace("${AWS::Region}", region)
    for key, expr in variables.items():
        cond, when_true, when_false = expr["Fn::If"]
        assert cond == "HasEnvName"
        chosen = when_true if env_name else when_false
        if isinstance(chosen, dict):  # !Sub "-${EnvName}" / " (${EnvName})"
            chosen = chosen["Fn::Sub"].replace("${EnvName}", env_name)
        out = out.replace(f"${{{key}}}", chosen)
    return out


def test_env_name_parameter_has_no_default_and_shares_the_three_layer_pattern():
    from stacks.naming import ENV_NAME_PATTERN

    template = _load()
    param = template["Parameters"]["EnvName"]
    # no default: the stack is created with an explicit name, and the empty one (an
    # environment whose stacks carry no suffix) is refused by a rule — the pattern literal
    # stays shared
    assert "Default" not in param
    assert [a["Assert"] for a in template["Rules"]["EnvNameIsNamedAndNotFrozen"]["Assertions"]] == [
        {"Fn::Not": [{"Fn::Equals": [{"Ref": "EnvName"}, ""]}]}
    ]
    assert "RuleCondition" not in template["Rules"]["EnvNameIsNamedAndNotFrozen"]
    assert param["AllowedPattern"] == ENV_NAME_PATTERN == "^[a-z][a-z0-9]{0,2}$"
    pattern = re.compile(param["AllowedPattern"])
    for ok in ("t1", "abc", "x99"):
        assert pattern.fullmatch(ok), ok
    # the first character is a letter: a name of digits only ends the way a region does,
    # and `*-1` would match every unsuffixed name of `…-cn-northwest-1`
    for bad in ("", "T1", "t-1", "t_1", "abcd", "t1 ", "prod", "1", "999", "1a"):
        assert not pattern.fullmatch(bad), bad
    assert template["Conditions"]["HasEnvName"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "EnvName"}, ""]}]
    }


def test_ops_role_name_is_suffixed_at_the_end_only_when_env_name_is_set():
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    role_name = role["Properties"]["RoleName"]
    # default: the unsuffixed name
    assert _resolve(role_name, "") == "launchpad-cn-ops-cn-northwest-1"
    assert _resolve(role_name, "t1") == "launchpad-cn-ops-cn-northwest-1-t1"
    assert len(_resolve(role_name, "zzz")) <= 64  # IAM role-name limit


def test_every_fixed_name_tag_is_suffixed_the_same_way():
    template = _load()
    tagged = {
        "Instance": "launchpad-cn-ops",
        "PolicyInterceptorSecurityGroup": "launchpad-cn-policy-interceptor",
    }
    for logical_id, base in tagged.items():
        tags = template["Resources"][logical_id]["Properties"]["Tags"]
        [name_tag] = [t for t in tags if t["Key"] == "Name"]
        assert _resolve(name_tag["Value"], "") == base, logical_id
        assert _resolve(name_tag["Value"], "t1") == f"{base}-t1", logical_id
    sg = template["Resources"]["ConsoleSecurityGroup"]
    desc = sg["Properties"]["GroupDescription"]
    assert _resolve(desc, "") == "Launchpad console - inbound ConsolePort from AllowedCidr only."
    assert "(t1)" in _resolve(desc, "t1")


def test_ops_role_wildcards_still_match_the_suffixed_resource_names():
    """The ops role scopes IAM/ECR/CodeBuild/SQS to launchpad-* names. Every name the
    back end and the CDK app produce for env_name=t1 (infra/tests/test_naming.py) that the
    host itself touches must still fall under them — otherwise `make bootstrap` on a
    suffixed host would be AccessDenied. The IAM WRITES are the roles the host makes, for
    its own environment (`${EnvName}` is rendered as t1 here); a role only the CDK stack
    makes (the memory extractor's) is read, never written."""
    import fnmatch

    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    statements = {s["Sid"]: s for s in _role_statements(template)}

    def patterns(sid: str) -> list[str]:
        res = statements[sid]["Resource"]
        res = res if isinstance(res, list) else [res]
        out = []
        for r in res:
            text = r["Fn::Sub"] if isinstance(r, dict) else r
            # the resource segment of the ARN, for environment t1
            out.append(text.rsplit(":", 1)[-1].replace("${EnvName}", "t1"))
        return out

    def matches(sid: str, resource: str) -> bool:
        return any(fnmatch.fnmatchcase(resource, p) for p in patterns(sid))

    made_here = (
        "role/launchpad-agent-execution-role-cn-northwest-1-t1",
        "role/launchpad-gateway-role-cn-northwest-1-t1",
        "role/launchpad-codebuild-role-cn-north-1-t1",
        "role/launchpad-agent-my-agent-0123abcd-t1",
        "role/launchpad-policy-interceptor-t1",
        "role/launchpad-evalfn-0123456789ab-role",
    )
    for sid in HOST_MADE_ROLE_SIDS:
        for resource in made_here:
            assert matches(sid, resource), (sid, resource)
        for resource in ("role/launchpad-memory-extractor-cn-northwest-1-t1",
                         "role/launchpad-memory-admin-cn-northwest-1-t1",
                         "role/launchpad-cn-ops-cn-northwest-1-t1",
                         # another environment's, and names without a suffix
                         "role/launchpad-agent-my-agent-0123abcd-t2",
                         "role/launchpad-agent-my-agent-0123abcd",
                         "role/launchpad-gateway-role-cn-northwest-1"):
            assert not matches(sid, resource), (sid, resource)
    for resource in (*made_here, "role/launchpad-memory-extractor-cn-northwest-1-t1"):
        assert matches("IamReadLaunchpadRoles", resource)
    assert matches("EcrForLaunchpadRepos", "repository/launchpad-agents-t1")
    assert matches("CodeBuildForLaunchpadProjects", "project/launchpad-agent-builder-t1")
    assert matches("MemoryQueueSend", "launchpad-memory-extract-cn-northwest-1-t1")
    # ...and nothing outside the launchpad-* namespace is admitted by the suffix
    assert not matches("IamReadLaunchpadRoles", "role/someone-else-t1")
    assert not matches("EcrForLaunchpadRepos", "repository/other-t1")


def test_user_data_writes_env_name_into_the_env_file_and_the_cdk_context():
    assert "printf 'LAUNCHPAD_BOOT_ENV_NAME=%q\\n' \"${EnvName}\"" in _user_data_text()
    assert "printf 'LAUNCHPAD_ENV_NAME=%s\\n' \"$LAUNCHPAD_BOOT_ENV_NAME\"" in _script_text()
    # the only `${AWS::StackName}` uses are the cfn-signal (stub), handing the
    # body the stack name for ITS cfn-signal, and the role's permission to send that
    # signal to this very stack; nothing derives a resource name from the EC2 stack's
    # own name
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    stack_name_lines = [ln for ln in text.splitlines() if "${AWS::StackName}" in ln]
    assert stack_name_lines and all(
        "signal-resource" in ln or "LAUNCHPAD_BOOT_STACK_NAME=" in ln
        or ln.strip().endswith(':stack/${AWS::StackName}/*"') for ln in stack_name_lines
    )
    assert "LAUNCHPAD_BOOT_STACK_NAME" in next(
        ln for ln in _script_text().splitlines() if "signal-resource" in ln
    )


def test_outputs_echo_env_name_and_ops_role_name():
    template = _load()
    assert template["Outputs"]["EnvName"]["Value"] == {"Ref": "EnvName"}
    assert template["Outputs"]["OpsRoleName"]["Value"] == {"Ref": "InstanceRole"}


def _ops_role_statements() -> list[dict]:
    return _role_statements(_load())


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def test_ops_role_cannot_change_the_shared_cdk_bootstrap_stack():
    # CDKToolkit — its roles, its image repository, its version marker — is shared by
    # everything that deploys with CDK in the account. A cold `cdk bootstrap` from a host
    # would need CreateRole / PutRolePolicy on role/cdk-*, the repository lifecycle
    # actions on repository/cdk-* and Put/DeleteParameter on /cdk-bootstrap/*,
    # and the same grants would let any host rewrite all three. The host does not
    # bootstrap, so none of them is granted: what is left for cdk-* is assuming the
    # bootstrap roles (`cdk deploy`) and reading the version.
    statements = _ops_role_statements()
    sids = {s.get("Sid") for s in statements}
    assert "EcrForCdkBootstrapRepo" not in sids and "SsmForCdkBootstrapVersion" not in sids

    def touching(fragment: str) -> list[dict]:
        return [s for s in statements
                if any(fragment in str(r) for r in _as_list(s.get("Resource")))]

    # roles: sts:AssumeRole only — no iam:* action names a cdk-* role
    cdk_roles = touching(":role/cdk-")
    assert [s["Sid"] for s in cdk_roles] == ["CdkAssumeBootstrapRoles"]
    assert _as_list(cdk_roles[0]["Action"]) == ["sts:AssumeRole"]
    for s in statements:
        if any(a.startswith("iam:") for a in _as_list(s.get("Action"))):
            assert "cdk-" not in str(s["Resource"]), s["Sid"]
            assert s.get("Resource") != "*", s["Sid"]
    # image repository: nothing at all on repository/cdk-*; ecr:* stays confined to the
    # launchpad-* repositories and the only ecr grant on "*" is GetAuthorizationToken
    assert touching(":repository/cdk-") == []
    for s in statements:
        actions = _as_list(s.get("Action"))
        if "ecr:*" in actions:
            assert s["Sid"] == "EcrForLaunchpadRepos"
            assert all(":repository/launchpad-*" in str(r) for r in _as_list(s["Resource"]))
        if any(a.startswith("ecr:") for a in actions) and s.get("Resource") == "*":
            assert actions == ["ecr:GetAuthorizationToken"], s
    # version marker: read only
    [marker] = touching(":parameter/cdk-bootstrap/")
    assert marker["Sid"] == "SsmReadCdkBootstrapVersion"
    assert sorted(marker["Action"]) == ["ssm:GetParameter", "ssm:GetParameters"]


def test_ops_role_may_read_the_cdk_bootstrap_version_parameter_only():
    # the read infra/ec2/cdk-cli.sh makes at first boot and before `host-update.sh
    # --with-cdk` deploys — scoped to the /cdk-bootstrap/ hierarchy, never a write
    statements = _ops_role_statements()
    [ssm] = [s for s in statements if s.get("Sid") == "SsmReadCdkBootstrapVersion"]
    assert sorted(ssm["Action"]) == ["ssm:GetParameter", "ssm:GetParameters"]
    resources = _as_list(ssm["Resource"])
    assert resources and all(":parameter/cdk-bootstrap/*" in str(r) for r in resources)
    assert all("${AWS::Partition}" in str(r) for r in resources)
    # no other statement may write SSM, and no ssm grant is ever on "*" — except
    # `SsmWriteLaunchpadSecretParameters` (Put / Delete / Tag on this environment's
    # `launchpad-*-<EnvName>-api-key` family only, pinned by its own test below)
    for s in statements:
        actions = _as_list(s.get("Action"))
        ssm_actions = [a for a in actions if a.startswith("ssm:")]
        if not ssm_actions:
            continue
        assert s.get("Resource") != "*", s
        if s["Sid"] == "SsmWriteLaunchpadSecretParameters":
            assert all(":parameter/launchpad-*-${EnvName}-api-key" in str(r)
                       for r in _as_list(s["Resource"])), s
            continue
        if s["Sid"] == "SsmReadsNoOtherParameter":
            # the denial of every parameter the statements here do not name (the SSM
            # agent's managed policy grants them all) — tests/test_host_role_escalation.py
            assert s["Effect"] == "Deny" and "Resource" not in s
            continue
        if s["Sid"] != "SsmReadCdkBootstrapVersion":
            assert ssm_actions == ["ssm:GetParameter"], s
            assert s["Sid"] == "ReadLaunchpadSecretParameters"


def test_user_data_writes_the_public_base_url_from_imdsv2_and_tls_mode():
    # Without LAUNCHPAD_PUBLIC_BASE_URL the as-user (3LO) OAuth return URL
    # is http://localhost:5173/auth/return and run_mode=prod warns about it.
    # It must be <scheme>://<public-ipv4>:<ConsolePort>,
    # public IP via IMDSv2 (token header), scheme from TlsMode's UseTls condition.
    text = _script_text()
    lines = text.splitlines()

    def idx(needle: str) -> int:
        matches = [i for i, ln in enumerate(lines) if needle in ln]
        assert len(matches) == 1, (needle, matches)
        return matches[0]

    printf_idx = idx(
        "printf 'LAUNCHPAD_PUBLIC_BASE_URL=%s://%s:%s\\n' "
        '"$CONSOLE_SCHEME" "$PUBLIC_IP" "$LAUNCHPAD_BOOT_CONSOLE_PORT"'
    )
    # inside the single env-file heredoc block
    first_env_line = idx("printf 'LAUNCHPAD_RUN_MODE=prod\\n'")
    assert first_env_line < printf_idx < idx("} > /etc/launchpad/env")
    # public IPv4 from IMDSv2, with the session token header, before the block
    public_ip_idx = idx('PUBLIC_IP="$(curl --fail --silent --show-error --retry 10 \\')
    assert public_ip_idx < printf_idx
    ip_block = "\n".join(lines[public_ip_idx : public_ip_idx + 6])
    assert ip_block.count('X-aws-ec2-metadata-token: ${IMDS_TOKEN}') == 2
    assert "latest/meta-data/public-ipv4" in ip_block
    # no public IPv4 (IMDS 404) must not abort boot under set -e: private IPv4 fallback
    assert "|| curl --fail" in ip_block and "latest/meta-data/local-ipv4" in ip_block
    assert idx("IMDS_TOKEN=\"$(curl") < public_ip_idx
    # scheme follows TlsMode via the existing UseTls -> UseTlsCookieFlag substitution
    https_idx = idx("CONSOLE_SCHEME=https")
    assert https_idx < printf_idx
    assert lines[https_idx - 1].strip() == 'if [ "$LAUNCHPAD_BOOT_TLS" = "true" ]; then'
    assert lines[https_idx + 1].strip() == "else"
    assert lines[https_idx + 2].strip() == "CONSOLE_SCHEME=http"
    template = _load()
    assert template["Conditions"]["UseTls"] == {"Fn::Equals": [{"Ref": "TlsMode"}, "selfsigned"]}
    # a stack created without naming TlsMode serves TLS, never plain HTTP
    assert template["Parameters"]["TlsMode"]["Default"] == "selfsigned"
    # never a literal origin
    assert "LAUNCHPAD_PUBLIC_BASE_URL=http" not in text


def test_ops_role_may_list_role_policies_for_agent_role_teardown():
    # Agent delete lists the per-agent role's policies before deleting it.
    template = _load()
    statements = _role_statements(template)
    iam_stmt = next(s for s in statements if s.get("Sid") == "IamReadLaunchpadRoles")
    assert "iam:ListRolePolicies" in iam_stmt["Action"]
    assert "iam:ListAttachedRolePolicies" in iam_stmt["Action"]
    assert all("role/launchpad-" in str(r) for r in iam_stmt["Resource"])


#: the statements that write the roles the host makes: create, inline policies, tag / delete,
#: pass. One list of names in all four (tests/test_host_role_escalation.py).
HOST_MADE_ROLE_SIDS = ("IamCreateBoundedRoles", "IamWriteBoundedRolePolicies",
                       "IamTagHostMadeRoles", "IamPassHostMadeRoles")


def _adopt_statements() -> tuple[list[dict], dict, dict]:
    statements = _ops_role_statements()
    others = [s for s in statements if s.get("Sid", "").startswith("Iam")
              and s["Effect"] == "Allow" and not s["Sid"].startswith("IamAdopt")]
    agent = next(s for s in statements if s.get("Sid") == "IamAdoptAgentRoles")
    workspace = next(s for s in statements if s.get("Sid") == "IamAdoptWorkspaceRoles")
    return others, agent, workspace


def _patterns(statement: dict) -> list[str]:
    resources = _as_list(statement["Resource"])
    assert all(isinstance(r, dict) and r["Fn::Sub"].startswith(
        "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/launchpad-") for r in resources)
    return [r["Fn::Sub"].rsplit(":", 1)[-1] for r in resources]


def test_ops_role_may_refresh_the_trust_policy_of_the_roles_it_adopts_only():
    """A resumed deploy adopts the agent's existing execution
    role and refreshes its trust policy only when it differs; the ops role must be
    allowed that write — on the per-agent `launchpad-agent-*` roles (`IamAdoptAgentRoles`)
    and the three roles the workspace bootstrap makes and re-adopts with the same refresh
    (`IamAdoptWorkspaceRoles`: the regional execution role,
    the gateway and CodeBuild roles), and nowhere else (no other Allow statement of the
    role carries it; the ops / memory-admin / CDK roles stay out of reach). The names are
    this environment's: `${EnvName}` closes every pattern."""
    import fnmatch

    others, agent, workspace = _adopt_statements()
    assert others and all(
        "iam:UpdateAssumeRolePolicy" not in _as_list(s["Action"]) for s in others)
    for statement in (agent, workspace):
        assert _as_list(statement["Action"]) == ["iam:UpdateAssumeRolePolicy"]
        assert statement["Effect"] == "Allow"
    assert _patterns(agent) == ["role/launchpad-agent-*-${EnvName}"]
    patterns = _patterns(workspace)
    assert patterns == [
        "role/launchpad-agent-execution-role-*-${EnvName}",
        "role/launchpad-gateway-role-*-${EnvName}",
        "role/launchpad-codebuild-role-*-${EnvName}",
    ]
    agent_glob = _patterns(agent)[0].replace("${EnvName}", "t1")
    patterns = [p.replace("${EnvName}", "t1") for p in patterns]

    def matches(resource: str) -> bool:
        return any(fnmatch.fnmatchcase(resource, p) for p in patterns)

    assert fnmatch.fnmatchcase("role/launchpad-agent-my-agent-0123abcd-t1", agent_glob)
    assert matches("role/launchpad-agent-execution-role-cn-north-1-t1")  # named explicitly
    # the workspace bootstrap's gateway / CodeBuild roles — this environment's;
    # names without a suffix are not this environment's, and another suffix is
    # another environment's
    for region in ("cn-northwest-1", "cn-north-1"):
        assert matches(f"role/launchpad-gateway-role-{region}-t1")
        assert matches(f"role/launchpad-codebuild-role-{region}-t1")
        for foreign in (f"role/launchpad-gateway-role-{region}",
                        f"role/launchpad-codebuild-role-{region}",
                        f"role/launchpad-gateway-role-{region}-t2",
                        f"role/launchpad-agent-execution-role-{region}"):
            assert not matches(foreign), foreign
    assert not fnmatch.fnmatchcase("role/launchpad-agent-my-agent-0123abcd", agent_glob)
    assert not fnmatch.fnmatchcase("role/launchpad-agent-my-agent-0123abcd-t2", agent_glob)
    for other in ("role/launchpad-cn-ops-cn-northwest-1",
                  "role/launchpad-cn-ops-cn-northwest-1-t1",
                  "role/launchpad-memory-admin-cn-northwest-1",
                  "role/launchpad-memory-admin-cn-northwest-1-t1",
                  "role/launchpad-workspace-role",  # the spoke role of a cross-account ws
                  "role/cdk-hnb659fds-cfn-exec-role-111122223333-cn-northwest-1"):
        assert not matches(other) and not fnmatch.fnmatchcase(other, agent_glob)
    # every other UpdateAssumeRolePolicy grant in the role is one of these two
    granting = [s["Sid"] for s in _ops_role_statements() if s["Effect"] == "Allow"
                and "iam:UpdateAssumeRolePolicy" in _as_list(s.get("Action"))]
    assert granting == ["IamAdoptAgentRoles", "IamAdoptWorkspaceRoles"]


def test_the_trust_refresh_statements_carry_the_resource_tag_conditions():
    """the name patterns also match the hub's CDK-made twins
    (`launchpad-gateway-role-<region>`, `launchpad-agent-execution-role-<region>` — tagged
    `launchpad:managed` only, infra/stacks/base_stack.py); `workspace_iam.ensure_role` refuses an
    untagged role in code, and the statements make IAM enforce the same tag: the per-agent
    statement requires `launchpad:agent-id` (what `agent_iam.ensure_role` tags in its CreateRole
    call), the workspace one `launchpad:workspace` (what `workspace_iam.ensure_role` tags in its
    CreateRole call — before any trust write). `StringLike "*"` = the key must exist, any value.
    The allowed / denied evaluation (tagged bootstrap roles allowed, CDK twins and bare roles
    denied) is `backend/tests/consistency/test_workspace_permissions.py`."""
    _broad, agent, workspace = _adopt_statements()
    # ... and, since the host can put either tag on a role of these names itself, the
    # boundary as well: a role without it is not re-trusted
    bounded = {"iam:PermissionsBoundary": {
        "Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:policy/"
                   "launchpad-role-boundary-${EnvName}"}}
    assert agent["Condition"] == {
        "StringLike": {"iam:ResourceTag/launchpad:agent-id": "*"}, "StringEquals": bounded}
    assert workspace["Condition"] == {
        "StringLike": {"iam:ResourceTag/launchpad:workspace": "*"}, "StringEquals": bounded}
    # the tag Condition narrows the trust WRITE only — the adopt path's reads, tag and
    # inline-policy writes and the create are the statements of their own, without it
    by_sid = {s["Sid"]: s for s in _ops_role_statements() if "Sid" in s}
    for sid, actions in (
        ("IamReadLaunchpadRoles", ("iam:GetRole", "iam:ListRoleTags")),
        ("IamTagHostMadeRoles", ("iam:TagRole",)),
        ("IamWriteBoundedRolePolicies", ("iam:PutRolePolicy",)),
        ("IamCreateBoundedRoles", ("iam:CreateRole",)),
    ):
        assert "iam:ResourceTag" not in json.dumps(by_sid[sid].get("Condition", {})), sid
        for action in actions:
            assert action in _as_list(by_sid[sid]["Action"]), (sid, action)


def test_ops_role_may_list_role_tags_for_role_adoption():
    # workspace_iam.ensure_role verifies the launchpad:workspace tag of a
    # role it adopts; the listing fallback must not be denied on the hub.
    template = _load()
    statements = _role_statements(template)
    by_sid = {s["Sid"]: s for s in statements if "Sid" in s}
    assert "iam:ListRoleTags" in by_sid["IamReadLaunchpadRoles"]["Action"]
    assert "iam:TagRole" in by_sid["IamTagHostMadeRoles"]["Action"]


def test_pip_extra_index_url_is_optional_and_reaches_the_host_env(monkeypatch):
    """an optional secondary PyPI index (NJU is the uv-complete
    fallback) — empty by default, written to /etc/launchpad/env as PIP_EXTRA_INDEX_URL
    + UV_INDEX + LAUNCHPAD_PIP_EXTRA_INDEX_URL only when set; the primary stays tuna."""
    template = _load()
    param = template["Parameters"]["PipExtraIndexUrl"]
    assert param["Default"] == ""
    assert template["Parameters"]["PipIndexUrl"]["Default"] == "https://pypi.tuna.tsinghua.edu.cn/simple"
    stub = _user_data_text()
    assert "printf 'LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL=%q\\n' \"${PipExtraIndexUrl}\"" in stub
    text = _script_text()
    extra = "$LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL"
    assert f'if [ -n "{extra}" ]; then' in text
    assert f"printf 'PIP_EXTRA_INDEX_URL=%s\\n' \"{extra}\"" in text
    assert f"printf 'UV_INDEX=%s\\n' \"{extra}\"" in text
    assert f"printf 'LAUNCHPAD_PIP_EXTRA_INDEX_URL=%s\\n' \"{extra}\"" in text
    # an empty extra index must still be *declared* (`?`, not `:?`) so the body boots
    assert ': "${LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL?}"' in text
    assert ': "${LAUNCHPAD_BOOT_ENV_NAME?}"' in text


def test_codebuild_pip_mirror_parameters_reach_the_backend_env_and_the_cdk_context():
    """the BUILD mirror is a separate parameter pair from the host mirror
    (`PipIndexUrl` stays tuna for the host's own uv/pip): `CodeBuildPipIndexUrl` (NJU,
    uv-complete) + `CodeBuildPipFallbackIndexUrl` (Tencent) are written to
    /etc/launchpad/env as the backend settings (the spoke CodeBuild projects read them) AND
    ride LAUNCHPAD_CDK_CONTEXT so the hub project the host deploys with `cdk deploy` gets
    the same mirrors (scripts/bootstrap.py and
    scripts/host-update.sh both split the variable on commas)."""
    template = _load()
    params = template["Parameters"]
    assert params["CodeBuildPipIndexUrl"]["Default"] == "https://mirror.nju.edu.cn/pypi/web/simple"
    assert params["CodeBuildPipFallbackIndexUrl"]["Default"] == (
        "https://mirrors.cloud.tencent.com/pypi/simple"
    )
    assert params["PipIndexUrl"]["Default"] == "https://pypi.tuna.tsinghua.edu.cn/simple"
    stub = _user_data_text()
    assert ("printf 'LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL=%q\\n' "
            "\"${CodeBuildPipIndexUrl}\"") in stub
    assert ("printf 'LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL=%q\\n' "
            "\"${CodeBuildPipFallbackIndexUrl}\"") in stub
    text = _script_text()
    assert ("printf 'LAUNCHPAD_CODEBUILD_PIP_INDEX_URL=%s\\n' "
            "\"$LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL\"") in text
    assert ("printf 'LAUNCHPAD_CODEBUILD_PIP_FALLBACK_INDEX_URL=%s\\n' "
            "\"$LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL\"") in text
    # the host's own installs keep the host mirror
    assert "printf 'PIP_INDEX_URL=%s\\n' \"$LAUNCHPAD_BOOT_PIP_INDEX_URL\"" in text
    assert '--index-url "${PipIndexUrl}" awscli' in stub
    ctx_line = next(line for line in text.splitlines() if "LAUNCHPAD_CDK_CONTEXT=" in line)
    assert "codebuild_pip_index_url=%s" in ctx_line
    assert "codebuild_pip_fallback_index_url=%s" in ctx_line
    assert "$LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL" in ctx_line
    assert "$LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL" in ctx_line


def test_user_data_runs_everything_that_writes_under_the_checkout_as_ubuntu():
    # the backend unit runs as `ubuntu` and rewrites data/ and config/ on every
    # repair/redeploy, so whatever the first boot writes there must be ubuntu-owned —
    # `uv sync`, `npm install`, `make bootstrap` and `npm run build` all
    # run inside the `runuser -u ubuntu -m` block, never as root (host-update.sh keeps the
    # same rule for every later update through `as_owner_env`).
    text = _script_text()
    start = text.index("runuser -u ubuntu -m -- bash -c '")
    end = text.index("\n)", start)
    block = text[start:end]
    for cmd in ("uv sync", "npm install", "make bootstrap", "npm run build"):
        assert cmd in block, cmd
    assert "cdk " not in block and "sts get-caller-identity" not in block
    # the build is stamped (as ubuntu, inside the same block) with the commit it
    # was built from, in exactly the form scripts/host-update.sh writes and reads
    # (`git rev-parse HEAD` = sha + newline; read back with `tr -d '[:space:]'`), so the
    # first host-update keeps dist/ instead of rebuilding for "no .launchpad-build stamp"
    stamp = (
        "git -C /home/ubuntu/launchpad rev-parse HEAD > "
        "/home/ubuntu/launchpad/frontend/dist/.launchpad-build"
    )
    assert stamp in block
    assert block.index("npm run build") < block.index(stamp)
    host_update = (Path(__file__).resolve().parents[2] / "scripts" / "host-update.sh").read_text(
        encoding="utf-8"
    )
    assert 'STAMP="frontend/dist/.launchpad-build"' in host_update
    assert "tr -d '[:space:]' <\"$STAMP\"" in host_update
    # ...and no root-run command after that block writes under the checkout (comments and
    # the unit's ExecStart line, which systemd runs as User=ubuntu, are not commands here)
    after = text[end:text.index("systemctl enable --now launchpad-backend")]
    commands = [
        line.strip() for line in after.splitlines()
        if line.strip() and not line.strip().startswith("#") and "ExecStart=" not in line
    ]
    writers = ("make bootstrap", "npm ", "uv sync", "uv run", "cdk ", "chown -R")
    assert [c for c in commands if c.startswith(writers)] == []


# ── UserData stub + infra/ec2/bootstrap-host.sh body ─────────────


def test_user_data_fits_the_ec2_limit_with_worst_case_parameter_values():
    # `aws cloudformation deploy` -> "User data is limited to
    # 16384 bytes", and the whole bootstrap written inline is larger than that. EC2 measures the
    # RAW (pre-base64) bytes, after CloudFormation's Fn::Sub. Render the stub with
    # every token at its longest legal value and keep a 512 B margin; and keep the
    # stub a stub — under half the limit — so the body cannot creep back in.
    rendered = _render_user_data(worst_case=True).encode("utf-8")
    assert len(rendered) < EC2_USER_DATA_LIMIT - USER_DATA_MARGIN, len(rendered)
    assert len(rendered) < EC2_USER_DATA_LIMIT // 2, (
        f"{len(rendered)} B: the stub is growing — move logic into bootstrap-host.sh"
    )
    # and the un-substituted template text itself, for the record
    assert len(_user_data_text().encode("utf-8")) < EC2_USER_DATA_LIMIT // 2


def test_user_data_stub_consumes_exactly_the_expected_tokens():
    # nothing a parameter feeds may silently stop reaching the host
    text, variables = _user_data_sub()
    assert _sub_tokens(text) == EXPECTED_STUB_TOKENS
    assert set(variables) == {"UseTlsCookieFlag"}
    template = _load()
    for token in EXPECTED_STUB_TOKENS - {"AWS::Region", "AWS::StackName", "UseTlsCookieFlag"}:
        assert token in template["Parameters"], token


def test_user_data_stub_execs_the_repo_bootstrap_body_as_its_last_step():
    stub = _user_data_text()
    lines = [ln.strip() for ln in stub.splitlines() if ln.strip()]
    assert f"BODY={BODY_ON_HOST}" in lines
    assert lines[-1] == 'exec bash "$BODY"'
    # a checkout without the body fails the stack at once
    body_guard = next(ln for ln in lines if '[ -r "$BODY" ]' in ln)
    assert body_guard.startswith('[ -r "$BODY" ] ||') and "exit 1" in body_guard
    # the stub does none of the body's work
    for body_only in ("make bootstrap", "cdk bootstrap", "npm install", "uv sync", "nginx",
                      "launchpad-backend.service", "/etc/launchpad/env\n", "signal_stack SUCCESS"):
        assert body_only not in stub, body_only


def test_user_data_stub_signals_failure_on_any_exit_before_the_exec():
    # An ERR trap does not fire for `[ ok ] || { ...; exit 1; }` paths
    # (the checkout-failed exit), which would leave CloudFormation to wait out PT60M. The stub's
    # EXIT trap covers set -e failures AND explicit exits; `exec` replaces the process
    # so a successful hand-off never fires it (the body signals from then on).
    stub = _user_data_text()
    lines = [ln.strip() for ln in stub.splitlines()]
    on_exit = 'on_exit() { rc=$?; [ "$rc" -eq 0 ] || signal_stack FAILURE || true; }'
    assert on_exit in lines
    assert lines.index("signal_stack() {") < lines.index(on_exit) < lines.index("trap on_exit EXIT")
    assert lines.index("trap on_exit EXIT") < lines.index("umask 077")  # armed before any real work
    assert "trap - EXIT" not in stub  # never disarmed: an exec failure must still signal
    assert "trap 'signal_stack FAILURE || true' ERR" not in stub  # the body keeps the ERR form
    # signal-resource targets this template's own Instance with the pseudo parameters
    signal = stub[stub.index("signal_stack() {"):stub.index("on_exit()")]
    assert '--stack-name "${AWS::StackName}"' in signal
    assert "--logical-resource-id Instance" in signal
    assert '--region "${AWS::Region}"' in signal


def test_stub_writes_exactly_the_bootstrap_env_keys_the_body_declares():
    # The contract: every LAUNCHPAD_BOOT_* the body reads is written by the stub and
    # nothing is written that the body never reads (no missing, no unused).
    written = _bootstrap_env_keys_written()
    declared = _bootstrap_env_keys_declared()
    assert written == declared, {
        "missing (body reads, stub never writes)": sorted(declared - written),
        "unused (stub writes, body never declares)": sorted(written - declared),
    }
    assert len(written) >= 13
    # ...and every LAUNCHPAD_BOOT_* reference anywhere in the body is a declared key
    referenced = set(re.findall(r"\$\{?(LAUNCHPAD_BOOT_[A-Z0-9_]+)", _script_text()))
    assert referenced <= declared, sorted(referenced - declared)
    # the body actually uses each declared key (a declaration alone is dead contract)
    used = set(re.findall(r"\$\{?(LAUNCHPAD_BOOT_[A-Z0-9_]+)\b(?!:?\?)", _script_text()))
    assert used == declared, sorted(declared ^ used)
    # the body refuses to run without the file and sources it before the contract block
    body = [ln.strip() for ln in _script_text().splitlines()]
    assert f"BOOTSTRAP_ENV={BOOTSTRAP_ENV}" in body
    assert body.index('. "$BOOTSTRAP_ENV"') < min(
        i for i, ln in enumerate(body) if ln.startswith(': "${LAUNCHPAD_BOOT_')
    )


def test_bootstrap_env_carries_parameter_values_only_never_a_secret():
    # bootstrap.env holds the SSM parameter *names* and the plain template
    # values — every line is a printf of a literal or of `${Token}`s; no command
    # substitution (nothing read from SSM/IMDS lands there), and the three secret
    # parameters appear only by name.
    block = _bootstrap_env_block(_user_data_text())
    assert block
    template = _load()
    for line in block:
        assert "$(" not in line, f"command substitution in bootstrap.env: {line!r}"
        assert "aws " not in line, line
        _key, _, value = line.strip().partition("=")
        tokens = _sub_tokens(value)
        bare = re.sub(r"\$\{[^}]*\}", "", value)
        assert "$" not in bare, f"a shell variable, not a template token: {line!r}"
        for token in tokens:
            assert token.startswith("AWS::") or token == "UseTlsCookieFlag" or (
                token in template["Parameters"]
            ), token
    joined = "\n".join(block)
    for name_param in ("ConsolePasswordParameter",):
        assert f"${{{name_param}}}" in joined  # the NAME travels...
    assert "--with-decryption" not in joined  # ...the value never does
    assert "LAUNCHPAD_BOOT_SIGNAL_RESOURCE=Instance" in joined  # the Instance logical id


def test_bootstrap_host_script_has_no_template_substitution_tokens():
    # The body is plain bash from the checkout — CloudFormation never sees it, so a
    # leftover `${Param}` / `${AWS::X}` / `${!Escape}` would be a silent empty string.
    text = _script_text()
    template = _load()
    forbidden = set(template["Parameters"]) | {"UseTlsCookieFlag"}
    for token in _sub_tokens(text):
        assert not token.startswith("AWS::"), token
        assert token not in forbidden, token
    assert "${!" not in text
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "Fn::" not in code and "!Ref" not in code and "!Sub" not in code


def test_bootstrap_host_script_is_executable_bash_with_strict_mode_and_logging():
    assert SCRIPT_PATH.stat().st_mode & 0o111, "bootstrap-host.sh must be executable"
    text = _script_text()
    assert text.startswith("#!/bin/bash\n")
    assert "set -Eeuo pipefail" in text
    assert "set -x" not in text.replace("No `set -x`", "")
    # logs where the operator looks, appending to the stub's log when run by hand;
    # the stub marks the descriptors as already attached so nothing is logged twice
    assert "tee -a /var/log/launchpad-bootstrap.log" in text
    assert 'if [ -z "${LAUNCHPAD_BOOTSTRAP_LOG_ATTACHED:-}" ]; then' in text
    assert "export LAUNCHPAD_BOOTSTRAP_LOG_ATTACHED=1" in _user_data_text()
    assert "tee /var/log/launchpad-bootstrap.log" in _user_data_text()
    # the body ends by disarming its trap and signalling success
    tail = [ln.strip() for ln in text.strip().splitlines()][-2:]
    assert tail == ["trap - ERR", "signal_stack SUCCESS"]


def test_bootstrap_host_script_and_rendered_stub_are_shellcheck_clean(tmp_path):
    import pytest

    if shutil.which("shellcheck") is None:
        pytest.skip(
            "shellcheck is not installed — install it (apt install shellcheck) to lint "
            "infra/ec2/bootstrap-host.sh and the rendered UserData stub"
        )
    body = subprocess.run(
        ["shellcheck", str(SCRIPT_PATH)], capture_output=True, text=True, check=False
    )
    assert body.returncode == 0, body.stdout + body.stderr
    stub_file = tmp_path / "user-data.sh"
    stub_file.write_text(_render_user_data(worst_case=False), encoding="utf-8")
    stub = subprocess.run(
        ["shellcheck", str(stub_file)], capture_output=True, text=True, check=False
    )
    assert stub.returncode == 0, stub.stdout + stub.stderr


def test_host_update_script_does_not_depend_on_the_bootstrap_body():
    # scripts/host-update.sh is the in-place update path; it reads nothing the first
    # boot left behind, so it also works on a host with no bootstrap.env and no body file.
    host_update = (Path(__file__).resolve().parents[2] / "scripts" / "host-update.sh").read_text(
        encoding="utf-8"
    )
    code = "\n".join(
        ln.split("#", 1)[0] for ln in host_update.splitlines() if not ln.lstrip().startswith("#")
    )
    assert "bootstrap.env" not in code
    assert "bootstrap-host.sh" not in code  # prose may name it; no code path reads it
    assert "LAUNCHPAD_BOOT_" not in code
    assert os.path.isfile(SCRIPT_PATH)


# ─── the stub is the same from release to release ───────────────────────────────────────
# When one line of the stub differs from the template a host stack was created with,
# CloudFormation lists the Instance as a
# "Conditional" replacement, and scripts/host_stack_update.py refuses the whole update.
# An instance whose UserData changes is STOPPED and STARTED by the update (its root volume
# is on EBS), and the changed text is never run: first boot is over. So the stub does not
# change. What a later release's first boot needs is read by the body from the stack's own
# parameters (infra/ec2/data-volume.sh does), not handed over in UserData.
#
# The stub is what takes the code: it copies a bundle from the environment's artifact
# bucket. The body cannot do that for it: the body is in the checkout.

USER_DATA_SHA256 = "9c550e281ddf136753e95107099886fe42dd37a6bcfc85849868a1f71d7fa68d"


def test_the_first_boot_stub_is_the_one_the_release_deploys():
    digest = hashlib.sha256(
        json.dumps(list(_user_data_sub()), sort_keys=True).encode()).hexdigest()
    assert digest == USER_DATA_SHA256, (
        "The Instance's UserData is not what the release deploys. Applying this "
        "template to a deployed host stack now stops and starts the host (and needs "
        "--allow-instance-change), for a text that host never runs. Put what the first boot "
        "needs into infra/ec2/bootstrap-host.sh, read from the stack's parameters. If the "
        "stub really must change: say in the release's upgrade steps "
        "(integration/deploy/upgrades) that every host restarts, then change this digest."
    )


# ─── Elastic IP ─────────────────────────────────────────────────────────────
# A stop/start (and the in-place UserData update path, deploy.md §8.2) re-assigns a host's
# auto-assigned public IPv4, and the
# console address plus /etc/launchpad/env's LAUNCHPAD_PUBLIC_BASE_URL go stale.
# So every host has an Elastic IP.


# The host's address is handed in from the
# addresses stack, which exists before COA does — COA's entry is told the address the first
# time it is deployed instead of being redeployed once the host exists. A host stack that
# owns its address (its HostEipAllocationId is empty) keeps updating in place.

IPV4 = ".".join(["203", "0", "113", "30"])  # documentation range


def _address_resources() -> tuple[dict, dict, dict, dict]:
    template = _load()
    resources = template["Resources"]
    [eip] = _resources_of_type(template, "AWS::EC2::EIP")
    assert eip is resources["ElasticIp"]
    associations = _resources_of_type(template, "AWS::EC2::EIPAssociation")
    assert len(associations) == 2
    return template, eip, resources["ElasticIpAssociation"], resources["HostAddressAssociation"]


def test_the_hosts_address_is_handed_in_as_an_allocation_id_and_its_address():
    template = _load()
    parameters = template["Parameters"]
    allocation, address = parameters["HostEipAllocationId"], parameters["HostIpAddress"]
    for parameter in (allocation, address):
        assert parameter["Type"] == "String"
        # empty on a host stack that owns its address only: an in-place update of such a stack
        # must not need a value (scripts/host_stack_update.py refuses a new parameter
        # without a default), and scripts/deploy_cn.py never creates a stack without one
        assert parameter["Default"] == ""
        assert parameter["AllowedPattern"].startswith("^$|^")
    assert re.fullmatch(allocation["AllowedPattern"], "eipalloc-0123456789abcdef0")
    assert re.fullmatch(allocation["AllowedPattern"], "")
    for wrong in ("eipalloc-", "eipassoc-0123456789abcdef0", IPV4, " eipalloc-0123456789abcdef0"):
        assert not re.fullmatch(allocation["AllowedPattern"], wrong), wrong
    assert re.fullmatch(address["AllowedPattern"], IPV4)
    assert re.fullmatch(address["AllowedPattern"], "")
    for wrong in ("256.0.0.1", "203.0.113", f"https://{IPV4}", f"{IPV4}/32"):
        assert not re.fullmatch(address["AllowedPattern"], wrong), wrong
    # there is no switch beside it: no way to ask for a host without a fixed address
    assert "AllocateElasticIp" not in parameters
    assert "AllocateElasticIp" not in TEMPLATE_PATH.read_text(encoding="utf-8")
    assert template["Conditions"]["OwnsHostAddress"] == {
        "Fn::Equals": [{"Ref": "HostEipAllocationId"}, ""]
    }
    assert template["Conditions"]["HostAddressGiven"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "HostEipAllocationId"}, ""]}]
    }


def test_the_allocation_id_and_the_address_are_given_together_or_not_at_all():
    rules = _load()["Rules"]
    given = rules["TheHostAddressIsGivenWhole"]
    no_allocation = {"Fn::Equals": [{"Ref": "HostEipAllocationId"}, ""]}
    assert given["RuleCondition"] == {"Fn::Not": [no_allocation]}
    [assertion] = given["Assertions"]
    assert assertion["Assert"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": "HostIpAddress"}, ""]}]}
    owned = rules["AStackThatOwnsItsAddressIsGivenNone"]
    assert owned["RuleCondition"] == no_allocation
    [assertion] = owned["Assertions"]
    assert assertion["Assert"] == {"Fn::Equals": [{"Ref": "HostIpAddress"}, ""]}
    # the host has a fixed address either way, so the data pages need no rule about it
    assert "TheDataPagesNeedAFixedHostAddress" not in rules


def test_the_address_handed_in_is_associated_and_never_allocated_or_released_here():
    _template, eip, _earlier, association = _address_resources()
    assert association["Condition"] == "HostAddressGiven"
    assert association["Properties"] == {
        "AllocationId": {"Ref": "HostEipAllocationId"},
        "InstanceId": {"Ref": "Instance"},
    }
    # the template's one AWS::EC2::EIP: only a host stack that owns its address has it
    assert eip["Condition"] == "OwnsHostAddress"
    # and the parameter says what tells such a stack apart: its value is empty
    described = " ".join(_load()["Parameters"]["HostEipAllocationId"]["Description"].split())
    assert ("Empty ONLY on a host stack that owns its address: this stack's own ElasticIp "
            "resource (below). Such a stack keeps updating in place with the value left "
            "empty.") in described


def test_a_host_stack_that_owns_its_address_keeps_the_two_resources_it_has_unchanged():
    """A host stack that owns its address was created with its own Elastic IP. An
    in-place update with this template must leave both resources exactly as they are: the
    address is what COA's entry trusts and what the console's certificate names."""
    _template, eip, association, _given = _address_resources()
    assert eip == {
        "Type": "AWS::EC2::EIP",
        "Condition": "OwnsHostAddress",
        "Properties": {
            "Domain": "vpc",
            "Tags": [{
                "Key": "Name",
                "Value": {"Fn::Sub": [
                    "launchpad-cn-ops${EnvSuffix}",
                    {"EnvSuffix": {"Fn::If": ["HasEnvName", {"Fn::Sub": "-${EnvName}"}, ""]}},
                ]},
            }],
        },
    }
    assert association == {
        "Type": "AWS::EC2::EIPAssociation",
        "Condition": "OwnsHostAddress",
        "Properties": {
            "AllocationId": {"Fn::GetAtt": "ElasticIp.AllocationId"},
            "InstanceId": {"Ref": "Instance"},
        },
    }
    assert _resolve(eip["Properties"]["Tags"][0]["Value"], "t1") == "launchpad-cn-ops-t1"


def test_exactly_one_association_exists_whichever_way_the_stack_was_created():
    template, _eip, earlier, given = _address_resources()
    conditions = template["Conditions"]
    # the two conditions are each other's negation over the same parameter
    assert conditions["HostAddressGiven"] == {"Fn::Not": [conditions["OwnsHostAddress"]]}
    assert {earlier["Condition"], given["Condition"]} == {"OwnsHostAddress", "HostAddressGiven"}


def test_neither_association_touches_the_instance():
    # The association is its own resource — the AWS::EC2::Instance must neither reference
    # an address nor be referenced from the EIP (EIP.InstanceId would make the EIP resource
    # depend on the instance's lifecycle and is the documented replacement-prone shape).
    template, eip, _earlier, _given = _address_resources()
    [instance] = _resources_of_type(template, "AWS::EC2::Instance")
    for name in ("ElasticIp", "HostEipAllocationId", "HostIpAddress", "HostAddressAssociation"):
        assert name not in json.dumps(instance), name
    assert "InstanceId" not in eip["Properties"]
    # the NIC auto-assigns a public IPv4: the first boot needs egress (apt / npm / pip
    # mirrors, S3, SSM, cfn-signal) before the association exists, and the fixed address
    # supersedes it
    assert instance["Properties"]["NetworkInterfaces"][0]["AssociatePublicIpAddress"] is True


def test_public_ip_and_console_url_outputs_are_the_fixed_address():
    template = _load()
    outputs = template["Outputs"]
    host = {"Fn::If": ["OwnsHostAddress", {"Ref": "ElasticIp"}, {"Ref": "HostIpAddress"}]}
    assert outputs["PublicIp"]["Value"] == host
    # ConsoleUrl: scheme from UseTls, host the fixed address — both branches
    console = outputs["ConsoleUrl"]["Value"]["Fn::If"]
    assert console[0] == "UseTls"
    for branch, scheme in ((console[1], "https"), (console[2], "http")):
        text, variables = branch["Fn::Sub"]
        assert text == f"{scheme}://${{Host}}:${{ConsolePort}}"
        assert variables["Host"] == host
    # never the address the NIC was given at launch: it is not the one the host keeps
    assert "Instance.PublicIp" not in json.dumps(outputs)
    # the allocation id is an output only of a stack that owns the address
    assert outputs["ElasticIpAllocationId"]["Condition"] == "OwnsHostAddress"
    assert outputs["ElasticIpAllocationId"]["Value"] == {"Fn::GetAtt": "ElasticIp.AllocationId"}
    # never a hard-coded address anywhere in the outputs
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", json.dumps(outputs))


def test_the_hosts_address_is_not_a_user_data_concern():
    # The host learns its address from IMDSv2 (bootstrap-host.sh on first boot,
    # host-update.sh step 12b afterwards) — the parameters never reach the stub, so the
    # 16 KB budget and the bootstrap.env key parity are unaffected.
    for name in ("HostEipAllocationId", "HostIpAddress"):
        assert name not in _sub_tokens(_user_data_text())
        assert name not in _both_texts()


# ─── Pin the AMI ───────────────────────────────────────────────────────────
# CloudFormation re-resolves a dynamic reference such as
# `{{resolve:ssm:/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/
# ebs-gp3/ami-id}}`
# on EVERY stack update — so every change set would mark the
# Instance "Replacement: Conditional", and the first newer Canonical AMI would turn
# any unrelated update (an IAM statement, say) into an instance REPLACEMENT:
# new host, /etc/launchpad gone. So ImageId is the `AmiId` parameter, a literal;
# every update passes
# the running AMI (deploy.md §3 "AMI pin", §8.2).

LATEST_AMI_LOOKUP = (
    "{{resolve:ssm:/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/"
    "ebs-gp3/ami-id}}"
)


def _strings_containing(value, needle: str, path: tuple = ()) -> list[tuple]:
    """Every (path, string) in a parsed template whose string contains `needle`."""
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            found += _strings_containing(child, needle, path + (key,))
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            found += _strings_containing(child, needle, path + (idx,))
    elif isinstance(value, str) and needle in value:
        found.append((path, value))
    return found


def test_ami_id_parameter_is_required_and_accepts_only_an_ami_id():
    template = _load()
    param = template["Parameters"]["AmiId"]
    # String, not AWS::EC2::Image::Id: that type re-checks on every update that the image
    # still exists, and a retired image must not block an unrelated update of a live host
    assert param["Type"] == "String"
    # no default: there is no "latest image" mode a stack could be left in
    assert "Default" not in param
    pattern = re.compile(param["AllowedPattern"])
    for ok in ("ami-12345678", "ami-0123456789abcdef0", "ami-00000000000000001"):
        assert pattern.fullmatch(ok), ok
    for bad in (
        "", "latest", "ami-", "ami-1234567", "ami-" + "0" * 18, "ami-0123456789ABCDEF0",
        "ami-0g3b2733686736f80", " ami-12345678", "ami-12345678 ", "AMI-12345678",
        LATEST_AMI_LOOKUP,
    ):
        assert not pattern.fullmatch(bad), bad
    # the hazard is spelled out where the operator reads the parameter
    description = " ".join(param["Description"].split())
    assert "A different value REPLACES the instance" in description
    assert "scripts/host_stack_update.py refuses any change set that replaces the Instance" in (
        description
    )
    assert "ConstraintDescription" in param
    assert "UseLatestAmi" not in template["Conditions"]


def test_image_id_is_the_parameter_and_nothing_else():
    template = _load()
    [instance] = _resources_of_type(template, "AWS::EC2::Instance")
    assert instance["Properties"]["ImageId"] == {"Ref": "AmiId"}


def test_the_template_has_no_dynamic_reference_at_all():
    # A `{{resolve:ssm:...}}` (or secretsmanager) reference is re-resolved on every update:
    # an image lookup here would replace the instance the day a newer image is
    # published. scripts/deploy_cn.py does the lookup once and passes a literal.
    template = _load()
    assert _strings_containing(template, "{{resolve:") == []


def test_ami_id_is_not_a_user_data_concern():
    # The pin is a CloudFormation-side property; it never reaches the stub or the body,
    # so the 16 KB budget and the bootstrap.env key parity are unaffected.
    assert "AmiId" not in _sub_tokens(_user_data_text())
    assert "AmiId" not in _both_texts()


def test_deploy_doc_documents_the_ami_pin_procedure():
    deploy = (Path(__file__).resolve().parents[2] / "docs" / "cn" / "interfaces" / "deploy.md")
    deploy = deploy.read_text(encoding="utf-8")
    # the operator command that reads the running AMI, and the rule that every update
    # passes it; a change set with an Instance replacement row is never executed
    assert "aws ec2 describe-instances --instance-ids" in deploy
    assert "'Reservations[0].Instances[0].ImageId'" in deploy
    assert "AmiId=<running-ami>" in deploy or "AmiId=<running AMI>" in deploy
    section_8_2 = deploy[deploy.index("### 8.2 Template path"):deploy.index("### 8.3 ")]
    assert "AmiId" in section_8_2
    assert "must never be executed" in section_8_2
    # the rule and its reason are found by what they say: the bullet that states the rule,
    # why a dynamic image reference is a hazard, and the stop on a replacement row
    pin = " ".join(section_8_2[section_8_2.index("* **AMI pin"):].split())
    assert pin.startswith("* **AMI pin — pass `AmiId=<running AMI>` on every update.**")
    assert "CloudFormation re-resolves dynamic references on every update" in pin
    assert "an `Instance` row with `Replacement: True`/`Conditional` is a STOP" in pin
    section_3 = deploy[deploy.index("## 3. EC2 stack parameters"):deploy.index("### 3.1 ")]
    assert "AmiId" in section_3


def test_template_is_cfn_lint_clean():
    import pytest

    # Same tool and skip rule as scripts/verify.sh: cfn-lint runs from uv's tool cache.
    if shutil.which("uvx") is None:
        pytest.skip("uvx is not on PATH — install uv to lint infra/ec2/*.yaml")
    probe = subprocess.run(
        ["uvx", "cfn-lint", "--version"], capture_output=True, text=True, check=False
    )
    if probe.returncode != 0:
        pytest.skip("uvx could not provide cfn-lint — run `uvx cfn-lint --version` once")
    result = subprocess.run(
        ["uvx", "cfn-lint", str(TEMPLATE_PATH)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_iam_statement_grants_the_registry_api_key_pattern():
    """The model registry reads every provider's
    `launchpad-<name>-<EnvName>-api-key` SecureString itself (`aws_clients.ssm_client` →
    `GetParameter`), so the ops role's `ReadLaunchpadSecretParameters` statement carries THIS
    environment's pattern next to the two explicit parameters — partition-safe,
    region/account-bound, `ssm:GetParameter` only."""
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    statements = _role_statements(template)
    [ssm_statement] = [s for s in statements if s.get("Sid") == "ReadLaunchpadSecretParameters"]
    assert ssm_statement["Action"] == "ssm:GetParameter"
    subs = [r["Fn::Sub"] for r in ssm_statement["Resource"]
            if isinstance(r, dict) and "Fn::Sub" in r]
    [pattern] = [s for s in subs if s.endswith("-api-key")]
    assert pattern == PROVIDER_KEY_PARAMETERS
    # ...and not the family without an environment name
    assert not any(s.endswith(":parameter/launchpad-*-api-key") for s in subs)
    # the explicit parameters are granted beside it (the host's boot path reads them)
    joined = str(ssm_statement["Resource"])
    assert "ConsolePasswordParameter" in joined
    # the pattern covers exactly the names the registry accepts in this environment (backend
    # `core/model_credential_names.ssm_parameter_glob`) and none of another environment's
    for own in ("launchpad-litellm-v3-api-key", "launchpad-modelgw-v3-api-key",
                "launchpad-user-u1-ppio-v3-api-key"):
        assert _provider_key_pattern_matches("v3", own), own
    for other in ("launchpad-litellm-api-key", "launchpad-modelgw-api-key",
                  "launchpad-litellm-p9-api-key", "launchpad-user-u1-ppio-api-key",
                  "launchpad-console-password", "launchpad-litellm-v3"):
        assert not _provider_key_pattern_matches("v3", other), other


PROVIDER_KEY_PARAMETERS = (
    "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:"
    "parameter/launchpad-*-${EnvName}-api-key"
)


def _provider_key_pattern_matches(env_name: str, parameter: str) -> bool:
    """Whether the template's provider-key resource, deployed as `env_name`, covers the SSM
    parameter `parameter` (IAM `*` = any run of characters)."""
    import fnmatch

    pattern = PROVIDER_KEY_PARAMETERS.rsplit("parameter/", 1)[1].replace("${EnvName}", env_name)
    return fnmatch.fnmatchcase(parameter, pattern)


def test_iam_statement_lets_the_console_host_write_and_delete_provider_key_parameters():
    """A model-provider API key typed in the console is written to its SSM
    SecureString by the console host and deleted with the provider — `SsmWriteLaunchpadSecret
    Parameters` grants PutParameter / DeleteParameter / AddTagsToResource on exactly THIS
    environment's `launchpad-*-<EnvName>-api-key` family (partition-safe, region/account-bound),
    nothing wider — in particular not `launchpad-*-api-key`, which would let this host
    overwrite or delete the keys of every other environment in the account — and no
    KMS twin (the default `alias/aws/ssm` key needs none — the read statement relies on that
    already)."""
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    statements = _role_statements(template)
    [write] = [s for s in statements if s.get("Sid") == "SsmWriteLaunchpadSecretParameters"]
    assert write["Effect"] == "Allow"
    assert sorted(write["Action"]) == ["ssm:AddTagsToResource", "ssm:DeleteParameter",
                                       "ssm:PutParameter"]
    assert write["Resource"] == [{"Fn::Sub": PROVIDER_KEY_PARAMETERS}]
    # the boot-path parameter (console password) is NOT writable: its
    # name does not match the pattern, and no other statement grants ssm:PutParameter on it
    for name in ("launchpad-console-password", "launchpad-console-password-v3"):
        assert not re.fullmatch(r"launchpad-.*-api-key", name)
    writers = [s for s in statements if s.get("Effect") == "Allow"
               and "ssm:PutParameter" in (s["Action"] if isinstance(s["Action"], list)
                                          else [s["Action"]])]
    assert {s["Sid"] for s in writers} == {"SsmWriteLaunchpadSecretParameters"}
    # ...and SecureStrings use the default key: no KMS grant for them. The one statement
    # of the role that names a kms: action encrypts and nothing else (a person's COA token,
    # for the data service: contract amendment 20) — it reads no parameter
    with_kms = [s for s in statements if any("kms:" in a for a in (
        s["Action"] if isinstance(s["Action"], list) else [s["Action"]]))]
    assert [(s["Sid"], s["Action"]) for s in with_kms] == [
        ("EncryptUserTokensForTheDataService", "kms:Encrypt")]


def test_ops_role_reads_no_bucket_outside_its_environment():
    """The role does not hold `s3:*` on every bucket, and no procedure needs it: demo-video
    media are not copied onto the host from a bucket that is not this environment's —
    recordings are staged through
    the environment's own artifacts bucket (docs/cn/interfaces/deploy.md §8.8). Every S3
    statement names this environment's buckets or the code bundles it is deployed from; the
    one on `*` lists bucket names."""
    template = _load()
    [role] = _resources_of_type(template, "AWS::IAM::Role")
    s3 = {
        s["Sid"]: [r["Fn::Sub"] if isinstance(r, dict) else r for r in _as_list(s["Resource"])]
        for s in _role_statements(template)
        if any(str(a).lower().startswith("s3:") for a in _as_list(s["Action"]))
    }
    assert s3 == {
        "BucketNames": ["*"],
        "ArtifactBuckets": [
            "arn:${AWS::Partition}:s3:::launchpad-artifacts-${AWS::AccountId}-*-${EnvName}",
            "arn:${AWS::Partition}:s3:::launchpad-artifacts-${AWS::AccountId}-*-${EnvName}/*",
        ],
        # the code bundles of the bucket the stack was told: a read, of one prefix
        "CodeBundles": ["arn:${AWS::Partition}:s3:::${CodeBucket}/bundles/*"],
    }
    # there is no ledger backup: no bucket of it, and no key, is named
    assert "Backup" not in TEMPLATE_PATH.read_text(encoding="utf-8")
    assert "evidence" not in TEMPLATE_PATH.read_text(encoding="utf-8").lower()
    staging = (TEMPLATE_PATH.parents[2] / "docs" / "cn" / "interfaces" / "deploy.md").read_text(
        encoding="utf-8")
    start = staging.index("### 8.8 Self-hosted demo-video media")
    section = staging[start:staging.index("### 8.9 ", start)]
    assert "BUCKET=launchpad-artifacts-<ACCOUNT_ID>-cn-northwest-1-<env>" in section
    assert 'aws s3 cp "s3://$BUCKET/videos/$REV/"' in section
    assert "evidence" not in section.lower()


def test_bootstrap_pins_the_unattended_upgrades_reboot_window():
    # An automatic reboot by unattended-upgrades can fall inside Beijing working hours
    # (02:04Z is 10:04 there). The bootstrap body writes a drop-in sorted after
    # 50unattended-upgrades
    # that keeps automatic reboots but moves them to 20:00 UTC (04:00 Beijing) and never with a
    # user logged in. Idempotent: a plain `cat >` of fixed content, no append.
    body = _script_text()
    start = body.index("cat >/etc/apt/apt.conf.d/51-launchpad-upgrades <<'APT'")
    block = body[start: body.index("\nAPT\n", start)]
    for line in (
        "// Launchpad-CN: reboot for unattended upgrades only in the maintenance window.",
        'Unattended-Upgrade::Automatic-Reboot "true";',
        'Unattended-Upgrade::Automatic-Reboot-Time "20:00";',
        'Unattended-Upgrade::Automatic-Reboot-WithUsers "false";',
    ):
        assert line in block, line
    assert ">>/etc/apt/apt.conf.d/51-launchpad-upgrades" not in body          # never appended
    assert "chmod 0644 /etc/apt/apt.conf.d/51-launchpad-upgrades" in body


# ── The CDK CLI is pinned; the shared bootstrap stack is read, never bootstrapped ─────────
# infra/ec2/cdk-cli.sh (tests/test_cdk_cli.py) holds the pin and the read-only check. A new
# host runs neither `npm install --global aws-cdk` (whatever is published that day) nor
# `cdk bootstrap`, which upgrades the CDKToolkit stack the whole account shares whenever
# the CLI is newer than the one that last wrote it.


def _code_lines(text: str) -> list[str]:
    """Shell lines with comments removed (a `#` inside a quoted string is rare enough in
    these two scripts that the callers only look for command words)."""
    return [ln.split("#", 1)[0].rstrip() for ln in text.splitlines()
            if ln.split("#", 1)[0].strip()]


def test_first_boot_never_runs_cdk_bootstrap():
    for name, text in (("stub", _user_data_text()), ("body", _script_text())):
        for line in _code_lines(text):
            assert "cdk bootstrap" not in line, f"{name}: {line.strip()}"
            assert "bootstrap aws://" not in line, f"{name}: {line.strip()}"
    # ...and the template does not describe itself as doing it
    assert "runs `cdk bootstrap`" not in TEMPLATE_PATH.read_text(encoding="utf-8")


def test_first_boot_installs_exactly_the_pinned_cdk_cli():
    body = _script_text()
    code = _code_lines(body)
    # no unpinned install, in any spelling
    for line in code:
        if "npm install" in line and "--global" in line:
            raise AssertionError(f"a global npm install outside cdk-cli.sh: {line.strip()}")
        assert "aws-cdk@latest" not in line and not re.search(r"\baws-cdk\b(?!@)", line), line
    lib = code.index('. "$(dirname "${BASH_SOURCE[0]}")/cdk-cli.sh"')
    install, check = code.index("install_cdk_cli"), code.index("require_cdk_cli")
    registry = code.index('npm config set registry "$LAUNCHPAD_BOOT_NPM_REGISTRY"')
    owner_block = next(i for i, ln in enumerate(code) if "runuser -u ubuntu -m -- bash -c" in ln)
    # sourced, then installed from the configured registry, then verified — all before the
    # block that runs `make bootstrap` (the first `cdk deploy`)
    assert lib < registry < install < check < owner_block


def test_first_boot_checks_the_bootstrap_stack_before_installing_anything():
    # a region that was never bootstrapped (or is too old) fails the boot in seconds, with
    # the stack signalled, instead of deep inside `cdk deploy` 20 minutes later
    code = _code_lines(_script_text())
    check = code.index('require_cdk_toolkit "$LAUNCHPAD_BOOT_REGION"')
    trap = code.index("trap 'signal_stack FAILURE || true' ERR")
    nodesource = next(i for i, ln in enumerate(code) if "nodesource" in ln)
    assert trap < check < nodesource
    assert code.index('export AWS_DEFAULT_REGION="$LAUNCHPAD_BOOT_REGION"') < check


# What the fake `aws` answers for the console password: long enough for the boot's check.
CONSOLE_SECRET = "OTHER-SECRET-0123456789ab"


def _run_env_file_block(
    tmp_path, *, console_secret: str = CONSOLE_SECRET,
    directory_function: str = "", expect_exit: int = 0,
) -> dict[str, str]:
    """Execute the body's `{ … } > /etc/launchpad/env` block — and the SSM reads above it —
    with a fake `aws`, and return the env file it writes plus the fake's call log."""
    body = _script_text()
    start = body.index('CONSOLE_PASSWORD="$(aws ssm get-parameter')
    end = body.index("} > /etc/launchpad/env")
    block = body[start:end] + "}\n"
    assert "umask 077" in block
    calls = tmp_path / "aws-calls"
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "aws").write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\necho "{console_secret}"\n')
    (fake / "aws").chmod(0o755)
    env = {
        "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}",
        "LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER": "console-param",
        "LAUNCHPAD_BOOT_REGION": "cn-northwest-1", "LAUNCHPAD_BOOT_ENV_NAME": "v3",
        "LAUNCHPAD_BOOT_PIP_INDEX_URL": "https://pip.invalid/simple",
        "LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL": "",
        "LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL": "https://cb.invalid/simple",
        "LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL": "https://cb2.invalid/simple",
        "LAUNCHPAD_BOOT_NPM_REGISTRY": "https://npm.invalid",
        "LAUNCHPAD_BOOT_CONSOLE_PORT": "8443", "CONSOLE_SCHEME": "https",
        "LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET": "", "LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER": "",
        "LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET": "",
        "LAUNCHPAD_BOOT_IDP_DIRECTORY_FUNCTION": directory_function,
        "PUBLIC_IP": "192.0.2.10",
    }
    out = subprocess.run(["bash", "-euo", "pipefail", "-c", block], env=env,
                         capture_output=True, text=True)
    assert out.returncode == expect_exit, out.stderr
    if expect_exit:
        return {"__stdout__": out.stdout, "__stderr__": out.stderr}
    assert out.stderr == ""
    written = dict(line.split("=", 1) for line in out.stdout.splitlines())
    written["__aws_calls__"] = calls.read_text() if calls.exists() else ""
    return written


def test_the_env_file_carries_no_model_provider_key_and_no_direct_path_switch(tmp_path):
    env = _run_env_file_block(tmp_path)
    # one SSM read (the console password) and nothing about a model provider: a host is
    # gateway-only by construction, so there is neither a key line nor a mode switch
    assert env["__aws_calls__"].count("get-parameter") == 1
    assert "--name console-param --with-decryption" in env["__aws_calls__"]
    assert not [name for name in env if "BEDROCK" in name or name.endswith("_API_KEY")
                or name.startswith("LAUNCHPAD_MODEL_")]
    # the rest of the file is unaffected
    assert env["LAUNCHPAD_AUTH_PASSWORD"] == CONSOLE_SECRET
    assert env["LAUNCHPAD_ENV_NAME"] == "v3" and env["LAUNCHPAD_RUN_MODE"] == "prod"


def test_the_backend_has_no_direct_path_setting_for_a_host_to_write():
    config = (TEMPLATE_PATH.parents[2] / "backend" / "app" / "core" / "config.py").read_text(
        encoding="utf-8")
    assert "model_direct_bedrock" not in config and "model_region" not in config


def test_no_parameter_defaults_to_the_frozen_environment():
    """No default points at a deployment: no repository or branch, no shared OpenSearch
    domain, no empty environment name."""
    template = _load()
    params = template["Parameters"]
    for name in ("CodeBucket", "GitCommit", "EnvName"):
        assert "Default" not in params[name], name
    # the domain layout is not a choice: no parameter, no rule, no stub key
    assert "MemoryDomainMode" not in params
    assert "DedicatedMemoryRequiresEnv" not in template["Rules"]
    text = TEMPLATE_PATH.read_text()
    assert "MemoryDomainMode" not in text and "MEMORY_DOMAIN_MODE" not in text
    assert "shared" not in "".join(
        line for line in text.splitlines() if "MemoryDomain" in line or "memory_domain" in line
    )



def test_no_step_of_the_first_boot_reaches_github():
    """A host in this region takes nothing from GitHub: not the code (a bundle in the
    artifact bucket), and not a tool. uv comes from the PyPI mirror the stack names, the
    way the stub installs the AWS CLI — astral.sh's installer script would fetch the
    binary from GitHub's release files."""
    stub, body = _user_data_text(), _script_text()
    for text in (stub, body):
        code = "\n".join(ln.split("#", 1)[0] for ln in text.splitlines())
        for host in ("github.com", "githubusercontent.com", "astral.sh", "pypi.org",
                     "files.pythonhosted.org", "registry.npmjs.org", "download.pytorch.org"):
            assert host not in code, host
    lines = [ln.strip() for ln in body.splitlines()]
    install = lines.index("python3 -m pip install --break-system-packages --no-cache-dir \\")
    assert lines[install + 1] == '--index-url "$LAUNCHPAD_BOOT_PIP_INDEX_URL" uv'
    # the unit and the bootstrap call it by this path
    assert lines[install + 2].startswith("[ -x /usr/local/bin/uv ] ||")
    assert "ExecStart=/usr/local/bin/uv run uvicorn" in body
    # before anything is synced with it
    assert install < next(i for i, ln in enumerate(lines) if "uv sync" in ln)
