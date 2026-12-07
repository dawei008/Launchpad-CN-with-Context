"""Loader function of the acceptance run's JDBC test database (jdbc-postgres.yaml).

Runs inside the deployment's VPC, where the database is. Two actions:

  {"action": "load"}                 creates the sample schema (schema.sql, seed.sql; both can be
                                     run again), creates the read-only login and gives it its
                                     password, then counts the rows AS that login
  {"action": "sql", "sql": "...", "as": "reader" | "owner"}
                                     one statement, for a look at the data; at most 200 rows back

Both logins come from Secrets Manager at run time. Neither a password nor a secret's content
is logged or returned.
"""

import json
import os

import boto3
import pg8000

HERE = os.path.dirname(__file__)
COUNTS = (
    "SELECT (SELECT count(*) FROM e2e_supply.suppliers), (SELECT count(*) FROM e2e_supply.warehouses), "
    "(SELECT count(*) FROM e2e_supply.shipments), current_user"
)


def _login(arn):
    client = boto3.client("secretsmanager", region_name=os.environ["AWS_REGION"])
    return json.loads(client.get_secret_value(SecretId=arn)["SecretString"])


def _connect(login):
    return pg8000.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        user=login["username"],
        password=login["password"],
        database=os.environ["DB_NAME"],
        ssl_context=True,
    )


def statements(text):
    """The statements of an SQL file: comment lines dropped, split at ';' outside quotes."""
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    out, current, quoted = [], [], False
    for char in text:
        if char == "'":
            quoted = not quoted
        if char == ";" and not quoted:
            out.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    out.append("".join(current).strip())
    return [statement for statement in out if statement]


def _file(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as handle:
        return handle.read()


def _run(arn, sql):
    connection = _connect(_login(arn))
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        rows = cursor.fetchall() if cursor.description else []
        connection.commit()
        return {"rows": [[str(cell) for cell in row] for row in rows][:200]}
    finally:
        connection.close()


def _load():
    reader = _login(os.environ["READER_SECRET_ARN"])
    name = reader["username"]
    if not name.replace("_", "").isalnum():
        return {"error": "the reader's name must be a plain identifier"}
    connection = _connect(_login(os.environ["OWNER_SECRET_ARN"]))
    try:
        cursor = connection.cursor()
        for statement in statements(_file("schema.sql")) + statements(_file("seed.sql")):
            cursor.execute(statement)
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
        if not cursor.fetchall():
            cursor.execute(f'CREATE ROLE "{name}" LOGIN')
        quoted = reader["password"].replace("'", "''")
        cursor.execute(f"ALTER ROLE \"{name}\" PASSWORD '{quoted}'")
        cursor.execute(f'GRANT USAGE ON SCHEMA e2e_supply TO "{name}"')
        cursor.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA e2e_supply TO "{name}"')
        connection.commit()
    finally:
        connection.close()
    # Counted as the reader: it proves the login the JDBC source will use works and may read.
    return _run(os.environ["READER_SECRET_ARN"], COUNTS)


def handler(event, _context):
    action = event.get("action")
    if action == "load":
        return _load()
    if action == "sql":
        key = "READER_SECRET_ARN" if event.get("as") == "reader" else "OWNER_SECRET_ARN"
        return _run(os.environ[key], event["sql"])
    return {"error": "unknown action"}
