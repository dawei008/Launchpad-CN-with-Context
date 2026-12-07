from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from app.core.config import Settings
from app.services import governance

from .conftest import adopt_gateway, ws_ctx


class _NotFound(Exception):
    pass


def _gateway(
    gateway_id: str,
    name: str,
    *,
    engine_arn: str | None = None,
    authorizer: str = "AWS_IAM",
) -> dict:
    value = {
        "gatewayId": gateway_id,
        "gatewayArn": f"arn:aws:bedrock-agentcore:us-west-2:123:gateway/{gateway_id}",
        "gatewayUrl": f"https://{gateway_id}.example.test/mcp",
        "name": name,
        "status": "READY",
        "statusReasons": [],
        "updatedAt": datetime.now(UTC),
        "protocolType": "MCP",
        "authorizerType": authorizer,
        "roleArn": "arn:aws:iam::123:role/gateway",
    }
    if engine_arn:
        value["policyEngineConfiguration"] = {
            "arn": engine_arn,
            "mode": "LOG_ONLY",
        }
    return value


def _control(gateways: list[dict]) -> MagicMock:
    control = MagicMock()
    control.list_gateways.return_value = {
        "items": [
            {
                "gatewayId": gateway["gatewayId"],
                "name": gateway["name"],
                "protocolType": "MCP",
            }
            for gateway in gateways
        ]
    }
    by_id = {gateway["gatewayId"]: gateway for gateway in gateways}

    def get_gateway(gatewayIdentifier: str) -> dict:
        if gatewayIdentifier not in by_id:
            raise _NotFound(gatewayIdentifier)
        return by_id[gatewayIdentifier]

    control.exceptions.ResourceNotFoundException = _NotFound
    control.get_gateway.side_effect = get_gateway
    control.list_gateway_targets.return_value = {"items": []}
    control.list_registry_records.return_value = {"registryRecords": []}
    control.get_policy_engine.return_value = {
        "policyEngineId": "pe-1",
        "policyEngineArn": "arn:engine/pe-1",
        "name": "shared",
        "status": "ACTIVE",
        "updatedAt": datetime.now(UTC),
    }
    return control


def test_the_list_is_the_environments_and_no_tag_is_read_or_written():
    """"Managed" is the ledger's word (`services/gateway_ownership.py`): the workspace's own
    gateway and the ones an administrator adopted. No tag on the cloud resource says it."""
    own, adopted, foreign = (_gateway("own", "launchpad-gw"), _gateway("adopted", "team-gw"),
                             _gateway("foreign", "another-environment-gw"))
    control = _control([own, adopted, foreign])
    adopt_gateway("adopted")
    workspace = ws_ctx({"gateway_id": "own", "gateway_url": own["gatewayUrl"]})
    governance.invalidate_gateway_cache()

    member = governance.list_gateway_views(control, workspace, refresh=True)
    assert [view["id"] for view in member["gateways"]] == ["own", "adopted"]
    assert all(view["managed"] is True for view in member["gateways"])
    assert member["unmanaged_gateways"] == []
    control.list_gateways.assert_not_called()  # the account is not listed for a member
    assert "foreign" not in [call.kwargs.get("gatewayIdentifier")
                             for call in control.get_gateway.call_args_list]

    administrator = governance.list_gateway_views(control, workspace, account=True, refresh=True)
    assert [view["id"] for view in administrator["gateways"]] == ["own", "adopted"]
    assert [(view["id"], view["managed"]) for view in administrator["unmanaged_gateways"]] == [
        ("foreign", False)]
    # the foreign gateway is named from the account's list, never opened
    assert "foreign" not in [call.kwargs.get("gatewayIdentifier")
                             for call in control.get_gateway.call_args_list]
    for write in (control.tag_resource, control.untag_resource, control.update_gateway,
                  control.list_tags_for_resource):
        write.assert_not_called()

    assert governance.gateway_detail(control, "foreign", workspace)["managed"] is False
    assert governance.gateway_detail(control, "adopted", workspace)["managed"] is True


def test_attachability_has_no_oauth_arm_for_custom_jwt_gateways():
    """the CN build writes no `oauth_provider_arn` and no runtime honours an OAuth
    gateway, so a CUSTOM_JWT authorizer is catalog-only even on the workspace's own gateway
    — a stale `oauth_provider_arn` key in the resource map changes nothing."""
    launchpad = _gateway("managed", "launchpad-gw", authorizer="CUSTOM_JWT")
    external = _gateway("external", "partner-gw", authorizer="CUSTOM_JWT")
    control = _control([launchpad, external])
    adopt_gateway("external")
    governance.invalidate_gateway_cache()
    views = governance.list_gateway_views(
        control,
        ws_ctx({
                "gateway_id": "managed",
                "gateway_url": launchpad["gatewayUrl"],
                "oauth_provider_arn": "arn:oauth",  # stale key: must be ignored
                "registry_id": "",
            }),
        refresh=True,
    )["gateways"]
    by_id = {view["id"]: view for view in views}
    unmanaged = {
        "attachable": False,
        "reason": "custom_jwt_provider_unmanaged",
        "auth_type": "oauth",
    }
    assert by_id["managed"]["attachability"] == unmanaged
    assert by_id["managed"]["policy_test_available"] is True  # independent of attachability
    assert by_id["external"]["attachability"] == unmanaged
    assert by_id["external"]["policy_test_available"] is False
    assert "oauth_provider_arn" not in Path(governance.__file__).read_text(encoding="utf-8")


def test_policy_test_availability_requires_configured_gateway_id_and_url():
    launchpad = _gateway("managed", "launchpad-gw", authorizer="CUSTOM_JWT")
    control = _control([launchpad])
    adopt_gateway("managed")  # listed whatever the resource map names as its own

    for resources, expected in [
        (
            {
                "gateway_id": launchpad["gatewayId"],
                "gateway_url": launchpad["gatewayUrl"],
                "registry_id": "",
            },
            True,
        ),
        (
            {
                "gateway_id": launchpad["gatewayId"],
                "gateway_url": "https://different.example.test/mcp",
                "registry_id": "",
            },
            False,
        ),
        (
            {
                "gateway_id": "different",
                "gateway_url": launchpad["gatewayUrl"],
                "registry_id": "",
            },
            False,
        ),
    ]:
        governance.invalidate_gateway_cache()
        [view] = governance.list_gateway_views(
            control,
            ws_ctx(resources),
            refresh=True,
        )["gateways"]
        assert view["policy_test_available"] is expected


def test_external_custom_jwt_detail_offers_token_free_tools_list_template():
    launchpad = _gateway("managed", "launchpad-gw", authorizer="CUSTOM_JWT")
    external = _gateway("external", "partner-gw", authorizer="CUSTOM_JWT")
    iam_gateway = _gateway("iam", "internal-gw")
    control = _control([launchpad, external, iam_gateway])
    settings = Settings(
        resources={
            "gateway_id": "managed",
            "registry_id": "",
        }
    )

    command = governance.gateway_detail(
        control,
        "external",
        ws_ctx(settings.resources),
    )["external_tools_list_command"]
    assert "tools/list" in command
    assert "https://external.example.test/mcp" in command
    # the template must reference an operator-side variable, never a real token
    assert "$GATEWAY_ACCESS_TOKEN" in command

    for gateway_id in ("managed", "iam"):
        assert (
            governance.gateway_detail(
                control,
                gateway_id,
                ws_ctx(settings.resources),
            )["external_tools_list_command"]
            is None
        )


def test_action_discovery_uses_exact_control_plane_names():
    actions = governance.discover_actions(
        [
            {
                "targetId": "t-1",
                "name": "hr",
                "targetConfiguration": {
                    "mcp": {
                        "lambda": {
                            "toolSchema": {
                                "inlinePayload": [
                                    {
                                        "name": "get_employee",
                                        "description": "Get employee",
                                        "inputSchema": {"type": "object"},
                                    }
                                ]
                            }
                        }
                    }
                },
            },
            {
                "targetId": "t-2",
                "name": "facts",
                "targetConfiguration": {
                    "mcp": {
                        "openApiSchema": {
                            "inlinePayload": (
                                '{"paths":{"/facts":{"get":'
                                '{"operationId":"list_facts"}}}}'
                            )
                        }
                    }
                },
            },
        ]
    )
    assert [action["name"] for action in actions] == [
        "facts___list_facts",
        "hr___get_employee",
    ]
    assert all(action["verified"] for action in actions)


def test_launchpad_gateway_detail_shows_aws_iam_clearly():
    """The shared launchpad-gw is always AWS_IAM; gateway_detail's
    generic authorizer_type field already surfaces that with no special-casing
    needed — this pins the display so a future change notices."""
    launchpad = _gateway("managed", "launchpad-gw")  # authorizer defaults to AWS_IAM
    control = _control([launchpad])

    detail = governance.gateway_detail(
        control,
        "managed",
        ws_ctx({
            "gateway_id": "managed",
            "gateway_url": launchpad["gatewayUrl"],
            "registry_id": "",
        }),
    )
    assert detail["authorizer_type"] == "AWS_IAM"
    assert detail["attachability"] == {"attachable": True, "reason": None, "auth_type": "aws_iam"}
    assert detail["authorizer_configuration"] is None


