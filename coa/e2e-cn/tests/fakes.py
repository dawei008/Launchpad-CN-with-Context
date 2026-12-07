"""Stand-ins the offline tests run the tools and the runner against: one AWS account that
remembers what was done to it, one entry that answers over HTTPS with its own CA, one
identity provider that knows temporary passwords, and one console the scripted items drive.

Nothing here reaches a network other than loopback. Every AWS call is recorded as
"<service>:<Operation>" in ``Account.calls``; a call nothing here knows is an error of the test.
"""

from __future__ import annotations

import datetime
import io
import ipaddress
import json
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from botocore.exceptions import ClientError

ACCOUNT_ID = "123456789012"
REGION = "cn-northwest-1"
VPC_ID, VPC_CIDR = "vpc-0aaa", "10.1.0.0/16"
MARKER = "coa-e2e-fixture-of"
# The console's built-in (emergency) administrator, as the tests name it: the one place. The
# scripts themselves take the name as an argument (--console-user) and hold none.
CONSOLE_ADMIN = "local-admin"
MCP_CLIENT = "coa-mcp-cli"  # what a deployment keeps under /<prefix>/mcp-client-id


def client_error(code: str, message: str = "", operation: str = "Operation") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message or code}}, operation)


def _operation(method: str) -> str:
    return "".join(part.capitalize() for part in method.split("_"))


class Account:
    """One account and region. `deploy(prefix, env)` puts a healthy COA deployment into it."""

    def __init__(self):
        self.calls: list[str] = []
        self.sessions: list[dict] = []
        self.buckets: dict[str, dict] = {}
        self.databases: dict[str, dict] = {}
        self.secrets: dict[str, dict] = {}
        self.stacks: dict[str, dict] = {}
        self.functions: dict[str, dict] = {}
        self.parameters: dict[str, str] = {}
        # A deployment in a VPC it was handed: no subnet carries the CDK's tag, and the subnets it was
        # given are those of its graph database's subnet group (name -> (subnet, zone) pairs).
        self.handed_vpc = False
        self.subnet_groups: dict[str, list[tuple[str, str]]] = {}
        self.secure_parameters: set[str] = set()
        self.users: dict[str, dict] = {}  # the identity provider's accounts, by e-mail or login name
        self.logins: dict[str, str] = {}  # the login name each account opened by add-user was given, by e-mail
        self.loader_rows = [["5", "3", "12", "coa_reader"]]
        self.pending_stack_polls = 1  # describe calls a stack stays *_IN_PROGRESS for
        self.domains: list[dict] = []
        self.db_instances: list[dict] = []
        self.load_balancers: list[dict] = []
        self.rest_apis: list[dict] = []
        self.security_groups: list[dict] = []
        self.network_interfaces: list[dict] = []

    # -- what the tests read
    def called(self, prefix: str) -> list[str]:
        return [c for c in self.calls if c.startswith(prefix)]

    def changing_calls(self) -> list[str]:
        verbs = ("Create", "Delete", "Put", "Update", "Tag", "Untag", "Invoke")
        return [c for c in self.calls if c.split(":", 1)[1].startswith(verbs)]

    def secret_arn(self, name: str) -> str:
        return f"arn:aws-cn:secretsmanager:{REGION}:{ACCOUNT_ID}:secret:{name}-AbCdEf"

    def add_secret(self, name: str, value: str, tags: dict | None = None) -> str:
        self.secrets[name] = {"value": value, "tags": dict(tags or {}), "arn": self.secret_arn(name)}
        return self.secrets[name]["arn"]

    def deploy(self, prefix: str, env: str, stacks: int = 16) -> None:
        """A complete, private deployment `<prefix>-<env>`: stacks, VPC, data stores, one entry."""
        base = f"{prefix}-{env}"
        names = ["network", "eni-warm", "identity", "storage", "authnz", "namespace", "sources", "serve"]
        names += ["metric-service", "ontology", "api", "mcp", "vkg", "web", "control-plane", "monitoring"]
        for name in names[:stacks]:
            self.stacks[f"{base}-{name}"] = {"status": "CREATE_COMPLETE", "tags": {}, "outputs": {}}
        self.parameters[f"/{prefix}/{env}/network/vpc-id"] = VPC_ID
        self.parameters[f"/{prefix}/mcp-client-id"] = MCP_CLIENT
        self.functions[f"{base}-idp-init"] = {"policy": None}
        self.functions[f"{base}-sources-api"] = {"policy": None}
        self.add_secret(f"{base}-idp/initial-admin-password", "Temp-Admin-Password-1")
        self.users["admin"] = {"password": "Temp-Admin-Password-1", "temporary": True, "groups": ["Admin"]}
        self.buckets[f"{base}-web-{ACCOUNT_ID}"] = {"tags": {}, "objects": {}, "block": True, "policy": True}
        self.security_groups = [
            {"GroupId": "sg-entry", "IpPermissions": [_rule(8443, "0.0.0.0/0")]},
            {"GroupId": "sg-data", "IpPermissions": [_rule(8182, VPC_CIDR)]},
        ]
        self.domains = [
            {"DomainName": f"{base}-vectors", "VPCOptions": {"VPCId": VPC_ID, "SecurityGroupIds": ["sg-data"]}}
        ]
        self.db_instances = [
            _instance(f"{base}-graph", "neptune", "sg-data"),
            _instance(f"{base}-idp-db", "postgres", "sg-data"),
        ]
        self.load_balancers = [
            {"LoadBalancerArn": "arn:entry", "LoadBalancerName": f"{base}-entry", "VpcId": VPC_ID}
            | {"Scheme": "internet-facing", "Type": "network", "ports": [8443]}
        ]
        self.network_interfaces = [
            {
                "NetworkInterfaceId": "eni-nat",
                "InterfaceType": "nat_gateway",
                "Association": {"PublicIp": "198.51.100.7"},
            },
            {"NetworkInterfaceId": "eni-nlb", "InterfaceType": "network_load_balancer"}
            | {"Association": {"PublicIp": "198.51.100.8"}},
            {"NetworkInterfaceId": "eni-task", "InterfaceType": "interface"},
        ]
        self.rest_apis = [{"name": f"{base}-api", "endpointConfiguration": {"types": ["PRIVATE"]}}]

    def session(self, **kwargs) -> Session:
        self.sessions.append(kwargs)
        return Session(self)


def _rule(port: int, cidr: str) -> dict:
    return {"IpProtocol": "tcp", "FromPort": port, "ToPort": port, "IpRanges": [{"CidrIp": cidr}], "Ipv6Ranges": []}


def _instance(name: str, engine: str, group: str) -> dict:
    return {
        "DBInstanceIdentifier": name,
        "Engine": engine,
        "PubliclyAccessible": False,
        "DBSubnetGroup": {"VpcId": VPC_ID},
        "VpcSecurityGroups": [{"VpcSecurityGroupId": group}],
    }


class Session:
    def __init__(self, account: Account):
        self.account = account

    def client(self, service: str, **_kwargs):
        return Client(service, self.account)


class _Paginator:
    def __init__(self, call):
        self.call = call

    def paginate(self, **kwargs):
        yield self.call(**kwargs)


class Client:
    """Dispatches `client.some_operation(**kw)` to `_<service>_some_operation`, recording the call."""

    def __init__(self, service: str, account: Account):
        self.service, self.account = service, account
        self.exceptions = type("exceptions", (), {})

    def __getattr__(self, method: str):
        handler = getattr(self, f"_{self.service}_{method}", None)
        if handler is None:
            raise AssertionError(f"an AWS call the stand-in does not know: {self.service}:{_operation(method)}")

        def call(**kwargs):
            self.account.calls.append(f"{self.service}:{_operation(method)}")
            return handler(**kwargs)

        return call

    def get_paginator(self, method: str):
        return _Paginator(getattr(self, method))

    # ---- sts, ssm
    def _sts_get_caller_identity(self):
        return {"Account": ACCOUNT_ID}

    def _ssm_get_parameter(self, Name, WithDecryption=False):  # noqa: N803 - the SDK's argument names
        if Name not in self.account.parameters:
            raise client_error("ParameterNotFound", Name)
        value = self.account.parameters[Name]
        if Name in self.account.secure_parameters and not WithDecryption:
            value = "AQICAH-ciphertext"  # a SecureString read without decryption is not the password
        return {"Parameter": {"Value": value}}

    # ---- s3
    def _bucket(self, name: str) -> dict:
        if name not in self.account.buckets:
            raise client_error("NoSuchBucket", name)
        return self.account.buckets[name]

    def _s3_list_buckets(self):
        return {"Buckets": [{"Name": n} for n in sorted(self.account.buckets)]}

    def _s3_get_bucket_location(self, Bucket):  # noqa: N803
        self._bucket(Bucket)
        return {"LocationConstraint": REGION}

    def _s3_get_bucket_tagging(self, Bucket):  # noqa: N803
        tags = self._bucket(Bucket)["tags"]
        if not tags:
            raise client_error("NoSuchTagSet")
        return {"TagSet": [{"Key": k, "Value": v} for k, v in tags.items()]}

    def _s3_create_bucket(self, Bucket, **_kwargs):  # noqa: N803
        self.account.buckets[Bucket] = {"tags": {}, "objects": {}, "block": False, "policy": False}

    def _s3_put_bucket_tagging(self, Bucket, Tagging):  # noqa: N803
        self._bucket(Bucket)["tags"] = {t["Key"]: t["Value"] for t in Tagging["TagSet"]}

    def _s3_put_public_access_block(self, Bucket, PublicAccessBlockConfiguration):  # noqa: N803
        self._bucket(Bucket)["block"] = all(PublicAccessBlockConfiguration.values())

    def _s3_get_public_access_block(self, Bucket):  # noqa: N803
        on = self._bucket(Bucket)["block"]
        keys = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
        return {"PublicAccessBlockConfiguration": dict.fromkeys(keys, on)}

    def _s3_put_bucket_encryption(self, Bucket, **_kwargs):  # noqa: N803
        self._bucket(Bucket)

    def _s3_put_bucket_policy(self, Bucket, Policy):  # noqa: N803
        self._bucket(Bucket)["policy"] = json.loads(Policy)

    def _s3_get_bucket_policy_status(self, Bucket):  # noqa: N803
        if not self._bucket(Bucket)["policy"]:
            raise client_error("NoSuchBucketPolicy")
        return {"PolicyStatus": {"IsPublic": False}}

    def _s3_put_object(self, Bucket, Key, Body):  # noqa: N803
        self._bucket(Bucket)["objects"][Key] = Body

    def _s3_list_object_versions(self, Bucket, Prefix="", **_kwargs):  # noqa: N803
        keys = sorted(k for k in self._bucket(Bucket)["objects"] if k.startswith(Prefix))
        return {"Versions": [{"Key": k, "VersionId": "null"} for k in keys], "IsTruncated": False}

    def _s3_delete_objects(self, Bucket, Delete):  # noqa: N803
        for item in Delete["Objects"]:
            self._bucket(Bucket)["objects"].pop(item["Key"], None)

    def _s3_delete_bucket(self, Bucket):  # noqa: N803
        if self._bucket(Bucket)["objects"]:
            raise client_error("BucketNotEmpty")
        del self.account.buckets[Bucket]

    # ---- glue
    def _database(self, arn_or_name: str) -> dict:
        name = arn_or_name.rsplit("/", 1)[-1]
        if name not in self.account.databases:
            raise client_error("EntityNotFoundException", name)
        return self.account.databases[name]

    def _glue_get_tags(self, ResourceArn):  # noqa: N803
        assert ResourceArn.startswith(f"arn:aws-cn:glue:{REGION}:{ACCOUNT_ID}:database/"), ResourceArn
        return {"Tags": dict(self._database(ResourceArn)["tags"])}

    def _glue_create_database(self, DatabaseInput, Tags=None):  # noqa: N803
        if DatabaseInput["Name"] in self.account.databases:
            raise client_error("AlreadyExistsException")
        self.account.databases[DatabaseInput["Name"]] = {"tags": dict(Tags or {}), "tables": {}}

    def _glue_create_table(self, DatabaseName, TableInput):  # noqa: N803
        tables = self._database(DatabaseName)["tables"]
        if TableInput["Name"] in tables:
            raise client_error("AlreadyExistsException")
        tables[TableInput["Name"]] = TableInput

    def _glue_update_table(self, DatabaseName, TableInput):  # noqa: N803
        self._database(DatabaseName)["tables"][TableInput["Name"]] = TableInput

    def _glue_delete_table(self, DatabaseName, Name):  # noqa: N803
        if Name not in self._database(DatabaseName)["tables"]:
            raise client_error("EntityNotFoundException")
        del self._database(DatabaseName)["tables"][Name]

    def _glue_get_tables(self, DatabaseName):  # noqa: N803
        return {"TableList": [{"Name": n} for n in sorted(self._database(DatabaseName)["tables"])]}

    def _glue_delete_database(self, Name):  # noqa: N803
        self._database(Name)
        del self.account.databases[Name]

    def _glue_tag_resource(self, ResourceArn, TagsToAdd):  # noqa: N803
        self._database(ResourceArn)["tags"].update(TagsToAdd)

    def _glue_untag_resource(self, ResourceArn, TagsToRemove):  # noqa: N803
        for key in TagsToRemove:
            self._database(ResourceArn)["tags"].pop(key, None)

    # ---- secretsmanager
    def _secret(self, ident: str) -> dict:
        for name, secret in self.account.secrets.items():
            if ident in (name, secret["arn"]):
                return secret
        raise client_error("ResourceNotFoundException", "Secrets Manager can't find the specified secret.")

    def _secretsmanager_describe_secret(self, SecretId):  # noqa: N803
        secret = self._secret(SecretId)
        return {"ARN": secret["arn"], "Tags": [{"Key": k, "Value": v} for k, v in secret["tags"].items()]}

    def _secretsmanager_get_secret_value(self, SecretId):  # noqa: N803
        return {"SecretString": self._secret(SecretId)["value"]}

    def _secretsmanager_tag_resource(self, SecretId, Tags):  # noqa: N803
        self._secret(SecretId)["tags"].update({t["Key"]: t["Value"] for t in Tags})

    def _secretsmanager_untag_resource(self, SecretId, TagKeys):  # noqa: N803
        for key in TagKeys:
            self._secret(SecretId)["tags"].pop(key, None)

    # ---- cloudformation
    def _cloudformation_describe_stacks(self, StackName=None):  # noqa: N803
        if StackName is None:
            return {"Stacks": [self._stack_row(n) for n in sorted(self.account.stacks)]}
        if StackName not in self.account.stacks:
            raise client_error("ValidationError", f"Stack with id {StackName} does not exist")
        stack = self.account.stacks[StackName]
        if stack["status"].endswith("_IN_PROGRESS"):
            if stack["polls"] > 0:
                stack["polls"] -= 1
            elif stack["status"] == "DELETE_IN_PROGRESS":
                del self.account.stacks[StackName]
                raise client_error("ValidationError", f"Stack with id {StackName} does not exist")
            else:
                stack["status"] = stack.get("ends_as", "CREATE_COMPLETE")
        return {"Stacks": [self._stack_row(StackName)]}

    def _stack_row(self, name: str) -> dict:
        stack = self.account.stacks[name]
        return {
            "StackName": name,
            "StackStatus": stack["status"],
            "StackStatusReason": stack.get("reason", ""),
            "CreationTime": datetime.datetime(2026, 11, 30, tzinfo=datetime.UTC),
            "Tags": [{"Key": k, "Value": v} for k, v in stack["tags"].items()],
            "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in stack["outputs"].items()],
        }

    def _cloudformation_create_stack(self, StackName, TemplateBody, Parameters, Capabilities, Tags):  # noqa: N803
        given = {p["ParameterKey"]: p["ParameterValue"] for p in Parameters}
        prefix, env = given["Prefix"], given["Env"]
        reader = f"{prefix}/{env}/e2e/jdbc-supply"
        self.account.add_secret(f"{prefix}/{env}/e2e/pg-owner", "owner-password-generated-by-secrets-manager")
        arn = self.account.add_secret(reader, "reader-password-generated-by-secrets-manager")
        loader = f"{prefix}-{env}-e2e-pg-loader"
        self.account.functions[loader] = {"policy": None}
        self.account.db_instances.append(_instance(f"{prefix}-{env}-e2e-pg", "postgres", "sg-data"))
        self.account.stacks[StackName] = {
            "status": "CREATE_IN_PROGRESS",
            "polls": self.account.pending_stack_polls,
            "tags": {t["Key"]: t["Value"] for t in Tags},
            "parameters": given,
            "template": TemplateBody,
            "capabilities": Capabilities,
            "outputs": {
                "DatabaseHost": f"{prefix}-{env}-e2e-pg.abcdefgh.rds.{REGION}.amazonaws.com.cn",
                "DatabasePort": "5432",
                "DatabaseName": "e2esupply",
                "ReaderSecretArn": arn,
                "LoaderFunction": loader,
            },
        }

    def _cloudformation_delete_stack(self, StackName):  # noqa: N803
        stack = self.account.stacks[StackName]
        stack.update(status="DELETE_IN_PROGRESS", polls=self.account.pending_stack_polls)
        given = stack.get("parameters") or {}
        for name in ("pg-owner", "jdbc-supply"):
            self.account.secrets.pop(f"{given.get('Prefix')}/{given.get('Env')}/e2e/{name}", None)
        self.account.functions.pop(stack["outputs"].get("LoaderFunction"), None)

    # ---- lambda
    def _lambda_invoke(self, FunctionName, Payload):  # noqa: N803
        if FunctionName not in self.account.functions:
            raise client_error("ResourceNotFoundException", FunctionName)
        event = json.loads(Payload)
        if FunctionName.endswith("-e2e-pg-loader"):
            return {"Payload": io.BytesIO(json.dumps({"rows": self.account.loader_rows}).encode())}
        prefix = FunctionName.removesuffix("-idp-init")
        email = event.get("email", "")
        if event["action"] == "add-user":
            created = email not in self.account.users
            password = f"Temp-{len(self.account.calls)}-{email}"
            self.account.users[email] = {"password": password, "temporary": True, "groups": event.get("groups", [])}
            # As the identity function does: the login name is required, and the secret is named by it.
            username = event["username"]
            self.account.logins[email] = username
            name = f"{prefix}-idp/users/{username}"
            self.account.add_secret(name, password)
            answer = {
                "username": username,
                "email": email,
                "created": created,
                "groups": [],
                "passwordSecretName": name,
            }
        elif event["action"] == "delete-user":
            answer = {"email": email, "deleted": self.account.users.pop(email, None) is not None}
            self.account.secrets.pop(f"{prefix}-idp/users/{self.account.logins.pop(email, '')}", None)
        else:
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(b'{"errorMessage": "unknown action"}')}
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}

    def _lambda_list_functions(self):
        return {"Functions": [{"FunctionName": n} for n in sorted(self.account.functions)]}

    def _lambda_list_function_url_configs(self, FunctionName):  # noqa: N803
        # cn-northwest-1 has no function-URL API: every name gets this refusal.
        raise client_error("AccessDeniedException", "Unable to determine service/operation name to be authorized")

    def _lambda_get_policy(self, FunctionName):  # noqa: N803
        policy = self.account.functions[FunctionName]["policy"]
        if policy is None:
            raise client_error("ResourceNotFoundException")
        return {"Policy": json.dumps(policy)}

    # ---- the reads of item 10
    def _ec2_describe_vpcs(self, VpcIds):  # noqa: N803
        return {
            "Vpcs": [{"VpcId": VpcIds[0], "CidrBlock": VPC_CIDR, "CidrBlockAssociationSet": [{"CidrBlock": VPC_CIDR}]}]
        }

    def _ec2_describe_subnets(self, Filters):  # noqa: N803
        assert {"Name": "tag:aws-cdk:subnet-type", "Values": ["Private"]} in Filters
        if self.account.handed_vpc:  # nobody tagged its subnets
            return {"Subnets": []}
        zones = (("subnet-a", f"{REGION}a"), ("subnet-b", f"{REGION}b"), ("subnet-a2", f"{REGION}a"))
        return {"Subnets": [{"SubnetId": s, "AvailabilityZone": z} for s, z in zones]}

    def _neptune_describe_db_subnet_groups(self, DBSubnetGroupName):  # noqa: N803
        subnets = self.account.subnet_groups.get(DBSubnetGroupName)
        if subnets is None:
            raise client_error("DBSubnetGroupNotFoundFault")
        return {
            "DBSubnetGroups": [
                {
                    "DBSubnetGroupName": DBSubnetGroupName,
                    "Subnets": [
                        {"SubnetIdentifier": s, "SubnetAvailabilityZone": {"Name": z}} for s, z in subnets
                    ],
                }
            ]
        }

    def _ec2_describe_security_groups(self, Filters):  # noqa: N803
        return {"SecurityGroups": self.account.security_groups}

    def _ec2_describe_network_interfaces(self, Filters):  # noqa: N803
        return {"NetworkInterfaces": self.account.network_interfaces}

    def _opensearch_list_domain_names(self):
        return {"DomainNames": [{"DomainName": d["DomainName"]} for d in self.account.domains]}

    def _opensearch_describe_domains(self, DomainNames):  # noqa: N803
        return {"DomainStatusList": [d for d in self.account.domains if d["DomainName"] in DomainNames]}

    def _rds_describe_db_instances(self):
        return {"DBInstances": self.account.db_instances}

    def _elbv2_describe_load_balancers(self):
        return {"LoadBalancers": self.account.load_balancers}

    def _elbv2_describe_listeners(self, LoadBalancerArn):  # noqa: N803
        balancer = next(b for b in self.account.load_balancers if b["LoadBalancerArn"] == LoadBalancerArn)
        return {"Listeners": [{"Port": p} for p in balancer["ports"]]}

    def _apigateway_get_rest_apis(self):
        return {"items": self.account.rest_apis}


# ---------------------------------------------------------------- the entry


def make_ca(folder: Path) -> dict:
    """A CA and a certificate for 127.0.0.1 signed by it, as PEM files under `folder`."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)

    def certificate(subject, issuer, key, signer, ca: bool):
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        )
        if not ca:
            names = [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
        return builder.sign(signer, hashes.SHA256())

    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = certificate("stand-in entry CA", "stand-in entry CA", ca_key, ca_key, True)
    leaf = certificate("127.0.0.1", "stand-in entry CA", key, ca_key, False)
    pem = serialization.Encoding.PEM
    paths = {"ca": folder / "ca.pem", "cert": folder / "entry.pem", "key": folder / "entry.key"}
    paths["ca"].write_bytes(ca.public_bytes(pem))
    paths["cert"].write_bytes(leaf.public_bytes(pem))
    paths["key"].write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return {k: str(v) for k, v in paths.items()}


class Entry:
    """What the entry of a deployment answers: its runtime-config.json and the serve runtime's
    query trace history, by the caller's token. Every request is recorded."""

    def __init__(self, runtime_config: dict):
        self.runtime_config = runtime_config
        self.requests: list[str] = []
        self.asked: dict[str, list[str]] = {}  # namespace id -> questions the "Playground" was asked
        self.managers: set[str] = set()  # tokens that may see a namespace's whole history
        self.trace_history = True
        self.base_url = ""
        # The root page: an application (a console to drive), or the notice the entry serves
        # because the pages are in the Launchpad console.
        self.root_page = '<!doctype html><div id="root"></div><script type="module" src="/assets/app.js"></script>'
        self.serves_runtime_config = True  # what the console's host provides for the data pages

    def serve(self, token: str | None, payload: dict) -> tuple[int, dict]:
        if payload.get("action") != "listQueryTraces":
            return 400, {"error": "ValidationError", "statusCode": 400}
        if token is None:
            return 401, {"message": "Unauthorized"}
        if not self.trace_history:
            return 200, {"error": "QueryTraceHistoryDisabled", "statusCode": 404, "requestId": "r"}
        if token not in self.managers:
            return 200, {"error": "AccessDeniedError", "statusCode": 403, "requestId": "r"}
        items = [{"question": q, "requestId": f"q{i}"} for i, q in enumerate(self.asked.get(payload["namespace"], []))]
        return 200, {"items": items, "nextToken": None, "scope": "namespace", "statusCode": 200, "requestId": "r"}


@contextmanager
def running_entry(entry: Entry, pems: dict):
    """Serves `entry` on https://127.0.0.1:<free port> with the stand-in certificate."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _answer(self, status: int, body: dict | None, sse: bool = False):
            text = json.dumps(body) if body is not None else ""
            data = (f"data: {text}\n\n" if sse else text).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802 - the handler's interface
            entry.requests.append(f"GET {self.path}")
            if self.path == "/runtime-config.json":
                if not entry.serves_runtime_config:
                    return self._answer(404, {"message": "Not Found"})
                return self._answer(200, entry.runtime_config)
            if self.path == "/":
                page = entry.root_page.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                return self.wfile.write(page)
            return self._answer(404, {"message": "Not Found"})

        def do_POST(self):  # noqa: N802
            entry.requests.append(f"POST {self.path}")
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/agentcore/serve/":
                bearer = self.headers.get("Authorization", "")
                status, body = entry.serve(bearer.removeprefix("Bearer ") or None, payload)
                return self._answer(status, body, sse=status == 200)
            return self._answer(404, {"message": "Not Found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pems["cert"], pems["key"])
    server.socket = context.wrap_socket(server.socket, server_side=True)
    entry.base_url = f"https://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield entry
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def runtime_config(prefix: str, env: str, region: str = REGION, **extra) -> dict:
    arn = f"arn:aws-cn:bedrock-agentcore:{region}:{ACCOUNT_ID}:runtime/{prefix}_{env}_{{name}}-AbCd123456"
    return {
        "region": region,
        "stage": env,
        "authority": "",
        "clientId": "coa-console",  # the audience of the console's tokens: no client of the realm
        "apiEndpoint": "/api/",
        "serveRuntimeArn": arn.format(name="context_manager"),
        "mcpRuntimeArn": arn.format(name="mcp_server"),
        "agentCoreEndpoint": "/agentcore/serve/",
        "mcpEndpoint": "/agentcore/mcp/",
        "version": "1.0.0",
        "queryTraceHistoryEnabled": True,
        **extra,
    }


# ---------------------------------------------------------------- the browser and the identity provider


class Page:
    """A page that holds the signed-in user's token and does nothing else."""

    def __init__(self, console):
        self.console = console
        self.token: str | None = None
        self.url = "about:blank"

    def evaluate(self, script, *_args):
        return self.token if "oidc.user:" in script else 0

    def wait_for_timeout(self, _ms):
        self.console.waits += 1

    def screenshot(self, **_kwargs):
        raise RuntimeError("no screen in the stand-in browser")

    def locator(self, _selector):
        return self


class Context:
    def __init__(self, console):
        self.console = console
        console.contexts += 1

    def new_page(self):
        return Page(self.console)

    def close(self):
        self.console.contexts_closed += 1


class IdentityProvider:
    """Signs a user in when the password is the current one; a temporary password must be replaced."""

    def __init__(self, account: Account):
        self.account = account
        self.sign_ins: list[tuple] = []

    def sign_in(self, user: str, password: str | None, new_password: str | None) -> bool:
        record = self.account.users.get(user)
        self.sign_ins.append((user, "temporary" if record and record["temporary"] else "chosen"))
        if not record or record["password"] != password:
            raise RuntimeError(f"the identity provider did not sign {user} in: Invalid username or password.")
        if not record["temporary"]:
            return False
        if not new_password:
            raise RuntimeError(f"the identity provider asks {user} for a new password and none was given")
        record.update(password=new_password, temporary=False)
        return True
