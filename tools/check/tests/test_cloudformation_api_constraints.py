"""What the service refuses and no linter sees.

The text of security group descriptions. EC2 takes a security group's description and a rule's
description from a fixed character set (AWS::EC2::SecurityGroup, GroupDescription; IpRange and
UserIdGroupPair, Description, in the EC2 API reference). A template with any other character — an
apostrophe is enough — passes cfn-lint and is refused when the stack is created: the stack rolls
back at that resource. Every CloudFormation template in the repository is read here; nothing is
deployed.

The logical ids of a stack policy. CloudFormation checks a stack policy against the stack it is set
on and refuses one that names a logical id the stack does not have (SetStackPolicy, ValidationError:
"Unknown logical id … stack policies can only be applied to logical ids referenced in the
template"); a resource the stack's template declares behind a condition that is false counts as not
there. Which resources a stack has is a fact of the deployed stack — its parameter values decide its
conditions — so no reading of the repository can say whether a policy fits. What can be read is who
sends one: every file that does is listed here with the test that runs it against a stand-in
refusing as the service does, and a file that starts sending one fails until it is listed.
"""

from __future__ import annotations

import pathlib
import re
import subprocess

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[3]
LIMIT = 255
#: A group's description, and a rule's description when the rule names an address range or a prefix list.
ALLOWED = re.compile(r"[a-zA-Z0-9 ._\-:/()#,@\[\]+=&;{}!$*]*")
#: A rule that names another security group: the same set without the ampersand.
ALLOWED_FOR_A_GROUP_PAIR = re.compile(r"[a-zA-Z0-9 ._\-:/()#,@\[\]+=;{}!$*]*")
GROUP_REFERENCES = ("SourceSecurityGroupId", "SourceSecurityGroupName", "DestinationSecurityGroupId")
#: Text a `${…}` of Fn::Sub may stand for: checked as if it were a name.
PLACEHOLDER = re.compile(r"\$\{[^}]+\}")


class _Loader(yaml.SafeLoader):
    """CloudFormation's short tags (`!Ref`, `!Sub`, …) read as their long form."""


def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node):
    name = suffix if suffix in ("Ref", "Condition") else f"Fn::{suffix}"
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _tag)


def templates() -> list[pathlib.Path]:
    """Every tracked file that is a CloudFormation template, test fixtures aside."""
    listed = subprocess.run(["git", "ls-files", "*.yaml", "*.yml"], cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
    found = []
    for name in listed:
        if re.search(r"(^|/)(tests?|fixtures|node_modules)/", name):
            continue
        text = (REPO / name).read_text(encoding="utf-8")
        if re.search(r"^Resources:\s*$", text, flags=re.M) and re.search(r"^\s+Type:\s*[\"']?AWS::", text, flags=re.M):
            found.append(REPO / name)
    return found


def _text(value) -> str | None:
    """The literal text of a description; None when the template computes it (a Ref, a Join)."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and set(value) == {"Fn::Sub"}:
        body = value["Fn::Sub"][0] if isinstance(value["Fn::Sub"], list) else value["Fn::Sub"]
        return PLACEHOLDER.sub("name", body)
    return None


def descriptions(template: dict) -> list[tuple[str, str, bool]]:
    """(where, text, the rule names another group) for every description of a security group and of its rules."""
    found = []
    for logical, resource in (template.get("Resources") or {}).items():
        kind, properties = resource.get("Type"), resource.get("Properties") or {}
        if kind == "AWS::EC2::SecurityGroup":
            found.append((f"{logical}.GroupDescription", properties.get("GroupDescription"), False))
            for direction in ("SecurityGroupIngress", "SecurityGroupEgress"):
                rules = properties.get(direction) or []
                for index, rule in enumerate(rules if isinstance(rules, list) else []):
                    if isinstance(rule, dict) and "Description" in rule:
                        found.append((f"{logical}.{direction}[{index}].Description", rule["Description"], any(key in rule for key in GROUP_REFERENCES)))
        elif kind in ("AWS::EC2::SecurityGroupIngress", "AWS::EC2::SecurityGroupEgress") and "Description" in properties:
            found.append((f"{logical}.Description", properties["Description"], any(key in properties for key in GROUP_REFERENCES)))
    return found


def problems(template: dict) -> list[str]:
    found = []
    for where, value, group_pair in descriptions(template):
        text = _text(value)
        if text is None:
            continue
        allowed = ALLOWED_FOR_A_GROUP_PAIR if group_pair else ALLOWED
        refused = sorted({character for character in text if not allowed.fullmatch(character)})
        if refused:
            found.append(f"{where}: EC2 refuses {' '.join(repr(character) for character in refused)} in {text!r}")
        if len(text) > LIMIT:
            found.append(f"{where}: {len(text)} characters, the limit is {LIMIT}")
    return found


#: How a stack policy reaches CloudFormation: boto3's call, the API's parameters (also of CreateStack
#: and UpdateStack), the CLI's command and its options.
SENDS_A_STACK_POLICY = r"set_stack_policy\(|StackPolicy(Body|URL|DuringUpdateBody|DuringUpdateURL)|set-stack-policy|--stack-policy-"
#: Every file that sends one → the test that runs it against a stand-in of CloudFormation that
#: refuses a logical id the stack does not have, in the service's words.
STACK_POLICY_SENDERS = {
    "launchpad/scripts/host_stack_update.py": "launchpad/backend/tests/test_host_network_conversion.py",
}
#: how the service ends that refusal
UNKNOWN_LOGICAL_ID = "stack policies can only be applied to logical ids referenced in the template"


def stack_policy_senders() -> set[str]:
    """Every tracked file that sends CloudFormation a stack policy; tests, fixtures and prose aside."""
    listed = subprocess.run(["git", "grep", "-l", "-I", "-E", SENDS_A_STACK_POLICY], cwd=REPO, capture_output=True, text=True, check=False)
    assert listed.returncode in (0, 1), listed.stderr
    return {name for name in listed.stdout.split("\n") if name and not name.endswith(".md") and not re.search(r"(^|/)(tests?|fixtures|node_modules)/", name)}


def test_every_file_that_sends_a_stack_policy_is_listed() -> None:
    assert stack_policy_senders() == set(STACK_POLICY_SENDERS)


@pytest.mark.parametrize(("sender", "proof"), sorted(STACK_POLICY_SENDERS.items()))
def test_a_sender_is_tested_against_a_service_that_refuses_an_unknown_logical_id(sender: str, proof: str) -> None:
    # a sentence written over two lines of source is one sentence
    text = re.sub(r'"\s+f?"', "", (REPO / proof).read_text(encoding="utf-8"))
    assert pathlib.PurePosixPath(sender).name in text
    assert UNKNOWN_LOGICAL_ID in text and "ValidationError" in text and "SetStackPolicy" in text


def test_the_scan_sees_each_way_a_stack_policy_is_sent() -> None:
    for sent in (
        "cfn.set_stack_policy(StackName=stack, StackPolicyBody=body)",
        "client.create_stack(StackName=name, StackPolicyURL=url)",
        "cfn.update_stack(StackName=name, StackPolicyDuringUpdateBody=body)",
        "aws cloudformation set-stack-policy --stack-name host",
        "aws cloudformation create-stack --stack-name host --stack-policy-body file://policy.json",
    ):
        assert re.search(SENDS_A_STACK_POLICY, sent), sent
    # an IAM action in a permission list, and reading the policy, send none
    for other in ('"cloudformation:SetStackPolicy"', "cfn.get_stack_policy(StackName=stack)"):
        assert not re.search(SENDS_A_STACK_POLICY, other), other


def test_there_are_templates_to_read() -> None:
    names = {path.relative_to(REPO).as_posix() for path in templates()}
    assert {"platform/network/network.yaml", "platform/buildhost/buildhost.yaml", "launchpad/infra/ec2/launchpad-cn-ec2.yaml"} <= names


@pytest.mark.parametrize("path", templates(), ids=lambda path: path.relative_to(REPO).as_posix())
def test_every_security_group_description_is_one_ec2_accepts(path: pathlib.Path) -> None:
    assert problems(yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)) == []  # noqa: S506 - a SafeLoader subclass


def test_the_check_sees_what_ec2_refuses() -> None:
    template = yaml.load(
        """
Resources:
  Group:
    Type: AWS::EC2::SecurityGroup
    Properties:
      GroupDescription: !Sub "Hosts of ${EnvName} - no inbound rule"
      SecurityGroupIngress:
        - {IpProtocol: tcp, FromPort: 443, ToPort: 443, CidrIp: 10.0.0.0/16, Description: HTTPS from the VPC's own range}
        - {IpProtocol: tcp, FromPort: 443, ToPort: 443, CidrIp: 10.0.0.0/16, Description: "HTTPS & DNS, from inside"}
        - {IpProtocol: tcp, FromPort: 443, ToPort: 443, SourceSecurityGroupId: !Ref Other, Description: "HTTPS & DNS, from the other group"}
  Rule:
    Type: AWS::EC2::SecurityGroupEgress
    Properties: {GroupId: !Ref Group, IpProtocol: tcp, FromPort: 443, ToPort: 443, CidrIp: 0.0.0.0/0, Description: "To anywhere? yes"}
  Long:
    Type: AWS::EC2::SecurityGroup
    Properties: {GroupDescription: "%s"}
"""
        % ("x" * 256),
        Loader=_Loader,  # noqa: S506
    )
    assert problems(template) == [
        'Group.SecurityGroupIngress[0].Description: EC2 refuses "\'" in "HTTPS from the VPC\'s own range"',
        "Group.SecurityGroupIngress[2].Description: EC2 refuses '&' in 'HTTPS & DNS, from the other group'",
        "Rule.Description: EC2 refuses '?' in 'To anywhere? yes'",
        "Long.GroupDescription: 256 characters, the limit is 255",
    ]
