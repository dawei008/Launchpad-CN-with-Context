// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { execFileSync } from "child_process";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import {
  AGENTCORE_PLATFORM_VERSION_PROPS,
  CUSTOM_RESOURCE_SDK_PROPS,
  DEPLOYMENT_SWITCH_SPECS,
  DeploymentSwitches,
  IDP_POSTGRES_VERSION_DEFAULT,
  TAG_EXCLUDED_RESOURCE_TYPES,
  TELEMETRY_OPT_OUT_ENVIRONMENT,
  interfaceEndpointService,
  interfaceEndpointServiceName,
  modelProviderEnvironment,
  resolveDeployRegion,
  resolveDeploymentSwitches,
  resolveModelGateway,
  resolveQueryTraceRetentionDays,
} from "../../lib/utils/deployment-switches";

const REPO_ROOT = path.resolve(__dirname, "../../..");
const SHELL_HELPER = path.join(REPO_ROOT, "scripts/lib/deployment-switches.sh");

/** Run a snippet with the helper sourced and a clean SCL_* environment. */
function shell(snippet: string, env: Record<string, string> = {}): string {
  const clean: Record<string, string> = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (v !== undefined && !k.startsWith("SCL_")) clean[k] = v;
  }
  return execFileSync(
    "bash",
    ["-c", `set -euo pipefail; source "${SHELL_HELPER}"; ${snippet}`],
    { encoding: "utf8", env: { ...clean, ...env } },
  ).trim();
}

/** Resolve the switches as a deploy to `region` with the given context would. */
function switchesFor(
  region: string | undefined,
  context: Record<string, unknown> = {},
): DeploymentSwitches {
  const saved = process.env.CDK_DEFAULT_REGION;
  if (region === undefined) delete process.env.CDK_DEFAULT_REGION;
  else process.env.CDK_DEFAULT_REGION = region;
  try {
    return resolveDeploymentSwitches(new cdk.App({ context }));
  } finally {
    if (saved === undefined) delete process.env.CDK_DEFAULT_REGION;
    else process.env.CDK_DEFAULT_REGION = saved;
  }
}

/** Every switch at its default, spelled out so a changed default fails here. */
const DEFAULTS: Omit<DeploymentSwitches, "deployRegion" | "partition"> = {
  neptuneInstanceClass: "db.r7g.large",
  queryTraceHistory: false,
};

describe("deployment switches — defaults", () => {
  it.each(["cn-northwest-1", "cn-north-1"])(
    "a China region (%s) resolves to the defaults",
    (region) => {
      expect(switchesFor(region)).toEqual({
        deployRegion: region,
        partition: "aws-cn",
        ...DEFAULTS,
      });
    },
  );

  it("no region at all (credentialless synth) is cn-northwest-1", () => {
    expect(switchesFor(undefined)).toEqual({
      deployRegion: "cn-northwest-1",
      partition: "aws-cn",
      ...DEFAULTS,
    });
  });

  it("the partition follows the region; the defaults do not", () => {
    expect(switchesFor("us-east-1")).toEqual({
      deployRegion: "us-east-1",
      partition: "aws",
      ...DEFAULTS,
    });
    expect(switchesFor("us-gov-west-1").partition).toBe("aws-us-gov");
  });

  it("resolveDeployRegion reads CDK_DEFAULT_REGION and falls back to cn-northwest-1", () => {
    const saved = process.env.CDK_DEFAULT_REGION;
    try {
      process.env.CDK_DEFAULT_REGION = "cn-north-1";
      expect(resolveDeployRegion()).toBe("cn-north-1");
      process.env.CDK_DEFAULT_REGION = "";
      expect(resolveDeployRegion()).toBe("cn-northwest-1");
      delete process.env.CDK_DEFAULT_REGION;
      expect(resolveDeployRegion()).toBe("cn-northwest-1");
    } finally {
      if (saved === undefined) delete process.env.CDK_DEFAULT_REGION;
      else process.env.CDK_DEFAULT_REGION = saved;
    }
  });
});

describe("deployment switches — a stack's concrete region decides for that stack", () => {
  const withDeployRegion = <T>(region: string, fn: () => T): T => {
    const saved = process.env.CDK_DEFAULT_REGION;
    process.env.CDK_DEFAULT_REGION = region;
    try {
      return fn();
    } finally {
      if (saved === undefined) delete process.env.CDK_DEFAULT_REGION;
      else process.env.CDK_DEFAULT_REGION = saved;
    }
  };

  it("a stack with a concrete region is resolved for that region", () => {
    const s = withDeployRegion("cn-northwest-1", () => {
      const stack = new cdk.Stack(new cdk.App(), "S", {
        env: { account: "123456789012", region: "cn-north-1" },
      });
      return resolveDeploymentSwitches(stack);
    });
    expect(s.deployRegion).toBe("cn-north-1");
    expect(s.partition).toBe("aws-cn");
  });

  it("an environment-agnostic stack follows the app-wide deploy region", () => {
    const s = withDeployRegion("cn-north-1", () =>
      resolveDeploymentSwitches(
        new cdk.CfnResource(new cdk.Stack(new cdk.App(), "S"), "R", {
          type: "Test::X::Y",
        }),
      ),
    );
    expect(s.deployRegion).toBe("cn-north-1");
    expect(s.partition).toBe("aws-cn");
  });
});

describe("deployment switches — explicit context wins", () => {
  it("each switch can be set, one at a time", () => {
    expect(
      switchesFor("cn-northwest-1", { neptune_instance_class: "db.r6g.large" }),
    ).toEqual({
      deployRegion: "cn-northwest-1",
      partition: "aws-cn",
      ...DEFAULTS,
      neptuneInstanceClass: "db.r6g.large",
    });
    expect(
      switchesFor("cn-northwest-1", { query_trace_history: "true" })
        .queryTraceHistory,
    ).toBe(true);
  });

  it("booleans accept true/false, on/off, yes/no and 1/0 in any case; a blank is unset", () => {
    for (const word of ["true", "TRUE", " on ", "Yes", "1", true]) {
      expect(
        switchesFor("cn-northwest-1", { query_trace_history: word })
          .queryTraceHistory,
      ).toBe(true);
    }
    for (const word of ["false", "Off", " no ", "0", false, "", "  "]) {
      expect(
        switchesFor("cn-northwest-1", { query_trace_history: word })
          .queryTraceHistory,
      ).toBe(false);
    }
  });

  it("a free-form value passes through untouched: only an absent key takes the default", () => {
    expect(
      switchesFor("cn-northwest-1", { neptune_instance_class: "db.t4g.medium" })
        .neptuneInstanceClass,
    ).toBe("db.t4g.medium");
    expect(
      switchesFor("cn-northwest-1", { neptune_instance_class: "" })
        .neptuneInstanceClass,
    ).toBe("");
  });

  it("rejects a boolean that is neither true nor false", () => {
    expect(() =>
      switchesFor("cn-northwest-1", { query_trace_history: "maybe" }),
    ).toThrow(
      /query_trace_history \(SCL_QUERY_TRACE_HISTORY\) must be true or false, got "maybe"/,
    );
  });

  it("what the partition fixes is not a context key", () => {
    // These keys are not switches and select nothing: there is one behaviour.
    expect(
      switchesFor("cn-northwest-1", {
        llm_provider: "bedrock",
        vector_store: "aoss",
        metadata_store_backend: "datazone",
        web_exposure: "cloudfront",
        self_hosted_idp: "false",
        api_endpoint_type: "EDGE",
        guardrails_enabled: "true",
      }),
    ).toEqual({
      deployRegion: "cn-northwest-1",
      partition: "aws-cn",
      ...DEFAULTS,
    });
  });
});

describe("deployment switches — graph_base_uri with an IP-literal host", () => {
  const IP_LITERAL = [
    "https://203.0.113.10:8443",
    "http://203.0.113.10",
    "http://10.0.0.5/ontology",
    "HTTPS://203.0.113.10:8443/",
    "http://user@203.0.113.10/x",
    "http://[2001:db8::1]",
    "https://[2001:db8::1]:8443/x",
    " http://127.0.0.1 ",
    // Forms a client also resolves as an address.
    "http://10.1.2.3./",
    "http://2130706433/",
    "http://0x7f000001/",
    "http://127.1/",
    "http://0x7f.0.0.1:8080/x",
  ];
  const NAMED = [
    "http://coa.amazon.com",
    "https://ontology.cn.example:8443/base",
    "http://10.example.com",
    "http://host-203.0.113.10.example.com",
    "http://1.2.3.4.example.com",
    "http://0xbeef.example.com",
    "http://coa.amazon.com:8443/10.0.0.1",
    "urn:coa:ontology",
  ];

  it.each(IP_LITERAL)("refuses %p", (value) => {
    for (const region of ["cn-northwest-1", "cn-north-1"]) {
      expect(() => switchesFor(region, { graph_base_uri: value })).toThrow(
        /graph_base_uri .* is refused: its host is an IP address/,
      );
    }
  });

  it.each(NAMED)("accepts %p", (value) => {
    expect(() =>
      switchesFor("cn-northwest-1", { graph_base_uri: value }),
    ).not.toThrow();
  });

  it("the default is accepted", () => {
    expect(() => switchesFor("cn-northwest-1")).not.toThrow();
  });

  it("the shell twin refuses and accepts the same values", () => {
    const probe = (value: string) =>
      shell(
        `rc=0; coa_validate_switches 2>&1 >/dev/null || rc=$?; echo rc=$rc`,
        { SCL_GRAPH_BASE_URI: value },
      );
    for (const value of IP_LITERAL) {
      expect(probe(value)).toMatch(
        /graph_base_uri .* is refused: its host is an IP address[^]*rc=2$/,
      );
    }
    for (const value of NAMED) {
      expect(probe(value)).toBe("rc=0");
    }
  });
});

describe("deployment switches — fixed properties", () => {
  it("Lambda event source mappings are left out of the stack tags", () => {
    expect(TAG_EXCLUDED_RESOURCE_TYPES).toEqual([
      "AWS::Lambda::EventSourceMapping",
    ]);
  });

  it("AgentCore runtimes run on platform version V2", () => {
    expect(AGENTCORE_PLATFORM_VERSION_PROPS.platformVersion.value).toBe("V2");
  });

  it("custom resources do not install the AWS SDK at execution time", () => {
    expect(CUSTOM_RESOURCE_SDK_PROPS).toEqual({ installLatestAwsSdk: false });
  });

  it("bundled third-party libraries are told not to send usage telemetry", () => {
    expect(TELEMETRY_OPT_OUT_ENVIRONMENT).toEqual({ DO_NOT_TRACK: "1" });
  });

  it("the identity provider's database has a full PostgreSQL version", () => {
    expect(IDP_POSTGRES_VERSION_DEFAULT).toMatch(/^16\.\d+$/);
  });
});

describe("deployment switches — model gateway (llm_base_url, llm_api_key_secret_arn)", () => {
  const SECRET =
    "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:coa/llm-gateway-key-AbCdEf";
  const URL = "https://gateway.example.com/v1";

  /** Resolve the gateway as a deploy to `region` would; `account` makes it account-bound. */
  function gatewayFor(
    region: string,
    context: Record<string, unknown>,
    account?: string,
  ) {
    const saved = {
      region: process.env.CDK_DEFAULT_REGION,
      account: process.env.CDK_DEFAULT_ACCOUNT,
    };
    process.env.CDK_DEFAULT_REGION = region;
    if (account) process.env.CDK_DEFAULT_ACCOUNT = account;
    else delete process.env.CDK_DEFAULT_ACCOUNT;
    try {
      return resolveModelGateway(new cdk.App({ context }));
    } finally {
      if (saved.region === undefined) delete process.env.CDK_DEFAULT_REGION;
      else process.env.CDK_DEFAULT_REGION = saved.region;
      if (saved.account === undefined) delete process.env.CDK_DEFAULT_ACCOUNT;
      else process.env.CDK_DEFAULT_ACCOUNT = saved.account;
    }
  }

  it("takes the address and the secret ARN from context", () => {
    expect(
      gatewayFor(
        "cn-northwest-1",
        { llm_base_url: ` ${URL}/ `, llm_api_key_secret_arn: SECRET },
        "123456789012",
      ),
    ).toEqual({ baseUrl: URL, apiKeySecretArn: SECRET, placeholder: false });
  });

  it("an account-bound synth refuses to go on without them, naming both keys and variables", () => {
    expect(() => gatewayFor("cn-northwest-1", {}, "123456789012")).toThrow(
      /llm_base_url \(SCL_LLM_BASE_URL\).*llm_api_key_secret_arn \(SCL_LLM_API_KEY_SECRET_ARN\)/s,
    );
    expect(() =>
      gatewayFor("cn-northwest-1", { llm_base_url: URL }, "123456789012"),
    ).toThrow(/llm_api_key_secret_arn/);
  });

  it("a credentialless synth gets marked placeholders, so the templates still synthesize", () => {
    const gateway = gatewayFor("cn-northwest-1", {});
    expect(gateway.placeholder).toBe(true);
    expect(gateway.baseUrl).toMatch(/^https:\/\/[a-z.-]+\.invalid\/v1$/);
    expect(gateway.apiKeySecretArn).toMatch(
      /^arn:aws-cn:secretsmanager:cn-northwest-1:000000000000:secret:/,
    );
  });

  it.each([
    ["no scheme", "gateway.example.com/v1"],
    ["another scheme", "ftp://gateway.example.com/v1"],
    ["credentials in the address", "https://user:pass@gateway.example.com/v1"],
    [
      "a query string (a key could hide there)",
      "https://gateway.example.com/v1?api_key=abc",
    ],
    ["a fragment", "https://gateway.example.com/v1#x"],
    ["blanks inside", "https://gateway.example .com/v1"],
  ])("refuses an address with %s", (_what, url) => {
    expect(() =>
      gatewayFor("cn-northwest-1", {
        llm_base_url: url,
        llm_api_key_secret_arn: SECRET,
      }),
    ).toThrow(/llm_base_url/);
  });

  it("refuses a secret reference that is not a Secrets Manager ARN of the deploy partition, without echoing it", () => {
    for (const value of [
      "sk-this-is-a-key-not-an-arn-0123456789",
      "coa/llm-gateway-key",
      "arn:aws:secretsmanager:us-east-1:123456789012:secret:coa/llm-gateway-key-AbCdEf",
      "arn:aws-cn:ssm:cn-northwest-1:123456789012:parameter/x",
    ]) {
      let message = "";
      try {
        gatewayFor("cn-northwest-1", {
          llm_base_url: URL,
          llm_api_key_secret_arn: value,
        });
      } catch (error) {
        message = (error as Error).message;
      }
      expect(message).toMatch(/llm_api_key_secret_arn .* must be the ARN/);
      // The value could be a key pasted by mistake: it must not reach a log.
      expect(message).not.toContain(value);
    }
  });

  it("modelProviderEnvironment: the gateway's address and key secret, and no variable that names a provider", () => {
    expect(
      modelProviderEnvironment({
        baseUrl: URL,
        apiKeySecretArn: SECRET,
        placeholder: false,
      }),
    ).toEqual({
      COA_LLM_BASE_URL: URL,
      COA_LLM_API_KEY_SECRET_ARN: SECRET,
    });
  });
});

describe("deployment switches — VPC endpoint service names", () => {
  const china = switchesFor("cn-northwest-1");
  const commercial = switchesFor("us-east-1");

  it.each([
    "athena",
    "ecr.api",
    "ecr.dkr",
    "execute-api",
    "lambda",
    "monitoring",
    "s3",
    "sqs",
    "states",
    "sync-states",
    "sts",
    "xray",
  ])("%s carries the cn. prefix in Ningxia", (service) => {
    expect(interfaceEndpointServiceName(china, service, "cn-northwest-1")).toBe(
      `cn.com.amazonaws.cn-northwest-1.${service}`,
    );
  });

  it.each([
    "bedrock-agentcore",
    "bedrock-agentcore-control",
    "bedrock-agentcore.gateway",
    "ecs",
    "events",
    "glue",
    "guardduty",
    "kms",
    "logs",
    "scheduler",
    "secretsmanager",
    "ssm",
    "ssmmessages",
    "ec2messages",
  ])("%s has no prefix in Ningxia", (service) => {
    expect(interfaceEndpointServiceName(china, service, "cn-northwest-1")).toBe(
      `com.amazonaws.cn-northwest-1.${service}`,
    );
  });

  it("no service is prefixed in a commercial region", () => {
    for (const service of ["athena", "ecr.api", "lambda", "sts", "logs"]) {
      expect(
        interfaceEndpointServiceName(commercial, service, "us-east-1"),
      ).toBe(`com.amazonaws.us-east-1.${service}`);
    }
  });

  it("outside the China partition the CDK constant is used as it is", () => {
    const stock = ec2.InterfaceVpcEndpointAwsService.ECR;
    expect(interfaceEndpointService(commercial, stock, "us-east-1")).toBe(
      stock,
    );
  });

  it("a China deployment names the service explicitly, with a token region", () => {
    const stack = new cdk.Stack();
    const service = interfaceEndpointService(
      china,
      ec2.InterfaceVpcEndpointAwsService.ECR,
      stack.region,
    );
    expect(stack.resolve(service.name)).toEqual({
      "Fn::Join": [
        "",
        ["cn.com.amazonaws.", { Ref: "AWS::Region" }, ".ecr.api"],
      ],
    });
    expect(service.port).toBe(443);
  });
});

describe("deployment switches — query trace history", () => {
  it("is off by default and can be turned on", () => {
    for (const region of ["cn-northwest-1", "cn-north-1"]) {
      expect(switchesFor(region).queryTraceHistory).toBe(false);
      expect(
        switchesFor(region, { query_trace_history: "true" }).queryTraceHistory,
      ).toBe(true);
      expect(
        switchesFor(region, { query_trace_history: " On " }).queryTraceHistory,
      ).toBe(true);
      expect(
        switchesFor(region, { query_trace_history: "off" }).queryTraceHistory,
      ).toBe(false);
    }
    expect(() =>
      switchesFor("cn-northwest-1", { query_trace_history: "maybe" }),
    ).toThrow(/query_trace_history \(SCL_QUERY_TRACE_HISTORY\)/);
  });

  const retention = (context: Record<string, unknown> = {}) =>
    resolveQueryTraceRetentionDays(new cdk.App({ context }));

  it("keeps traces 30 days unless told otherwise, from 1 to 90", () => {
    expect(retention()).toBe(30);
    expect(retention({ query_trace_retention_days: "" })).toBe(30);
    expect(retention({ query_trace_retention_days: "1" })).toBe(1);
    expect(retention({ query_trace_retention_days: " 90 " })).toBe(90);
    expect(retention({ query_trace_retention_days: 7 })).toBe(7);
  });

  it.each(["0", "91", "-1", "30.5", "1e1", "thirty", "0x10", "1000"])(
    "refuses a retention of %s days",
    (value) => {
      expect(() => retention({ query_trace_retention_days: value })).toThrow(
        /query_trace_retention_days \(SCL_QUERY_TRACE_RETENTION_DAYS\) must be a whole number of days from 1 to 90/,
      );
    },
  );

  it("the shell twin accepts and refuses the same retention values", () => {
    const probe = (value: string) =>
      shell(
        `if coa_validate_switches 2>/dev/null; then echo ok; else echo "rc=$?"; fi`,
        { SCL_QUERY_TRACE_RETENTION_DAYS: value },
      );
    for (const value of ["1", "30", " 90 ", "07"]) {
      expect(probe(value)).toBe("ok");
      expect(retention({ query_trace_retention_days: value })).toBe(
        Number(value.trim()),
      );
    }
    for (const value of ["0", "91", "-1", "30.5", "1e1", "thirty", "1000"]) {
      expect(probe(value)).toBe("rc=2");
    }
  });

  it("cdk-context.sh forwards the switch and the retention", () => {
    const cdkContext = path.join(REPO_ROOT, "scripts/lib/cdk-context.sh");
    // The script has no default prefix: it stops unless SCL_PREFIX names the
    // deployment, and always forwards it.
    const run = (env: Record<string, string>) =>
      shell(
        `CONTEXT=(--context env=dev); source "${cdkContext}"; printf '%s\\n' "\${CONTEXT[*]}"`,
        { SCL_PREFIX: "probe", ...env },
      );
    expect(
      run({
        SCL_QUERY_TRACE_HISTORY: "true",
        SCL_QUERY_TRACE_RETENTION_DAYS: "14",
      }),
    ).toBe(
      "--context env=dev --context resource_prefix=probe " +
        "--context query_trace_retention_days=14 --context query_trace_history=true",
    );
  });
});

describe("deployment switches — shell twin (scripts/lib/deployment-switches.sh)", () => {
  const specs = Object.entries(DEPLOYMENT_SWITCH_SPECS);

  it("lists exactly the context keys the CDK module defines, in the same order", () => {
    expect(shell("coa_switch_keys").split("\n")).toEqual(
      specs.map(([, spec]) => spec.contextKey),
    );
  });

  it("has the same defaults as CDK, whatever region a caller still passes", () => {
    const fromCdk = specs.map(
      ([, spec]) => `${spec.contextKey}=${spec.default}`,
    );
    for (const region of ["", "cn-northwest-1", "cn-north-1", "us-east-1"]) {
      const fromShell = shell(
        `for k in $(coa_switch_keys); do printf '%s=%s\\n' "$k" "$(coa_switch "$k" ${region})"; done`,
      ).split("\n");
      expect(fromShell).toEqual(fromCdk);
    }
  });

  it("reads the same SCL_* variable names the CDK module documents", () => {
    for (const [, spec] of specs) {
      const value = spec.values === "boolean" ? "true" : "db.example.large";
      expect(
        shell(`coa_switch ${spec.contextKey}`, { [spec.envVar]: value }),
      ).toBe(value);
    }
  });

  it("normalizes booleans the way CDK does", () => {
    expect(
      shell("coa_switch query_trace_history", {
        SCL_QUERY_TRACE_HISTORY: " On ",
      }),
    ).toBe("true");
    expect(
      shell("coa_switch query_trace_history", {
        SCL_QUERY_TRACE_HISTORY: " Off ",
      }),
    ).toBe("false");
  });

  it("rejects an invalid value with exit status 2", () => {
    expect(
      shell("coa_switch query_trace_history 2>/dev/null || echo rc=$?", {
        SCL_QUERY_TRACE_HISTORY: "maybe",
      }),
    ).toBe("rc=2");
    expect(
      shell("coa_validate_switches 2>/dev/null || echo rc=$?", {
        SCL_QUERY_TRACE_HISTORY: "perhaps",
      }),
    ).toBe("rc=2");
    expect(shell("coa_switch vector_store 2>/dev/null || echo rc=$?")).toBe(
      "rc=2",
    );
  });

  it("what the partition fixes is not a variable the twin reads", () => {
    expect(
      shell("coa_validate_switches && coa_switch_context_pairs", {
        SCL_LLM_PROVIDER: "bedrock",
        SCL_VECTOR_STORE: "aoss",
        SCL_SELF_HOSTED_IDP: "false",
        SCL_API_GATEWAY_CLOUDWATCH_ROLE: "true",
      }),
    ).toBe("");
  });

  it("coa_switch_enabled follows the resolved value", () => {
    const probe = (env: Record<string, string> = {}) =>
      shell(
        `if coa_switch_enabled query_trace_history; then echo yes; else echo no; fi`,
        env,
      );
    expect(probe()).toBe("no");
    expect(probe({ SCL_QUERY_TRACE_HISTORY: "true" })).toBe("yes");
  });

  it("lists only explicitly set switches as CDK context pairs", () => {
    expect(shell("coa_switch_context_pairs")).toBe("");
    expect(
      shell("coa_switch_context_pairs", {
        SCL_QUERY_TRACE_HISTORY: "true",
        // Forwarded by scripts/lib/cdk-context.sh already; must not be doubled.
        SCL_NEPTUNE_INSTANCE_CLASS: "db.t4g.medium",
      }),
    ).toBe("query_trace_history=true");
  });

  it("forwards the resolved value, trimmed and canonical, never a raw one with blanks", () => {
    expect(
      shell("coa_switch_context_pairs", {
        SCL_QUERY_TRACE_HISTORY: "  Off ",
      }),
    ).toBe("query_trace_history=false");
    // An invalid value is not forwarded at all (validation reports it).
    expect(
      shell("coa_switch_context_pairs", { SCL_QUERY_TRACE_HISTORY: "may be" }),
    ).toBe("");
  });

  it("cdk-context.sh appends those pairs to the deploy scripts' CONTEXT", () => {
    const cdkContext = path.join(REPO_ROOT, "scripts/lib/cdk-context.sh");
    // The script has no default prefix: it stops unless SCL_PREFIX names the
    // deployment, and always forwards it.
    const run = (env: Record<string, string>) =>
      shell(
        `CONTEXT=(--context env=dev); source "${cdkContext}"; printf '%s\\n' "\${CONTEXT[*]}"`,
        { SCL_PREFIX: "probe", ...env },
      );
    expect(run({})).toBe("--context env=dev --context resource_prefix=probe");
    expect(run({ SCL_QUERY_TRACE_HISTORY: "on" })).toBe(
      "--context env=dev --context resource_prefix=probe --context query_trace_history=true",
    );
    // The model gateway and the other wiring keys that are not switches.
    expect(
      run({
        SCL_LLM_BASE_URL: "https://gateway.example.com/v1",
        SCL_LLM_API_KEY_SECRET_ARN:
          "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:k-AbCdEf",
        SCL_OPENSEARCH_OPERATOR_PRINCIPAL_ARNS:
          "arn:aws-cn:iam::123456789012:role/ops",
        SCL_EXECUTE_API_VPC_ENDPOINT_ID: "vpce-0123456789abcdef0",
      }),
    ).toBe(
      "--context env=dev --context resource_prefix=probe " +
        "--context llm_base_url=https://gateway.example.com/v1 " +
        "--context llm_api_key_secret_arn=arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:k-AbCdEf " +
        "--context opensearch_operator_principal_arns=arn:aws-cn:iam::123456789012:role/ops " +
        "--context execute_api_vpc_endpoint_id=vpce-0123456789abcdef0",
    );
  });

  it("cdk-context.sh stops without SCL_PREFIX instead of leaving the prefix to the app", () => {
    const cdkContext = path.join(REPO_ROOT, "scripts/lib/cdk-context.sh");
    expect(() =>
      shell(
        `CONTEXT=(--context env=dev); source "${cdkContext}"; printf '%s\\n' "\${CONTEXT[*]}"`,
      ),
    ).toThrow("SCL_PREFIX is not set and there is no default prefix");
  });

  it("maps regions to partitions like @coa/shared", () => {
    expect(
      shell(
        'for r in us-east-1 us-gov-west-1 cn-north-1 cn-northwest-1; do printf "%s:%s:%s " $r "$(coa_partition $r)" "$(coa_dns_suffix $r)"; done',
      ),
    ).toBe(
      "us-east-1:aws:amazonaws.com us-gov-west-1:aws-us-gov:amazonaws.com " +
        "cn-north-1:aws-cn:amazonaws.com.cn cn-northwest-1:aws-cn:amazonaws.com.cn",
    );
  });
});
