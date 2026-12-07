# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The whole-deployment teardown the federation provisioner runs as the creator.

A stand-in account keeps catalogs, Lake Formation registrations, connections and
grants, and answers the way Glue and Lake Formation do: a catalog is dropped only
by a principal holding DROP on it, and a connection is not deleted while its
catalog exists.
"""

from __future__ import annotations

from unittest.mock import patch

import coa_sources.database.connectors.glue_connection_provisioner as prov
import coa_sources.database.pipeline.federation_handler  # noqa: F401
import pytest
from botocore.exceptions import ClientError

pytestmark = pytest.mark.unit

HANDLER = "coa_sources.database.pipeline.federation_handler"
ACCOUNT = "123456789012"
CATALOG_ROLE = f"arn:aws:iam::{ACCOUNT}:role/coa-dev-federated-catalog-role"
CONNECTOR_SG = "sg-0connector"
CREATOR_ROLE = f"arn:aws:iam::{ACCOUNT}:role/coa-dev-sources-FederationProvisionerFnS-ABCDEFGH1234"
SERVE_ROLE = f"arn:aws:iam::{ACCOUNT}:role/coa-dev-serve-runtime"
OURS_A = "coadevds_00000000000000aa"
OURS_B = "coadevds_00000000000000bb"


def _error(code: str, message: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def _not_found(operation: str) -> ClientError:
    return _error("EntityNotFoundException", "not found", operation)


class Account:
    """Glue and Lake Formation as the calling role sees them."""

    def __init__(self) -> None:
        self.catalogs: set[str] = set()
        self.connections: dict[str, dict] = {}
        self.registrations: dict[str, str] = {}  # connection ARN -> role
        self.drop_holders: dict[str, set[str]] = {}  # catalog -> principals holding DROP
        self.caller = CREATOR_ROLE
        self.caller_is_lake_admin = True
        self.native: dict[str, set[str]] = {}  # principal -> databases it holds a native grant on
        self.other_permissions: list[dict] = []
        self.page_size = 1000
        self.failing: dict[str, ClientError] = {}  # operation -> error to raise
        self.calls: list[tuple[str, str]] = []

    def source(self, name: str, *, role: str = CATALOG_ROLE, sg: str = CONNECTOR_SG, creator: str = CREATOR_ROLE):
        self.catalogs.add(name)
        self.drop_holders[name] = {creator}
        self.connections[name] = {
            "Name": name,
            "ConnectionProperties": {"ROLE_ARN": role},
            "PhysicalConnectionRequirements": {"SecurityGroupIdList": [sg]},
        }
        self.registrations[self.connection_arn(name)] = role

    @staticmethod
    def connection_arn(name: str) -> str:
        return f"arn:aws:glue:us-east-1:{ACCOUNT}:connection/{name}"

    def left(self, name: str) -> list[str]:
        kinds = []
        if name in self.catalogs:
            kinds.append("catalog")
        if self.connection_arn(name) in self.registrations:
            kinds.append("registration")
        if name in self.connections:
            kinds.append("connection")
        return kinds

    def _call(self, operation: str, target: str) -> None:
        self.calls.append((operation, target))
        if operation in self.failing:
            raise self.failing[operation]

    # Glue
    def get_connection(self, *, Name, HidePassword=False):
        self._call("GetConnection", Name)
        if Name not in self.connections:
            raise _not_found("GetConnection")
        return {"Connection": self.connections[Name]}

    def get_catalog(self, *, CatalogId):
        self._call("GetCatalog", CatalogId)
        if CatalogId not in self.catalogs:
            raise _not_found("GetCatalog")
        return {"Catalog": {"Name": CatalogId}}

    def delete_catalog(self, *, CatalogId):
        self._call("DeleteCatalog", CatalogId)
        if CatalogId not in self.catalogs:
            raise _not_found("DeleteCatalog")
        if self.caller not in self.drop_holders.get(CatalogId, set()):
            raise _error(
                "AccessDeniedException",
                "Insufficient Lake Formation permission(s): Required Drop on Catalog",
                "DeleteCatalog",
            )
        self.catalogs.discard(CatalogId)

    def delete_connection(self, *, ConnectionName):
        self._call("DeleteConnection", ConnectionName)
        if ConnectionName not in self.connections:
            raise _not_found("DeleteConnection")
        if ConnectionName in self.catalogs:
            raise _error("InvalidInputException", "federated resources associated with connection", "DeleteConnection")
        del self.connections[ConnectionName]

    # Lake Formation
    def describe_resource(self, *, ResourceArn):
        self._call("DescribeResource", ResourceArn)
        if ResourceArn not in self.registrations:
            raise _not_found("DescribeResource")
        return {"ResourceInfo": {"ResourceArn": ResourceArn, "RoleArn": self.registrations[ResourceArn]}}

    def deregister_resource(self, *, ResourceArn):
        self._call("DeregisterResource", ResourceArn)
        if ResourceArn not in self.registrations:
            raise _not_found("DeregisterResource")
        del self.registrations[ResourceArn]

    def grant_permissions(self, *, Principal, Resource, Permissions):
        self._call("GrantPermissions", str(Resource))
        if not self.caller_is_lake_admin:
            raise _error("AccessDeniedException", "not a data lake administrator", "GrantPermissions")
        catalog = Resource["Catalog"]["Id"].split(":", 1)[1]
        self.drop_holders.setdefault(catalog, set()).add(Principal["DataLakePrincipalIdentifier"])

    def revoke_permissions(self, *, Principal, Resource, Permissions):
        self._call("RevokePermissions", str(Resource))
        if "Catalog" in Resource:
            catalog = Resource["Catalog"]["Id"].split(":", 1)[1]
            self.drop_holders.get(catalog, set()).discard(Principal["DataLakePrincipalIdentifier"])
            return
        database = Resource.get("Database", {}).get("Name") or Resource["Table"]["DatabaseName"]
        held = self.native.get(Principal["DataLakePrincipalIdentifier"], set())
        if "Database" in Resource:
            held.discard(database)

    def list_permissions(self, *, Principal=None, Resource=None, MaxResults=None, NextToken=None):
        """As Lake Formation answers: a principal without a resource is refused."""
        self._call("ListPermissions", (Principal or {}).get("DataLakePrincipalIdentifier", "everyone"))
        if Principal is not None and Resource is None:
            raise _error(
                "InvalidInputException", "Resource is mandatory if Principal is set in the input.", "ListPermissions"
            )
        assert Principal is None and Resource is None, "only the unfiltered listing is modelled"
        entries = []
        for principal in sorted(self.native):
            holder = {"DataLakePrincipalIdentifier": principal}
            for database in sorted(self.native[principal]):
                entries.append(
                    {
                        "Principal": holder,
                        "Resource": {"Database": {"CatalogId": ACCOUNT, "Name": database}},
                        "Permissions": ["DESCRIBE"],
                    }
                )
                entries.append(
                    {
                        "Principal": holder,
                        "Resource": {"Table": {"CatalogId": ACCOUNT, "DatabaseName": database, "TableWildcard": {}}},
                        "Permissions": ["SELECT", "DESCRIBE"],
                    }
                )
        entries += self.other_permissions
        start = int(NextToken or 0)
        page = {"PrincipalResourcePermissions": entries[start : start + self.page_size]}
        if start + self.page_size < len(entries):
            page["NextToken"] = str(start + self.page_size)
        return page


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("RESOURCE_PREFIX", "coa-dev-")
    monkeypatch.setenv("SOURCES_TABLE", "sources")
    monkeypatch.setattr(prov, "_READ_BACK_PAUSE_SECONDS", 0)


@pytest.fixture
def account():
    acct = Account()
    with (
        patch.object(prov, "_get_glue", return_value=acct),
        patch.object(prov, "_get_lakeformation", return_value=acct),
        patch.object(prov, "_get_account_id", return_value=ACCOUNT),
        patch.object(prov, "_caller_role_arn", side_effect=lambda: acct.caller),
    ):
        yield acct


def _teardown(names):
    return prov.teardown_federated_resources(
        names, catalog_role_arn=CATALOG_ROLE, connector_security_group_id=CONNECTOR_SG
    )


class TestCreatorDeletesWhatItMade:
    def test_catalog_registration_and_connection_go_and_are_read_back(self, account):
        account.source(OURS_A)
        account.source(OURS_B)

        results = _teardown([OURS_A, OURS_B])

        assert [(r["name"], r["outcome"], r["left"]) for r in results] == [
            (OURS_A, "gone", []),
            (OURS_B, "gone", []),
        ]
        assert account.left(OURS_A) == [] and account.left(OURS_B) == []
        about_a = [c[0] for c in account.calls if c[1] in (OURS_A, Account.connection_arn(OURS_A))]
        deletes = [c for c in about_a if c.startswith(("Delete", "Deregister"))]
        assert deletes == ["DeleteCatalog", "DeregisterResource", "DeleteConnection"]
        # Each of the three is asked for again after the deletes.
        assert sorted(about_a[-3:]) == ["DescribeResource", "GetCatalog", "GetConnection"]

    def test_a_second_run_finds_nothing_and_says_gone(self, account):
        account.source(OURS_A)
        _teardown([OURS_A])
        account.calls.clear()

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "gone"
        assert not [c for c in account.calls if c[0].startswith(("Delete", "Deregister"))]

    def test_a_catalog_of_an_earlier_creator_is_dropped_after_a_self_grant(self, account):
        account.source(OURS_A, creator=f"arn:aws:iam::{ACCOUNT}:role/the-role-before-a-redeploy")

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "gone", result
        assert account.left(OURS_A) == []
        assert ("GrantPermissions", str({"Catalog": {"Id": f"{ACCOUNT}:{OURS_A}"}})) in account.calls

    def test_a_run_that_stopped_after_the_connection_still_drops_catalog_and_registration(self, account):
        account.source(OURS_A)
        del account.connections[OURS_A]

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "gone", result
        assert account.left(OURS_A) == []


class TestDryRun:
    def test_a_dry_run_says_what_exists_and_deletes_nothing(self, account):
        account.source(OURS_A)

        (result,) = prov.teardown_federated_resources(
            [OURS_A], catalog_role_arn=CATALOG_ROLE, connector_security_group_id=CONNECTOR_SG, dry_run=True
        )

        assert (result["outcome"], result["left"]) == ("found", ["catalog", "registration", "connection"])
        assert account.left(OURS_A) == ["catalog", "registration", "connection"]
        assert not [c for c in account.calls if c[0].startswith(("Delete", "Deregister", "Grant"))]

    def test_a_dry_run_still_refuses_what_is_not_this_deployments(self, account):
        account.source(OURS_A, sg="sg-0someoneelse")

        (result,) = prov.teardown_federated_resources(
            [OURS_A], catalog_role_arn=CATALOG_ROLE, connector_security_group_id=CONNECTOR_SG, dry_run=True
        )

        assert result["outcome"] == "refused"

    def test_a_dry_run_of_something_already_gone_says_gone(self, account):
        (result,) = prov.teardown_federated_resources(
            [OURS_A], catalog_role_arn=CATALOG_ROLE, connector_security_group_id=CONNECTOR_SG, dry_run=True
        )

        assert result["outcome"] == "gone"


class TestOnlyThisDeploymentsResources:
    @pytest.mark.parametrize(
        "name",
        ["coadev1ds_00000000000000aa", "otherds_00000000000000aa", "coadevds_zz", "coadevds_00000000000000aa/x", ""],
    )
    def test_a_name_outside_the_window_is_refused(self, account, name):
        account.source(name)
        account.calls.clear()

        (result,) = _teardown([name])

        assert result["outcome"] == "refused"
        assert account.calls == []
        assert account.left(name) == ["catalog", "registration", "connection"]

    def test_a_connection_with_another_role_is_refused(self, account):
        account.source(OURS_A, role=f"arn:aws:iam::{ACCOUNT}:role/coa-dev1-federated-catalog-role")

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "refused"
        assert "role" in result["reason"]
        assert account.left(OURS_A) == ["catalog", "registration", "connection"]

    def test_a_connection_outside_the_connector_security_group_is_refused(self, account):
        account.source(OURS_A, sg="sg-0someoneelse")

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "refused"
        assert account.left(OURS_A) == ["catalog", "registration", "connection"]

    def test_a_catalog_with_neither_connection_nor_registration_is_refused(self, account):
        account.catalogs.add(OURS_A)

        (result,) = _teardown([OURS_A])

        assert (result["outcome"], result["left"]) == ("refused", ["catalog"])
        assert OURS_A in account.catalogs

    def test_a_registration_under_another_role_is_refused(self, account):
        account.source(OURS_A)
        del account.connections[OURS_A]
        account.registrations[Account.connection_arn(OURS_A)] = f"arn:aws:iam::{ACCOUNT}:role/someone-else"

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "refused"
        assert account.left(OURS_A) == ["catalog", "registration"]


class TestWhatCannotBeDeletedIsReported:
    def test_a_catalog_that_cannot_be_dropped_keeps_its_registration_and_connection(self, account):
        account.source(OURS_A, creator="someone-else")
        account.caller_is_lake_admin = False

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "left"
        assert result["left"] == ["catalog", "registration", "connection"]
        assert "Required Drop on Catalog" in result["reason"]
        assert not [c for c in account.calls if c[0] in ("DeregisterResource", "DeleteConnection")]

    def test_one_failure_does_not_stop_the_next_name(self, account):
        account.source(OURS_A, creator="someone-else")
        account.caller_is_lake_admin = False
        account.source(OURS_B)

        results = _teardown([OURS_A, OURS_B])

        assert [r["outcome"] for r in results] == ["left", "gone"]

    def test_a_connection_glue_will_not_delete_is_reported_with_the_error(self, account):
        account.source(OURS_A)
        account.failing["DeleteConnection"] = _error("InternalServiceException", "try later", "DeleteConnection")

        (result,) = _teardown([OURS_A])

        assert (result["outcome"], result["left"]) == ("left", ["connection"])
        assert "try later" in result["reason"]

    def test_a_lookup_that_fails_is_not_read_as_gone(self, account):
        account.source(OURS_A)
        account.failing["GetConnection"] = _error("ThrottlingException", "slow down", "GetConnection")

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "left"
        assert "slow down" in result["reason"]
        assert account.left(OURS_A) == ["catalog", "registration", "connection"]

    def test_a_read_back_that_fails_is_not_read_as_gone(self, account):
        account.source(OURS_A)
        account.failing["GetCatalog"] = _error("ThrottlingException", "slow down", "GetCatalog")

        (result,) = _teardown([OURS_A])

        assert result["outcome"] == "left"
        assert "catalog" in result["left"]


class TestNativeGrants:
    def test_every_native_grant_of_the_query_role_is_taken_back_and_read_back(self, account):
        account.native[SERVE_ROLE] = {"sales", "ops"}
        account.native["someone-else"] = {"sales"}

        result = prov.revoke_native_grants(SERVE_ROLE)

        assert result == {"principal": SERVE_ROLE, "revoked": ["ops", "sales"], "left": [], "reason": ""}
        assert account.native == {SERVE_ROLE: set(), "someone-else": {"sales"}}
        assert account.calls[-1][0] == "ListPermissions"

    def test_the_listing_names_no_principal_because_the_service_refuses_one_without_a_resource(self, account):
        account.native[SERVE_ROLE] = {"sales"}

        result = prov.revoke_native_grants(SERVE_ROLE)

        assert result["left"] == [] and result["revoked"] == ["sales"], result
        assert {target for operation, target in account.calls if operation == "ListPermissions"} == {"everyone"}

    def test_grants_on_a_later_page_of_the_listing_are_found(self, account):
        account.native["a-role-that-sorts-first"] = {"theirs1", "theirs2", "theirs3"}
        account.native[SERVE_ROLE] = {"sales", "ops"}
        account.page_size = 3

        result = prov.revoke_native_grants(SERVE_ROLE)

        assert result["revoked"] == ["ops", "sales"]
        assert account.native["a-role-that-sorts-first"] == {"theirs1", "theirs2", "theirs3"}

    def test_a_dry_run_lists_what_is_held_and_revokes_nothing(self, account):
        account.native[SERVE_ROLE] = {"sales"}

        result = prov.revoke_native_grants(SERVE_ROLE, dry_run=True)

        assert (result["revoked"], result["left"]) == ([], ["sales"])
        assert "dry run" in result["reason"]
        assert not [c for c in account.calls if c[0] == "RevokePermissions"]

    def test_tables_are_revoked_before_their_database(self, account):
        account.native[SERVE_ROLE] = {"sales"}

        prov.revoke_native_grants(SERVE_ROLE)

        revokes = [c[1] for c in account.calls if c[0] == "RevokePermissions"]
        assert ["Table" in r for r in revokes] == [True, False]

    def test_grants_in_a_nested_catalog_and_other_shapes_are_left_alone(self, account):
        holder = {"DataLakePrincipalIdentifier": SERVE_ROLE}
        account.other_permissions = [
            {
                "Principal": holder,
                "Resource": {"Database": {"CatalogId": f"{ACCOUNT}:{OURS_A}", "Name": "public"}},
                "Permissions": ["DESCRIBE"],
            },
            {
                "Principal": holder,
                "Resource": {"DataLocation": {"ResourceArn": "arn:aws:s3:::bucket"}},
                "Permissions": ["DATA_LOCATION_ACCESS"],
            },
        ]

        result = prov.revoke_native_grants(SERVE_ROLE)

        assert (result["revoked"], result["left"]) == ([], [])
        assert not [c for c in account.calls if c[0] == "RevokePermissions"]

    def test_a_grant_that_stays_is_reported(self, account):
        account.native[SERVE_ROLE] = {"sales"}
        account.failing["RevokePermissions"] = _error("AccessDeniedException", "no", "RevokePermissions")

        result = prov.revoke_native_grants(SERVE_ROLE)

        assert result["left"] == ["sales"]

    def test_a_listing_that_lags_behind_an_accepted_revoke_is_asked_again(self, account, monkeypatch):
        account.native[SERVE_ROLE] = {"sales"}
        real = account.revoke_permissions
        lagging = {"lists": 0}

        def revoke(**kwargs):  # accepted, and visible in the listing only at its third reading
            account._call("RevokePermissions", str(kwargs["Resource"]))

        def listing(**kwargs):
            lagging["lists"] += 1
            if lagging["lists"] == 3:
                account.native[SERVE_ROLE] = set()
            return Account.list_permissions(account, **kwargs)

        monkeypatch.setattr(account, "revoke_permissions", revoke)
        monkeypatch.setattr(account, "list_permissions", listing)

        result = prov.revoke_native_grants(SERVE_ROLE)

        assert real is not None and result["left"] == [] and result["revoked"] == ["sales"]

    def test_a_listing_that_fails_is_reported_not_read_as_nothing_held(self, account):
        account.native[SERVE_ROLE] = {"sales"}
        account.failing["ListPermissions"] = _error("AccessDeniedException", "cannot list", "ListPermissions")

        result = prov.revoke_native_grants(SERVE_ROLE)

        assert result["left"] == ["?"]
        assert "cannot list" in result["reason"]


class TestHandlerEntry:
    @pytest.fixture(autouse=True)
    def _handler_env(self, monkeypatch):
        import coa_sources.database.pipeline.federation_handler as mod

        monkeypatch.setattr(mod, "FEDERATED_CATALOG_ROLE_ARN", CATALOG_ROLE)
        monkeypatch.setenv("CONNECTOR_SECURITY_GROUP_ID", CONNECTOR_SG)
        self.mod = mod

    def test_the_teardown_call_deletes_and_answers_per_name(self, account):
        account.source(OURS_A)

        answer = self.mod.handler({"action": "teardown_federated", "names": [OURS_A]})

        assert answer == {
            "teardown": {"version": 1, "federated": [{"name": OURS_A, "outcome": "gone", "left": [], "reason": ""}]}
        }
        assert account.left(OURS_A) == []

    def test_native_grants_are_revoked_when_asked_for(self, account):
        account.native[SERVE_ROLE] = {"sales"}

        with patch(f"{HANDLER}._query_role_for_teardown", return_value=(SERVE_ROLE, "")):
            answer = self.mod.handler({"action": "teardown_federated", "names": [], "nativeGrants": True})

        assert answer["teardown"]["nativeGrants"]["revoked"] == ["sales"]
        assert account.native[SERVE_ROLE] == set()

    def test_the_call_can_be_made_as_a_dry_run(self, account):
        account.source(OURS_A)
        account.native[SERVE_ROLE] = {"sales"}

        with patch(f"{HANDLER}._query_role_for_teardown", return_value=(SERVE_ROLE, "")):
            answer = self.mod.handler(
                {"action": "teardown_federated", "names": [OURS_A], "nativeGrants": True, "dryRun": True}
            )

        teardown = answer["teardown"]
        assert teardown["dryRun"] is True
        assert teardown["federated"][0]["outcome"] == "found"
        assert teardown["nativeGrants"]["left"] == ["sales"]
        assert account.left(OURS_A) == ["catalog", "registration", "connection"]
        assert account.native[SERVE_ROLE] == {"sales"}

    @pytest.mark.parametrize("flag", ["true", 1, None])
    def test_only_a_true_flag_is_a_dry_run(self, account, flag):
        account.source(OURS_A)

        answer = self.mod.handler({"action": "teardown_federated", "names": [OURS_A], "dryRun": flag})

        assert "dryRun" not in answer["teardown"]
        assert account.left(OURS_A) == []

    def test_a_query_role_that_cannot_be_looked_up_is_reported_not_passed_over(self, account):
        with patch(f"{HANDLER}._query_role_for_teardown", return_value=("", "ssm said no")):
            answer = self.mod.handler({"action": "teardown_federated", "names": [], "nativeGrants": True})

        assert answer["teardown"]["nativeGrants"]["left"] == ["?"]
        assert "ssm said no" in answer["teardown"]["nativeGrants"]["reason"]

    def test_a_query_role_whose_parameter_is_deleted_holds_the_teardown_up_no_longer(self, account):
        # The serve stack owns the parameter and is deleted before the sources stack: a second
        # run finds this function still there and the parameter gone.
        with patch(f"{HANDLER}._query_role_for_teardown", return_value=("", "")):
            answer = self.mod.handler({"action": "teardown_federated", "names": [], "nativeGrants": True})

        grants = answer["teardown"]["nativeGrants"]
        assert (grants["principal"], grants["left"]) == ("", [])
        assert "parameter" in grants["reason"]

    def test_the_parameter_lookup_tells_deleted_from_unreadable(self, monkeypatch):
        class Ssm:
            def __init__(self, outcome):
                self.outcome = outcome

            def get_parameter(self, *, Name):
                if isinstance(self.outcome, Exception):
                    raise self.outcome
                return {"Parameter": {"Value": self.outcome}}

        monkeypatch.setattr(self.mod, "CONSUMER_QUERY_ROLE_SSM_PARAM", "/coa/dev/serve/runtime-role-arn")
        monkeypatch.setattr(self.mod, "_ssm", Ssm(f" {SERVE_ROLE}\n"))
        assert self.mod._query_role_for_teardown() == (SERVE_ROLE, "")
        monkeypatch.setattr(self.mod, "_ssm", Ssm(_error("ParameterNotFound", "gone", "GetParameter")))
        assert self.mod._query_role_for_teardown() == ("", "")
        monkeypatch.setattr(self.mod, "_ssm", Ssm(_error("AccessDeniedException", "ssm said no", "GetParameter")))
        role, why = self.mod._query_role_for_teardown()
        assert role == "" and "ssm said no" in why

    @pytest.mark.parametrize("names", [None, "coadevds_00000000000000aa", [1], [OURS_A] * 26])
    def test_a_malformed_call_is_refused_whole(self, account, names):
        account.source(OURS_A)

        with pytest.raises(ValueError):
            self.mod.handler({"action": "teardown_federated", "names": names})

        assert account.left(OURS_A) == ["catalog", "registration", "connection"]

    def test_a_scan_pipeline_event_is_not_a_teardown(self, account):
        account.source(OURS_A)

        with patch(f"{HANDLER}._get_dao") as dao:
            dao.return_value.get.return_value = {}
            self.mod.handler(
                {"datasourceId": "DS#x", "namespaceId": "ns", "action": "teardown_federated", "names": [OURS_A]}
            )

        assert account.left(OURS_A) == ["catalog", "registration", "connection"]
