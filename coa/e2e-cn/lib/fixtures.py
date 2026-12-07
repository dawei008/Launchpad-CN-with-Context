"""The acceptance run's own test data in one deployment: what it is called, the file that
hands it to the runner, and what the runner does with it while a round runs.

Every name carries the deployment's prefix and environment, so the test data of two
deployments in one account never meet, and a frozen live environment's data cannot be
named at all (the prefix is refused first, lib/cmd.py). Created and deleted by
tools/fixtures.py; used by run.py:

- ``Names``: the names, derived from prefix and environment and from nothing else.
- ``load`` / ``apply_to_environment``: the fixtures file (written by ``tools/fixtures.py
  create`` outside the checkout) checked against the deployment the runner was told.
- ``bind`` / ``unbind``: a namespace may catalog a Glue database, and use a credential
  secret, only when the resource's tag ``<prefix>:namespace`` lists it. The runner adds
  the namespace of its run to that list after creating it, and takes it out at teardown.
  Other entries stay: a namespace kept for other purposes can share the test data.
- ``provision_viewer`` / ``remove_viewer``: the user without any grant that item 9 signs in as.
"""

from __future__ import annotations

import json
import re
import secrets
import string
from dataclasses import dataclass
from pathlib import Path

from . import cmd, config

KIND = "coa-e2e-fixtures"
MARKER_TAG = "coa-e2e-fixture-of"  # on everything tools/fixtures.py creates; its value is <prefix>-<env>
SHARED_WITH_ALL = "ALL"  # Glue only: every namespace of the deployment may catalog the database
TAG_VALUE_LIMIT = 256  # Glue and Secrets Manager
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")


@dataclass(frozen=True)
class Names:
    """Names of the test data, and of the deployment's own resources the run reads."""

    prefix: str
    env: str

    @property
    def deployment(self) -> str:
        return f"{self.prefix}-{self.env}"

    # -- created by tools/fixtures.py
    def bucket(self, account_id: str) -> str:
        # Starts with "<prefix>-": the serve role reads Glue data outside Lake Formation only from such buckets.
        return f"{self.deployment}-e2e-data-{account_id}"

    @property
    def glue_en(self) -> str:
        return f"{self.prefix}_{self.env}_e2e_retail_en"

    @property
    def glue_zh(self) -> str:
        return f"{self.prefix}_{self.env}_e2e_retail_zh"

    @property
    def stack(self) -> str:
        """The CloudFormation stack of the JDBC test database. Named like a stack of the
        deployment, so a snapshot comparison files it under this deployment; item 1 leaves it
        out of the deployment's own stacks by this exact name."""
        return f"{self.deployment}-e2e-jdbc"

    @property
    def owner_secret(self) -> str:
        # "<prefix>/..." and not "<prefix>-...": the serve runtime may read untagged "<prefix>-*" secrets.
        return f"{self.prefix}/{self.env}/e2e/pg-owner"

    @property
    def reader_secret(self) -> str:
        return f"{self.prefix}/{self.env}/e2e/jdbc-supply"

    # -- the deployment's own
    @property
    def tag_key(self) -> str:
        return f"{self.prefix}:namespace"

    @property
    def idp_init_function(self) -> str:
        return f"{self.deployment}-idp-init"

    @property
    def mcp_client_parameter(self) -> str:
        """Where the deployment keeps the id of the client a person's own MCP client signs in at
        (the product's MCP proxy reads the same parameter; it is under the prefix, not the environment)."""
        return f"/{self.prefix}/mcp-client-id"

    @property
    def initial_admin_secret(self) -> str:
        return f"{self.deployment}-idp/initial-admin-password"

    @property
    def user_secret_prefix(self) -> str:
        return f"{self.deployment}-idp/users/"

    @property
    def vpc_parameter(self) -> str:
        return f"/{self.prefix}/{self.env}/network/vpc-id"

    @property
    def graph_subnet_group(self) -> str:
        """The graph database's subnet group: the two private subnets the deployment itself is in."""
        return f"{self.deployment}-neptune-subnet-group"

    def viewer_email(self, run_id: str) -> str:
        return f"e2e-viewer-{run_id}@example.com"

    def viewer_username(self, run_id: str) -> str:
        """The login name the run's user is opened under (add-user takes a login name, not an address).

        Shorter than the address's local part: a login name is at most 32 characters, and a run id may be 31.
        A run id longer than 28 characters is refused by the identity function, which says why.
        """
        return f"e2e-{run_id}"


def names_for(prefix: str | None, env: str | None) -> Names:
    """The names of ``<prefix>-<env>``; refuses a deployment that may not be acted on (exit status 2)."""
    reason = cmd.target_problem(prefix, env)
    if reason:
        cmd.refuse("e2e-cn", reason)
    return Names(str(prefix), str(env))


# ---------------------------------------------------------------- the fixtures file


def file_problem(path: str | Path) -> str | None:
    """Why the fixtures file must not be at ``path``: it holds the account id, so it stays out of every checkout."""
    inside = config.checkout_holding(Path(path))
    if inside:
        return f"the fixtures file {path} is inside the git checkout {inside}; keep it outside every checkout"
    return None


def document(names: Names, region: str, account_id: str, jdbc: dict | None, zh_names: str = "ascii") -> dict:
    """What ``tools/fixtures.py create`` writes for the runner. Names only, no credential."""
    return {
        "kind": KIND,
        "prefix": names.prefix,
        "env": names.env,
        "region": region,
        "bucket": names.bucket(account_id),
        "glue": {"catalog_id": account_id, "en": names.glue_en, "zh": names.glue_zh, "zh_names": zh_names},
        "jdbc": jdbc,
    }


def problems(doc: object, names: Names, region: str) -> list[str]:
    """Why ``doc`` is not the test data of ``<prefix>-<env>`` in ``region``; empty when it is."""
    if not isinstance(doc, dict) or doc.get("kind") != KIND:
        return [f'it is not a fixtures file (no "kind": "{KIND}")']
    found = []
    for key, wanted in (("prefix", names.prefix), ("env", names.env), ("region", region)):
        if doc.get(key) != wanted:
            found.append(f"it is for {key} {doc.get(key)!r}, not '{wanted}'")
    if found:
        return found
    glue = doc.get("glue")
    if not isinstance(glue, dict):
        return ["glue is not an object"]
    if not re.fullmatch(r"\d{12}", str(glue.get("catalog_id") or "")):
        found.append("glue.catalog_id is not an account id")
    for key, wanted in (("en", names.glue_en), ("zh", names.glue_zh)):
        if glue.get(key) != wanted:
            found.append(f"glue.{key} is {glue.get(key)!r}, not '{wanted}'")
    if glue.get("zh_names") not in ("ascii", "zh"):
        found.append("glue.zh_names is neither 'ascii' nor 'zh'")
    if not str(doc.get("bucket") or "").startswith(f"{names.deployment}-e2e-data-"):
        found.append(f"bucket is {doc.get('bucket')!r}, not one of '{names.deployment}-e2e-data-…'")
    jdbc = doc.get("jdbc")
    if jdbc is not None:
        if not isinstance(jdbc, dict):
            return [*found, "jdbc is not an object"]
        for key in ("host", "port", "database", "schema", "secret_arn"):
            if not jdbc.get(key):
                found.append(f"jdbc.{key} is missing")
        arn = str(jdbc.get("secret_arn") or "")
        if arn and f":secret:{names.reader_secret}" not in arn:
            found.append(f"jdbc.secret_arn is not the secret '{names.reader_secret}' of this deployment")
        if arn and f":{region}:" not in arn:
            found.append(f"jdbc.secret_arn is not in {region}")
    return found


def load(path: str | Path, names: Names, region: str) -> dict:
    """The fixtures file at ``path``, when it is this deployment's. Refuses (exit status 2) otherwise."""
    reason = file_problem(path)
    if reason:
        cmd.refuse("e2e-cn", reason)
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        cmd.refuse("e2e-cn", f"the fixtures file {path} cannot be read ({type(error).__name__}: {error})")
    found = problems(doc, names, region)
    if found:
        why = "; ".join(found)
        cmd.refuse(
            "e2e-cn", f"the fixtures file {path} is not the test data of '{names.deployment}' in {region}: {why}"
        )
    return doc


def environment(doc: dict) -> dict[str, str]:
    """The E2E_* variables the items read (lib/config.py), as the fixtures file fills them."""
    glue, jdbc = doc["glue"], doc.get("jdbc") or {}
    values = {
        "E2E_GLUE_CATALOG_ID": glue["catalog_id"],
        "E2E_GLUE_REGION": doc["region"],
        "E2E_GLUE_DATABASE": glue["en"],
        "E2E_ZH_GLUE_DATABASE": glue["zh"],
        "E2E_ZH_NAMES": glue["zh_names"],
    }
    if jdbc:
        values.update(
            E2E_JDBC_ENGINE=jdbc.get("engine", "PostgreSQL"),
            E2E_JDBC_HOST=jdbc["host"],
            E2E_JDBC_PORT=str(jdbc["port"]),
            E2E_JDBC_DATABASE=jdbc["database"],
            E2E_JDBC_SECRET_ARN=jdbc["secret_arn"],
            E2E_JDBC_SCHEMA_FILTER=jdbc["schema"],
        )
    return values


# ---------------------------------------------------------------- binding a namespace


def tag_with(value: str | None, namespace_id: str) -> str:
    """The tag value that also lists ``namespace_id``. ``ALL`` (Glue) already does."""
    if not _UUID.fullmatch(namespace_id):
        raise ValueError(f"'{namespace_id}' is not a namespace id")
    if (value or "").strip().upper() == SHARED_WITH_ALL:
        return SHARED_WITH_ALL
    listed = (value or "").split()
    if namespace_id not in listed:
        listed.append(namespace_id)
    joined = " ".join(listed)
    if len(joined) > TAG_VALUE_LIMIT:
        raise ValueError(
            f"the tag already lists {len(listed) - 1} namespaces and a tag value holds {TAG_VALUE_LIMIT} characters: "
            f"take the ones that no longer exist out first (tools/fixtures.py unbind). Listed: {', '.join(listed[:-1])}"
        )
    return joined


def tag_without(value: str | None, namespace_id: str) -> str | None:
    """The tag value without ``namespace_id``; None when nothing is left (the tag is removed). ``ALL`` stays."""
    if (value or "").strip().upper() == SHARED_WITH_ALL:
        return SHARED_WITH_ALL
    listed = [entry for entry in (value or "").split() if entry != namespace_id]
    return " ".join(listed) or None


def _glue_arn(session, region: str, database: str) -> str:
    account = session.client("sts").get_caller_identity()["Account"]
    return f"arn:{cmd.partition_of(region)}:glue:{region}:{account}:database/{database}"


def _write_tag(read, write, remove, change) -> dict:
    before = read()
    after = change(before)
    if after == before:
        return {"before": before, "after": after, "changed": False}
    if after is None:
        remove()
    else:
        write(after)
    return {"before": before, "after": after, "changed": True}


def _retag_database(session, names: Names, region: str, database: str, change) -> dict:
    glue = session.client("glue")
    arn = _glue_arn(session, region, database)
    return {
        "resource": f"Glue database {database}",
        **_write_tag(
            lambda: glue.get_tags(ResourceArn=arn).get("Tags", {}).get(names.tag_key),
            lambda value: glue.tag_resource(ResourceArn=arn, TagsToAdd={names.tag_key: value}),
            lambda: glue.untag_resource(ResourceArn=arn, TagsToRemove=[names.tag_key]),
            change,
        ),
    }


def _retag_secret(session, names: Names, secret_arn: str, change) -> dict:
    sm = session.client("secretsmanager")

    def read():
        tags = sm.describe_secret(SecretId=secret_arn).get("Tags") or []
        return next((t["Value"] for t in tags if t["Key"] == names.tag_key), None)

    return {
        "resource": f"secret {names.reader_secret}",
        **_write_tag(
            read,
            lambda value: sm.tag_resource(SecretId=secret_arn, Tags=[{"Key": names.tag_key, "Value": value}]),
            lambda: sm.untag_resource(SecretId=secret_arn, TagKeys=[names.tag_key]),
            change,
        ),
    }


def _targets(doc: dict, which: str) -> tuple[list[str], str | None]:
    """The Glue databases and the secret a namespace of kind ``which`` ('en' or 'zh') uses."""
    if which == "zh":
        return [doc["glue"]["zh"]], None
    return [doc["glue"]["en"]], (doc.get("jdbc") or {}).get("secret_arn")


def bind(session, names: Names, doc: dict, namespace_id: str, which: str) -> list[dict]:
    """Lets the namespace use the test data of its kind: adds it to the ``<prefix>:namespace`` tags."""
    databases, secret = _targets(doc, which)
    done = [_retag_database(session, names, doc["region"], d, lambda v: tag_with(v, namespace_id)) for d in databases]
    if secret:
        done.append(_retag_secret(session, names, secret, lambda v: tag_with(v, namespace_id)))
    return done


def unbind(session, names: Names, doc: dict, namespace_id: str, which: str) -> list[dict]:
    """Takes the namespace out of the tags again. Other namespaces listed there stay."""
    databases, secret = _targets(doc, which)
    done = [
        _retag_database(session, names, doc["region"], d, lambda v: tag_without(v, namespace_id)) for d in databases
    ]
    if secret:
        done.append(_retag_secret(session, names, secret, lambda v: tag_without(v, namespace_id)))
    return done


# ---------------------------------------------------------------- credentials the run reads or makes


def secret_value(session, secret_id: str) -> str:
    """The value of one secret of the deployment. Returned to the caller, never printed or stored."""
    return session.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"]


def new_password(length: int = 28) -> str:
    """A password for an account the run itself makes. It lives in this process only."""
    alphabet = string.ascii_letters + string.digits
    while True:
        value = "".join(secrets.choice(alphabet) for _ in range(length))
        if any(c.islower() for c in value) and any(c.isupper() for c in value) and any(c.isdigit() for c in value):
            return value


def _invoke_init(session, names: Names, payload: dict) -> dict:
    answer = session.client("lambda").invoke(
        FunctionName=names.idp_init_function, Payload=json.dumps(payload).encode("utf-8")
    )
    body = answer["Payload"].read()
    try:
        result = json.loads(body)
    except ValueError:
        result = None
    if answer.get("FunctionError") or not isinstance(result, dict):
        # The function's error text names the action and the reason; it holds no credential.
        raise RuntimeError(
            f"{names.idp_init_function} did not do '{payload.get('action')}': {body[:300].decode('utf-8', 'replace')}"
        )
    return result


def provision_viewer(session, names: Names, run_id: str) -> dict:
    """Makes (or resets) the run's user without any group or grant and returns how it signs in.

    ``{"email", "password"}``: the password is the temporary one the identity provider stored
    under the deployment's own name; the user must choose another at the first sign-in.
    Asking again for the same run issues a new temporary password, so item 9 can be repeated.
    """
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError(f"'{run_id}' is not a run id")
    email = names.viewer_email(run_id)
    result = _invoke_init(
        session,
        names,
        {
            "action": "add-user",
            "username": names.viewer_username(run_id),
            "email": email,
            "groups": [],
            "resetPassword": True,
        },
    )
    stored = str(result.get("passwordSecretName") or "")
    if not stored.startswith(names.user_secret_prefix):
        raise RuntimeError(
            f"{names.idp_init_function} stored the temporary password under '{stored}', "
            f"not under '{names.user_secret_prefix}…': not this deployment's identity provider"
        )
    return {"email": email, "password": secret_value(session, stored)}


def remove_viewer(session, names: Names, run_id: str) -> dict:
    """Deletes the run's user and its stored temporary password."""
    return _invoke_init(session, names, {"action": "delete-user", "email": names.viewer_email(run_id)})
