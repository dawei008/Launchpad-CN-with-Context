# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""JDBC connector: a source configuration without ``region`` uses the region the code runs in.

Reading the credential secret in ``us-east-1`` whenever the configuration carries
no region looks for the secret in the wrong place in another region (and always in
the China partition, which has no ``us-east-1``). Both places that fetch credentials
take the region from the run-time environment, through the project's one resolver;
an explicit ``region`` in the configuration wins.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_sources.database.connectors.jdbc import JdbcConnector

pytestmark = pytest.mark.unit

_SECRET = "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:db-creds"


class _Stop(Exception):
    """Raised by the patched credential fetch: the test only needs its arguments."""


def _config(**extra: str) -> dict[str, object]:
    return {
        "host": "db.example.com",
        "port": 5432,
        "engine": "POSTGRESQL",
        "database_name": "testdb",
        "credential_secret_arn": _SECRET,
        **extra,
    }


def _region_used_by_test_connection(config: dict[str, object]) -> str:
    connector = JdbcConnector()
    with (
        patch("coa_sources.database.connectors.jdbc.socket.create_connection"),
        patch.object(connector, "_fetch_credentials", side_effect=ValueError("stop")) as fetch,
    ):
        connector.test_connection(config)
    return str(fetch.call_args.args[1])


def _region_used_by_discovery(config: dict[str, object]) -> str:
    connector = JdbcConnector()
    with patch.object(connector, "_fetch_credentials", side_effect=_Stop()) as fetch, pytest.raises(_Stop):
        connector.discover_metadata(config)
    return str(fetch.call_args.args[1])


@pytest.mark.parametrize("region_used", [_region_used_by_test_connection, _region_used_by_discovery])
class TestRegionOfTheCredentialSecret:
    def test_without_a_region_in_the_configuration_it_is_the_run_time_region(
        self, region_used, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
        assert region_used(_config()) == "cn-northwest-1"

    def test_the_default_region_variable_is_used_when_aws_region_is_absent(
        self, region_used, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
        assert region_used(_config()) == "eu-central-1"

    def test_an_explicit_region_in_the_configuration_wins(self, region_used, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_REGION", "cn-northwest-1")
        assert region_used(_config(region="cn-north-1")) == "cn-north-1"

    def test_with_no_region_anywhere_the_region_is_us_east_1(
        self, region_used, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
        assert region_used(_config()) == "us-east-1"
