# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""An account's grants in the data service end with the account, and an address is handed on without any.

The case: an administrator deletes an account in the console, somebody else applies under the
same login name and is approved with nothing ticked - and would hold the first person's data
role from the first sign-in. The data service grants by the address a token carries, and the
address of an account without a mailbox is made from its login name.

So the functions that end an account or give out an address ask the data service's grants
function first (``grants.py``). Here that function is a stand-in with the real one's
contract (``coa_control_plane/grants/account_grants.py``, whose own tests run it against the
real grant handlers); the Admin API is the fake of ``conftest.py``.
"""

from __future__ import annotations

import io
import json
import logging
from typing import Any

import grants
import pytest

from .test_applications import realm  # noqa: F401 - fixture
from .test_handler import handler_module, secrets_manager  # noqa: F401 - fixtures

FUNCTION = "coa-dev-account-grants"
OWNER = "namespace-owner"


class _NotFound(Exception):
    pass


class Grants:
    """The data service's account-grants function, as the identity stack's functions invoke it."""

    class exceptions:  # noqa: N801 - boto3's spelling
        ResourceNotFoundException = _NotFound

    def __init__(self, keycloak: Any) -> None:
        self.keycloak = keycloak
        # (principal, namespace or None for the platform, role)
        self.held: list[tuple[str, str | None, str]] = []
        self.groups: set[str] = set()  # the principals above that are groups
        self.asked: list[dict[str, Any]] = []
        # which accounts the realm held when each revocation ran: the grants go first
        self.accounts_then: list[set[str]] = []
        self.fail: Exception | None = None
        self.function_error = False
        self.answer: Any = None  # answer every request with this instead
        self.deployed = True
        # raised by the next invocations, one each, before the request is looked at: a
        # connection that could not carry it (the function never saw the request)
        self.not_carried: list[Exception] = []
        self.invocations = 0

    @staticmethod
    def _key(principal: str) -> str:
        """As the data service folds a principal: an address in lower case, anything else as written."""
        return principal.strip().lower() if "@" in principal else principal

    def grant(self, principal: str, role: str, namespace: str | None = None, *, group: bool = False) -> None:
        self.held.append((self._key(principal), namespace, role))
        if group:
            self.groups.add(self._key(principal))

    def revocations(self) -> list[dict[str, Any]]:
        """The requests that took something back (not the read that comes before a delete)."""
        return [event for event in self.asked if event["action"] == "revoke-principal-grants"]

    def of(self, principal: str) -> list[tuple[str | None, str]]:
        return sorted(
            ((ns, role) for who, ns, role in self.held if who == self._key(principal)), key=lambda g: (g[0] or "", g[1])
        )

    def invoke(self, FunctionName: str, InvocationType: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        assert (FunctionName, InvocationType) == (FUNCTION, "RequestResponse")
        self.invocations += 1
        if not self.deployed:
            raise _NotFound("Function not found")
        if self.fail is not None:
            raise self.fail
        if self.not_carried:
            raise self.not_carried.pop(0)
        event = json.loads(Payload)
        self.asked.append(event)
        if self.function_error:
            body = {"errorMessage": "1 of 2 grants could not be revoked", "errorType": "RuntimeError"}
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(body).encode())}
        answer = self._act(event) if self.answer is None else self.answer
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}

    def _act(self, event: dict[str, Any]) -> dict[str, Any]:
        if event["action"] == "list-user-grants":
            assert set(event) == {"action"}
            people = sorted({who for who, _ns, _role in self.held})
            return {
                "principals": [
                    {"principalId": who, "grants": [{"namespaceId": ns, "role": role} for ns, role in self.of(who)]}
                    for who in people
                ],
                "truncated": False,
            }
        leaving = {self._key(p) for p in event.get("principals", [])} - self.groups  # a person's keys, never a group's
        theirs = [g for g in self.held if g[0] in leaving]
        if event["action"] == "list-other-owners":
            assert set(event) == {"action", "principals"}
            owned = sorted({ns for _who, ns, role in theirs if role == OWNER and ns})
            return {
                "owned": [
                    {
                        "namespaceId": ns,
                        "otherOwners": [
                            {"principalType": "Group" if who in self.groups else "User", "principalId": who}
                            for who, n, role in self.held
                            if who not in leaving and n == ns and role == OWNER
                        ],
                    }
                    for ns in owned
                ]
            }
        assert event["action"] == "revoke-principal-grants"
        assert set(event) <= {"action", "principals", "soleOwner", "by"}
        self.accounts_then.append({str(u.get("username")) for u in self.keycloak.users.values()})
        if event["soleOwner"] == "refuse":
            owned = sorted({ns for _who, ns, role in theirs if role == OWNER and ns})
            sole = [
                ns
                for ns in owned
                if not any(who not in leaving and n == ns and role == OWNER for who, n, role in self.held)
            ]
            if sole:
                return {"revoked": 0, "found": len(theirs), "soleOwnerOf": sole, "grants": []}
        self.held = [g for g in self.held if g[0] not in leaving]
        return {"revoked": len(theirs), "found": len(theirs), "soleOwnerOf": [], "grants": []}


@pytest.fixture()
def data(keycloak, monkeypatch) -> Grants:
    fake = Grants(keycloak)
    monkeypatch.setenv(grants.FUNCTION_ENV, FUNCTION)
    monkeypatch.setattr(grants, "_lambda_client", fake)
    return fake


def _apply_and_approve(realm, keycloak, name: str = "zhangsan", **more: Any) -> tuple[str, dict[str, Any]]:  # noqa: F811
    applicant = keycloak.register(name, f"{name}@corp.example")
    answer = realm.applications_handler(
        {"action": "approve-application", "id": applicant, "username": name, **more}, None
    )
    assert answer["approved"] is True
    return applicant, answer


def _delete(realm, user_id: str, username: str = "zhangsan", **more: Any) -> dict[str, Any]:  # noqa: F811
    return realm.applications_handler(
        {"action": "delete-approved-account", "id": user_id, "username": username, **more}, None
    )


ZHANG = "zhangsan@platform.invalid"


class TestALoginNameUsedAgain:
    """End to end at the provider."""

    def test_whoever_is_approved_under_a_deleted_account_s_login_name_holds_none_of_its_grants(
        self,
        realm,  # noqa: F811
        keycloak,
        data,  # noqa: F811
    ):
        first, _ = _apply_and_approve(realm, keycloak)
        # an administrator ticks "create data domains"; an owner gives a role narrowed to tables
        data.grant(ZHANG, "namespace-creator")
        data.grant(ZHANG, "data-analyst", "finance")

        assert _delete(realm, first, by="local-admin")["deleted"] is True
        assert first not in keycloak.users

        # somebody else applies under the same name, and is approved with the dialog's defaults
        second, answer = _apply_and_approve(realm, keycloak)
        assert second != first and answer["email"] == ZHANG
        assert data.of(ZHANG) == []

    def test_grants_left_by_an_account_removed_elsewhere_are_taken_back_when_the_name_is_approved_again(
        self,
        realm,  # noqa: F811
        keycloak,
        data,  # noqa: F811
    ):
        first, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, "namespace-creator")
        data.grant(ZHANG, OWNER, "finance")  # nobody is left to keep the domain for
        del keycloak.users[first]  # deleted in the provider's own console

        _second, answer = _apply_and_approve(realm, keycloak, by="local-admin")

        assert answer["grantsRevoked"] == 2
        assert data.of(ZHANG) == []
        assert data.asked[-1] == {
            "action": "revoke-principal-grants",
            "principals": [ZHANG],
            "soleOwner": "allow",
            "by": "local-admin",
        }


class TestDeletingAnApprovedAccount:
    def test_the_grants_of_its_address_and_of_its_id_go_before_the_account_does(self, realm, keycloak, data, caplog):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        _apply_and_approve(realm, keycloak, "lisi")
        data.grant(ZHANG, "data-analyst", "finance")
        data.grant(account, "data-steward", "finance")  # by the provider's id: the data service honours one
        data.grant("lisi@platform.invalid", "data-analyst", "finance")
        data.asked.clear()

        with caplog.at_level(logging.INFO):
            answer = _delete(realm, account, by="local-admin", grants="revoke")

        assert answer == {
            "id": account,
            "username": "zhangsan",
            "found": True,
            "deleted": True,
            "by": "local-admin",
            "grantsRevoked": 2,
        }
        assert data.asked == [
            # first who else owns what the account owns (nothing: it owns no data domain) ...
            {"action": "list-other-owners", "principals": [ZHANG, account]},
            # ... then the grants
            {
                "action": "revoke-principal-grants",
                "principals": [ZHANG, account],
                "soleOwner": "refuse",
                "by": "local-admin",
            },
        ]
        assert "zhangsan" in data.accounts_then[-1]  # the account was still there when they went
        assert data.of(ZHANG) == [] and data.of(account) == []
        assert data.of("lisi@platform.invalid") == [("finance", "data-analyst")]
        line = json.loads(caplog.records[-1].getMessage())
        assert (line["deleted"], line["grantsRevoked"]) == (True, 2)

    def test_the_only_owner_of_a_data_domain_is_kept_and_the_domains_are_named(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, OWNER, "finance")
        data.grant(ZHANG, OWNER, "sales")
        data.grant(ZHANG, "namespace-creator")
        keycloak.log.clear()

        answer = _delete(realm, account)

        assert answer == {
            "id": account,
            "username": "zhangsan",
            "found": True,
            "deleted": False,
            "soleOwnerOf": ["finance", "sales"],
        }
        assert account in keycloak.users and keycloak.writes() == []
        assert len(data.of(ZHANG)) == 3

        # once each domain has another owner, the account and its grants go
        _apply_and_approve(realm, keycloak, "lisi")
        data.grant("lisi@platform.invalid", OWNER, "finance")
        data.grant("lisi@platform.invalid", OWNER, "sales")
        assert _delete(realm, account)["deleted"] is True
        assert data.of(ZHANG) == [] and account not in keycloak.users

    @pytest.mark.parametrize("how", ["unreachable", "incomplete", "unreadable"])
    def test_while_the_grants_cannot_be_taken_back_the_account_stays(self, realm, keycloak, data, how):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, "data-analyst", "finance")
        if how == "unreachable":
            data.fail = TimeoutError("endpoint")
        elif how == "incomplete":
            data.function_error = True
        else:
            data.answer = {"message": "Internal server error"}
        keycloak.log.clear()

        with pytest.raises(grants.GrantsUnavailable):
            _delete(realm, account)

        assert account in keycloak.users and keycloak.writes() == []

        # asking again once the data service answers finishes it
        data.fail, data.function_error, data.answer = None, False, None
        assert _delete(realm, account)["deleted"] is True
        assert data.of(ZHANG) == []

    def test_an_account_whose_deletion_failed_after_its_grants_went_is_deleted_by_asking_again(
        self,
        realm,  # noqa: F811
        keycloak,
        data,
        monkeypatch,  # noqa: F811
    ):
        import idp_init

        account, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, "data-analyst", "finance")
        real = idp_init.KeycloakAdmin.request

        def failing(self, method, path, *args, **kwargs):
            if method == "DELETE" and path.endswith(f"/users/{account}"):
                raise RuntimeError("the provider did not answer")
            return real(self, method, path, *args, **kwargs)

        monkeypatch.setattr(idp_init.KeycloakAdmin, "request", failing)
        with pytest.raises(RuntimeError, match="did not answer"):
            _delete(realm, account)
        # an account without grants: never grants without an account
        assert account in keycloak.users and data.of(ZHANG) == []

        monkeypatch.setattr(idp_init.KeycloakAdmin, "request", real)
        answer = _delete(realm, account)
        assert (answer["deleted"], answer["grantsRevoked"]) == (True, 0)

    def test_an_account_that_is_not_the_console_s_to_delete_keeps_its_grants(self, realm, keycloak, data):  # noqa: F811
        analyst = next(u for u in keycloak.users.values() if u["username"] == "analyst")
        data.grant("analyst@example.com", "data-analyst", "finance")
        with pytest.raises(ValueError, match="not deleted here"):
            _delete(realm, analyst["id"], "analyst")
        assert data.asked == [] and data.of("analyst@example.com") == [("finance", "data-analyst")]

    def test_names_that_do_not_belong_together_take_nobody_s_grants(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        _apply_and_approve(realm, keycloak, "lisi")
        data.grant("lisi@platform.invalid", "data-analyst", "finance")
        data.asked.clear()
        with pytest.raises(ValueError, match="do not belong to the same account"):
            _delete(realm, account, "lisi")
        assert data.asked == []

    def test_an_account_that_is_gone_has_what_was_left_under_its_names_taken_back(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, OWNER, "finance")
        data.grant(account, "data-analyst", "sales")
        del keycloak.users[account]
        data.asked.clear()

        answer = _delete(realm, account)

        assert answer == {"id": account, "username": "zhangsan", "found": False, "deleted": False, "grantsRevoked": 2}
        assert data.asked == [
            {"action": "revoke-principal-grants", "principals": [account, ZHANG], "soleOwner": "allow"}
        ]
        assert data.of(ZHANG) == [] and data.of(account) == []

    def test_an_id_that_is_gone_does_not_take_the_grants_of_the_account_that_holds_the_name_now(
        self,
        realm,  # noqa: F811
        keycloak,
        data,  # noqa: F811
    ):
        first, _ = _apply_and_approve(realm, keycloak)
        del keycloak.users[first]
        _second, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, "data-analyst", "finance")  # the second person's
        data.asked.clear()

        answer = _delete(realm, first)

        assert (answer["found"], answer["grantsRevoked"]) == (False, 0)
        assert [event["principals"] for event in data.asked] == [[first]]
        assert data.of(ZHANG) == [("finance", "data-analyst")]

    def test_the_key_a_console_sends_says_revoke_or_is_left_out(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak, grants="revoke")
        keycloak.log.clear()
        with pytest.raises(ValueError, match='"grants" is "revoke" or left out'):
            _delete(realm, account, grants="keep")
        assert keycloak.log == [] and data.revocations()[-1]["soleOwner"] == "allow"

    def test_the_administration_function_s_delete_user_takes_them_back_too(self, realm, keycloak, data):  # noqa: F811
        analyst = next(u for u in keycloak.users.values() if u["username"] == "analyst")
        data.grant("analyst@example.com", "data-analyst", "finance")
        data.grant("analyst@example.com", OWNER, "sales")

        with pytest.raises(ValueError, match=r"only owner of 1 data domain\(s\) \(sales\).*nothing was changed"):
            realm.handler({"action": "delete-user", "username": "analyst"}, None)
        assert analyst["id"] in keycloak.users and len(data.of("analyst@example.com")) == 2

        _apply_and_approve(realm, keycloak, "lisi")
        data.grant("lisi@platform.invalid", OWNER, "sales")
        answer = realm.handler({"action": "delete-user", "username": "analyst"}, None)
        assert (answer["deleted"], answer["grantsRevoked"]) == (True, 2)
        assert data.asked[-1]["principals"] == ["analyst@example.com", analyst["id"]]
        assert analyst["id"] not in keycloak.users and data.of("analyst@example.com") == []

    def test_delete_user_for_an_address_nobody_holds_takes_back_what_was_left_there(self, realm, keycloak, data):  # noqa: F811
        data.grant("gone@example.com", OWNER, "finance")
        data.grant(ZHANG, "data-analyst", "finance")
        answer = realm.handler({"action": "delete-user", "email": "Gone@Example.com"}, None)
        assert (answer["deleted"], answer["grantsRevoked"]) == (False, 1)
        answer = realm.handler({"action": "delete-user", "username": "zhangsan"}, None)
        assert (answer["deleted"], answer["grantsRevoked"]) == (False, 1)
        assert data.held == []


class TestGivingOutAnAddress:
    def test_an_approval_that_cannot_take_the_leftovers_back_lets_nobody_in(self, realm, keycloak, data):  # noqa: F811
        applicant = keycloak.register("zhangsan", "zhangsan@corp.example")
        data.grant(ZHANG, "namespace-creator")
        data.fail = TimeoutError("endpoint")
        keycloak.log.clear()

        with pytest.raises(grants.GrantsUnavailable):
            realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)

        assert keycloak.approved("zhangsan") is False and keycloak.writes() == []
        assert not keycloak.users[applicant].get("email")
        listed = realm.applications_handler({"action": "list-applications"}, None)
        assert [item["id"] for item in listed["applications"]] == [applicant]

    def test_an_approval_with_nothing_left_behind_says_so(self, realm, keycloak, data):  # noqa: F811
        _account, answer = _apply_and_approve(realm, keycloak)
        assert answer["grantsRevoked"] == 0

    def test_a_new_account_an_operator_opens_gets_an_address_nobody_s_grants_wait_under(
        self,
        realm,  # noqa: F811
        keycloak,
        data,
        secrets_manager,  # noqa: F811
    ):
        data.grant("wangwu@platform.invalid", "namespace-creator")
        data.grant("zhao.liu@example.com", "data-analyst", "finance")

        plain = realm.handler({"action": "add-user", "username": "wangwu"}, None)
        mailbox = realm.handler({"action": "add-user", "username": "zhaoliu", "email": "zhao.liu@example.com"}, None)

        assert (plain["created"], plain["grantsRevoked"]) == (True, 1)
        assert (mailbox["created"], mailbox["grantsRevoked"]) == (True, 1)
        assert data.held == []
        assert [event["soleOwner"] for event in data.revocations()] == ["allow", "allow"]

    def test_an_account_that_keeps_its_address_is_not_asked_about(self, realm, keycloak, data):  # noqa: F811
        data.grant("analyst@example.com", "data-analyst", "finance")
        answer = realm.handler({"action": "add-user", "username": "analyst", "groups": ["launchpad-users"]}, None)
        assert "grantsRevoked" not in answer and data.asked == []
        assert data.of("analyst@example.com") == [("finance", "data-analyst")]

    def test_an_account_given_another_address_leaves_no_grants_under_the_old_one_and_finds_none_under_the_new(
        self,
        realm,  # noqa: F811
        keycloak,
        data,  # noqa: F811
    ):
        data.grant("analyst@example.com", "data-analyst", "finance")
        data.grant("a.nalyst@example.com", "platform-admin")  # left by somebody who had this address

        answer = realm.handler({"action": "add-user", "username": "analyst", "email": "a.nalyst@example.com"}, None)

        assert answer["grantsRevoked"] == 2 and data.held == []
        assert [(e["principals"], e["soleOwner"]) for e in data.revocations()] == [
            (["analyst@example.com"], "refuse"),
            (["a.nalyst@example.com"], "allow"),
        ]

    def test_an_address_is_not_changed_while_the_account_alone_owns_a_data_domain_under_it(self, realm, keycloak, data):  # noqa: F811
        data.grant("analyst@example.com", OWNER, "finance")
        keycloak.log.clear()
        with pytest.raises(ValueError, match="address is not changed.*only owner.*finance"):
            realm.handler({"action": "add-user", "username": "analyst", "email": "a.nalyst@example.com"}, None)
        assert keycloak.writes() == []
        assert next(u for u in keycloak.users.values() if u["username"] == "analyst")["email"] == "analyst@example.com"


class TestWhereThereIsNoDataServiceToAsk:
    def test_a_deployment_that_names_no_grants_function_asks_nothing(self, realm, keycloak, monkeypatch):  # noqa: F811
        monkeypatch.delenv(grants.FUNCTION_ENV, raising=False)
        monkeypatch.setattr(grants, "_lambda_client", None)
        monkeypatch.setattr(grants.boto3, "client", lambda *a, **k: pytest.fail("no client is made"))
        account, answer = _apply_and_approve(realm, keycloak)
        assert "grantsRevoked" not in answer
        assert _delete(realm, account) == {
            "id": account,
            "username": "zhangsan",
            "found": True,
            "deleted": True,
            "by": None,
        }

    def test_a_function_that_is_named_and_not_there_ends_no_account_and_gives_out_no_address(
        self,
        realm,  # noqa: F811
        keycloak,
        data,
        secrets_manager,  # noqa: F811
    ):
        """The data service is deployed and holds grants; the function the identity stack names is
        not there yet (an upgrade, between the identity stack's update and the namespace stack's;
        for good when that update fails). The delete must not go on: the
        grants would stay, and the next holder of the login name would have them."""
        first, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, "data-analyst", "finance")
        data.grant(ZHANG, "namespace-creator")
        data.grant("wangwu@platform.invalid", "namespace-creator")
        waiting = keycloak.register("lisi", "lisi@corp.example")
        data.deployed = False  # invoke -> ResourceNotFoundException
        keycloak.log.clear()

        with pytest.raises(grants.GrantsUnavailable, match="has no function coa-dev-account-grants yet"):
            _delete(realm, first, grants="revoke", by="local-admin")
        with pytest.raises(grants.GrantsUnavailable):
            realm.applications_handler(
                {"action": "approve-application", "id": waiting, "username": "lisi", "grants": "revoke"}, None
            )
        with pytest.raises(grants.GrantsUnavailable):
            realm.handler({"action": "delete-user", "username": "zhangsan"}, None)
        with pytest.raises(grants.GrantsUnavailable):
            realm.handler({"action": "add-user", "username": "wangwu"}, None)

        assert keycloak.writes() == []
        assert first in keycloak.users and keycloak.approved("lisi") is False
        assert not any(u["username"] == "wangwu" for u in keycloak.users.values())
        assert len(data.of(ZHANG)) == 2

        # once the data service's stacks are updated, the same requests go through
        data.deployed = True
        assert _delete(realm, first)["grantsRevoked"] == 2


class TestADataDomainKeepsAnOwnerWhoIsSomebody:
    """An owner grant keeps a data domain only when it names somebody, not whoever it names."""

    def test_an_owner_grant_to_an_address_nobody_holds_does_not_keep_the_domain(self, realm, keycloak, data):  # noqa: F811
        """``finance`` has two owner grants: the account, and an address no account holds (left by an
        account deleted in the provider's own console - what list-ownerless-grants lists). Deleting the account would
        leave the domain to a grant that is taken back the moment that address is given out."""
        account, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, OWNER, "finance")
        data.grant("lisi@platform.invalid", OWNER, "finance")
        keycloak.log.clear()
        data.asked.clear()

        answer = _delete(realm, account, grants="revoke")

        assert (answer["deleted"], answer["soleOwnerOf"]) == (False, ["finance"])
        assert account in keycloak.users and keycloak.writes() == []
        assert data.revocations() == [] and data.of(ZHANG) == [("finance", OWNER)]

    def test_a_group_counts_while_somebody_is_in_it(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak, groups=["launchpad-users"])
        _apply_and_approve(realm, keycloak, "lisi", groups=["launchpad-users"])
        data.grant(ZHANG, OWNER, "finance")
        data.grant("launchpad-users", OWNER, "finance", group=True)  # lisi is in it
        data.grant(ZHANG, OWNER, "sales")
        data.grant("a-group-nobody-is-in", OWNER, "sales", group=True)
        data.grant(ZHANG, OWNER, "ops")
        data.grant("Admin", OWNER, "ops", group=True)  # the realm has it; the first administrator is in it

        assert _delete(realm, account)["soleOwnerOf"] == ["sales"]

        # the group is nobody once its other member is the one who leaves
        data.held = [g for g in data.held if g[1] != "sales"]
        assert _delete(realm, account)["deleted"] is True
        lisi = next(u["id"] for u in keycloak.users.values() if u["username"] == "lisi")
        data.grant("lisi@platform.invalid", OWNER, "hr")
        data.grant("launchpad-users", OWNER, "hr", group=True)  # only lisi is left in it
        assert _delete(realm, lisi, "lisi")["soleOwnerOf"] == ["hr"]

    def test_an_owner_by_the_provider_s_id_of_a_living_account_counts(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        other, _ = _apply_and_approve(realm, keycloak, "lisi")
        data.grant(ZHANG, OWNER, "finance")
        data.grant(other, OWNER, "finance")
        assert _delete(realm, account)["deleted"] is True

    def test_an_answer_that_does_not_say_who_else_owns_ends_no_account(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        data.answer = {"owned": [{"namespaceId": "finance"}]}
        with pytest.raises(grants.GrantsUnavailable, match="who else owns"):
            _delete(realm, account)
        assert account in keycloak.users


def _closed() -> Exception:
    """What botocore raises when the connection it kept was closed by the other side."""
    from botocore.exceptions import ConnectionClosedError

    return ConnectionClosedError(endpoint_url="https://lambda.cn-northwest-1.amazonaws.com.cn")


class TestAConnectionThatWasClosedWhileIdle:
    """A warm execution environment - the Users page lists applications through it all day -
    keeps its connection to the data service's function, and the other side closes one that
    has been idle for long: the next request never leaves. With one attempt an approval would
    be answered 503 with nothing wrong at either end.

    A connection that could not carry the request is asked once more. Asking twice is safe
    whether or not the first request arrived: the two readings are readings, and taking the
    same principals' grants back again removes what is still there, which is nothing.
    """

    def test_an_approval_goes_through_at_once(self, realm, keycloak, data):  # noqa: F811
        applicant = keycloak.register("zhangsan", "zhangsan@corp.example")
        data.grant(ZHANG, "namespace-creator")
        data.not_carried = [_closed()]

        answer = realm.applications_handler(
            {"action": "approve-application", "id": applicant, "username": "zhangsan", "grants": "revoke"}, None
        )

        assert (answer["approved"], answer["grantsRevoked"]) == (True, 1)
        assert keycloak.approved("zhangsan") is True and data.of(ZHANG) == []
        assert data.invocations == 2 and len(data.asked) == 1  # the request reached the function once

    def test_deleting_an_account_goes_through_at_once(self, realm, keycloak, data):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, "data-analyst", "finance")
        data.invocations = 0
        data.not_carried = [_closed()]

        answer = _delete(realm, account, grants="revoke")

        assert (answer["deleted"], answer["grantsRevoked"]) == (True, 1)
        assert account not in keycloak.users and data.of(ZHANG) == []
        assert data.invocations == 3  # who else owns (asked twice), then the grants

    def test_opening_an_account_goes_through_at_once(self, realm, keycloak, data, secrets_manager):  # noqa: F811
        data.grant("wangwu@platform.invalid", "namespace-creator")
        data.not_carried = [_closed()]
        answer = realm.handler({"action": "add-user", "username": "wangwu"}, None)
        assert (answer["created"], answer["grantsRevoked"]) == (True, 1)
        assert data.held == [] and data.invocations == 2

    def test_a_connection_that_cannot_be_made_either_time_still_ends_no_account_and_lets_nobody_in(
        self,
        realm,  # noqa: F811
        keycloak,
        data,
    ):
        """Asked twice and no more: what cannot be asked is still refused, with nothing changed."""
        account, _ = _apply_and_approve(realm, keycloak)
        waiting = keycloak.register("lisi", "lisi@corp.example")
        data.grant(ZHANG, "data-analyst", "finance")
        data.grant("lisi@platform.invalid", "namespace-creator")
        keycloak.log.clear()

        for request in (
            {"action": "delete-approved-account", "id": account, "username": "zhangsan"},
            {"action": "approve-application", "id": waiting, "username": "lisi"},
        ):
            data.invocations = 0
            data.not_carried = [_closed(), _closed()]
            with pytest.raises(grants.GrantsUnavailable, match="could not be asked \\(ConnectionClosedError\\)"):
                realm.applications_handler(request, None)
            assert data.invocations == 2 and data.not_carried == []

        assert keycloak.writes() == []
        assert account in keycloak.users and keycloak.approved("lisi") is False
        assert data.of(ZHANG) == [("finance", "data-analyst")] and len(data.of("lisi@platform.invalid")) == 1

    @pytest.mark.parametrize("how", ["read timed out", "refused", "anything else"])
    def test_a_request_that_may_still_be_running_or_was_refused_is_not_asked_again(self, realm, keycloak, data, how):  # noqa: F811
        """Only a connection that could not carry the request is tried again. A request the
        function may still be working on (a read that timed out) would run beside its own
        repetition and take the caller past its own time limit; a refusal stays a refusal."""
        from botocore.exceptions import ClientError, ReadTimeoutError

        account, _ = _apply_and_approve(realm, keycloak)
        data.invocations = 0
        data.fail = {
            "read timed out": ReadTimeoutError(endpoint_url="https://lambda.invalid"),
            "refused": ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Invoke"),
            "anything else": TimeoutError("endpoint"),
        }[how]
        with pytest.raises(grants.GrantsUnavailable):
            _delete(realm, account)
        assert data.invocations == 1 and account in keycloak.users

    def test_a_revocation_whose_answer_was_lost_is_asked_again_and_removes_nothing_more(self, realm, keycloak, data):  # noqa: F811
        """The other way a connection closes: the request arrived, the grants went, the answer
        did not come back. Asking again finds nothing left under those names - no grant of
        anybody else is touched - so the account is deleted as it should be. What is lost is
        the count: the answer says how many the second request took back."""
        account, _ = _apply_and_approve(realm, keycloak)
        _apply_and_approve(realm, keycloak, "lisi")
        data.grant(ZHANG, "data-analyst", "finance")
        data.grant(ZHANG, "namespace-creator")
        data.grant("lisi@platform.invalid", "data-analyst", "finance")
        lost = []
        real = data._act  # noqa: SLF001 - the stand-in's own dispatch

        def lose_the_revocation_s_answer(event):
            if event["action"] == "revoke-principal-grants" and not lost:
                lost.append(True)
                real(event)
                raise _closed()
            return real(event)

        data._act = lose_the_revocation_s_answer  # noqa: SLF001
        data.asked.clear()

        answer = _delete(realm, account)

        assert (answer["deleted"], answer["grantsRevoked"]) == (True, 0)
        assert data.of(ZHANG) == [] and account not in keycloak.users
        assert len(data.revocations()) == 2
        assert data.of("lisi@platform.invalid") == [("finance", "data-analyst")]


def test_the_error_a_caller_reads_is_named_for_what_could_not_be_asked(realm, keycloak, data):  # noqa: F811
    """The Lambda service reports a raised exception by its class name (``errorType``). The
    console reads that name to tell "the data service's grants could not be asked about" from
    "the unified sign-in cannot be reached" (launchpad ``identity_provider._GRANTS_UNAVAILABLE``):
    renaming the class would send administrators to look at the wrong service."""
    applicant = keycloak.register("zhangsan", "zhangsan@corp.example")
    data.deployed = False
    with pytest.raises(grants.GrantsUnavailable) as refused:
        realm.applications_handler({"action": "approve-application", "id": applicant, "username": "zhangsan"}, None)
    assert type(refused.value).__name__ == "GrantsUnavailable"
    assert not isinstance(refused.value, ValueError)  # a ValueError is a refusal the console shows as one


class TestTheInventory:
    def test_it_lists_the_grants_of_people_who_have_no_account_and_changes_nothing(self, realm, keycloak, data, caplog):  # noqa: F811
        account, _ = _apply_and_approve(realm, keycloak)
        data.grant(ZHANG, "data-analyst", "finance")  # has an account
        data.grant(account, "data-steward", "finance")  # the same account, by its id
        data.grant("Analyst@Example.com", "data-analyst", "finance")  # an operator-opened account
        data.grant("lisi@platform.invalid", "namespace-creator")  # deleted in the provider's own console
        data.grant("lisi@platform.invalid", OWNER, "sales")
        data.grant("5f0c0f6e-1111-4222-8333-00000000dead", "data-analyst", "sales")  # an id the realm does not hold
        before = list(data.held)
        keycloak.log.clear()

        with caplog.at_level(logging.INFO):
            answer = realm.handler({"action": "list-ownerless-grants"}, None)

        assert answer == {
            "asked": True,
            "held": 3,
            "truncated": False,
            "ownerless": [
                {
                    "principal": "5f0c0f6e-1111-4222-8333-00000000dead",
                    "grants": [{"namespaceId": "sales", "role": "data-analyst"}],
                },
                {
                    "principal": "lisi@platform.invalid",
                    "grants": [
                        {"namespaceId": None, "role": "namespace-creator"},
                        {"namespaceId": "sales", "role": OWNER},
                    ],
                },
            ],
        }
        assert data.held == before and keycloak.writes() == []
        # the log says how many, never who
        line = caplog.records[-1].getMessage()
        assert json.loads(line) == {"event": "idp_list-ownerless-grants", "ownerless": 2, "held": 3, "asked": True}

    def test_the_console_s_function_does_not_answer_it(self, realm, data):  # noqa: F811
        with pytest.raises(ValueError, match="every other action is the administration function's"):
            realm.applications_handler({"action": "list-ownerless-grants"}, None)
        with pytest.raises(ValueError, match="does not take"):
            realm.handler({"action": "list-ownerless-grants", "revoke": True}, None)
        assert data.asked == []

    def test_without_a_data_service_it_says_it_asked_nobody(self, realm, monkeypatch):  # noqa: F811
        monkeypatch.delenv(grants.FUNCTION_ENV, raising=False)
        assert realm.handler({"action": "list-ownerless-grants"}, None) == {
            "asked": False,
            "ownerless": [],
            "held": 0,
            "truncated": False,
        }
