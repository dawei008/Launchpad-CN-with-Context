"""A minimal IAM evaluator over the CN hub's EC2 CloudFormation template.

Renders the instance role's identity policy of ``infra/ec2/launchpad-cn-ec2.yaml`` for one
``(stack region, account, parameters)`` — ``!Sub`` with the pseudo parameters, ``!If`` with the
template's ``Conditions`` evaluated from the parameter map, ``AWS::NoValue`` dropped from lists —
into plain ``Statement`` rows, and answers "may this role perform ``action`` on ``resource``?" the
way IAM does for an identity policy without conditions: an explicit Deny wins, else any Allow whose
action glob and resource glob both match, else implicit deny. Globs are IAM's (``*`` any run of
characters, ``?`` one); action matching is case-insensitive, resource matching is not.

Conditions: a statement's ``Condition`` block is modelled for the one shape the
template uses — ``StringLike`` / ``StringEquals`` on ``iam:ResourceTag/<key>`` — against the
``resource_tags`` the caller passes (the tags the resource carries when the call is made; a
bootstrap-made role is tagged in its ``CreateRole`` call). A missing tag key fails a positive
operator the way IAM does; any other operator or key raises ``NotImplementedError`` rather than
guessing. Two request-context keys are modelled as well, for ``StringEquals``:
``iam:PermissionsBoundary`` (the boundary a ``CreateRole`` request names, or the one the role
carries when a policy is written into it) and ``iam:PassedToService`` (the service a role is
passed to) — the caller hands both in ``context``; a key the request does not carry fails the
statement, as in IAM. Also modelled: ``NotResource`` (the one denial of parameter reads) and
Lambda's three network keys under ``Null`` / ``ForAnyValue:StringNotEquals`` (the denials
that pin where a function is attached). What this deliberately does NOT model: every other
condition operator /
key, what a permissions boundary does to the role that carries it (``tests/consistency/
test_role_boundary.py`` checks that separately), SCPs and resource policies. The role's one
AWS-managed policy IS modelled: ``AmazonSSMManagedInstanceCore`` (``SSM_CORE_ACTIONS`` on
``*`` — the SSM agent's grant, which includes ``ssm:GetParameter`` / ``ssm:GetParameters`` and so
DOES cover the model-credential stage's registry pass in every region). Any other
managed policy on the role is an error here, not something to model: the template attaches
none.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE_PATH = REPO_ROOT / "infra" / "ec2" / "launchpad-cn-ec2.yaml"

_NO_VALUE = object()


# ---------------------------------------------------------------------------
# loading (the cfn-flip trick: every `!Tag` → {"Fn::Tag": …} / {"Ref": …})
# ---------------------------------------------------------------------------


def _cfn_multi_constructor(loader: yaml.SafeLoader, tag_suffix: str, node: Any) -> Any:
    tag = "Ref" if tag_suffix == "Ref" else f"Fn::{tag_suffix}"
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)
    return {tag: value}


class _CfnLoader(yaml.SafeLoader):
    pass


_CfnLoader.add_multi_constructor("!", _cfn_multi_constructor)


def load_template(path: Path = TEMPLATE_PATH) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_CfnLoader)


# ---------------------------------------------------------------------------
# rendering intrinsic functions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scope:
    """The values a render sees: pseudo parameters + the stack's parameters."""

    region: str
    account: str
    partition: str
    parameters: dict[str, str]
    conditions: dict[str, Any]
    stack_name: str = "launchpad-cn-ec2"
    #: what `!Ref <resource>` gives for the stack's own resources a statement names (the
    #: interceptor's subnets and security group): a stand-in id per logical name
    resource_ids: Mapping[str, str] = field(default_factory=dict)

    def ref(self, name: str) -> Any:
        # the partition→suffix table lives in aws_clients; mirrored for the pseudo parameter
        suffix = "amazonaws.com" + (".cn" if self.partition == "aws-cn" else "")  # cn-lint: allow
        pseudo = {
            "AWS::Region": self.region,
            "AWS::AccountId": self.account,
            "AWS::Partition": self.partition,
            "AWS::StackName": self.stack_name,
            "AWS::URLSuffix": suffix,
        }
        if name == "AWS::NoValue":
            return _NO_VALUE
        if name in pseudo:
            return pseudo[name]
        if name in self.parameters:
            return self.parameters[name]
        if name in self.resource_ids:
            return self.resource_ids[name]
        raise KeyError(f"unresolvable Ref {name!r} (not a parameter or pseudo parameter)")


_SUB_TOKEN = re.compile(r"\$\{([^}]+)\}")


def _sub(text: str, scope: Scope, variables: dict[str, Any]) -> str:
    def repl(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("!"):
            return "${" + token[1:] + "}"
        if token in variables:
            return str(render(variables[token], scope))
        return str(scope.ref(token))

    return _SUB_TOKEN.sub(repl, text)


def condition_value(name: str, scope: Scope) -> bool:
    return bool(render(scope.conditions[name], scope))


def render(node: Any, scope: Scope) -> Any:
    """Resolve the intrinsic functions the template's IAM section uses. Lists drop
    ``AWS::NoValue`` members (the template relies on that for optional ARNs)."""
    if isinstance(node, list):
        out = []
        for item in node:
            value = render(item, scope)
            if value is not _NO_VALUE:
                out.append(value)
        return out
    if not isinstance(node, dict):
        return node
    if len(node) == 1:
        (key, value), = node.items()
        if key == "Ref":
            return scope.ref(str(value))
        if key == "Fn::Sub":
            if isinstance(value, list):
                text, variables = value
                return _sub(str(text), scope, dict(variables or {}))
            return _sub(str(value), scope, {})
        if key == "Fn::If":
            cond, when_true, when_false = value
            chosen = when_true if condition_value(str(cond), scope) else when_false
            return render(chosen, scope)
        if key == "Fn::Equals":
            a, b = (render(v, scope) for v in value)
            return str(a) == str(b)
        if key == "Fn::Not":
            return not render(value[0], scope)
        if key == "Fn::And":
            return all(render(v, scope) for v in value)
        if key == "Fn::Or":
            return any(render(v, scope) for v in value)
        if key == "Fn::Join":
            sep, items = value
            return str(sep).join(str(v) for v in render(items, scope))
        if key == "Fn::Split":
            sep, text = value
            return str(render(text, scope)).split(str(sep))
        if key == "Condition":
            return condition_value(str(value), scope)
    return {k: render(v, scope) for k, v in node.items()}


# ---------------------------------------------------------------------------
# the role's statements
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Condition:
    """One ``<operator>: {<key>: <values>}`` entry of a statement's ``Condition`` block."""

    operator: str  # StringLike | StringEquals (the modelled subset)
    key: str  # iam:ResourceTag/<tag key>
    values: tuple[str, ...]


@dataclass(frozen=True)
class Statement:
    sid: str
    effect: str  # Allow | Deny
    actions: tuple[str, ...]
    resources: tuple[str, ...]
    conditions: tuple[Condition, ...] = ()  # all must hold (IAM ANDs the block's entries)
    #: `NotResource`: the statement is about every resource EXCEPT these (the one denial
    #: of parameter reads); `resources` is then empty
    not_resources: tuple[str, ...] = ()


SSM_CORE_SID = "AmazonSSMManagedInstanceCore (AWS managed)"
#: the SSM half of AmazonSSMManagedInstanceCore (the ssmmessages / ec2messages channel actions
#: are omitted: no bootstrap need names them). GetParameter / GetParameters on `*` are the ones
#: that matter here.
SSM_CORE_ACTIONS: tuple[str, ...] = (
    "ssm:DescribeAssociation", "ssm:GetDeployablePatchSnapshotForInstance", "ssm:GetDocument",
    "ssm:DescribeDocument", "ssm:GetManifest", "ssm:GetParameter", "ssm:GetParameters",
    "ssm:ListAssociations", "ssm:ListInstanceAssociations", "ssm:PutInventory",
    "ssm:PutComplianceItems", "ssm:PutConfigurePackageResult", "ssm:UpdateAssociationStatus",
    "ssm:UpdateInstanceAssociationStatus", "ssm:UpdateInstanceInformation",
)


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    return (str(value),)


SUPPORTED_CONDITION_OPERATORS = ("StringLike", "StringEquals")
RESOURCE_TAG_PREFIX = "iam:ResourceTag/"
#: request-context keys (``StringEquals`` only): the caller passes their values in ``context``
PERMISSIONS_BOUNDARY, PASSED_TO_SERVICE = "iam:PermissionsBoundary", "iam:PassedToService"
#: the one use the host may encrypt for (contract amendment 20): the `lp:use` entry of the
#: request's KMS encryption context
KMS_USE = "kms:EncryptionContext:lp:use"
CONTEXT_KEYS = (PERMISSIONS_BOUNDARY, PASSED_TO_SERVICE, KMS_USE)
#: the aliases of the KMS key a request is about (multi-valued): the caller passes them in
#: ``context`` as a tuple; `ForAnyValue:StringEquals` holds when one of them is listed, and a
#: key without an alias matches nothing
KEY_ALIASES_OPERATOR, KEY_ALIASES = "ForAnyValue:StringEquals", "kms:ResourceAliases"
#: Lambda's network keys, as the three denials of the role use them: `Null … "false"` (the
#: request names a VPC) and `ForAnyValue:StringNotEquals` (some subnet / security group of
#: the request is not one of the listed). The caller passes the request's values in
#: ``context`` — a tuple for the two multi-valued keys; a request without a VpcConfig
#: carries none of them and matches neither operator.
LAMBDA_VPC, LAMBDA_SUBNETS, LAMBDA_GROUPS = (
    "lambda:VpcIds", "lambda:SubnetIds", "lambda:SecurityGroupIds")
NETWORK_OPERATORS = {"Null": (LAMBDA_VPC,),
                     "ForAnyValue:StringNotEquals": (LAMBDA_SUBNETS, LAMBDA_GROUPS)}
#: the one request-context condition the template uses: every tag key of a tagging request
#: is one of the listed keys (the data volume's `launchpad:formatted` record)
REQUEST_TAG_KEYS_OPERATOR, REQUEST_TAG_KEYS = "ForAllValues:StringEquals", "aws:TagKeys"


def _conditions(block: Any) -> tuple[Condition, ...]:
    """Parse a rendered ``Condition`` block; refuse anything outside the modelled subset."""
    if not block:
        return ()
    out: list[Condition] = []
    for operator, entries in dict(block).items():
        if operator == REQUEST_TAG_KEYS_OPERATOR and list(dict(entries)) == [REQUEST_TAG_KEYS]:
            out.append(Condition(operator, REQUEST_TAG_KEYS, _as_tuple(entries[REQUEST_TAG_KEYS])))
            continue
        if operator == KEY_ALIASES_OPERATOR and list(dict(entries)) == [KEY_ALIASES]:
            out.append(Condition(operator, KEY_ALIASES, _as_tuple(entries[KEY_ALIASES])))
            continue
        if operator in NETWORK_OPERATORS:
            for key, values in dict(entries).items():
                if str(key) not in NETWORK_OPERATORS[operator]:
                    raise NotImplementedError(f"{operator} on {key!r} is not modelled")
                out.append(Condition(str(operator), str(key), _as_tuple(values)))
            continue
        if operator not in SUPPORTED_CONDITION_OPERATORS:
            raise NotImplementedError(f"condition operator {operator!r} is not modelled")
        for key, values in dict(entries).items():
            if str(key) in CONTEXT_KEYS:
                if operator != "StringEquals":
                    raise NotImplementedError(f"{operator} on {key!r} is not modelled")
            elif not str(key).startswith(RESOURCE_TAG_PREFIX):
                raise NotImplementedError(f"condition key {key!r} is not modelled")
            out.append(Condition(str(operator), str(key), _as_tuple(values)))
    return tuple(out)


def template_scope(template: dict[str, Any], *, region: str, account: str, partition: str,
                   parameters: dict[str, str] | None = None) -> Scope:
    """Every template parameter at its ``Default`` unless overridden; the parameters without a
    default (the SSM parameter NAMES the stack is deployed with, the CIDR) take the stand-in
    values of ``REQUIRED_PARAMETER_STAND_INS`` unless overridden."""
    values: dict[str, str] = dict(REQUIRED_PARAMETER_STAND_INS)
    for name, spec in template.get("Parameters", {}).items():
        if "Default" in spec:
            values[name] = str(spec["Default"])
    for name, value in (parameters or {}).items():
        if name not in template.get("Parameters", {}):
            raise KeyError(f"{name!r} is not a parameter of the template")
        values[name] = str(value)
    missing = sorted(set(template.get("Parameters", {})) - set(values))
    if missing:
        raise KeyError(f"template parameters without a default or a stand-in: {missing}")
    return Scope(region=region, account=account, partition=partition, parameters=values,
                 conditions=dict(template.get("Conditions") or {}))


#: the deploy.md §1 / §3 names for the parameters the template requires (SSM parameter names,
#: never values; the CIDR is the operator's; the bucket a host takes its code bundle from
#: and the commit it checks out have no default either).
REQUIRED_PARAMETER_STAND_INS: dict[str, str] = {
    "AllowedCidr": "203.0.113.7/32",
    "ConsolePasswordParameter": "launchpad-console-password",
    "CodeBucket": "lpcoa-t1-artifacts-123456789012-cn-northwest-1",
    "GitCommit": "0123456789abcdef0123456789abcdef01234567",
    # no default: every environment is named
    "EnvName": "t1",
    # the image is a literal (no "latest" lookup in the template), and where the host's
    # data lives comes from the host state stack: the data volume
    "AmiId": "ami-0123456789abcdef0",
    "DataVolumeId": "vol-0123456789abcdef0",
    # the stack creates no network: the VPC, the instance's public subnet, the
    # interceptor's two private subnets and the S3 prefix list are given by id
    "VpcId": "vpc-0123456789abcdef0",
    "PublicSubnetId": "subnet-0123456789abcdef0",
    "PrivateSubnetIds": "subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb",
    "S3PrefixListId": "pl-0123456789abcdef0",
    # (the host state template) the zone of the data volume: the zone of that public subnet
    "AvailabilityZone": "cn-northwest-1a",
}


#: the stack's own managed policies on the role, by logical id — its statements are in
#: three documents because one role's inline policies hold 10,240 characters in all
ROLE_MANAGED_POLICIES = ("HostRoleMakesRoles", "HostRoleRunsCode")
#: stand-ins for the resources those statements name by `!Ref`
RESOURCE_STAND_INS: dict[str, str] = {
    "PolicyInterceptorSecurityGroup": "sg-0cccccccccccccccc",
}


def instance_role_statements(template: dict[str, Any], scope: Scope) -> list[Statement]:
    """Every statement of the instance role: the inline policy, the stack's two managed
    policies (attached by `!Ref` in `ManagedPolicyArns`) and the SSM agent's AWS-managed
    policy — in that order, which is the order an Allow is attributed in."""
    roles = [r for r in template["Resources"].values() if r["Type"] == "AWS::IAM::Role"]
    assert len(roles) == 1, "the EC2 template declares exactly one IAM role"
    props = roles[0]["Properties"]
    scope = replace(scope, resource_ids={**RESOURCE_STAND_INS, **scope.resource_ids})
    documents: list[tuple[str, Any]] = [
        (str(policy.get("PolicyName") or ""), policy["PolicyDocument"])
        for policy in props.get("Policies") or []
    ]
    aws_managed: list[str] = []
    for entry in props.get("ManagedPolicyArns") or []:
        if isinstance(entry, dict) and set(entry) == {"Ref"} and (
                template["Resources"].get(entry["Ref"], {}).get("Type")
                == "AWS::IAM::ManagedPolicy"):
            documents.append((entry["Ref"],
                              template["Resources"][entry["Ref"]]["Properties"]["PolicyDocument"]))
        else:
            value = render(entry, scope)
            if value is not _NO_VALUE:
                aws_managed.append(str(value))
    out: list[Statement] = []
    for name, document in documents:
        for i, stmt in enumerate(render(document["Statement"], scope)):
            out.append(Statement(
                sid=str(stmt.get("Sid") or f"{name}#{i}"),
                effect=str(stmt.get("Effect") or "Allow"),
                actions=_as_tuple(stmt.get("Action")),
                resources=_as_tuple(stmt.get("Resource")),
                conditions=_conditions(stmt.get("Condition")),
                not_resources=_as_tuple(stmt.get("NotResource")),
            ))
    for arn in aws_managed:
        if not arn.endswith(":policy/AmazonSSMManagedInstanceCore"):
            raise NotImplementedError(
                f"managed policy {arn!r} on the instance role is not modelled")
        out.append(Statement(SSM_CORE_SID, "Allow", SSM_CORE_ACTIONS, ("*",)))
    return out


# ---------------------------------------------------------------------------
# evaluation
# ---------------------------------------------------------------------------


def _glob(pattern: str, value: str, *, fold: bool) -> bool:
    if fold:
        pattern, value = pattern.lower(), value.lower()
    # IAM wildcards only: escape fnmatch's `[` so an ARN with brackets never becomes a class
    escaped = pattern.replace("[", "[[]")
    return fnmatch.fnmatchcase(value, escaped)


def action_matches(pattern: str, action: str) -> bool:
    return _glob(pattern, action, fold=True)


def resource_matches(pattern: str, resource: str) -> bool:
    return _glob(pattern, resource, fold=False)


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    by: str | None  # the Sid that decided (an Allow that matched, or the Deny)

    @property
    def text(self) -> str:
        return ("allowed by " + self.by) if self.allowed else (
            f"DENIED by {self.by}" if self.by else "DENIED (no statement matches)")


def condition_holds(condition: Condition, resource_tags: Mapping[str, str],
                    request_tag_keys: tuple[str, ...] = (),
                    context: Mapping[str, str] | None = None) -> bool:
    """``iam:ResourceTag/<key>`` against the resource's tags: a missing key is false for the
    positive operators (IAM evaluates a missing context key as not matching); ``StringLike`` is
    IAM's glob (case-sensitive), ``StringEquals`` exact. ``ForAllValues:StringEquals`` on
    ``aws:TagKeys``: every tag key the REQUEST carries is listed (a request without tags
    holds, as in IAM)."""
    if condition.key == REQUEST_TAG_KEYS:
        return all(key in condition.values for key in request_tag_keys)
    if condition.key == KEY_ALIASES:
        return any(alias in condition.values
                   for alias in _as_tuple((context or {}).get(KEY_ALIASES)))
    if condition.key in CONTEXT_KEYS:
        # a request that does not carry the key fails a positive operator
        return (context or {}).get(condition.key) in condition.values
    if condition.operator == "Null":
        return (condition.key not in (context or {})) == (condition.values == ("true",))
    if condition.operator == "ForAnyValue:StringNotEquals":
        return any(value not in condition.values
                   for value in _as_tuple((context or {}).get(condition.key)))
    tag_key = condition.key[len(RESOURCE_TAG_PREFIX):]
    if tag_key not in resource_tags:
        return False
    value = resource_tags[tag_key]
    if condition.operator == "StringLike":
        return any(_glob(pattern, value, fold=False) for pattern in condition.values)
    return value in condition.values  # StringEquals


def evaluate(statements: list[Statement], action: str, resource: str, *,
             resource_tags: Mapping[str, str] | None = None,
             request_tag_keys: tuple[str, ...] = (),
             context: Mapping[str, str] | None = None) -> Verdict:
    """Identity-policy evaluation: explicit Deny → Allow → implicit deny. A statement matches
    when its action glob, its resource glob AND every entry of its ``Condition`` block hold
    against ``resource_tags`` (the tags the resource carries at call time; ``None`` =
    an untagged resource, so a conditional statement never matches) and ``context`` (the
    request's ``iam:PermissionsBoundary`` / ``iam:PassedToService``; absent = the request
    names neither)."""
    tags = dict(resource_tags or {})
    def on_resource(s: Statement) -> bool:
        if s.not_resources:
            return not any(resource_matches(r, resource) for r in s.not_resources)
        return any(resource_matches(r, resource) for r in s.resources)

    matches = [
        s for s in statements
        if any(action_matches(a, action) for a in s.actions)
        and on_resource(s)
        and all(condition_holds(c, tags, request_tag_keys, context) for c in s.conditions)
    ]
    for s in matches:
        if s.effect == "Deny":
            return Verdict(False, s.sid)
    for s in matches:
        if s.effect == "Allow":
            return Verdict(True, s.sid)
    return Verdict(False, None)
