# COA unified entry

One HTTPS origin (`https://<ENTRY_IP>:8443`) for deployments that have no CloudFront, no domain and no publicly
trusted certificate (the China partition). It forwards `/api/` to the private API Gateway, forwards the sign-in
pages of the self-hosted identity provider, invokes the two AgentCore runtimes with SigV4 after verifying the
caller's token, and serves a few public files (the CA certificate, the MCP proxy's source bundle, optional sample
questions, `runtime-config.json`). It has no web application: the product's pages are part of the Launchpad
console, its root answers with a one-paragraph notice, and any other path is 404.

The contract with the rest of the system — routing table, environment variables, IAM, certificates, the forwarded
header and what each receiver verifies — is `docs/cn/interfaces/entry.md`.

## Layout

| Path | Content |
|---|---|
| `src/coa_entry/routing.py` | the path table, decided on the raw request target |
| `src/coa_entry/tokens.py` | ID-token verification (RS256, issuer, audience, expiry) with a JWKS cache |
| `src/coa_entry/agentcore.py`, `sigv4.py` | `/agentcore/…`: verify, sign, stream |
| `src/coa_entry/forward.py` | `/api/` and `/idp/` |
| `src/coa_entry/static.py` | the notice at `/` and the public files, mirrored from a private S3 bucket |
| `src/coa_entry/notice.py` | the text of the notice (standard library only) |
| `src/coa_entry/backends.py` | backend addresses from SSM, refreshed at run time |
| `src/coa_entry/server.py` | the listener: connection caps, header/idle/TLS-handshake deadlines |
| `src/coa_entry/accesslog.py` | JSON logs without query strings or header values |
| `tests/` | unit tests and an end-to-end test of the real process against local fakes |

## Tests

From the repository root (the repository's virtual environment already has every dependency):

```bash
mise exec -- uv run pytest entry/tests -q
mise exec -- pnpm nx run entry:lint
```

No test calls AWS. `tests/test_e2e.py` starts `python -m coa_entry` with TLS and points the AWS SDK at local fakes
through `AWS_ENDPOINT_URL_*`.

## Dependencies

`pyproject.toml` lists them; `requirements.txt` pins them with hashes for the image, at exactly the versions the
repository's virtual environment has, so the image runs what the tests ran
(`tests/test_logging_and_config.py::test_the_image_installs_exactly_the_versions_these_tests_run_with` fails when
they drift, for example after the root lock file moves). To regenerate, from the repository root:

```bash
uv pip freeze --python .venv/bin/python | grep -E '^[A-Za-z0-9_.-]+==' > /tmp/tested-pins.txt
cd entry && uv pip compile pyproject.toml -c /tmp/tested-pins.txt -o requirements.txt --generate-hashes \
  --python-version 3.12 --python-platform linux --no-header
```

The directory is not a member of the repository's uv workspace, so the root lock file is not affected.

## Running it by hand

```bash
ENTRY_PUBLIC_ORIGIN=https://127.0.0.1:28443 ENTRY_LISTEN_PORT=28443 AWS_REGION=cn-northwest-1 \
ENTRY_TLS_CERT_FILE=cert.pem ENTRY_TLS_KEY_FILE=key.pem ENTRY_SITE_LOCAL_DIR=packages/mcp-proxy/bundle \
PYTHONPATH=entry/src python -m coa_entry
```

Without `ENTRY_SSM_PREFIX` no backend is registered: `/api/` and `/agentcore/` answer 503; the notice, the files
under `/downloads/` and `/healthz` work.
