#!/usr/bin/env python3
"""Creates, shows and deletes the acceptance run's own test data in ONE deployment.

  T="--prefix PFX --env ENV --region R --profile P"
  tools/fixtures.py create $T --output <file outside the checkout> [--execute]
  tools/fixtures.py status $T [--execute]
  tools/fixtures.py unbind $T --namespace-id <uuid> [--kind en|zh] [--execute]
  tools/fixtures.py delete $T [--even-if-bound] [--execute]

Without --execute every action is a rehearsal: it prints what it would create or delete and
the AWS operations it would call, opens no AWS session and writes nothing.

What `create` makes, all named for the deployment (lib/fixtures.py `Names`):

  S3 bucket      <prefix>-<env>-e2e-data-<account>   four public-access blocks, encryption, TLS-only policy
  Glue databases <prefix>_<env>_e2e_retail_en / _zh  three tables each over CSV files in that bucket
                                                     (zh: pinyin names, Chinese comments and values)
  stack          <prefix>-<env>-e2e-jdbc             fixtures/jdbc/jdbc-postgres.yaml: RDS PostgreSQL
                                                     db.t4g.micro in two private subnets of the deployment's
                                                     VPC, not public, admits tcp/5432 from the VPC only;
                                                     the owner's and the reader's logins as two secrets whose
                                                     passwords Secrets Manager generates (they never reach
                                                     this machine); a loader function in the VPC
  the sample schema, loaded by that function, and the reader login the JDBC source will use

and writes the fixtures file run.py takes (--fixtures): names, the database's address and the
reader secret's ARN, no credential. The file holds the account id, so it must be outside every
git checkout. `create` can be run again: what exists and carries this tool's tag is kept.

`delete` removes exactly that, and only what carries the tag `coa-e2e-fixture-of=<prefix>-<env>`
this tool put there: the stack; the tables it defined, and each database when nothing else is
left in it; the objects under its own key prefixes, and the bucket when it is then empty. It
refuses while a namespace is still bound to the data (the `<prefix>:namespace` tags), because
that namespace's sources would break: tear the run down first (run.py --teardown), take a
namespace that no longer exists out with `unbind`, or say --even-if-bound.

--prefix, --env and --region have no default. A prefix of a frozen live environment, or of its
family, is refused before any AWS call (platform/guard); so is an environment that is not a
name. Nothing here reads or writes a bucket, database, secret or parameter of another deployment.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib import cmd  # noqa: E402
from lib import fixtures as fx  # noqa: E402

SAMPLE = ROOT / "sample-data"
JDBC = ROOT / "fixtures" / "jdbc"
TEMPLATE = JDBC / "jdbc-postgres.yaml"
LOADER = JDBC / "loader"
# (key in the fixtures file, folder of sample-data, table definitions, key prefix in the bucket)
DATASETS = (("en", "glue-en", "tables.json"), ("zh", "glue-zh", "tables.ascii-names.json"))
LOADER_PREFIX = "loader"
EXPECTED_ROWS = ["5", "3", "12"]  # suppliers, warehouses, shipments (sample-data/jdbc-postgres/seed.sql)
STACK_WAIT_SECONDS = 45 * 60
POLL_SECONDS = 15


class Stop(Exception):
    """The action cannot go on; the message says why. Exit status 1."""


def _code(error: Exception) -> str:
    return getattr(error, "response", {}).get("Error", {}).get("Code", type(error).__name__)


def _say(masker, document: dict) -> None:
    print(masker(json.dumps(document, indent=2, ensure_ascii=False)), flush=True)


# ---------------------------------------------------------------- rehearsal


def rehearsal(action: str, names: fx.Names, args) -> dict:
    """What the action would do, without an AWS session. The account id is not known here."""
    bucket = names.bucket("<ACCOUNT_ID>")
    data = {
        "bucket": bucket,
        "glue_databases": [names.glue_en, names.glue_zh],
        "stack": names.stack,
        "secrets": [names.owner_secret, names.reader_secret],
    }
    steps = {
        "create": [
            ("account", ["sts:GetCallerIdentity"]),
            (
                f"bucket {bucket}",
                ["s3:GetBucketTagging", "s3:CreateBucket", "s3:PutPublicAccessBlock", "s3:PutBucketEncryption"]
                + ["s3:PutBucketPolicy", "s3:PutBucketTagging", "s3:GetPublicAccessBlock"],
            ),
            (
                f"Glue databases {names.glue_en}, {names.glue_zh}: 3 tables each over uploaded CSV files",
                ["s3:PutObject", "glue:GetTags", "glue:CreateDatabase", "glue:CreateTable", "glue:UpdateTable"],
            ),
            *(
                []
                if args.no_jdbc
                else [
                    (
                        "the deployment's VPC and two of its private subnets",
                        ["ssm:GetParameter " + names.vpc_parameter, "ec2:DescribeVpcs", "ec2:DescribeSubnets"]
                        + ["rds:DescribeDBSubnetGroups " + names.graph_subnet_group + " (a VPC the deployment was handed)"],
                    ),
                    ("loader package (pip download of the pinned files, on this machine)", ["s3:PutObject"]),
                    (
                        f"stack {names.stack} (PostgreSQL db.t4g.micro, two secrets, loader function)",
                        ["cloudformation:DescribeStacks", "cloudformation:CreateStack"],
                    ),
                    ("sample schema and the reader login", [f"lambda:Invoke {names.deployment}-e2e-pg-loader"]),
                ]
            ),
            (f"fixtures file {args.output or '<--output>'}", []),
        ],
        "status": [
            ("account", ["sts:GetCallerIdentity"]),
            (
                "what exists, and which namespaces are bound",
                [
                    "s3:GetBucketTagging",
                    "glue:GetTags",
                    "cloudformation:DescribeStacks",
                    "secretsmanager:DescribeSecret",
                ],
            ),
        ],
        "unbind": [
            ("account", ["sts:GetCallerIdentity"]),
            (
                f"take namespace {args.namespace_id} out of the tag {names.tag_key}",
                ["glue:GetTags", "glue:TagResource", "glue:UntagResource"]
                + ["secretsmanager:DescribeSecret", "secretsmanager:TagResource", "secretsmanager:UntagResource"],
            ),
        ],
        "delete": [
            ("account", ["sts:GetCallerIdentity"]),
            ("refuse while a namespace is bound", ["glue:GetTags", "secretsmanager:DescribeSecret"]),
            (f"stack {names.stack}", ["cloudformation:DescribeStacks", "cloudformation:DeleteStack"]),
            (
                f"the tables this tool defined in {names.glue_en}, {names.glue_zh}; each database when then empty",
                ["glue:GetTags", "glue:DeleteTable", "glue:GetTables", "glue:DeleteDatabase"],
            ),
            (
                f"objects under glue-en/, glue-zh/, {LOADER_PREFIX}/ of {bucket}; the bucket when then empty",
                ["s3:GetBucketTagging", "s3:ListObjectVersions", "s3:DeleteObjects", "s3:DeleteBucket"],
            ),
        ],
    }[action]
    return {
        "mode": "rehearsal: no AWS call was made; add --execute to act",
        "action": action,
        "deployment": names.deployment,
        "region": args.region,
        "test_data": data,
        "would": [{"step": step, "calls": calls} for step, calls in steps],
    }


# ---------------------------------------------------------------- bucket and Glue data


def _marked(tags: dict | None, names: fx.Names) -> bool:
    return (tags or {}).get(fx.MARKER_TAG) == names.deployment


def _owner(tags: dict | None, names: fx.Names) -> str:
    if tags is None:
        return "absent"
    return "this tool's" if _marked(tags, names) else "exists, not this tool's"


def _bucket_tags(s3, bucket: str) -> dict | None:
    """The bucket's tags; None when there is no such bucket."""
    try:
        return {t["Key"]: t["Value"] for t in s3.get_bucket_tagging(Bucket=bucket)["TagSet"]}
    except Exception as error:  # noqa: BLE001 - told apart by the code below
        if _code(error) == "NoSuchBucket":
            return None
        if _code(error) == "NoSuchTagSet":
            return {}
        raise


def ensure_bucket(s3, names: fx.Names, region: str, bucket: str) -> str:
    tags = _bucket_tags(s3, bucket)
    if tags is not None:
        if not _marked(tags, names):
            raise Stop(
                f"the bucket {bucket} exists and does not carry {fx.MARKER_TAG}={names.deployment}: not this tool's"
            )
        return "kept"
    extra = {} if region == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": region}}
    s3.create_bucket(Bucket=bucket, **extra)
    # Tagged first: whatever fails next, `delete` recognises the bucket as its own.
    s3.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [{"Key": fx.MARKER_TAG, "Value": names.deployment}]})
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    arn = f"arn:{cmd.partition_of(region)}:s3:::{bucket}"
    deny_plain = {
        "Sid": "DenyInsecureTransport",
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:*",
        "Resource": [arn, arn + "/*"],
        "Condition": {"Bool": {"aws:SecureTransport": "false"}},
    }
    s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps({"Version": "2012-10-17", "Statement": [deny_plain]}))
    block = s3.get_public_access_block(Bucket=bucket)["PublicAccessBlockConfiguration"]
    if len(block) != 4 or not all(block.values()):
        raise Stop(f"the public access block of {bucket} is not fully set: {block}")
    return "created"


def _database_arn(names: fx.Names, region: str, account: str, database: str) -> str:
    return f"arn:{cmd.partition_of(region)}:glue:{region}:{account}:database/{database}"


def _database_tags(glue, arn: str) -> dict | None:
    """The database's tags; None when there is no such database."""
    try:
        return glue.get_tags(ResourceArn=arn).get("Tags", {})
    except Exception as error:  # noqa: BLE001
        if _code(error) == "EntityNotFoundException":
            return None
        raise


def _definitions(folder: str, file: str) -> dict:
    return json.loads((SAMPLE / folder / file).read_text(encoding="utf-8"))


def ensure_dataset(s3, glue, names: fx.Names, region: str, account: str, bucket: str, database: str, folder, file):
    defs = _definitions(folder, file)
    arn = _database_arn(names, region, account, database)
    tags = _database_tags(glue, arn)
    if tags is not None and not _marked(tags, names):
        raise Stop(f"the Glue database {database} exists and does not carry {fx.MARKER_TAG}={names.deployment}")
    uploaded = []
    for table in defs["tables"]:
        for path in sorted((SAMPLE / folder / table["folder"]).glob("*.csv")):
            key = f"{folder}/{table['folder']}/{path.name}"
            s3.put_object(Bucket=bucket, Key=key, Body=path.read_bytes())
            uploaded.append(key)
    if tags is None:
        glue.create_database(
            DatabaseInput={"Name": database, "Description": defs["database_description"]},
            Tags={fx.MARKER_TAG: names.deployment},
        )
    tables = []
    for table in defs["tables"]:
        definition = copy.deepcopy(table["table"])
        definition["StorageDescriptor"]["Location"] = f"s3://{bucket}/{folder}/{table['folder']}/"
        try:
            glue.create_table(DatabaseName=database, TableInput=definition)
        except Exception as error:  # noqa: BLE001
            if _code(error) != "AlreadyExistsException":
                raise
            glue.update_table(DatabaseName=database, TableInput=definition)
        tables.append(definition["Name"])
    return {
        "database": database,
        "state": "kept" if tags is not None else "created",
        "tables": tables,
        "objects": uploaded,
    }


# ---------------------------------------------------------------- the JDBC test database


def private_subnets(session, names: fx.Names) -> dict:
    """The deployment's VPC, its address range and two private subnets in different zones."""
    vpc_id = session.client("ssm").get_parameter(Name=names.vpc_parameter)["Parameter"]["Value"]
    ec2 = session.client("ec2")
    vpc = ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"][0]
    found = ec2.describe_subnets(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}, {"Name": "tag:aws-cdk:subnet-type", "Values": ["Private"]}]
    )["Subnets"]
    by_zone: dict[str, str] = {}
    for subnet in sorted(found, key=lambda s: (s["AvailabilityZone"], s["SubnetId"])):
        by_zone.setdefault(subnet["AvailabilityZone"], subnet["SubnetId"])
    if len(by_zone) < 2:
        # Only a VPC the network stack created has subnets with that tag. In a VPC the deployment was
        # handed, its private subnets are the ones it was given: those of its graph database's subnet group.
        group = names.graph_subnet_group
        listed = session.client("neptune").describe_db_subnet_groups(DBSubnetGroupName=group)["DBSubnetGroups"]
        by_zone = {}
        for subnet in sorted(
            (s for g in listed for s in g["Subnets"]),
            key=lambda s: (s["SubnetAvailabilityZone"]["Name"], s["SubnetIdentifier"]),
        ):
            by_zone.setdefault(subnet["SubnetAvailabilityZone"]["Name"], subnet["SubnetIdentifier"])
    if len(by_zone) < 2:
        raise Stop(
            f"the VPC {vpc_id} has private subnets in {len(by_zone)} zone(s), by the tag "
            f"aws-cdk:subnet-type=Private and by the subnet group {names.graph_subnet_group}; "
            "the database's subnet group needs two"
        )
    first, second = list(by_zone.values())[:2]
    return {"vpc_id": vpc_id, "cidr": vpc["CidrBlock"], "subnets": [first, second]}


def loader_package(index_url: str | None = None) -> bytes:
    """The loader function's code: its handler, the sample schema and the pinned PostgreSQL client.

    The client's files are downloaded by pip on this machine, each checked against the hash in
    fixtures/jdbc/loader/requirements.txt, and unpacked as they are (pure-Python wheels). The
    archive is built the same way every time, so the same inputs give the same bytes.
    """
    files: dict[str, bytes] = {
        "index.py": (LOADER / "index.py").read_bytes(),
        "schema.sql": (SAMPLE / "jdbc-postgres" / "schema.sql").read_bytes(),
        "seed.sql": (SAMPLE / "jdbc-postgres" / "seed.sql").read_bytes(),
    }
    with tempfile.TemporaryDirectory(prefix="e2e-loader-") as tmp:
        argv = [sys.executable, "-m", "pip", "download", "--quiet", "--disable-pip-version-check", "--no-deps"]
        argv += ["--require-hashes", "--only-binary=:all:", "--python-version", "3.12", "--implementation", "py"]
        argv += ["--abi", "none", "--platform", "any", "--dest", tmp, "-r", str(LOADER / "requirements.txt")]
        if index_url:
            argv += ["--index-url", index_url]
        done = subprocess.run(argv, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            raise Stop(
                f"the loader's packages could not be downloaded (pip exit {done.returncode}): {done.stderr[-600:]}"
            )
        for wheel in sorted(Path(tmp).glob("*.whl")):
            with zipfile.ZipFile(wheel) as archive:
                for name in archive.namelist():
                    if not name.endswith("/"):
                        files[name] = archive.read(name)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            archive.writestr(info, files[name], zipfile.ZIP_DEFLATED)
    return out.getvalue()


def _stack(cloudformation, name: str) -> dict | None:
    try:
        return cloudformation.describe_stacks(StackName=name)["Stacks"][0]
    except Exception as error:  # noqa: BLE001
        if _code(error) == "ValidationError" and "does not exist" in str(error):
            return None
        raise


def _wait_stack(cloudformation, name: str, done: tuple[str, ...], gone_is_done: bool = False) -> dict | None:
    end = time.time() + STACK_WAIT_SECONDS
    while True:
        stack = _stack(cloudformation, name)
        if stack is None:
            if gone_is_done:
                return None
            raise Stop(f"the stack {name} disappeared while it was awaited")
        status = stack["StackStatus"]
        if status in done:
            return stack
        if not status.endswith("_IN_PROGRESS"):
            reason = stack.get("StackStatusReason", "")
            raise Stop(
                f"the stack {name} ended as {status}: {reason} "
                "(read its events for the first failure; `delete` removes what is left, then `create` again)"
            )
        if time.time() >= end:
            raise Stop(f"the stack {name} is still {status} after {STACK_WAIT_SECONDS // 60} minutes")
        time.sleep(POLL_SECONDS)


def ensure_jdbc(session, names: fx.Names, bucket: str, args) -> dict:
    cloudformation = session.client("cloudformation")
    stack = _stack(cloudformation, names.stack)
    state = "kept"
    if stack is not None and not _marked({t["Key"]: t["Value"] for t in stack.get("Tags", [])}, names):
        raise Stop(f"the stack {names.stack} exists and does not carry {fx.MARKER_TAG}={names.deployment}")
    if stack is None:
        network = private_subnets(session, names)
        package = loader_package(args.pip_index_url)
        key = f"{LOADER_PREFIX}/{hashlib.sha256(package).hexdigest()[:16]}.zip"
        session.client("s3").put_object(Bucket=bucket, Key=key, Body=package)
        parameters = {
            "Prefix": names.prefix,
            "Env": names.env,
            "VpcId": network["vpc_id"],
            "VpcCidr": network["cidr"],
            "PrivateSubnetA": network["subnets"][0],
            "PrivateSubnetB": network["subnets"][1],
            "BucketName": bucket,
            "LoaderKey": key,
            "PostgresVersion": args.postgres_version,
        }
        cloudformation.create_stack(
            StackName=names.stack,
            TemplateBody=TEMPLATE.read_text(encoding="utf-8"),
            Parameters=[{"ParameterKey": k, "ParameterValue": v} for k, v in parameters.items()],
            Capabilities=["CAPABILITY_NAMED_IAM"],
            Tags=[{"Key": fx.MARKER_TAG, "Value": names.deployment}],
        )
        state = "created"
    stack = _wait_stack(cloudformation, names.stack, ("CREATE_COMPLETE", "UPDATE_COMPLETE"))
    outputs = {o["OutputKey"]: o["OutputValue"] for o in (stack or {}).get("Outputs", [])}
    answer = session.client("lambda").invoke(FunctionName=outputs["LoaderFunction"], Payload=b'{"action": "load"}')
    loaded = json.loads(answer["Payload"].read() or b"null")
    rows = (loaded or {}).get("rows") if isinstance(loaded, dict) else None
    if answer.get("FunctionError") or not rows or rows[0][:3] != EXPECTED_ROWS:
        # The function's answer holds row counts or an error text; no credential.
        raise Stop(f"the loader did not load the sample schema as expected ({EXPECTED_ROWS}): {str(loaded)[:400]}")
    return {
        "state": state,
        "engine": "PostgreSQL",
        "host": outputs["DatabaseHost"],
        "port": int(outputs["DatabasePort"]),
        "database": outputs["DatabaseName"],
        "schema": "e2e_supply",
        "secret_arn": outputs["ReaderSecretArn"],
        "stack": names.stack,
        "rows_read_as": rows[0][3],
    }


# ---------------------------------------------------------------- the actions


def bindings(session, names: fx.Names, region: str, account: str) -> dict:
    """Which namespaces each tagged resource of the test data is bound to (None: none, or no such resource)."""
    glue, found = session.client("glue"), {}
    for database in (names.glue_en, names.glue_zh):
        tags = _database_tags(glue, _database_arn(names, region, account, database))
        found[f"Glue database {database}"] = (tags or {}).get(names.tag_key)
    try:
        tags = session.client("secretsmanager").describe_secret(SecretId=names.reader_secret).get("Tags") or []
        found[f"secret {names.reader_secret}"] = next((t["Value"] for t in tags if t["Key"] == names.tag_key), None)
    except Exception as error:  # noqa: BLE001
        if _code(error) != "ResourceNotFoundException":
            raise
        found[f"secret {names.reader_secret}"] = None
    return found


def create(session, names: fx.Names, args, account: str) -> dict:
    bucket = names.bucket(account)
    s3, glue = session.client("s3"), session.client("glue")
    report: dict = {"bucket": {"name": bucket, "state": ensure_bucket(s3, names, args.region, bucket)}, "glue": []}
    for key, folder, file in DATASETS:
        database = names.glue_en if key == "en" else names.glue_zh
        report["glue"].append(ensure_dataset(s3, glue, names, args.region, account, bucket, database, folder, file))
    jdbc = None
    if not args.no_jdbc:
        jdbc = ensure_jdbc(session, names, bucket, args)
        report["jdbc"] = jdbc
        jdbc = {k: v for k, v in jdbc.items() if k not in ("state", "rows_read_as")}
    else:
        report["jdbc"] = "not created (--no-jdbc): item 4 will be not-run for the JDBC source"
    output = Path(args.output).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    document = fx.document(names, args.region, account, jdbc)
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(document, indent=2) + "\n")
    report["fixtures_file"] = str(output)
    return report


def status(session, names: fx.Names, args, account: str) -> dict:
    bucket = names.bucket(account)
    stack = _stack(session.client("cloudformation"), names.stack)
    glue = session.client("glue")
    databases = {
        d: _owner(_database_tags(glue, _database_arn(names, args.region, account, d)), names)
        for d in (names.glue_en, names.glue_zh)
    }
    return {
        "bucket": {bucket: _owner(_bucket_tags(session.client("s3"), bucket), names)},
        "glue_databases": databases,
        "stack": {names.stack: stack["StackStatus"] if stack else "absent"},
        "bound_namespaces": bindings(session, names, args.region, account),
    }


def unbind(session, names: fx.Names, args, account: str) -> dict:
    document = fx.document(names, args.region, account, None)
    secret = None
    if args.kind == "en":
        try:
            secret = session.client("secretsmanager").describe_secret(SecretId=names.reader_secret)["ARN"]
        except Exception as error:  # noqa: BLE001
            if _code(error) != "ResourceNotFoundException":
                raise
    document["jdbc"] = {"secret_arn": secret} if secret else None
    return {"unbound": fx.unbind(session, names, document, args.namespace_id, args.kind)}


def delete(session, names: fx.Names, args, account: str) -> dict:
    bucket = names.bucket(account)
    bound = {k: v for k, v in bindings(session, names, args.region, account).items() if v}
    if bound and not args.even_if_bound:
        cmd.refuse(
            "fixtures",
            "namespaces are still bound to the test data, and their sources would break: "
            + "; ".join(f"{k}: {v}" for k, v in bound.items())
            + ". Tear the run down first (run.py --teardown), `unbind` a namespace that no longer exists, "
            "or pass --even-if-bound",
        )
    report: dict = {"stack": None, "glue": [], "bucket": None}
    cloudformation = session.client("cloudformation")
    stack = _stack(cloudformation, names.stack)
    if stack is None:
        report["stack"] = "absent"
    elif not _marked({t["Key"]: t["Value"] for t in stack.get("Tags", [])}, names):
        report["stack"] = f"left: it does not carry {fx.MARKER_TAG}={names.deployment}"
    else:
        cloudformation.delete_stack(StackName=names.stack)
        _wait_stack(cloudformation, names.stack, ("DELETE_COMPLETE",), gone_is_done=True)
        report["stack"] = "deleted"
    glue = session.client("glue")
    for key, folder, file in DATASETS:
        database = names.glue_en if key == "en" else names.glue_zh
        tags = _database_tags(glue, _database_arn(names, args.region, account, database))
        if tags is None:
            report["glue"].append({"database": database, "state": "absent"})
            continue
        if not _marked(tags, names):
            report["glue"].append({"database": database, "state": f"left: no {fx.MARKER_TAG}={names.deployment}"})
            continue
        dropped = []
        for table in _definitions(folder, file)["tables"]:
            try:
                glue.delete_table(DatabaseName=database, Name=table["table"]["Name"])
                dropped.append(table["table"]["Name"])
            except Exception as error:  # noqa: BLE001
                if _code(error) != "EntityNotFoundException":
                    raise
        others = [t["Name"] for t in glue.get_tables(DatabaseName=database).get("TableList", [])]
        if others:
            state = f"left: it holds tables this tool did not define ({', '.join(others[:5])})"
        else:
            glue.delete_database(Name=database)
            state = "deleted"
        report["glue"].append({"database": database, "state": state, "tables_deleted": dropped})
    s3 = session.client("s3")
    tags = _bucket_tags(s3, bucket)
    if tags is None:
        report["bucket"] = "absent"
    elif not _marked(tags, names):
        report["bucket"] = f"left: it does not carry {fx.MARKER_TAG}={names.deployment}"
    else:
        removed = 0
        for prefix in (*(folder for _key, folder, _file in DATASETS), LOADER_PREFIX):
            listed = s3.list_object_versions(Bucket=bucket, Prefix=prefix + "/")
            while True:
                objects = [
                    {"Key": o["Key"], "VersionId": o["VersionId"]}
                    for o in listed.get("Versions", []) + listed.get("DeleteMarkers", [])
                ]
                if objects:
                    s3.delete_objects(Bucket=bucket, Delete={"Objects": objects})
                    removed += len(objects)
                if not listed.get("IsTruncated"):
                    break
                listed = s3.list_object_versions(
                    Bucket=bucket,
                    Prefix=prefix + "/",
                    KeyMarker=listed["NextKeyMarker"],
                    VersionIdMarker=listed["NextVersionIdMarker"],
                )
        rest = s3.list_object_versions(Bucket=bucket)
        left = [o["Key"] for o in rest.get("Versions", []) + rest.get("DeleteMarkers", [])]
        if left:
            report["bucket"] = f"left: {removed} objects of this tool deleted, others remain ({', '.join(left[:5])})"
        else:
            s3.delete_bucket(Bucket=bucket)
            report["bucket"] = f"deleted ({removed} objects)"
    return report


ACTIONS = {"create": create, "status": status, "unbind": unbind, "delete": delete}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=sorted(ACTIONS))
    cmd.add_target_arguments(ap)
    ap.add_argument("--region", required=True, help="AWS region of the deployment (no default on purpose)")
    ap.add_argument("--profile", help="AWS CLI profile; required with --execute (no default on purpose)")
    ap.add_argument("--execute", action="store_true", help="act; without it the action is only rehearsed")
    ap.add_argument("--output", help="create: where the fixtures file goes (outside every git checkout)")
    ap.add_argument("--no-jdbc", action="store_true", help="create: leave the JDBC test database out")
    ap.add_argument("--postgres-version", default="17", help="create: engine version of the test database")
    ap.add_argument("--pip-index-url", help="create: package index for the loader's pinned files (a mirror)")
    ap.add_argument("--namespace-id", help="unbind: the namespace to take out of the tags")
    ap.add_argument("--kind", choices=["en", "zh"], default="en", help="unbind: which data the namespace used")
    ap.add_argument("--even-if-bound", action="store_true", help="delete: although namespaces are bound")
    args = ap.parse_args(argv)
    # Before anything else: which deployment's test data this is. A frozen one stops here.
    names = fx.names_for(args.prefix, args.env)
    problem = cmd.data_target_problem(args.prefix, names.glue_en, names.bucket("0"))
    if problem:
        cmd.refuse("fixtures", problem)
    if args.action == "create":
        if not args.output:
            ap.error("create needs --output: where the fixtures file for run.py goes")
        problem = fx.file_problem(args.output)
        if problem:
            cmd.refuse("fixtures", problem)
    if args.action == "unbind" and not args.namespace_id:
        ap.error("unbind needs --namespace-id")
    if not args.execute:
        print(json.dumps(rehearsal(args.action, names, args), indent=2, ensure_ascii=False))
        return 0
    if not args.profile:
        ap.error("--execute needs --profile: the AWS CLI profile to act with (no default on purpose)")
    session = cmd.session(args)
    account = {"id": ""}

    def masker(text: str) -> str:
        return text.replace(account["id"], "<ACCOUNT_ID>") if account["id"] else text

    try:
        account["id"] = session.client("sts").get_caller_identity()["Account"]
        report = ACTIONS[args.action](session, names, args, account["id"])
    except Stop as stop:
        print(masker(f"ERROR: fixtures: {stop}"), file=sys.stderr)
        return 1
    _say(masker, {"action": args.action, "deployment": names.deployment, "region": args.region, **report})
    return 0


if __name__ == "__main__":
    sys.exit(main())
