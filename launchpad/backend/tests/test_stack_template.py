"""scripts/stack_template.py: what a template's property is once its functions are
resolved — and that what it cannot resolve is said, never guessed."""
import pytest

from tests.test_cn_distribution import REPO, module

STACK = {"StackName": "launchpad-cn-ec2-lab",
         "StackId": "arn:aws-cn:cloudformation:cn-northwest-1:123456789012:stack/x/1"}
TEMPLATE = """
Parameters:
  EnvName: {Type: String}
  Names: {Type: CommaDelimitedList, Default: ""}
  Subnets: {Type: "List<AWS::EC2::Subnet::Id>", Default: ""}
Conditions:
  Named: !Not [!Equals [!Ref EnvName, ""]]
  Both: !And [!Condition Named, !Or [!Equals [a, b], !Equals [!Ref EnvName, lab]]]
Resources:
  Role: {Type: AWS::IAM::Role}
  Later: {Type: AWS::IAM::Role}
"""


@pytest.fixture
def st():
    # the module as scripts/host_stack_update.py imports it
    return module(REPO / "scripts/host_stack_update.py").stack_template


@pytest.fixture
def scope(st):
    return st.Scope(template=st.load(TEMPLATE), pseudo=st.pseudo_parameters(STACK),
                    parameters={"EnvName": "lab", "Names": "a, b", "Subnets": ""},
                    resources={"Role": "role-physical"})


def test_the_functions_a_policy_uses_are_resolved(st, scope):
    node = st.load("""
        Arn: !Sub "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/${EnvName}"
        Mapped: !Sub ["${Stem}-b/${!Literal}", {Stem: !Select [0, !Split ["-x", "a-x-y"]]}]
        Joined: !Join ["/", [!Ref "AWS::StackName", !Ref Role]]
        Chosen: !If [Both, yes-both, !Ref "AWS::NoValue"]
        Dropped: !If [Named, !Ref "AWS::NoValue", kept]
        List: [!Ref EnvName, !If [Named, !Ref "AWS::NoValue", x], !Ref Names]
        Empty: !Ref Subnets
        Plain: {Version: "2012-10-17", Count: 3}
    """)
    assert st.resolve(node, scope) == {
        "Arn": "arn:aws-cn:ssm:cn-northwest-1:123456789012:parameter/lab",
        "Mapped": "a-b/${Literal}",
        "Joined": "launchpad-cn-ec2-lab/role-physical",
        "Chosen": "yes-both",
        "List": ["lab", ["a", "b"]],
        "Empty": [],
        "Plain": {"Version": "2012-10-17", "Count": 3},
    }


@pytest.mark.parametrize("text, why", [
    ("!GetAtt Role.Arn", "Fn::GetAtt is not resolved"),
    ("!Sub '${Role.Arn}'", "is an attribute of a resource"),
    ("!Ref Later", "resource Later does not exist yet"),
    ("!Ref Nobody", "is not a parameter, a pseudo parameter or a resource"),
    ("!If [Unknown, a, b]", "condition Unknown is not declared"),
    ("!Sub '${Names}'", "is not a string"),
    ("!ImportValue other-stack", "Fn::ImportValue is not resolved"),
    ("!Ref 'AWS::URLSuffix'", "is not a parameter"),
])
def test_what_is_not_resolved_is_said(st, scope, text, why):
    with pytest.raises(st.Unresolved, match=why):
        st.resolve(st.load(f"Value: {text}"), scope)


def test_a_parameter_without_a_value_is_not_given_one(st, scope):
    del scope.parameters["EnvName"]
    with pytest.raises(st.Unresolved, match="parameter EnvName has no value"):
        st.resolve({"Ref": "EnvName"}, scope)


def test_a_json_template_is_read_as_it_is(st):
    body = {"Resources": {"P": {"Type": "AWS::IAM::Policy",
                                "Properties": {"PolicyName": {"Fn::Sub": "p-${AWS::Region}"}}}}}
    template = st.load(body)
    assert template == body and template is not body
    scope = st.Scope(template=template, parameters={}, pseudo=st.pseudo_parameters(STACK))
    assert st.resolve(template["Resources"]["P"]["Properties"], scope) == {
        "PolicyName": "p-cn-northwest-1"}
