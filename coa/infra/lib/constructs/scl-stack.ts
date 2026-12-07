// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";
import { resolveContext, prefixed } from "../context";
import {
  RESERVED_DATASOURCE_ROLE_SEGMENT,
  ReservedRoleNamePrefix,
} from "../aspects/reserved-role-prefix";
import { solutionStackDescription } from "../solution";
import {
  DeploymentSwitches,
  ModelGateway,
  modelGatewaySecretResources,
  modelProviderEnvironment,
  resolveDeploymentSwitches,
  resolveModelGateway,
  TAG_EXCLUDED_RESOURCE_TYPES,
} from "../utils/deployment-switches";

/**
 * Base stack for all SemanticContext CloudFormation stacks.
 *
 * ## CDK Context Variables
 *   - `resource_prefix` (default: `DEFAULT_RESOURCE_PREFIX`, i.e. `"coa"`)
 *   - `env`             (default: `"dev"`)
 *   - `project_tag`     (default: `"semantic-context"`)
 *   - `vpc_id`          (on NetworkStack - the VPC to deploy into, with the
 *                        keys that describe it; see network-stack.ts)
 *
 * ## Resource Naming
 *   All resources follow `{prefix}-{env}-{name}` pattern via `prefixed()`.
 *   Example: `coa-dev-neptune`, `coa-staging-ingestion-queue`
 *
 * ## Tagging
 *   Auto-applied to all resources in every stack:
 *   - `Project`     = `project_tag` context value
 *   - `Environment` = `env` context value
 *   - `Component`   = per-stack via `addComponentTag()`
 *   Lambda event source mappings are left out of these tags
 *   (`TAG_EXCLUDED_RESOURCE_TYPES`, see lib/utils/deployment-switches.ts).
 *
 * ## Deployment switches
 *   `this.switches` holds the resolved switches and the deployment's
 *   partition. Stacks read them instead of testing the region.
 *
 * ## Deployment Examples
 *   ```
 *   cdk deploy --all                                          # defaults
 *   cdk deploy --all -c env=staging                           # staging
 *   cdk deploy --all -c resource_prefix=myproj -c env=prod   # custom prefix
 *   ```
 */
/** Logical-id prefix of the rules {@link SCLStack.blockDeployment} adds. */
const DEPLOY_BLOCKER_PREFIX = "DeployBlocker";

/**
 * The deploy blockers of a synthesized template: id → reason. Empty for a
 * template that can be deployed. For tests and checks that must know whether
 * a stack is complete.
 */
export function deployBlockersOf(template: {
  Rules?: Record<string, unknown>;
}): Record<string, string> {
  const found: Record<string, string> = {};
  for (const [logicalId, rule] of Object.entries(template.Rules ?? {})) {
    if (!logicalId.startsWith(DEPLOY_BLOCKER_PREFIX)) continue;
    const assertions = (
      rule as { Assertions?: { AssertDescription?: string }[] }
    ).Assertions;
    found[logicalId.slice(DEPLOY_BLOCKER_PREFIX.length)] =
      assertions?.[0]?.AssertDescription ?? "";
  }
  return found;
}

export class SCLStack extends cdk.Stack {
  public readonly envName: string;

  /** Deployment switches resolved for this app (context, else the switch's default). */
  public readonly switches: DeploymentSwitches;

  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, {
      ...props,
      // AWS Solutions counts stack launches by the `(SO0376)` description prefix.
      description: props?.description ?? solutionStackDescription(id),
    });

    this.switches = resolveDeploymentSwitches(this);

    const { envName, projectTag } = resolveContext(this.node);
    cdk.Tags.of(this).add("Project", projectTag, this.stackTagProps());
    cdk.Tags.of(this).add("Environment", envName, this.stackTagProps());

    this.envName = envName;

    // Attached in the base class, not at the grant site: the reserved
    // `{prefix}-{env}-datasource-access-*` name bounds which roles COA will
    // assume, and a role created in any stack lands inside that bound.
    // Inheritance means a stack added later cannot forget the check.
    cdk.Aspects.of(this).add(
      new ReservedRoleNamePrefix(
        prefixed(this.node, RESERVED_DATASOURCE_ROLE_SEGMENT),
      ),
    );
  }

  private modelProviderCache?: {
    gateway: ModelGateway;
    environment: Record<string, string>;
  };

  /**
   * What a unit that calls a model needs to reach the model gateway
   * (docs/cn/interfaces/model-provider.md):
   *
   *  - `environment`: spread into the unit's environment.
   *  - `grantKeyRead(grantee)`: lets the unit read the gateway's key secret
   *    (by ARN; the value never enters a template).
   *
   * A stack that asks for this while the gateway is a credentialless synth's
   * placeholder blocks its own deployment.
   */
  protected get modelProvider(): {
    environment: Record<string, string>;
    grantKeyRead: (grantee: iam.IGrantable) => void;
  } {
    if (!this.modelProviderCache) {
      const gateway = resolveModelGateway(this);
      if (gateway.placeholder) {
        this.blockDeployment(
          "LlmGateway",
          "the model gateway is not configured: this template was synthesized without " +
            "llm_base_url (SCL_LLM_BASE_URL) and llm_api_key_secret_arn " +
            "(SCL_LLM_API_KEY_SECRET_ARN), so its units point at a placeholder address and secret.",
        );
      }
      this.modelProviderCache = {
        gateway,
        environment: modelProviderEnvironment(gateway),
      };
    }
    const { gateway, environment } = this.modelProviderCache;
    return {
      environment,
      grantKeyRead: (grantee: iam.IGrantable): void => {
        grantee.grantPrincipal.addToPrincipalPolicy(
          new iam.PolicyStatement({
            actions: ["secretsmanager:GetSecretValue"],
            resources: modelGatewaySecretResources(gateway),
          }),
        );
      },
    };
  }

  /** Ids of the deploy blockers added to this stack, in the order they were added. */
  public get deployBlockers(): string[] {
    return [...this.deployBlockerIds];
  }
  private readonly deployBlockerIds: string[] = [];
  private deployBlockerState?: cdk.CfnParameter;

  /**
   * Mark this stack as not deployable yet, without failing synthesis.
   *
   * Adds a CloudFormation rule that can never hold, so the template still
   * synthesizes and lints (the whole app can be checked), but CloudFormation
   * refuses to create or update the stack and shows `reason` (when a change
   * set is executed, or on a direct create or update, before any resource is
   * created; a change set for such a template can still be created, so
   * someone who only prepares one learns of the blocker at execution). The rule is
   * parameter validation, which is what the `Rules` section is documented for
   * ("If a parameter value is invalid, CloudFormation does not create or update
   * the stack"; a rule without a condition always takes effect): the stack gets
   * a parameter that admits the value `blocked` only, and the rule requires it
   * to be `deployable`. No parameter override can satisfy both, so the refusal
   * does not depend on the deploy script.
   * For a stack that is synthesized with placeholder values, or whose wiring is
   * knowingly incomplete: a silent skip would deploy something that cannot work.
   * Remove the call together with what made it necessary.
   */
  public blockDeployment(id: string, reason: string): void {
    if (!/^[A-Za-z0-9]+$/.test(id)) {
      throw new Error(
        `deploy blocker id must be letters and digits only, got "${id}"`,
      );
    }
    if (!reason.trim()) {
      throw new Error(`deploy blocker ${id} needs a reason`);
    }
    if (this.deployBlockerIds.includes(id)) {
      throw new Error(`deploy blocker ${id} is already set on ${this.node.id}`);
    }
    this.deployBlockerIds.push(id);
    this.deployBlockerState ??= new cdk.CfnParameter(
      this,
      `${DEPLOY_BLOCKER_PREFIX}State`,
      {
        type: "String",
        default: "blocked",
        allowedValues: ["blocked"],
        description:
          "Fixed by the template. A stack that carries a deploy blocker is not deployable; see the Rules section for the reasons.",
      },
    );
    new cdk.CfnRule(this, `${DEPLOY_BLOCKER_PREFIX}${id}`, {
      assertions: [
        {
          assert: cdk.Fn.conditionEquals(
            this.deployBlockerState.valueAsString,
            "deployable",
          ),
          assertDescription: `NOT DEPLOYABLE (${id}): ${reason.trim()}`,
        },
      ],
    });
  }

  /** Return a consistently prefixed resource name. */
  protected prefixed(name: string): string {
    return prefixed(this.node, name);
  }

  /** Add a `Component` tag to this stack and all its children. */
  protected addComponentTag(component: string): void {
    cdk.Tags.of(this).add("Component", component, this.stackTagProps());
  }

  /** Options for the stack-level tags: the resource types that do not take them. */
  private stackTagProps(): cdk.TagProps {
    return { excludeResourceTypes: [...TAG_EXCLUDED_RESOURCE_TYPES] };
  }
}
