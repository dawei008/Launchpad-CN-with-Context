import pytest
from coa_entry.backends import BackendRegistry

from .fakes import MCP_ARN, REGION, SERVE_ARN

PREFIX = "/coa/dev/entry"


def registry(values: dict[str, str], **kwargs) -> tuple[BackendRegistry, list[list[str]]]:
    calls: list[list[str]] = []

    def reader(names: list[str]) -> dict[str, str]:
        calls.append(names)
        if "boom" in values:
            raise RuntimeError("ssm unavailable")
        return {name: values[name] for name in names if name in values}

    return BackendRegistry(reader=reader, prefix=PREFIX, region=REGION, **kwargs), calls


async def test_reads_exactly_the_three_parameters_of_the_contract() -> None:
    reg, calls = registry({})
    await reg.refresh()
    assert calls == [[f"{PREFIX}/api-invoke-url", f"{PREFIX}/serve-runtime-arn", f"{PREFIX}/mcp-runtime-arn"]]
    assert reg.current.api_invoke_url is None and reg.current.serve_runtime_arn is None


async def test_values_are_validated_and_normalised() -> None:
    values = {
        f"{PREFIX}/api-invoke-url": "https://abc123-vpce-0f1e2d.execute-api.cn-northwest-1.example.test/prod/ ",
        f"{PREFIX}/serve-runtime-arn": SERVE_ARN,
        f"{PREFIX}/mcp-runtime-arn": MCP_ARN,
    }
    reg, _ = registry(values)
    await reg.refresh()
    assert reg.current.api_invoke_url == "https://abc123-vpce-0f1e2d.execute-api.cn-northwest-1.example.test/prod"
    assert reg.current.serve_runtime_arn == SERVE_ARN
    assert reg.current.mcp_runtime_arn == MCP_ARN


@pytest.mark.parametrize(
    "arn",
    [
        "not-an-arn",
        SERVE_ARN.replace(REGION, "us-east-1"),  # a runtime in another region is not ours to call
        SERVE_ARN.replace("bedrock-agentcore", "lambda"),
        SERVE_ARN + "/runtime-endpoint/DEFAULT",
        SERVE_ARN + "?x=1",
        "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/a/../b",
    ],
)
async def test_invalid_runtime_arn_is_treated_as_absent(arn: str) -> None:
    reg, _ = registry({f"{PREFIX}/serve-runtime-arn": arn})
    await reg.refresh()
    assert reg.current.serve_runtime_arn is None


async def test_http_api_url_is_refused_unless_explicitly_allowed() -> None:
    values = {f"{PREFIX}/api-invoke-url": "http://10.0.0.5/prod"}
    strict, _ = registry(values)
    await strict.refresh()
    assert strict.current.api_invoke_url is None
    lax, _ = registry(values, allow_insecure=True)
    await lax.refresh()
    assert lax.current.api_invoke_url == "http://10.0.0.5/prod"


async def test_a_failed_read_keeps_the_last_view_and_a_removed_parameter_clears_it() -> None:
    values = {f"{PREFIX}/serve-runtime-arn": SERVE_ARN}
    reg, _ = registry(values)
    await reg.refresh()
    values["boom"] = "1"
    await reg.refresh()
    assert reg.current.serve_runtime_arn == SERVE_ARN
    del values["boom"], values[f"{PREFIX}/serve-runtime-arn"]
    await reg.refresh()
    assert reg.current.serve_runtime_arn is None


async def test_without_a_prefix_nothing_is_read() -> None:
    calls: list[list[str]] = []
    reg = BackendRegistry(reader=lambda names: calls.append(names) or {}, prefix=None, region=REGION)
    await reg.refresh()
    assert calls == [] and reg.current.api_invoke_url is None


# ── entry-iam mode (docs/cn/interfaces/api-auth.md section 7.4) ───────────────────────────────────────────────

AUTHORIZER = f"arn:aws-cn:lambda:{REGION}:111122223333:function:coa-dev-authorizer"
IAM_LEAVES = [
    "api-invoke-url",
    "serve-runtime-arn",
    "mcp-runtime-arn",
    "authorizer-function-arn",
    "download-bucket-ontology",
    "download-bucket-metric",
]


async def test_entry_iam_reads_four_more_parameters_and_the_default_mode_none_of_them() -> None:
    reg, calls = registry({}, api_auth=True)
    await reg.refresh()
    assert calls == [[f"{PREFIX}/{leaf}" for leaf in IAM_LEAVES]]
    assert (reg.current.authorizer, reg.current.api_gateway, dict(reg.current.download_buckets)) == (None, None, {})

    # In the default mode even present values are neither read nor used.
    everything = {
        f"{PREFIX}/api-invoke-url": f"https://a1b2c3d4e5.execute-api.{REGION}.example.test/prod",
        f"{PREFIX}/authorizer-function-arn": AUTHORIZER,
        f"{PREFIX}/download-bucket-ontology": "coa-dev-ontology-artifacts",
    }
    reg, calls = registry(everything)
    await reg.refresh()
    assert not any("authorizer" in name or "download" in name for name in calls[0])
    assert (reg.current.authorizer, reg.current.api_gateway, dict(reg.current.download_buckets)) == (None, None, {})


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # The API's own host name carries the id; the stage is the path.
        (f"https://a1b2c3d4e5.execute-api.{REGION}.amazonaws.com.cn/prod", ("a1b2c3d4e5", "prod")),
        (f"https://a1b2c3d4e5.execute-api.{REGION}.amazonaws.com.cn/prod/", ("a1b2c3d4e5", "prod")),
        (f"https://a1b2c3d4e5.execute-api.{REGION}.amazonaws.com/v1", ("a1b2c3d4e5", "v1")),
        # Anything else: no API in this mode (503 on /api/ and /files/), never a guess.
        (f"https://vpce-00000000000000001-abcdefgh.execute-api.{REGION}.vpce.amazonaws.com.cn/prod", None),
        (f"https://a1b2c3d4e5-vpce-00000000000000001.execute-api.{REGION}.amazonaws.com.cn/prod", None),
        ("https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com/prod", None),  # another region
        (f"https://a1b2c3d4e5.execute-api.{REGION}.amazonaws.com.cn", None),  # no stage
        (f"https://a1b2c3d4e5.execute-api.{REGION}.amazonaws.com.cn/prod/extra", None),
        (f"https://a1b2c3d4e5.execute-api.{REGION}.vpce.amazonaws.com.cn/prod", None),  # a VPC-endpoint name
        ("https://10.0.3.7/prod", None),
        ("https://api.internal.example/prod", None),
    ],
)
async def test_api_id_and_stage_come_from_the_invoke_url_in_its_host_form_only(
    url: str, expected: tuple[str, str] | None, caplog
) -> None:
    reg, _ = registry({f"{PREFIX}/api-invoke-url": url}, api_auth=True)
    await reg.refresh()
    gateway = reg.current.api_gateway
    if expected is None:
        assert gateway is None
        # The log names the parameter and says what is expected, so the operator knows what to fix.
        record = next(r for r in caplog.records if r.getMessage() == "backend_parameter_invalid")
        assert record.fields["parameter"] == f"{PREFIX}/api-invoke-url"
        assert "private DNS" in record.fields["reason"] and "execute-api" in record.fields["reason"]
    else:
        assert gateway is not None and (gateway.api_id, gateway.stage) == expected
        assert "backend_parameter_invalid" not in caplog.text


async def test_the_same_url_is_fine_in_the_default_mode_which_needs_no_api_id() -> None:
    url = f"https://vpce-00000000000000001-abcdefgh.execute-api.{REGION}.vpce.amazonaws.com.cn/prod"
    reg, _ = registry({f"{PREFIX}/api-invoke-url": url})
    await reg.refresh()
    assert reg.current.api_invoke_url == url and reg.current.api_gateway is None


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws-cn:lambda:cn-north-1:111122223333:function:coa-dev-authorizer",  # another region
        f"arn:aws-cn:lambda:{REGION}:1111:function:coa-dev-authorizer",
        f"arn:aws-cn:lambda:{REGION}:111122223333:layer:coa-dev-authorizer",
        "arn:aws-cn:iam::111122223333:role/coa-dev-authorizer",
        "coa-dev-authorizer",
        "",
    ],
)
async def test_an_authorizer_parameter_that_is_not_a_function_of_this_region_is_absent(arn: str) -> None:
    reg, _ = registry({f"{PREFIX}/authorizer-function-arn": arn}, api_auth=True)
    await reg.refresh()
    assert reg.current.authorizer is None


async def test_the_authorizer_arn_gives_partition_and_account_and_buckets_are_validated() -> None:
    reg, _ = registry(
        {
            f"{PREFIX}/authorizer-function-arn": f" {AUTHORIZER}:live ",
            f"{PREFIX}/download-bucket-ontology": " coa-dev-ontology-artifacts ",
            f"{PREFIX}/download-bucket-metric": "Not_A_Bucket/../x",
        },
        api_auth=True,
    )
    await reg.refresh()
    function = reg.current.authorizer
    assert function is not None
    assert (function.partition, function.region, function.account) == ("aws-cn", REGION, "111122223333")
    assert function.arn == f"{AUTHORIZER}:live"
    assert dict(reg.current.download_buckets) == {"ontology": "coa-dev-ontology-artifacts"}
