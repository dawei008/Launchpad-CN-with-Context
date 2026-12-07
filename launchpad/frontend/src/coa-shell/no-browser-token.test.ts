// @vitest-environment node
// The browser holds no token COA accepts. This reads the sources of
// the data pages and of the layer that mounts them: nothing in them obtains, keeps or sends
// one, and every request that the console's session authorizes leaves through one function.
import { readFileSync, readdirSync, statSync } from "node:fs";
import { relative, resolve } from "node:path";

import { describe, expect, it } from "vitest";

const frontend = resolve(__dirname, "../..");
const roots = ["src/coa", "src/coa-shell"].map((dir) => resolve(frontend, dir));

function walk(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = resolve(dir, name);
    return statSync(path).isDirectory() ? walk(path) : [path];
  });
}

const isTest = (path: string) => /\.test\.tsx?$|\/__tests__\/|vitest-setup\.ts$/.test(path);
const sources = roots
  .flatMap(walk)
  .filter((path) => /\.tsx?$/.test(path) && !isTest(path))
  .map((path) => ({ path: relative(frontend, path), text: readFileSync(path, "utf8") }));

/** The code of a source: comments and the message catalogues' prose are not behaviour. */
function code(text: string): string {
  return text
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .split("\n")
    .filter((line) => !/^\s*\/\//.test(line))
    .join("\n");
}

const offenders = (pattern: RegExp, except: string[] = []) =>
  sources
    .filter(({ path, text }) => !except.includes(path) && pattern.test(code(text)))
    .map(({ path }) => path);

const SEAM = "src/coa/auth/session.ts";
const CATALOGUES = ["src/coa/i18n/messages.zh-CN.ts"];
// Text a person reads on the MCP page about a client of their OWN (which signs in by itself).
const MCP_PROSE = ["src/coa/pages/McpPage.tsx", ...CATALOGUES];

describe("the data pages hold no token", () => {
  it("finds the sources it reads", () => {
    expect(sources.length).toBeGreaterThan(150);
    expect(sources.map(({ path }) => path)).toContain(SEAM);
  });

  it("no sign-in library is a dependency or imported", () => {
    const manifest = JSON.parse(readFileSync(resolve(frontend, "package.json"), "utf8"));
    const declared = Object.keys({ ...manifest.dependencies, ...manifest.devDependencies });
    expect(declared.filter((name) => /oidc|oauth|openid|msal|keycloak|jwt/i.test(name))).toEqual([]);
    expect(offenders(/from\s+["'][^"']*(oidc|oauth|openid|msal|keycloak|jwt)[^"']*["']/i)).toEqual([]);
  });

  it("nothing reads, renews or exchanges a token", () => {
    expect(
      offenders(
        /getIdToken|getAccessToken|id_token|access_token|refresh_token|signinRedirect|signinSilent|UserManager|code_verifier|grant_type|OIDCProvider|oidcConfig/,
      ),
    ).toEqual([]);
  });

  it("no request header carries a credential: no Authorization key, no Bearer value", () => {
    // the one mention in code is the seam REMOVING the header from whatever a caller passed
    expect(offenders(/\bAuthorization\b/, [SEAM, ...MCP_PROSE, "src/coa/components/Chat/step-labels.ts"])).toEqual([]);
    expect(code(sources.find(({ path }) => path === SEAM)!.text).match(/Authorization/g)).toEqual(["Authorization"]);
    expect(code(sources.find(({ path }) => path === SEAM)!.text)).toContain('headers.delete("Authorization")');
    expect(offenders(/[`"']Bearer\s/, MCP_PROSE)).toEqual([]);
  });

  it("no token-shaped name is written to the browser's storage", () => {
    const writes = sources.flatMap(({ path, text }) =>
      [...code(text).matchAll(/(?:local|session)Storage\.setItem\(([^)]*)\)|document\.cookie\s*=/g)].map(
        (match) => `${path}: ${match[0]}`,
      ),
    );
    expect(writes.filter((write) => /token|jwt|oidc|auth|credential|secret/i.test(write))).toEqual([]);
    expect(offenders(/indexedDB|document\.cookie\s*=/)).toEqual([]);
  });

  it("only these files call fetch themselves — for public files and presigned storage addresses", () => {
    // Everything the console's session authorizes goes through `dataFetch` in the seam.
    expect(offenders(/(^|[^.\w])fetch\(/m).sort()).toEqual([
      "src/coa-shell/data-entitlement.ts", // /runtime-config.json, public (its two API requests go through the seam)
      "src/coa/api-hooks/use-example-questions.ts", // /questions/<domain>.json, public
      "src/coa/api-hooks/use-metrics.ts", // presigned upload
      SEAM,
      "src/coa/components/RuntimeContext/index.tsx", // /runtime-config.json, public
      "src/coa/pages/ConnectSource.tsx", // presigned upload
      "src/coa/pages/McpPage.tsx", // /downloads/…, public
      "src/coa/services/ontology-engine.ts", // presigned artifact GET / PUT
    ]);
  });

  it("there is no sign-in round trip in the browser: no return page, no authenticate route", () => {
    const names = sources.map(({ path }) => path);
    expect(names.filter((path) => /SignInReturn|OIDCProvider/.test(path))).toEqual([]);
    const app = readFileSync(resolve(frontend, "src/App.tsx"), "utf8");
    const routes = readFileSync(resolve(frontend, "src/coa-shell/routes.tsx"), "utf8");
    expect(app + routes).not.toMatch(/authenticate/);
  });
});
