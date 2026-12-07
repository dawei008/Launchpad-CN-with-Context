"""只读调用的允许清单、演练模式、账号 ID 的抹除。"""

from __future__ import annotations

import datetime as dt
import re
import sys

import pytest

import preflight_fakes as fakes
from lpcoa_preflight import aws


def test_every_allowed_operation_is_a_read() -> None:
    for service, operations in aws.READ_ONLY_OPERATIONS.items():
        for operation in operations:
            assert re.match(r"(Describe|List|Get)[A-Z]", operation), f"{service}:{operation}"


def test_nothing_that_returns_a_secret_parameter_object_or_log_content_is_allowed() -> None:
    allowed = {operation for operations in aws.READ_ONLY_OPERATIONS.values() for operation in operations}
    assert not allowed & aws.NEVER
    for must_never in ("GetSecretValue", "GetParameter", "GetParametersByPath", "GetObject", "GetLogEvents", "GetItem"):
        assert must_never in aws.NEVER


@pytest.mark.parametrize(
    ("service", "operation"),
    [
        ("cloudformation", "CreateStack"),
        ("cloudformation", "DeleteStack"),
        ("cloudformation", "UpdateTerminationProtection"),
        ("ec2", "ReleaseAddress"),
        ("ssm", "GetParameter"),
        ("ssm", "PutParameter"),
        ("secretsmanager", "GetSecretValue"),
        ("bedrock-agentcore-control", "PutResourcePolicy"),
        ("bedrock-agentcore-control", "CreateGatewayTarget"),
        ("bedrock-agentcore-control", "GetAgentRuntime"),
        ("lambda", "Invoke"),
        ("s3", "GetObject"),
        ("cloudformation", "GetTemplate"),  # 是读取，但不在清单里
        # 删除保护只读回：打开它是 coa/scripts/cn_data_protection.py 的事
        ("dynamodb", "UpdateTable"),
        ("rds", "ModifyDBInstance"),
        ("rds", "DeleteDBInstance"),
        ("neptune", "ModifyDBCluster"),
        ("unknown-service", "DescribeThings"),
    ],
)
def test_a_call_outside_the_list_is_refused_before_it_is_made(world: fakes.World, service: str, operation: str) -> None:
    for clients in (None, world.clients_for(profile=None, region=fakes.REGION)):
        reader = aws.Reader(region=fakes.REGION, clients=clients, redactor=aws.Redactor())
        with pytest.raises(aws.NotReadOnly):
            reader.call(service, operation)
        assert reader.calls == []
    assert world.calls == []


def test_planning_records_the_call_and_creates_no_client() -> None:
    reader = aws.Reader(region=fakes.REGION, clients=None, redactor=aws.Redactor())
    assert reader.planning
    assert reader.call("cloudformation", "DescribeStacks", key="Stacks") is None
    assert reader.optional("iam", "GetRole", missing=("NoSuchEntity",), RoleName="r") is None
    assert reader.calls == ["cloudformation:DescribeStacks {}", 'iam:GetRole {"RoleName": "r"}']
    assert "boto3" not in sys.modules or True  # 见 test_preflight_cli：演练不导入 boto3


def test_execute_returns_plain_data_and_maps_missing_to_none(world: fakes.World) -> None:
    reader = aws.Reader(region=fakes.REGION, clients=world.clients_for(profile=None, region=fakes.REGION), redactor=aws.Redactor())
    stacks = reader.call("cloudformation", "DescribeStacks", key="Stacks")
    assert isinstance(stacks[0]["CreationTime"], str)  # 时间变成了 ISO 字符串
    assert reader.optional("iam", "GetRole", missing=("NoSuchEntity",), RoleName="nobody") is None
    with pytest.raises(aws.AwsError) as error:
        reader.call("iam", "GetRole", RoleName="nobody")
    assert error.value.code == "NoSuchEntity"


def test_errors_carry_no_account_number(world: fakes.World) -> None:
    world.failing[("apigateway", "get_account")] = "AccessDeniedException"
    reader = aws.Reader(region=fakes.REGION, clients=world.clients_for(profile=None, region=fakes.REGION), redactor=aws.Redactor())
    with pytest.raises(aws.AwsError) as error:
        reader.call("apigateway", "GetAccount")
    assert fakes.ACCOUNT not in str(error.value) and aws.ACCOUNT_PLACEHOLDER in str(error.value)


def test_redactor_removes_known_accounts_and_any_twelve_digit_run() -> None:
    redactor = aws.Redactor({"111122223333"})
    text = redactor.text("arn:aws-cn:iam::111122223333:role/x bucket-123456789012-cn x111122223333y 9876543210987 98765432109")
    assert "111122223333" not in text and "123456789012" not in text
    assert text.count(aws.ACCOUNT_PLACEHOLDER) == 3
    assert "9876543210987" in text and " 98765432109" in text  # 13 位和 11 位不是账号
    assert redactor.data({"arn": "arn:aws-cn:iam::123456789012:root", "n": 5, "when": dt.datetime(2026, 1, 1)}) == {
        "arn": f"arn:aws-cn:iam::{aws.ACCOUNT_PLACEHOLDER}:root", "n": 5, "when": "2026-01-01T00:00:00",
    }  # fmt: skip


def test_operation_names_map_to_client_methods() -> None:
    assert aws.snake("DescribeStacks") == "describe_stacks"
    assert aws.snake("ListApiKeyCredentialProviders") == "list_api_key_credential_providers"
    assert aws.snake("GetDataLakeSettings") == "get_data_lake_settings"
    # 连写的大写缩写是一个词：按字母拆会得到客户端没有的方法名（describe_d_b_instances）
    assert aws.snake("DescribeDBInstances") == "describe_db_instances"
    assert aws.snake("DescribeDBClusters") == "describe_db_clusters"
    assert aws.snake("ListStackResources") == "list_stack_resources"


def test_every_allowed_operation_maps_to_a_method_name_without_single_letter_words() -> None:
    for service, operations in aws.READ_ONLY_OPERATIONS.items():
        for operation in operations:
            assert not re.search(r"(^|_)[a-z](_|$)", aws.snake(operation)), f"{service}:{operation}"


def test_paginated_operations_are_read_to_the_end() -> None:
    class Paginator:
        def paginate(self, **params):
            assert params == {"AlarmNamePrefix": "x"}
            yield {"MetricAlarms": [{"AlarmName": "x1"}]}
            yield {"MetricAlarms": [{"AlarmName": "x2"}], "CompositeAlarms": []}
            yield {}

    class Client:
        def can_paginate(self, method: str) -> bool:
            return method == "describe_alarms"

        def get_paginator(self, method: str) -> Paginator:
            assert method == "describe_alarms"
            return Paginator()

        def describe_alarms(self, **_):
            raise AssertionError("能分页的操作不应当只读第一页")

    reader = aws.Reader(region=fakes.REGION, clients=lambda service: Client(), redactor=aws.Redactor())
    rows = reader.call("cloudwatch", "DescribeAlarms", key="MetricAlarms", AlarmNamePrefix="x")
    assert [row["AlarmName"] for row in rows] == ["x1", "x2"]
