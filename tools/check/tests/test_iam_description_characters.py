"""What the service refuses and no linter sees: the text of an IAM role's or managed policy's description.

IAM takes a role's description from tab, line feed, carriage return, the printable ASCII characters and the
printable upper half of Latin-1 (IAM CreateRole, Description: ``[\\u0009\\u000A\\u000D\\u0020-\\u007E\\u00A1-\\u00FF]*``),
1,000 characters at most. Any other character — a Chinese sentence, a typographic dash or quote — passes
cfn-lint and is refused when the stack creates the role. For a managed policy the API reference
(CreatePolicy, Description) states the 1,000 characters only; the same character set is held here, since
the two descriptions go through the same service.

Read here: every CloudFormation template of the repository, and the templates the two CDK apps synthesize.
"""

from __future__ import annotations

import re

import pytest
import templates_at_their_longest as longest
from templates_at_their_longest import REPO, Longest

LIMIT = 1000
ALLOWED = re.compile(r"[\u0009\u000A\u000D\u0020-\u007E\u00A1-\u00FF]*")
DESCRIBED = ("AWS::IAM::Role", "AWS::IAM::ManagedPolicy")


def problems(template: dict) -> list[str]:
    """Every description of a role or a managed policy that IAM refuses, read at its longest."""
    reading = Longest(template, free_text=0)
    found = []
    for logical, resource in reading.resources.items():
        description = (resource.get("Properties") or {}).get("Description")
        if resource.get("Type") not in DESCRIBED or description is None:
            continue
        text = reading.text(description)
        if text is None:
            found.append(f"{logical}.Description: computed in a way this check does not read ({description!r}); write it as text or as a Fn::Sub")
            continue
        refused = sorted({character for character in text if not ALLOWED.fullmatch(character)})
        if refused:
            found.append(f"{logical}.Description: IAM refuses {' '.join(repr(character) for character in refused)} in {text!r}")
        if len(text) > LIMIT:
            found.append(f"{logical}.Description: {len(text)} characters at its longest, the limit is {LIMIT}")
    return found


def count(template: dict) -> int:
    return sum(
        resource.get("Type") in DESCRIBED and "Description" in (resource.get("Properties") or {})
        for resource in (template.get("Resources") or {}).values()
    )


def test_the_check_sees_what_iam_refuses() -> None:
    template = longest.parse(
        """
Parameters:
  EnvName: {Type: String, AllowedPattern: "^[a-z][a-z0-9]{0,2}$"}
Resources:
  Plain:
    Type: AWS::IAM::Role
    Properties: {Description: !Sub "Host of ${EnvName}: builds, pushes (stack ${AWS::StackName})"}
  Latin:
    Type: AWS::IAM::Role
    Properties: {Description: "Rôle de l'hôte, côté déploiement"}
  Chinese:
    Type: AWS::IAM::Role
    Properties: {Description: !Sub "控制台主机的角色（${EnvName}）"}
  Dash:
    Type: AWS::IAM::ManagedPolicy
    Properties: {Description: "Launchpad host — the roles it makes"}
  Long:
    Type: AWS::IAM::ManagedPolicy
    Properties: {Description: !Sub "${AWS::StackName} %s"}
  Computed:
    Type: AWS::IAM::Role
    Properties: {Description: !GetAtt Plain.Arn}
  NotIam:
    Type: AWS::Lambda::Function
    Properties: {Description: "函数的说明不归这里管"}
  Undescribed:
    Type: AWS::IAM::Role
"""
        % ("y" * 872)
    )
    assert problems(template) == [
        "Chinese.Description: IAM refuses '主' '制' '台' '控' '机' '的' '色' '角' '（' '）' in '控制台主机的角色（xxx）'",
        "Dash.Description: IAM refuses '—' in 'Launchpad host — the roles it makes'",
        "Long.Description: 1001 characters at its longest, the limit is 1000",
        "Computed.Description: computed in a way this check does not read ({'Fn::GetAtt': 'Plain.Arn'}); write it as text or as a Fn::Sub",
    ]
    assert count(template) == 6


@pytest.mark.parametrize("path", longest.templates(), ids=lambda path: path.relative_to(REPO).as_posix())
def test_every_iam_description_in_a_template_is_one_iam_accepts(path) -> None:
    assert problems(longest.load(path)) == []


def test_the_templates_describe_what_this_reads() -> None:
    assert sum(count(longest.load(path)) for path in longest.templates()) == 6


@pytest.mark.parametrize("product, described", [("coa", 4), ("launchpad", 3)])
def test_every_iam_description_a_cdk_app_synthesizes_is_one_iam_accepts(product: str, described: int) -> None:
    deployment = longest.deployments()[-1]
    templates = longest.synthesized(product, deployment)
    assert sum(count(template) for template in templates.values()) >= described
    assert [f"{stack}: {problem}" for stack, template in templates.items() for problem in problems(template)] == []
