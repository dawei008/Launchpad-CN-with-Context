# Self-hosted identity provider

For regions without Amazon Cognito. Keycloak (Apache-2.0) behind the entry service at
`https://<ENTRY_IP>:8443/idp`, issuer `https://<ENTRY_IP>:8443/idp/realms/platform`. The realm name is fixed, not a setting, and
the realm is the environment's: every application of the environment (the Launchpad console,
the MCP proxy) signs its users in through it.
The contract for every consumer is `docs/cn/interfaces/idp.md`.

| Path | What |
|---|---|
| `keycloak/Dockerfile` | Keycloak 26.8.2 with the build-time options fixed (`db=postgres`, `http-relative-path=/idp`, health, local cache). Built and pushed by CDK as a Docker asset. |
| `keycloak/entrypoint.sh` | The image's entry point: writes the CA certificate handed in as `KC_TRUSTED_CA_PEM` to a file, adds it to `KC_TRUSTSTORE_PATHS`, starts Keycloak. That is how Keycloak trusts the Launchpad console's certificate for the logout notice. |
| `jwks-proxy/` | The JWKS-only listener (nginx-unprivileged): second container of the task, the only port token verifiers are admitted to. Serves the realm's key document, 404 for everything else. |
| `project.json` | nx project `idp`: `pnpm nx run idp:test`, `idp:lint` (picked up by `nx run-many`). |
| `init/idp_init.py` | Idempotent initializer over the Keycloak Admin REST API: the realm, public client `coa-mcp-cli`, group mapper, group `Admin`, first administrator, and the login clients of other applications (confidential, Authorization Code + PKCE). Standard library only. |
| `init/handler.py` | Lambda entry point: CloudFormation custom resource, and the operator actions `initialize`, `add-user`, `delete-user`, the service-identity actions and `ensure-`/`rotate-`/`delete-login-client`. Passwords and client secrets only ever move between Secrets Manager and Keycloak. |
| `tests/` | Unit tests for both, against a fake Admin API over real HTTP. `uv run pytest idp/tests` |
| `scripts/run_local.sh` | The local gate: PostgreSQL + the image + a TLS proxy with a self-signed CA on a non-standard port under `/idp`, initialize twice, verify the requirements and the shared realm (registration closed, no sign-in with an unverified e-mail, a login client end to end and its access token against COA's verifier), replace the container, verify again. |
| `scripts/verify_oidc.py` | The checks themselves (one `PASS`/`FAIL`/`INFO` line each). |
| `scripts/tls_proxy.py` | Stand-in for the entry service, for the gate only. |
| `scripts/logout_receiver.py` | Stand-in for the Launchpad console's back-channel logout endpoint, for the gate only: takes the logout token over https, checks it the way the console does, records the outcome. |

The CDK construct is `infra/lib/constructs/cn/idp/`.

## Run the gate

```bash
idp/scripts/run_local.sh          # about one minute; removes everything it started
idp/scripts/run_local.sh --keep   # leave it running to look around; then:
idp/scripts/run_local.sh --down
```

It uses host networking on ports 25432, 28080, 28081, 29000, 28443 and 28444 (`IDP_GATE_*_PORT` to change),
creates containers `coa-idp-local-pg`, `coa-idp-local-kc`, `coa-idp-local-jwks` and volume `coa-idp-local-pgdata`
(`IDP_GATE_NAME` to change the `coa-idp-local` prefix, so that two checkouts can run it at once, each on
its own ports), removes them and verifies that nothing is left, and needs no AWS access.

Do not start `--keep` under the gate lock (`flock /tmp/coa-cn-gate.lock`, as in the gate's commands in `Makefile`): a kept instance is
meant to outlive the command. The stand-in proxy closes inherited descriptors, so it would not hold
the lock, but the rule is simpler than the reasoning.
