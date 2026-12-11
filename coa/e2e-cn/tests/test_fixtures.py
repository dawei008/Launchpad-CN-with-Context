"""The acceptance run's own test data (lib/fixtures.py, tools/fixtures.py): no network.

An account can hold the test data of more than one deployment and nothing but names tells
them apart: test data made without a deployment's prefix is the Glue databases `retail_en`
and `retail_zh`, the bucket `coa-testdata-...` and the test database's stack `coa-testdb`.
So the tool derives every name from the prefix and the environment it is told, refuses a
frozen prefix before any AWS call, rehearses unless told to act, and deletes only what
carries its own tag.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import fakes

from lib import cmd, fixtures

spec = importlib.util.spec_from_file_location("fixtures_tool", ROOT / "tools/fixtures.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

NS = "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c"
OTHER = "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11"
NAMES = fixtures.Names("coa3", "v3")
TARGET = ["--prefix", "coa3", "--env", "v3", "--region", fakes.REGION]


@pytest.fixture
def account(monkeypatch):
    account = fakes.Account()
    account.deploy("coa3", "v3")
    monkeypatch.setattr(cmd, "session", lambda args: account.session(profile=args.profile, region=args.region))
    monkeypatch.setattr(tool, "loader_package", lambda _index=None: b"loader package")
    monkeypatch.setattr(tool.time, "sleep", lambda _seconds: None)
    return account


def run(*argv, capsys=None):
    status = tool.main(list(argv))
    return status if capsys is None else (status, capsys.readouterr())


def created(account, tmp_path, capsys):
    output = tmp_path / "fixtures.json"
    status, said = run("create", *TARGET, "--profile", "p", "--output", str(output), "--execute", capsys=capsys)
    assert status == 0, said.err
    return json.loads(output.read_text()), json.loads(said.out)


def test_create_in_a_vpc_the_deployment_was_handed_takes_the_subnets_of_its_graph_database(
    account, tmp_path, capsys
):
    """No subnet of such a VPC carries the CDK's tag: the private subnets are the ones the deployment was given."""
    account.handed_vpc = True
    account.subnet_groups["coa3-v3-neptune-subnet-group"] = [
        ("subnet-given-b", f"{fakes.REGION}b"),
        ("subnet-given-a", f"{fakes.REGION}a"),
    ]
    created(account, tmp_path, capsys)

    parameters = account.stacks["coa3-v3-e2e-jdbc"]["parameters"]
    assert (parameters["PrivateSubnetA"], parameters["PrivateSubnetB"]) == ("subnet-given-a", "subnet-given-b")
    assert parameters["VpcId"] == fakes.VPC_ID


def test_create_stops_when_neither_the_tag_nor_the_subnet_group_gives_two_zones(account, tmp_path, capsys):
    account.handed_vpc = True
    account.subnet_groups["coa3-v3-neptune-subnet-group"] = [("subnet-given-a", f"{fakes.REGION}a")]
    output = str(tmp_path / "f.json")
    status, said = run("create", *TARGET, "--profile", "p", "--output", output, "--execute", capsys=capsys)
    assert status != 0
    assert "private subnets in 1 zone(s)" in said.err and "coa3-v3-neptune-subnet-group" in said.err
    assert "coa3-v3-e2e-jdbc" not in account.stacks


# ── names ────────────────────────────────────────────────────────────────────


def test_every_name_carries_the_prefix_and_the_environment():
    names = fixtures.Names("coa3", "v3")

    assert names.bucket("123456789012") == "coa3-v3-e2e-data-123456789012"
    assert (names.glue_en, names.glue_zh) == ("coa3_v3_e2e_retail_en", "coa3_v3_e2e_retail_zh")
    assert names.stack == "coa3-v3-e2e-jdbc"
    assert (names.owner_secret, names.reader_secret) == ("coa3/v3/e2e/pg-owner", "coa3/v3/e2e/jdbc-supply")
    assert names.tag_key == "coa3:namespace"
    # What the deployment itself names, read by the runner.
    assert names.idp_init_function == "coa3-v3-idp-init"
    assert names.initial_admin_secret == "coa3-v3-idp/initial-admin-password"
    assert names.vpc_parameter == "/coa3/v3/network/vpc-id"
    # The data tools' own rule (lib/cmd.py) accepts them: the serve role reads only "<prefix>-*" buckets.
    assert cmd.data_target_problem("coa3", names.glue_en, names.bucket("123456789012")) is None


def test_the_owners_secret_is_not_one_the_serve_runtime_may_read():
    """The serve runtime reads untagged secrets named '<prefix>-*' by its identity policy."""
    assert not NAMES.owner_secret.startswith("coa3-")
    assert not NAMES.reader_secret.startswith("coa3-")


@pytest.mark.parametrize(
    ("prefix", "env"), [("coa", "dev"), ("coa", "v3"), ("coa-v3", "x"), ("COA", "dev"), ("coa_x", "y")]
)
def test_no_name_is_made_for_a_frozen_deployment(prefix, env, capsys):
    with pytest.raises(SystemExit) as stop:
        fixtures.names_for(prefix, env)

    assert stop.value.code == 2
    assert "frozen live environment" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("prefix", "env"), [(None, "v3"), ("coa3", None), ("coa3", ""), ("coa3", "V2"), ("my-env", "v3")]
)
def test_no_name_is_made_without_a_deployment(prefix, env):
    with pytest.raises(SystemExit) as stop:
        fixtures.names_for(prefix, env)

    assert stop.value.code == 2


# ── the tool: what stops it, and the rehearsal ───────────────────────────────


@pytest.mark.parametrize("action", ["create", "status", "unbind", "delete"])
@pytest.mark.parametrize("missing", ["--prefix", "--env", "--region"])
def test_the_tool_has_no_default_deployment_or_region(action, missing, account, capsys):
    given = {"--prefix": "coa3", "--env": "v3", "--region": fakes.REGION}
    del given[missing]

    with pytest.raises(SystemExit) as stop:
        run(action, *[x for pair in given.items() for x in pair], "--execute", "--profile", "p")

    assert stop.value.code == 2
    assert f"the following arguments are required: {missing}" in capsys.readouterr().err
    assert account.sessions == []


@pytest.mark.parametrize("action", ["create", "status", "unbind", "delete"])
@pytest.mark.parametrize(("prefix", "env"), [("coa", "dev"), ("coa", "v3"), ("coa-demo", "x"), ("coa_dev", "x")])
def test_a_frozen_deployment_is_refused_before_any_aws_call(action, prefix, env, account, tmp_path, capsys):
    target = ["--prefix", prefix, "--env", env, "--region", fakes.REGION, "--profile", "p", "--execute"]

    with pytest.raises(SystemExit) as stop:
        run(action, *target, "--output", str(tmp_path / "f.json"), "--namespace-id", NS)

    assert stop.value.code == 2
    assert "frozen live environment" in capsys.readouterr().err
    assert account.sessions == [] and account.calls == []


@pytest.mark.parametrize("action", ["create", "status", "unbind", "delete"])
def test_without_execute_nothing_is_called(action, account, tmp_path, capsys):
    extra = {"create": ["--output", str(tmp_path / "f.json")], "unbind": ["--namespace-id", NS]}.get(action, [])

    status, said = run(action, *TARGET, "--profile", "p", *extra, capsys=capsys)

    plan = json.loads(said.out)
    assert status == 0
    assert plan["mode"].startswith("rehearsal") and plan["deployment"] == "coa3-v3"
    assert plan["test_data"]["bucket"] == "coa3-v3-e2e-data-<ACCOUNT_ID>"
    assert all(step["step"] for step in plan["would"])
    assert account.sessions == [] and account.calls == []
    assert not (tmp_path / "f.json").exists()


def test_acting_needs_a_profile(account, tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        run("status", *TARGET, "--execute")

    assert stop.value.code == 2
    assert "--execute needs --profile" in capsys.readouterr().err
    assert account.sessions == []


def test_the_fixtures_file_is_not_written_into_a_checkout(account, capsys):
    with pytest.raises(SystemExit) as stop:
        run("create", *TARGET, "--profile", "p", "--output", str(ROOT / "fixtures.json"), "--execute")

    assert stop.value.code == 2
    assert "is inside the git checkout" in capsys.readouterr().err
    assert account.sessions == []


# ── create ───────────────────────────────────────────────────────────────────


def test_create_makes_the_test_data_under_the_deployments_names(account, tmp_path, capsys):
    document, report = created(account, tmp_path, capsys)

    bucket = "coa3-v3-e2e-data-123456789012"
    assert account.sessions == [{"profile": "p", "region": fakes.REGION}]
    assert account.buckets[bucket]["block"] is True and account.buckets[bucket]["policy"]
    assert account.buckets[bucket]["tags"] == {fakes.MARKER: "coa3-v3"}
    assert sorted(account.databases) == ["coa3_v3_e2e_retail_en", "coa3_v3_e2e_retail_zh"]
    assert all(db["tags"] == {fakes.MARKER: "coa3-v3"} for db in account.databases.values())
    assert sorted(account.databases["coa3_v3_e2e_retail_en"]["tables"]) == ["customers", "orders", "products"]
    # The Chinese data is registered under pinyin names: the acceptance path (RUNBOOK §2).
    assert sorted(account.databases["coa3_v3_e2e_retail_zh"]["tables"]) == ["chanpin", "dingdan", "kehu"]
    where = account.databases["coa3_v3_e2e_retail_en"]["tables"]["orders"]["StorageDescriptor"]["Location"]
    assert where == f"s3://{bucket}/glue-en/orders/"
    assert "glue-en/orders/orders.csv" in account.buckets[bucket]["objects"]
    stack = account.stacks["coa3-v3-e2e-jdbc"]
    assert stack["tags"] == {fakes.MARKER: "coa3-v3"} and stack["status"] == "CREATE_COMPLETE"
    assert stack["parameters"] | {"LoaderKey": ""} == {
        "Prefix": "coa3",
        "Env": "v3",
        "VpcId": fakes.VPC_ID,
        "VpcCidr": fakes.VPC_CIDR,
        "PrivateSubnetA": "subnet-a",  # two zones, not two subnets of one zone
        "PrivateSubnetB": "subnet-b",
        "BucketName": bucket,
        "LoaderKey": "",
        "PostgresVersion": "17",
    }
    assert stack["parameters"]["LoaderKey"] in account.buckets[bucket]["objects"]
    assert document == {
        "kind": "coa-e2e-fixtures",
        "prefix": "coa3",
        "env": "v3",
        "region": fakes.REGION,
        "bucket": bucket,
        "glue": {
            "catalog_id": "123456789012",
            "en": "coa3_v3_e2e_retail_en",
            "zh": "coa3_v3_e2e_retail_zh",
            "zh_names": "ascii",
        },
        "jdbc": {
            "engine": "PostgreSQL",
            "host": "coa3-v3-e2e-pg.abcdefgh.rds.cn-northwest-1.amazonaws.com.cn",
            "port": 5432,
            "database": "e2esupply",
            "schema": "e2e_supply",
            "secret_arn": account.secret_arn("coa3/v3/e2e/jdbc-supply"),
            "stack": "coa3-v3-e2e-jdbc",
        },
    }
    assert report["jdbc"]["rows_read_as"] == "coa_reader"
    assert fixtures.problems(document, NAMES, fakes.REGION) == []


def test_create_prints_neither_the_account_id_nor_a_password(account, tmp_path, capsys):
    output = tmp_path / "fixtures.json"
    status, said = run("create", *TARGET, "--profile", "p", "--output", str(output), "--execute", capsys=capsys)

    assert status == 0
    for text in (said.out, said.err):
        assert fakes.ACCOUNT_ID not in text and "<ACCOUNT_ID>" in said.out
        assert "password-generated" not in text
    assert "password" not in output.read_text()
    assert output.stat().st_mode & 0o777 == 0o600
    # Neither login is ever read by the tool: the loader function reads them inside the VPC.
    assert account.called("secretsmanager:GetSecretValue") == []


def test_the_test_data_touches_nothing_of_another_deployment(account, tmp_path, capsys):
    """Test data without the deployment's prefix sits in the same account, and is left as it is."""
    account.buckets["coa-testdata-123456789012"] = {"tags": {}, "objects": {"glue-en/x.csv": b"1"}, "block": True}
    account.databases["retail_en"] = {"tags": {"coa:namespace": "ALL"}, "tables": {"orders": {}}}
    account.stacks["coa-testdb"] = {"status": "CREATE_COMPLETE", "tags": {}, "outputs": {}}
    account.add_secret("coa/jdbc/testdb", "live", {"coa:namespace": OTHER})
    before = json.dumps([account.buckets["coa-testdata-123456789012"], account.databases["retail_en"]], default=str)

    created(account, tmp_path, capsys)
    assert run("delete", *TARGET, "--profile", "p", "--execute") == 0

    after = json.dumps([account.buckets["coa-testdata-123456789012"], account.databases["retail_en"]], default=str)
    assert after == before
    assert account.stacks["coa-testdb"]["status"] == "CREATE_COMPLETE"
    assert account.secrets["coa/jdbc/testdb"]["tags"] == {"coa:namespace": OTHER}


def test_create_again_keeps_what_is_there(account, tmp_path, capsys):
    created(account, tmp_path, capsys)
    stacks_created = len(account.called("cloudformation:CreateStack"))

    _document, report = created(account, tmp_path, capsys)

    assert report["bucket"]["state"] == "kept" and report["jdbc"]["state"] == "kept"
    assert [g["state"] for g in report["glue"]] == ["kept", "kept"]
    assert len(account.called("cloudformation:CreateStack")) == stacks_created
    assert len(account.called("s3:CreateBucket")) == 1


@pytest.mark.parametrize("what", ["bucket", "database", "stack"])
def test_create_stops_at_something_of_that_name_it_did_not_make(what, account, tmp_path, capsys):
    if what == "bucket":
        account.buckets["coa3-v3-e2e-data-123456789012"] = {"tags": {"owner": "someone"}, "objects": {}, "block": True}
    elif what == "database":
        account.databases["coa3_v3_e2e_retail_en"] = {"tags": {}, "tables": {"theirs": {}}}
    else:
        account.stacks["coa3-v3-e2e-jdbc"] = {"status": "CREATE_COMPLETE", "tags": {}, "outputs": {}}

    status, said = run(
        "create", *TARGET, "--profile", "p", "--output", str(tmp_path / "f.json"), "--execute", capsys=capsys
    )

    assert status == 1
    assert f"does not carry {fakes.MARKER}=coa3-v3" in said.err
    assert not (tmp_path / "f.json").exists()


def test_a_stack_that_fails_says_so(account, tmp_path, capsys, monkeypatch):
    real = fakes.Client._cloudformation_create_stack

    def failing(self, **kwargs):
        real(self, **kwargs)
        account.stacks[kwargs["StackName"]].update(
            ends_as="ROLLBACK_COMPLETE", reason="Database: no such engine version"
        )

    monkeypatch.setattr(fakes.Client, "_cloudformation_create_stack", failing)

    status, said = run(
        "create", *TARGET, "--profile", "p", "--output", str(tmp_path / "f.json"), "--execute", capsys=capsys
    )

    assert status == 1
    assert "ended as ROLLBACK_COMPLETE" in said.err and "no such engine version" in said.err
    assert not (tmp_path / "f.json").exists()


def test_a_loader_that_did_not_load_stops_the_tool(account, tmp_path, capsys):
    account.loader_rows = [["0", "0", "0", "coa_reader"]]

    status, said = run(
        "create", *TARGET, "--profile", "p", "--output", str(tmp_path / "f.json"), "--execute", capsys=capsys
    )

    assert status == 1 and "did not load the sample schema as expected" in said.err
    assert not (tmp_path / "f.json").exists()


def test_the_jdbc_database_can_be_left_out(account, tmp_path, capsys):
    output = tmp_path / "fixtures.json"

    assert run("create", *TARGET, "--profile", "p", "--output", str(output), "--no-jdbc", "--execute") == 0

    assert json.loads(output.read_text())["jdbc"] is None
    assert "coa3-v3-e2e-jdbc" not in account.stacks and account.called("cloudformation:") == []


# ── the loader package and the template ──────────────────────────────────────


def test_the_loader_package_holds_the_handler_the_schema_and_the_pinned_client(monkeypatch):
    seen = {}

    def pip(argv, **_kwargs):
        seen["argv"] = argv
        wheel = Path(argv[argv.index("--dest") + 1]) / "pg8000-1.31.5-py3-none-any.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("pg8000/__init__.py", "version = 'stand-in'\n")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(tool.subprocess, "run", pip)

    first = tool.loader_package("https://mirror.example/simple")
    second = tool.loader_package("https://mirror.example/simple")

    names = zipfile.ZipFile(io.BytesIO(first)).namelist()
    assert names == ["index.py", "pg8000/__init__.py", "schema.sql", "seed.sql"]
    assert first == second  # the same inputs give the same bytes: the key in the bucket is their hash
    argv = seen["argv"]
    assert "--require-hashes" in argv and "--no-deps" in argv and "--only-binary=:all:" in argv
    assert argv[argv.index("--index-url") + 1] == "https://mirror.example/simple"
    assert argv[argv.index("-r") + 1].endswith("fixtures/jdbc/loader/requirements.txt")


def test_every_requirement_of_the_loader_is_pinned_by_version_and_hash():
    lines = (ROOT / "fixtures/jdbc/loader/requirements.txt").read_text().splitlines()
    packages = [line for line in lines if line and not line.startswith(("#", " "))]

    assert len(packages) == 5
    for index, line in enumerate(lines):
        if line in packages:
            assert "==" in line and line.endswith("\\")
            assert lines[index + 1].strip().startswith("--hash=sha256:")


def test_the_loader_splits_statements_outside_quotes():
    spec = importlib.util.spec_from_file_location("loader_index", ROOT / "fixtures/jdbc/loader/index.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["pg8000"] = SimpleNamespace()  # the function's own dependency; not needed to split text
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules["pg8000"]

    text = "-- a comment; with a semicolon\nCREATE TABLE t (a int);\nINSERT INTO t VALUES ('x;y');\n\nSELECT 1"
    assert module.statements(text) == ["CREATE TABLE t (a int)", "INSERT INTO t VALUES ('x;y')", "SELECT 1"]
    for name in ("schema.sql", "seed.sql"):
        statements = module.statements((ROOT / "sample-data/jdbc-postgres" / name).read_text(encoding="utf-8"))
        assert statements and all(s.count("'") % 2 == 0 for s in statements)


def jdbc_template(text: str | None = None) -> dict:
    """The JDBC template as CloudFormation reads it: YAML, with `!Ref`-style tags as one-key maps."""
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    def tag(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return {suffix: loader.construct_scalar(node)}
        build = loader.construct_sequence if isinstance(node, yaml.SequenceNode) else loader.construct_mapping
        return {suffix: build(node)}

    Loader.add_multi_constructor("!", tag)
    return yaml.load(text or (ROOT / "fixtures/jdbc/jdbc-postgres.yaml").read_text(), Loader)


def template_faults(template: dict) -> list[str]:
    """What CloudFormation refuses before it creates anything, as far as the file alone shows:
    a null anywhere, and a key a parameter or a resource cannot have."""
    faults = []

    def walk(value, where: str):
        if value is None:
            faults.append(f"{where}: null")
        elif isinstance(value, dict):
            for key, inner in value.items():
                walk(inner, f"{where}/{key}")
        elif isinstance(value, list):
            for index, inner in enumerate(value):
                walk(inner, f"{where}/{index}")

    walk(template, "")
    parameter_keys = {"Type", "Default", "Description", "AllowedPattern", "AllowedValues", "NoEcho", "MinLength"}
    for name, parameter in template["Parameters"].items():
        faults += [f"/Parameters/{name}/{key}: not a key of a parameter" for key in set(parameter) - parameter_keys]
    resource_keys = {"Type", "Properties", "DeletionPolicy", "UpdateReplacePolicy", "DependsOn"}
    for name, resource in template["Resources"].items():
        faults += [f"/Resources/{name}/{key}: not a key of a resource" for key in set(resource) - resource_keys]
    return faults


def test_the_template_has_no_null_and_no_key_cloudformation_does_not_know():
    """CreateStack refuses such a template: an unquoted description with a comma, inside a
    flow mapping, is two keys, the second without a value."""
    assert template_faults(jdbc_template()) == []
    text = (ROOT / "fixtures/jdbc/jdbc-postgres.yaml").read_text()
    quoted = "Description: 'the test-data bucket, which holds the loader package'"
    assert text.count(quoted) == 1
    as_it_was = jdbc_template(text.replace(quoted, quoted.replace("'", "")))
    assert template_faults(as_it_was) == [
        "/Parameters/BucketName/which holds the loader package: null",
        "/Parameters/BucketName/which holds the loader package: not a key of a parameter",
    ]


def test_the_tool_gives_the_stack_every_parameter_without_a_default_and_no_other():
    template = jdbc_template()
    required = {name for name, p in template["Parameters"].items() if "Default" not in p}
    source = (ROOT / "tools/fixtures.py").read_text()
    block = source.split("        parameters = {\n", 1)[1].split("        }\n", 1)[0]
    given = {line.split('"')[1] for line in block.splitlines()}
    assert len(given) == 9 and required <= given <= set(template["Parameters"]), (required, given)


def test_the_template_keeps_the_database_private_small_and_deletable():
    template = jdbc_template()
    resources = template["Resources"]
    database = resources["Database"]["Properties"]

    assert database["PubliclyAccessible"] is False and database["StorageEncrypted"] is True
    assert database["DBInstanceClass"] == "db.t4g.micro" and database["MultiAZ"] is False
    assert database["DeletionProtection"] is False and database["BackupRetentionPeriod"] == 0
    assert resources["Database"]["DeletionPolicy"] == "Delete"
    ingress = resources["DatabaseSecurityGroup"]["Properties"]["SecurityGroupIngress"]
    assert ingress == [
        {"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "CidrIp": {"Ref": "VpcCidr"}}
        | {"Description": "from the VPC of the deployment"}
    ]
    assert "SecurityGroupIngress" not in resources["LoaderSecurityGroup"]["Properties"]
    # Both passwords are generated by Secrets Manager; the template holds none and takes none.
    for name, secret in (("OwnerSecret", "pg-owner"), ("ReaderSecret", "jdbc-supply")):
        properties = resources[name]["Properties"]
        assert properties["Name"] == {"Sub": "${Prefix}/${Env}/e2e/" + secret}
        assert properties["GenerateSecretString"]["GenerateStringKey"] == "password"
    assert not [p for p in template["Parameters"] if "assword" in p]
    # Every fixed name starts with the deployment's prefix and environment.
    text = (ROOT / "fixtures/jdbc/jdbc-postgres.yaml").read_text()
    named = [
        line.split(":", 1)[1].strip()
        for line in text.splitlines()
        if "Name: !Sub" in line or "Identifier: !Sub" in line
    ]
    assert len(named) == 8 and all(
        n.startswith(("!Sub '${Prefix}-${Env}-e2e-", "!Sub '${Prefix}/${Env}/e2e/")) for n in named
    )


# ── binding ──────────────────────────────────────────────────────────────────


def test_a_namespace_is_added_to_the_list_and_taken_out_again():
    assert fixtures.tag_with(None, NS) == NS
    assert fixtures.tag_with(OTHER, NS) == f"{OTHER} {NS}"
    assert fixtures.tag_with(f"{OTHER} {NS}", NS) == f"{OTHER} {NS}"
    assert fixtures.tag_with("ALL", NS) == "ALL"  # Glue: already shared with every namespace
    assert fixtures.tag_without(f"{OTHER} {NS}", NS) == OTHER
    assert fixtures.tag_without(NS, NS) is None
    assert fixtures.tag_without(OTHER, NS) == OTHER
    assert fixtures.tag_without("ALL", NS) == "ALL"
    with pytest.raises(ValueError, match="is not a namespace id"):
        fixtures.tag_with(None, "ALL")


def test_a_full_tag_is_not_overwritten():
    listed = " ".join(f"{i:08d}-0000-4000-8000-000000000000" for i in range(6))

    with pytest.raises(ValueError, match="already lists 6 namespaces"):
        fixtures.tag_with(listed, NS)


def test_the_runner_binds_a_namespace_and_leaves_the_others(account, tmp_path, capsys):
    document, _report = created(account, tmp_path, capsys)
    session = account.session()
    account.databases["coa3_v3_e2e_retail_en"]["tags"]["coa3:namespace"] = OTHER  # a namespace kept for other use

    done = fixtures.bind(session, NAMES, document, NS, "en")

    assert account.databases["coa3_v3_e2e_retail_en"]["tags"]["coa3:namespace"] == f"{OTHER} {NS}"
    assert account.secrets["coa3/v3/e2e/jdbc-supply"]["tags"] == {"coa3:namespace": NS}
    assert "coa3:namespace" not in account.databases["coa3_v3_e2e_retail_zh"]["tags"]
    assert [d["changed"] for d in done] == [True, True]
    assert fixtures.bind(session, NAMES, document, NS, "en")[0]["changed"] is False  # again: nothing to write

    fixtures.bind(session, NAMES, document, OTHER, "zh")
    assert account.databases["coa3_v3_e2e_retail_zh"]["tags"]["coa3:namespace"] == OTHER
    assert account.secrets["coa3/v3/e2e/jdbc-supply"]["tags"] == {
        "coa3:namespace": NS
    }  # the zh namespace has no JDBC source

    fixtures.unbind(session, NAMES, document, NS, "en")
    assert account.databases["coa3_v3_e2e_retail_en"]["tags"]["coa3:namespace"] == OTHER
    assert account.secrets["coa3/v3/e2e/jdbc-supply"]["tags"] == {}


# ── delete ───────────────────────────────────────────────────────────────────


def test_delete_removes_what_create_made_and_nothing_else(account, tmp_path, capsys):
    before = {
        "buckets": sorted(account.buckets),
        "stacks": sorted(account.stacks),
        "secrets": sorted(account.secrets),
        "functions": sorted(account.functions),
    }
    created(account, tmp_path, capsys)

    status, said = run("delete", *TARGET, "--profile", "p", "--execute", capsys=capsys)

    report = json.loads(said.out)
    assert status == 0
    assert report["stack"] == "deleted" and report["bucket"].startswith("deleted")
    assert [g["state"] for g in report["glue"]] == ["deleted", "deleted"]
    assert account.databases == {}
    after = {
        "buckets": sorted(account.buckets),
        "stacks": sorted(account.stacks),
        "secrets": sorted(account.secrets),
        "functions": sorted(account.functions),
    }
    assert after == before


def test_delete_refuses_while_a_namespace_is_bound(account, tmp_path, capsys):
    document, _report = created(account, tmp_path, capsys)
    fixtures.bind(account.session(), NAMES, document, NS, "en")
    account.calls.clear()

    with pytest.raises(SystemExit) as stop:
        run("delete", *TARGET, "--profile", "p", "--execute")

    assert stop.value.code == 2
    assert "namespaces are still bound to the test data" in capsys.readouterr().err
    assert account.changing_calls() == [] and "coa3-v3-e2e-jdbc" in account.stacks

    # Taking the namespace out by hand (it no longer exists) lets the deletion go on.
    assert run("unbind", *TARGET, "--profile", "p", "--namespace-id", NS, "--execute") == 0
    assert run("delete", *TARGET, "--profile", "p", "--execute") == 0
    assert account.databases == {}


def test_delete_leaves_what_does_not_carry_the_tools_tag(account, capsys):
    bucket = "coa3-v3-e2e-data-123456789012"
    account.buckets[bucket] = {"tags": {}, "objects": {"glue-en/orders/orders.csv": b"x"}, "block": True}
    account.databases["coa3_v3_e2e_retail_en"] = {"tags": {}, "tables": {"orders": {}}}
    account.stacks["coa3-v3-e2e-jdbc"] = {"status": "CREATE_COMPLETE", "tags": {}, "outputs": {}}

    status, said = run("delete", *TARGET, "--profile", "p", "--execute", capsys=capsys)

    report = json.loads(said.out)
    assert status == 0
    assert report["stack"].startswith("left") and report["bucket"].startswith("left")
    assert report["glue"][0]["state"].startswith("left")
    assert account.changing_calls() == []
    assert account.buckets[bucket]["objects"] and account.databases["coa3_v3_e2e_retail_en"]["tables"]


def test_delete_keeps_a_bucket_and_a_database_that_hold_something_else(account, tmp_path, capsys):
    created(account, tmp_path, capsys)
    bucket = account.buckets["coa3-v3-e2e-data-123456789012"]
    bucket["objects"]["athena-check/result.csv"] = b"someone's query result"
    account.databases["coa3_v3_e2e_retail_en"]["tables"]["added_by_hand"] = {}

    status, said = run("delete", *TARGET, "--profile", "p", "--execute", capsys=capsys)

    report = json.loads(said.out)
    assert status == 0
    assert report["bucket"].startswith("left") and "athena-check/result.csv" in report["bucket"]
    assert list(bucket["objects"]) == ["athena-check/result.csv"]
    assert report["glue"][0]["state"].startswith("left") and "added_by_hand" in report["glue"][0]["state"]
    assert list(account.databases["coa3_v3_e2e_retail_en"]["tables"]) == ["added_by_hand"]
    assert "coa3_v3_e2e_retail_zh" not in account.databases


def test_status_reads_and_changes_nothing(account, tmp_path, capsys):
    document, _report = created(account, tmp_path, capsys)
    fixtures.bind(account.session(), NAMES, document, NS, "en")
    account.calls.clear()

    status, said = run("status", *TARGET, "--profile", "p", "--execute", capsys=capsys)

    report = json.loads(said.out)
    assert status == 0 and account.changing_calls() == []
    assert report["stack"] == {"coa3-v3-e2e-jdbc": "CREATE_COMPLETE"}
    assert report["bound_namespaces"]["Glue database coa3_v3_e2e_retail_en"] == NS
    assert report["bound_namespaces"]["Glue database coa3_v3_e2e_retail_zh"] is None


# ── the fixtures file, as the runner reads it ────────────────────────────────


def document():
    jdbc = {"host": "h", "port": 5432, "database": "e2esupply", "schema": "e2e_supply"}
    jdbc["secret_arn"] = f"arn:aws-cn:secretsmanager:{fakes.REGION}:123456789012:secret:coa3/v3/e2e/jdbc-supply-AbCdEf"
    return fixtures.document(NAMES, fakes.REGION, "123456789012", jdbc)


def test_a_fixtures_file_of_this_deployment_is_accepted_and_fills_the_run_parameters(tmp_path):
    path = tmp_path / "fixtures.json"
    path.write_text(json.dumps(document()))

    loaded = fixtures.load(path, NAMES, fakes.REGION)

    assert fixtures.environment(loaded) == {
        "E2E_GLUE_CATALOG_ID": "123456789012",
        "E2E_GLUE_REGION": fakes.REGION,
        "E2E_GLUE_DATABASE": "coa3_v3_e2e_retail_en",
        "E2E_ZH_GLUE_DATABASE": "coa3_v3_e2e_retail_zh",
        "E2E_ZH_NAMES": "ascii",
        "E2E_JDBC_ENGINE": "PostgreSQL",
        "E2E_JDBC_HOST": "h",
        "E2E_JDBC_PORT": "5432",
        "E2E_JDBC_DATABASE": "e2esupply",
        "E2E_JDBC_SECRET_ARN": document()["jdbc"]["secret_arn"],
        "E2E_JDBC_SCHEMA_FILTER": "e2e_supply",
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda d: d.update(kind="something else"), "it is not a fixtures file"),
        (lambda d: d.update(prefix="coa"), "it is for prefix 'coa', not 'coa3'"),
        (lambda d: d.update(env="dev"), "it is for env 'dev', not 'v3'"),
        (lambda d: d.update(region="cn-north-1"), "it is for region 'cn-north-1'"),
        # Test data without the deployment's prefix, under the deployment's header.
        (lambda d: d["glue"].update(en="retail_en"), "glue.en is 'retail_en', not 'coa3_v3_e2e_retail_en'"),
        (lambda d: d.update(bucket="coa-testdata-123456789012"), "not one of 'coa3-v3-e2e-data-…'"),
        (
            lambda d: d["jdbc"].update(
                secret_arn="arn:aws-cn:secretsmanager:cn-northwest-1:1:secret:coa/jdbc/testdb-x"
            ),
            "jdbc.secret_arn is not the secret 'coa3/v3/e2e/jdbc-supply' of this deployment",
        ),
        (lambda d: d["jdbc"].pop("host"), "jdbc.host is missing"),
        (lambda d: d["glue"].update(catalog_id="<ACCOUNT_ID>"), "glue.catalog_id is not an account id"),
    ],
)
def test_a_fixtures_file_of_anything_else_is_refused(change, reason, tmp_path, capsys):
    changed = document()
    change(changed)
    path = tmp_path / "fixtures.json"
    path.write_text(json.dumps(changed))

    with pytest.raises(SystemExit) as stop:
        fixtures.load(path, NAMES, fakes.REGION)

    assert stop.value.code == 2
    assert reason in capsys.readouterr().err


def test_a_fixtures_file_inside_a_checkout_or_unreadable_is_refused(tmp_path, capsys):
    for path, reason in (
        (ROOT / "fixtures.json", "is inside the git checkout"),
        (tmp_path / "none.json", "cannot be read"),
    ):
        with pytest.raises(SystemExit) as stop:
            fixtures.load(path, NAMES, fakes.REGION)
        assert stop.value.code == 2 and reason in capsys.readouterr().err


# ── the user of item 9 ───────────────────────────────────────────────────────


def test_the_runs_user_is_made_without_a_group_and_its_password_is_read_not_printed(account, capsys):
    made = fixtures.provision_viewer(account.session(), NAMES, "round-1")

    assert made["email"] == "e2e-viewer-round-1@example.com"
    assert account.users[made["email"]] == {"password": made["password"], "temporary": True, "groups": []}
    # opened under a login name (never the address); the temporary password is stored under that name
    assert account.logins[made["email"]] == "e2e-round-1" and "coa3-v3-idp/users/e2e-round-1" in account.secrets
    assert account.called("lambda:Invoke") == ["lambda:Invoke"]
    said = capsys.readouterr()
    assert made["password"] not in said.out + said.err

    again = fixtures.provision_viewer(account.session(), NAMES, "round-1")  # item 9 repeated: a new temporary password
    assert again["password"] != made["password"] and account.users[made["email"]]["temporary"] is True

    assert fixtures.remove_viewer(account.session(), NAMES, "round-1")["deleted"] is True
    assert made["email"] not in account.users and not [n for n in account.secrets if "idp/users/" in n]


def test_a_password_stored_under_another_deployments_name_is_not_read(account, monkeypatch):
    real = fakes.Client._lambda_invoke

    def elsewhere(self, **kwargs):
        answer = json.loads(real(self, **kwargs)["Payload"].read())
        answer["passwordSecretName"] = "coa-dev-idp/users/someone@example.com"
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}

    monkeypatch.setattr(fakes.Client, "_lambda_invoke", elsewhere)

    with pytest.raises(RuntimeError, match="not this deployment's identity provider"):
        fixtures.provision_viewer(account.session(), NAMES, "round-1")

    assert account.called("secretsmanager:GetSecretValue") == []


def test_a_password_the_run_makes_up_meets_the_realms_rule():
    made = {fixtures.new_password() for _ in range(20)}

    assert len(made) == 20
    assert all(len(p) >= 12 and p.isalnum() and not p.isalpha() and not p.isdigit() for p in made)
