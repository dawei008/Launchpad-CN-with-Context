"""What the service refuses and no linter sees: an instance's user data that outgrows 16 KB once its parameters are filled in.

EC2 takes 16 KB of user data, measured before it is base64-encoded (EC2 User Guide, the page on instance
user data; AWS::EC2::Instance, UserData). A template's user data is a
``Fn::Sub``: its size is the script plus whatever the parameters hold, so it is decided when the stack is
created, and an instance that is refused rolls the stack back.

Read here: every instance and launch template of the repository's templates and of the templates the two
CDK apps synthesize, with each parameter at the longest value its own rule lets through. A parameter whose
rule sets no bound (a package index address) is taken at ``FREE_TEXT`` bytes; CloudFormation itself takes
4,096 bytes for a parameter value, so that part is a stated allowance, not a proof.
"""

from __future__ import annotations

import pytest
import templates_at_their_longest as longest
from templates_at_their_longest import REPO, Longest

LIMIT = 16 * 1024
#: The length taken for a parameter with no bound of its own: longer than any address or name in use.
FREE_TEXT = 1024
HOSTS = {"platform/buildhost/buildhost.yaml": "Host", "launchpad/infra/ec2/launchpad-cn-ec2.yaml": "Instance"}


def user_data(template: dict) -> list[tuple[str, object]]:
    """(logical id, the UserData value) of every instance and launch template."""
    found = []
    for logical, resource in (template.get("Resources") or {}).items():
        properties = resource.get("Properties") or {}
        if resource.get("Type") == "AWS::EC2::LaunchTemplate":
            properties = properties.get("LaunchTemplateData") or {}
        elif resource.get("Type") not in ("AWS::EC2::Instance", "AWS::AutoScaling::LaunchConfiguration"):
            continue
        if "UserData" in properties:
            found.append((logical, properties["UserData"]))
    return found


def sizes(template: dict) -> dict[str, int | None]:
    """The size in bytes of each user data at its longest; None when the template does not decide the text."""
    reading = Longest(template, free_text=FREE_TEXT)
    found: dict[str, int | None] = {}
    for logical, value in user_data(template):
        text = reading.text(value)
        found[logical] = None if text is None else len(text.encode("utf-8"))
    return found


def problems(template: dict) -> list[str]:
    found = []
    for logical, size in sizes(template).items():
        if size is None:
            found.append(f"{logical}.UserData: computed in a way this check does not read; its size cannot be told")
        elif size > LIMIT:
            found.append(f"{logical}.UserData: {size} bytes with every parameter at its longest, EC2 takes {LIMIT}")
    return found


def test_the_check_sees_user_data_that_outgrows_the_limit() -> None:
    template = longest.parse(
        """
Parameters:
  EnvName: {Type: String, AllowedPattern: "^[a-z][a-z0-9]{0,11}$"}
  Mirror: {Type: String, Default: "https://mirror.example/simple"}
  Secret: {Type: String, AllowedPattern: "^[a-z-]+$", MaxLength: 512}
Conditions:
  Named: !Equals [!Ref EnvName, x]
Resources:
  Bucket:
    Type: AWS::S3::Bucket
    Properties: {BucketName: !Sub "artifacts-${EnvName}"}
  Small:
    Type: AWS::EC2::Instance
    Properties:
      UserData:
        Fn::Base64: !Sub |
          #!/bin/bash
          echo "${EnvName} ${!HOME} 主机" > /etc/host-name
  ByItsParameters:
    Type: AWS::EC2::Instance
    Properties:
      UserData:
        Fn::Base64: !Sub
          - |
            #!/bin/bash
            # %s
            fetch ${Mirror} ${Mirror} ${Mirror} ${Secret} s3://${Bucket}/bundle ${Flag}
          - Flag: !If [Named, "--named", ""]
  ByItsScript:
    Type: AWS::EC2::LaunchTemplate
    Properties:
      LaunchTemplateData:
        UserData: {Fn::Base64: "%s"}
  Undecided:
    Type: AWS::EC2::Instance
    Properties:
      UserData: {Fn::Base64: !Sub "echo ${Small.PrivateIp}"}
  NoUserData:
    Type: AWS::EC2::Instance
    Properties: {ImageId: ami-0123456789abcdef0}
"""
        % ("x" * 12740, "y" * (LIMIT + 1))
    )
    assert sizes(template) == {
        "Small": len('#!/bin/bash\necho "xxxxxxxxxxxx ${HOME} 主机" > /etc/host-name\n'.encode()),
        # a script of under 13 KB; three addresses of 1,024 bytes, a secret name of 512 and a bucket name make it too long
        "ByItsParameters": 16392,
        "ByItsScript": LIMIT + 1,
        "Undecided": None,
    }
    assert problems(template) == [
        "ByItsParameters.UserData: 16392 bytes with every parameter at its longest, EC2 takes 16384",
        "ByItsScript.UserData: 16385 bytes with every parameter at its longest, EC2 takes 16384",
        "Undecided.UserData: computed in a way this check does not read; its size cannot be told",
    ]


@pytest.mark.parametrize("path", longest.templates(), ids=lambda path: path.relative_to(REPO).as_posix())
def test_every_user_data_in_a_template_fits_at_its_longest(path) -> None:
    assert problems(longest.load(path)) == []


def test_the_two_hosts_are_read_and_have_room_to_spare() -> None:
    """The build host and the console host: with every parameter at its longest, and each unbounded one at
    ``FREE_TEXT`` bytes, their user data leaves at least 4,096 bytes — one more parameter value of the
    largest size CloudFormation takes."""
    found = {name: sizes(longest.load(REPO / name)) for name in HOSTS}
    assert {name: list(by_instance) for name, by_instance in found.items()} == {name: [logical] for name, logical in HOSTS.items()}
    assert all(size is not None and size <= LIMIT - 4096 for by_instance in found.values() for size in by_instance.values()), found


@pytest.mark.parametrize("product", ["coa", "launchpad"])
def test_every_user_data_a_cdk_app_synthesizes_fits(product: str) -> None:
    templates = longest.synthesized(product, longest.deployments()[-1])
    assert [f"{stack}: {problem}" for stack, template in templates.items() for problem in problems(template)] == []
