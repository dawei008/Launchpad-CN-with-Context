"""A model provider's API key enters through its host variable or its SSM
parameter, lands in an AgentCore Identity API-key credential provider, and is never written
or logged. No provider is required: a host that exports no key registers none."""

import json

import pytest
from botocore.exceptions import ClientError

from app.services import model_credential as mc
from tests.model_fixtures import seed_suite_catalog

ARN = (
    "arn:aws-cn:bedrock-agentcore:cn-northwest-1:100000000001:token-vault/default/"
    "apikeycredentialprovider/launchpad-modelgw-t1"
)
SECRET = (
    "arn:aws-cn:secretsmanager:cn-northwest-1:100000000001:secret:"
    "bedrock-agentcore-identity!default/apikey/launchpad-modelgw-t1-AbCdEf"
)


def _not_found() -> ClientError:
    return ClientError(
        {"Error": {"Code": "ResourceNotFoundException", "Message": "no such provider"}},
        "GetApiKeyCredentialProvider",
    )


class FakeControl:
    def __init__(self, existing: bool) -> None:
        self.existing = existing
        self.calls: list[tuple[str, dict]] = []

    def get_api_key_credential_provider(self, **kw):
        self.calls.append(("get", kw))
        if not self.existing:
            raise _not_found()
        return {"name": kw["name"], "credentialProviderArn": ARN, "apiKeySecretArn": SECRET}

    def create_api_key_credential_provider(self, **kw):
        self.calls.append(("create", kw))
        return {"name": kw["name"], "credentialProviderArn": ARN, "apiKeySecretArn": SECRET}

    def update_api_key_credential_provider(self, **kw):
        self.calls.append(("update", kw))
        return {"name": kw["name"], "credentialProviderArn": ARN, "apiKeySecretArn": SECRET}


def test_no_provider_key_is_required():
    assert mc.read_provider_api_key("modelgw", {}) is None
    assert mc.read_provider_api_key("modelgw", {"LAUNCHPAD_MODELGW_API_KEY": "   "}) is None
    assert mc.read_provider_api_key("modelgw", {"LAUNCHPAD_MODELGW_API_KEY": " k1 "}) == "k1"


def test_creates_the_provider_when_absent():
    control = FakeControl(existing=False)
    logs: list[str] = []
    result = mc.ensure_api_key_credential_provider(
        control, "launchpad-modelgw-t1", "k1", logs.append
    )
    assert result == {
        "arn": ARN,
        "secret_arn": SECRET,
        "name": "launchpad-modelgw-t1",
        "created": True,
        "rotated": False,
    }
    assert [c[0] for c in control.calls] == ["get", "create"]
    assert control.calls[1][1] == {"name": "launchpad-modelgw-t1", "apiKey": "k1"}
    assert "k1" not in " ".join(logs) and "created" in " ".join(logs)


def test_rotates_in_place_when_present():
    control = FakeControl(existing=True)
    logs: list[str] = []
    result = mc.ensure_api_key_credential_provider(
        control, "launchpad-modelgw-t1", "k2", logs.append
    )
    assert result["created"] is False and result["arn"] == ARN and result["secret_arn"] == SECRET
    assert result["rotated"] is True
    assert [c[0] for c in control.calls] == ["get", "update"]
    assert control.calls[1][1] == {"name": "launchpad-modelgw-t1", "apiKey": "k2"}
    assert "k2" not in " ".join(logs)


def test_rotate_false_leaves_an_existing_provider_untouched_and_creates_a_missing_one():
    """The caller established the key is current → no Update call, one `up to
    date` line, `rotated: False`; a provider Identity does not have is still created."""
    control = FakeControl(existing=True)
    logs: list[str] = []
    result = mc.ensure_api_key_credential_provider(
        control, "launchpad-litellm-t1", "k3", logs.append, rotate=False, key_version=7)
    assert result["created"] is False and result["rotated"] is False and result["arn"] == ARN
    assert [c[0] for c in control.calls] == ["get"]
    assert logs == [
        "api-key credential provider launchpad-litellm-t1 up to date (key version 7)"]
    absent = FakeControl(existing=False)
    result = mc.ensure_api_key_credential_provider(absent, "launchpad-litellm-t1", "k3",
                                                   rotate=False, key_version=7)
    assert result["created"] is True and result["rotated"] is False
    assert [c[0] for c in absent.calls] == ["get", "create"]
    assert "k3" not in " ".join(logs)


def test_key_is_current_compares_version_then_date_and_never_without_a_stored_version():
    stamp = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    secret = mc.SsmSecret(value="v", version=5, modified_at=stamp)
    assert mc.key_is_current(secret, version=5, modified_at=stamp) is True
    assert mc.key_is_current(secret, version=5, modified_at=None) is True  # date unknown
    assert mc.key_is_current(secret, version=4, modified_at=stamp) is False
    assert mc.key_is_current(secret, version=None, modified_at=stamp) is False  # first run
    assert mc.key_is_current(secret, version=5, modified_at=stamp.replace(hour=13)) is False
    # a host_env key (no SSM metadata) can never be proven current → rotate
    env_key = mc.SsmSecret(value="v", version=None, modified_at=None)
    assert mc.key_is_current(env_key, version=None, modified_at=None) is False


def test_other_client_errors_propagate():
    class Denied(FakeControl):
        def get_api_key_credential_provider(self, **kw):
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException"}}, "GetApiKeyCredentialProvider"
            )

    with pytest.raises(ClientError):
        mc.ensure_api_key_credential_provider(Denied(existing=True), "launchpad-x-t1", "k")


def test_an_exported_key_is_read_from_the_env_and_mapped_to_resources():
    control = FakeControl(existing=False)
    # A single-char key like "k" is a substring of "token" in the ARNs
    # themselves, which would make the leak-check below trip on the ARNs rather
    # than on an actual leak — use a value that cannot collide by coincidence.
    secret_value = "sekret-xyz123"
    results = mc.ensure_provider_credentials(
        control, environ={"LAUNCHPAD_MODELGW_API_KEY": secret_value}
    )
    assert control.calls == [
        ("get", {"name": "launchpad-modelgw-t1"}),
        ("create", {"name": "launchpad-modelgw-t1", "apiKey": secret_value}),
    ]
    resources = mc.provider_credential_resources(results)
    assert resources == {"model_credentials": {"modelgw": {
        "name": "launchpad-modelgw-t1", "arn": ARN, "secret_arn": SECRET, "configured": True}}}
    assert secret_value not in json.dumps(resources)  # the key never reaches launchpad.yaml
    # no key exported: nothing is created, nothing raises — the provider is reported
    quiet = FakeControl(existing=False)
    assert mc.ensure_provider_credentials(quiet, environ={}) == {
        "modelgw": {"configured": False, "name": "launchpad-modelgw-t1", "created": False}}
    assert quiet.calls == []


@pytest.mark.empty_registry
def test_an_empty_registry_has_no_credential_to_ensure():
    control = FakeControl(existing=False)
    assert mc.ensure_provider_credentials(control, environ={"ANY": "x"}) == {}
    assert mc.provider_credential_resources({}) == {"model_credentials": {}}
    assert control.calls == []


# ─── one Identity provider per configured row of PROVIDERS ──────────────────────────


@pytest.mark.litellm
def test_read_provider_api_key_is_optional_for_every_provider():
    env = {"LAUNCHPAD_MODELGW_API_KEY": "b", "LAUNCHPAD_LITELLM_API_KEY": " s "}
    assert mc.read_provider_api_key("modelgw", env) == "b"
    assert mc.read_provider_api_key("litellm", env) == "s"
    assert mc.read_provider_api_key("litellm",
                                    {"LAUNCHPAD_MODELGW_API_KEY": "b"}) is None
    assert mc.read_provider_api_key("modelgw", {"LAUNCHPAD_LITELLM_API_KEY": "s"}) is None


@pytest.mark.litellm
def test_ensure_provider_credentials_creates_every_configured_provider():
    control = FakeControl(existing=False)
    logs: list[str] = []
    results = mc.ensure_provider_credentials(
        control, logs.append,
        {"LAUNCHPAD_MODELGW_API_KEY": "b-key", "LAUNCHPAD_LITELLM_API_KEY": "s-key"},
    )
    assert set(results) == {"modelgw", "litellm"}
    assert results["modelgw"]["name"] == "launchpad-modelgw-t1"
    assert results["modelgw"]["created"]
    assert results["litellm"]["name"] == "launchpad-litellm-t1"
    assert results["litellm"]["created"] and results["litellm"]["configured"]
    creates = [kw for op, kw in control.calls if op == "create"]
    assert [(c["name"], c["apiKey"]) for c in creates] == [
        ("launchpad-modelgw-t1", "b-key"), ("launchpad-litellm-t1", "s-key")]
    assert "s-key" not in "\n".join(logs) and "b-key" not in "\n".join(logs)
    resources = mc.provider_credential_resources(results)
    assert set(resources) == {"model_credentials"}
    assert set(resources["model_credentials"]) == {"modelgw", "litellm"}
    assert resources["model_credentials"]["litellm"]["configured"] is True
    assert "s-key" not in json.dumps(resources)


@pytest.mark.litellm
def test_ensure_provider_credentials_skips_an_unconfigured_provider_with_a_line():
    control = FakeControl(existing=True)
    logs: list[str] = []
    results = mc.ensure_provider_credentials(control, logs.append,
                                             {"LAUNCHPAD_MODELGW_API_KEY": "b-key"})
    assert results["modelgw"]["configured"] and not results["modelgw"]["created"]
    assert results["litellm"] == {"configured": False, "name": "launchpad-litellm-t1",
                                      "created": False}
    assert not any(kw.get("name") == "launchpad-litellm-t1" for _op, kw in control.calls)
    line = next(line for line in logs if "not configured" in line)
    assert "launchpad-litellm-t1" in line and "LAUNCHPAD_LITELLM_API_KEY" in line
    assert "launchpad-litellm-t1-api-key" in line
    assert "LiteLLM models stay unavailable" in line
    resources = mc.provider_credential_resources(results)
    assert resources["model_credentials"]["litellm"]["configured"] is False
    assert resources["model_credentials"]["litellm"]["arn"] == ""


# ── the registry half — the key comes from an SSM parameter ──────────────────────────────
from datetime import UTC, datetime  # noqa: E402

KEY = "sf-live-KEY-0123456789abcdef"


class FakeSsm:
    def __init__(self, params: dict[str, tuple[str, int]] | None = None,
                 error: str | None = None) -> None:
        self.params = dict(params or {})
        self.error = error
        self.calls: list[tuple[str, bool]] = []

    def get_parameter(self, Name, WithDecryption=False):  # noqa: N803
        self.calls.append((Name, WithDecryption))
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "denied"}}, "GetParameter")
        if Name not in self.params:
            raise ClientError({"Error": {"Code": "ParameterNotFound",
                                         "Message": f"Parameter {Name} not found."}},
                              "GetParameter")
        value, version = self.params[Name]
        return {"Parameter": {"Name": Name, "Value": value, "Version": version,
                              "LastModifiedDate": datetime(2026, 10, 14, 12, 0, tzinfo=UTC)}}


def test_read_ssm_parameter_returns_version_and_date_and_hides_the_value_in_repr():
    ssm = FakeSsm({"launchpad-acme-t1-api-key": (f"  {KEY}  ", 3)})
    secret = mc.read_ssm_parameter(ssm, "launchpad-acme-t1-api-key")
    assert secret.value == KEY and secret.version == 3
    assert secret.modified_at == datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    assert KEY not in repr(secret) and KEY not in str(secret) and "version=3" in repr(secret)
    assert ssm.calls == [("launchpad-acme-t1-api-key", True)]  # WithDecryption always


def test_read_ssm_parameter_refuses_names_outside_the_pattern_before_any_call():
    ssm = FakeSsm()
    for bad in ("launchpad-console-password", "/launchpad-acme-t1-api-key", "other-api-key", ""):
        with pytest.raises(ValueError):
            mc.read_ssm_parameter(ssm, bad)
    assert ssm.calls == []


def test_read_ssm_parameter_missing_or_empty_is_a_parameter_missing_error():
    with pytest.raises(mc.ParameterMissingError, match="does not exist") as exc:
        mc.read_ssm_parameter(FakeSsm(), "launchpad-acme-t1-api-key")
    assert exc.value.parameter == "launchpad-acme-t1-api-key" and not exc.value.empty
    with pytest.raises(mc.ParameterMissingError, match="is empty") as exc:
        mc.read_ssm_parameter(FakeSsm({"launchpad-acme-t1-api-key": ("   ", 1)}),
                              "launchpad-acme-t1-api-key")
    assert exc.value.empty
    with pytest.raises(ClientError):  # anything else (AccessDenied) propagates for the caller
        mc.read_ssm_parameter(FakeSsm(error="AccessDeniedException"), "launchpad-acme-t1-api-key")


def test_rotation_line_names_the_ssm_parameter_when_given_as_the_source():
    control = FakeControl(existing=True)
    logs: list[str] = []
    mc.ensure_api_key_credential_provider(
        control, "launchpad-acme-t1", KEY, logs.append,
        source="SSM parameter launchpad-acme-t1-api-key (version 3)")
    assert logs == ["api-key credential provider launchpad-acme-t1 reused · key rotated from "
                    "SSM parameter launchpad-acme-t1-api-key (version 3)"]
    assert KEY not in "\n".join(logs)


def test_credential_record_adds_version_and_source_only_when_known():
    base = {"name": "launchpad-acme-t1", "arn": ARN, "secret_arn": SECRET, "configured": True,
            "created": True}
    assert mc.credential_record(base) == {"name": "launchpad-acme-t1", "arn": ARN,
                                         "secret_arn": SECRET, "configured": True}
    full = mc.credential_record(base, key_version=3, source="ssm")
    assert full["key_version"] == 3 and full["source"] == "ssm"
    assert set(full) == {"name", "arn", "secret_arn", "configured", "key_version", "source"}
    # the result's own keys are honoured too (the bootstrap pass carries them)
    assert mc.credential_record({**base, "key_version": 9, "source": "ssm"})["key_version"] == 9


class TestEnsureRegistryCredentials:
    """The bootstrap's registry pass: every provider row is read from its SSM parameter and
    registered in Identity; a row whose parameter does not exist is reported, not fatal."""

    @pytest.fixture
    def db(self):
        from app.core.db import SessionLocal
        from app.schemas import model_catalog

        session = SessionLocal()
        seed_suite_catalog(session)
        yield session
        session.close()
        model_catalog.reset()

    def _litellm(self, db):
        from sqlalchemy import select

        from app.models.model_registry import ModelProvider

        return db.scalar(select(ModelProvider).where(ModelProvider.name == "litellm"))

    @pytest.mark.litellm(registry=True)
    def test_registers_the_ssm_backed_rows_and_records_the_version(self, db):
        control = FakeControl(existing=False)
        ssm = FakeSsm({"launchpad-litellm-t1-api-key": (KEY, 5)})
        logs: list[str] = []
        results = mc.ensure_registry_credentials(control, ssm, logs.append, db=db, actor="boot")
        # every row is tried; the gateway's parameter does not exist in this account
        assert set(results) == {"modelgw", "litellm"}
        assert results["modelgw"]["configured"] is False
        result = results["litellm"]
        assert result["configured"] and result["created"] and result["key_version"] == 5
        assert result["source"] == "ssm" and result["name"] == "launchpad-litellm-t1"
        creates = [kw["name"] for op, kw in control.calls if op == "create"]
        assert creates == ["launchpad-litellm-t1"]
        assert ("launchpad-litellm-t1-api-key", True) in ssm.calls
        assert {name for name, _ in ssm.calls} == {"launchpad-litellm-t1-api-key",
                                                   "launchpad-modelgw-t1-api-key"}
        row = self._litellm(db)
        assert row.key_version == 5 and row.key_modified_at is not None
        from app.services import model_registry

        change = model_registry.list_changes(db, limit=1)[0]
        assert change.operation == "provider.credential" and change.actor == "boot"
        assert change.after == {"configured": True, "created": True, "rotated": False,
                                "key_version": 5,
                                "key_modified_at": "2026-10-14T12:00:00+00:00"}
        assert KEY not in "\n".join(logs) and KEY not in json.dumps(results)
        assert KEY not in json.dumps([change.before, change.after])
        # second pass: rotation in place, the version follows the parameter
        ssm.params["launchpad-litellm-t1-api-key"] = (KEY + "-v6", 6)
        control.existing = True
        again = mc.ensure_registry_credentials(control, ssm, logs.append, db=db)
        assert again["litellm"]["created"] is False and again["litellm"]["key_version"] == 6
        assert self._litellm(db).key_version == 6
        assert any("rotated from SSM parameter launchpad-litellm-t1-api-key (version 6)" in line
                   for line in logs)

    @pytest.mark.litellm(registry=True)
    def test_a_second_pass_with_the_same_parameter_version_is_a_no_op(self, db):
        """Bootstrap twice with an unchanged SSM parameter → the provider is
        created once, Identity is only read afterwards, exactly one `provider.credential`
        row exists and the catalog version is the same after the second run; a changed
        version rotates, journals and still leaves the catalog version alone (credential
        rows are audit-only — `test_model_registry.py` pins the stamp rule)."""
        from app.schemas import model_catalog
        from app.services import model_registry

        def credential_rows():
            return [c for c in model_registry.list_changes(db, limit=50)
                    if c.operation == "provider.credential"]

        control = FakeControl(existing=False)
        ssm = FakeSsm({"launchpad-litellm-t1-api-key": (KEY, 5)})
        logs: list[str] = []
        first = mc.ensure_registry_credentials(control, ssm, logs.append, db=db, actor="boot")
        assert first["litellm"]["created"] is True and first["litellm"]["rotated"] is False
        version_after_first = model_registry.stamp(db)
        assert model_catalog.current().version == version_after_first
        control.existing = True
        again = mc.ensure_registry_credentials(control, ssm, logs.append, db=db, actor="boot")
        assert again["litellm"] == {**first["litellm"], "created": False,
                                        "rotated": False}
        assert [op for op, _ in control.calls] == ["get", "create", "get"]  # no update
        assert len(credential_rows()) == 1
        assert model_registry.stamp(db) == version_after_first
        assert model_catalog.current().version == version_after_first
        assert self._litellm(db).key_version == 5
        assert logs[-1] == ("api-key credential provider launchpad-litellm-t1 up to date "
                            "(key version 5)")
        assert not any("rotated" in line for line in logs)
        # the parameter moved to v6 → rotate + journal; the catalog version still stands
        ssm.params["launchpad-litellm-t1-api-key"] = (KEY + "-v6", 6)
        third = mc.ensure_registry_credentials(control, ssm, logs.append, db=db, actor="boot")
        assert third["litellm"]["rotated"] is True and third["litellm"]["key_version"] == 6
        assert control.calls[-1][0] == "update"
        rows = credential_rows()
        assert len(rows) == 2 and rows[0].after["rotated"] is True
        assert rows[0].after["key_version"] == 6 and rows[0].before["key_version"] == 5
        assert self._litellm(db).key_version == 6
        assert model_registry.stamp(db) == version_after_first
        assert model_catalog.current().version == version_after_first
        assert KEY not in "\n".join(logs)

    @pytest.mark.litellm(registry=True)
    def test_a_spoke_pass_is_a_no_op_when_its_own_map_already_holds_the_version(self, db):
        """On a spoke (`record_on_row=False`) the hub row carries no version for
        it, so the comparison runs against the caller's `resources.model_credentials` map."""
        control = FakeControl(existing=True)
        ssm = FakeSsm({"launchpad-litellm-t1-api-key": (KEY, 8)})
        known = {"litellm": {"name": "launchpad-litellm-t1", "configured": True,
                                 "key_version": 8, "source": "ssm"}}
        results = mc.ensure_registry_credentials(control, ssm, db=db, record_on_row=False,
                                                 known_versions=known)
        assert results["litellm"]["rotated"] is False
        assert [op for op, _ in control.calls] == ["get"]
        # a stale map version → rotate; a record that is not configured → rotate
        for stale in ({"litellm": {**known["litellm"], "key_version": 7}},
                      {"litellm": {**known["litellm"], "configured": False}}, None):
            control.calls.clear()
            out = mc.ensure_registry_credentials(control, ssm, db=db, record_on_row=False,
                                                 known_versions=stale)
            assert out["litellm"]["rotated"] is True
            assert [op for op, _ in control.calls] == ["get", "update"]

    @pytest.mark.litellm(registry=True)
    def test_a_spoke_pass_leaves_the_hub_rows_version_and_journal_alone(self, db):
        """`record_on_row=False` (a spoke workspace's bootstrap) registers the
        provider and reports the version on its result — for the spoke's own resource map —
        but never writes the hub-global row's key_version / key_modified_at or the journal."""
        from app.services import model_registry

        control = FakeControl(existing=False)
        ssm = FakeSsm({"launchpad-litellm-t1-api-key": (KEY, 8)})
        results = mc.ensure_registry_credentials(control, ssm, db=db, actor="bootstrap:ws-two",
                                                 record_on_row=False)
        assert results["litellm"]["configured"] and results["litellm"]["key_version"] == 8
        assert [kw["name"] for op, kw in control.calls if op == "create"] == [
            "launchpad-litellm-t1"]
        row = self._litellm(db)
        assert row.key_version is None and row.key_modified_at is None
        assert not [c for c in model_registry.list_changes(db, limit=50)
                    if c.operation == "provider.credential"]

    @pytest.mark.litellm(registry=True)
    def test_a_missing_parameter_is_one_line_and_not_configured(self, db):
        control = FakeControl(existing=False)
        logs: list[str] = []
        results = mc.ensure_registry_credentials(control, FakeSsm(), logs.append, db=db)
        assert results["litellm"] == {"configured": False, "name": "launchpad-litellm-t1",
                                          "created": False}
        assert control.calls == []
        [line] = [line for line in logs if "not configured" in line and "litellm" in line]
        assert "launchpad-litellm-t1-api-key does not exist" in line
        assert "Register credential" in line and "LiteLLM models stay unavailable" in line
        assert self._litellm(db).key_version is None

    @pytest.mark.litellm(registry=True)
    def test_an_unreadable_parameter_degrades_with_the_code(self, db):
        control = FakeControl(existing=False)
        logs: list[str] = []
        results = mc.ensure_registry_credentials(control, FakeSsm(error="AccessDeniedException"),
                                                 logs.append, db=db)
        assert results["litellm"]["configured"] is False
        assert results["litellm"]["error"] == "AccessDeniedException"
        assert control.calls == []
        assert any("could not be read (AccessDeniedException" in line
                   and "launchpad-*-t1-api-key" in line for line in logs)

    @pytest.mark.litellm(registry=True)
    def test_an_identity_refusal_degrades_per_provider(self, db):
        class RefusingControl(FakeControl):
            def create_api_key_credential_provider(self, **kw):
                raise ClientError({"Error": {"Code": "ValidationException",
                                             "Message": f"bad key {kw['apiKey']}"}},
                                  "CreateApiKeyCredentialProvider")

        logs: list[str] = []
        ssm = FakeSsm({"launchpad-litellm-t1-api-key": (KEY, 1)})
        results = mc.ensure_registry_credentials(RefusingControl(existing=False), ssm,
                                                 logs.append, db=db)
        assert results["litellm"]["configured"] is False
        assert results["litellm"]["error"] == "ValidationException"
        assert KEY not in "\n".join(logs)
        assert self._litellm(db).key_version is None
