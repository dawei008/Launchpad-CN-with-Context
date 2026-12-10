"""``post 4b`` 认得出“AgentCore 在投递这套环境的网关（或专用 runtime）的应用日志”：那份日志逐条记下查数调用的请求，
提问人的数据令牌在请求里。开着：检查不过；读不到：说“没能确认”，不算过也不算不过；没开：不报。
"""

from __future__ import annotations

import json

import preflight_fakes as fakes
import pytest
from lpcoa_preflight import EXIT_FAILED, EXIT_OK, aws

CHECK = "gateway.application_logs_not_delivered"
GATEWAY_ARN = f"arn:aws-cn:bedrock-agentcore:{fakes.REGION}:{fakes.ACCOUNT}:gateway/launchpad-gw-v3-bbbbbbbbbb"
#: 默认部署的那个网关：名字是这套环境的网关名的开头
OTHER_GATEWAY_ARN = f"arn:aws-cn:bedrock-agentcore:{fakes.REGION}:{fakes.ACCOUNT}:gateway/launchpad-gw-aaaaaaaaaa"
DESTINATION = f"arn:aws-cn:logs:{fakes.REGION}:{fakes.ACCOUNT}:delivery-destination:gw-logs-dest"


def _source(name: str, arn: str, log_type: str = "APPLICATION_LOGS") -> dict:
    return {"name": name, "resourceArns": [arn], "service": "bedrock-agentcore", "logType": log_type}


def _delivery(name: str, kind: str = "CWL", ident: str = "d-1") -> dict:
    return {"id": ident, "deliverySourceName": name, "deliveryDestinationType": kind, "deliveryDestinationArn": DESTINATION}


@pytest.fixture
def post_4b(invoke, env_file):
    def _run(**changes: str | None):
        code, result, said = invoke("post", "4b", "--env-file", env_file(**changes), "--execute", "--profile", "p", cloud=True)
        return code, result, said

    return _run


def _row(result: dict) -> dict | None:
    return next((item for item in result["checks"] if item["id"] == CHECK), None)


def _everything(said: str, result: dict) -> str:
    return said + json.dumps(result, ensure_ascii=False)


def test_a_gateway_whose_application_logs_are_delivered_fails_the_check(post_4b, world) -> None:
    world.delivery_sources = [_source("gw-traces", GATEWAY_ARN, "TRACES"), _source("gw-logs", GATEWAY_ARN)]
    world.deliveries = [_delivery("gw-traces", "XRAY", "d-0"), _delivery("gw-logs")]
    code, result, said = post_4b()
    row = _row(result)
    assert code == EXIT_FAILED and row["ok"] is False
    assert f"没过的：{CHECK}" in said
    assert "数据令牌" in row["expected"]
    assert row["actual"] == [{"资源": "网关", "投递": "d-1", "投递源": "gw-logs", "目标类型": "CWL", "投递目标": "gw-logs-dest"}]
    assert result["unconfirmed"] == []
    assert fakes.ACCOUNT not in _everything(said, result)


def test_a_delivery_on_the_dedicated_runtime_fails_it_too(post_4b, world) -> None:
    """AgentCore 的文档写明 runtime 的应用日志带请求体；投递源点的可以是 runtime，也可以是它的端点。"""
    for arn in (fakes.RUNTIME_ARN, f"{fakes.RUNTIME_ARN}/runtime-endpoint/DEFAULT"):
        world.delivery_sources, world.deliveries = [_source("rt-logs", arn)], [_delivery("rt-logs", "S3")]
        code, result, _ = post_4b()
        assert code == EXIT_FAILED and [item["资源"] for item in _row(result)["actual"]] == ["专用 runtime"]
    # 这个变量还没填的时候（从零部署，专用 runtime 还没记下来）只看网关
    assert post_4b(LPCOA_SERVICE_RUNTIME_ARN=None, LPCOA_SERVICE_RUNTIME_NAME=None)[0] == EXIT_OK


@pytest.mark.parametrize(
    ("sources", "deliveries"),
    [
        ([], []),
        ([_source("gw-traces", GATEWAY_ARN, "TRACES")], [_delivery("gw-traces", "XRAY")]),
        ([_source("other", OTHER_GATEWAY_ARN)], [_delivery("other")]),
        ([_source("longer", GATEWAY_ARN + "x")], [_delivery("longer")]),
        # 只有投递源、没有投递：什么都没有记
        ([_source("gw-logs", GATEWAY_ARN)], []),
    ],
    ids=["nothing", "traces-only", "another-gateway", "longer-id", "source-without-delivery"],
)
def test_a_gateway_without_such_a_delivery_passes_and_says_nothing(post_4b, world, sources, deliveries) -> None:
    world.delivery_sources, world.deliveries = sources, deliveries
    code, result, said = post_4b()
    assert code == EXIT_OK and _row(result)["ok"] is True and _row(result)["actual"] == []
    assert result["unconfirmed"] == [] and "没能确认" not in said


@pytest.mark.parametrize("method", ["describe_delivery_sources", "describe_deliveries"])
def test_a_read_that_is_refused_is_said_as_unconfirmed_and_stops_nothing(post_4b, world, method) -> None:
    """挂着上一版最小权限策略的部署身份没有这两个动作：不能把这样的环境挡住，也不能说成“没有开”。"""
    world.delivery_sources, world.deliveries = [_source("gw-logs", GATEWAY_ARN)], [_delivery("gw-logs")]
    world.failing[("logs", method)] = "AccessDeniedException"
    code, result, said = post_4b()
    assert code == EXIT_OK and _row(result) is None
    (entry,) = result["unconfirmed"]
    assert entry["id"] == CHECK and "AccessDeniedException" in entry["reason"]
    assert "不等于没有开" in entry["reason"] and "describe-delivery-sources" in entry["reason"]
    assert f"没能确认的：{CHECK}" in said
    assert fakes.ACCOUNT not in _everything(said, result)


def test_the_plan_lists_the_read_and_issues_nothing(invoke, env_file) -> None:
    code, result, _ = invoke("post", "4b", "--env-file", env_file())
    assert code == EXIT_OK
    assert any(call.startswith("logs:DescribeDeliverySources ") for call in result["calls"])
    assert any("logs:DescribeDeliveries" in note for note in result["follow_up_calls"])


def test_the_two_reads_return_configuration_only() -> None:
    """清单里新加的两个操作只读投递的配置；读日志内容的操作仍然一个也不在。"""
    assert {"DescribeDeliverySources", "DescribeDeliveries"} <= aws.READ_ONLY_OPERATIONS["logs"]
    assert not {"GetLogEvents", "FilterLogEvents", "StartQuery", "GetQueryResults", "GetLogRecord"} & aws.READ_ONLY_OPERATIONS["logs"]
