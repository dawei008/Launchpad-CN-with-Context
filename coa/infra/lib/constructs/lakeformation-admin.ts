// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Provider } from "aws-cdk-lib/custom-resources";
import { Construct } from "constructs";

export interface LakeFormationAdminProps {
  /** SSM parameter name holding the IAM role ARN to register as an LF data-lake admin. */
  readonly roleArnSsmParameterName: string;
  /**
   * The role ARN the SSM parameter resolves to.
   *
   * Passed as a custom-resource property purely so a change to the *value*
   * produces a property diff. With only the parameter *name* as a property, a
   * deployment that repointed the parameter at a different role left the custom
   * resource untouched (no diff → no Update → the new role never registered);
   * the handler still reads the authoritative value from SSM at runtime.
   */
  readonly roleArn: string;
}

/**
 * Non-destructively registers an IAM role as a Lake Formation data-lake admin.
 *
 * Reads the role ARN from SSM, fetches the current settings
 * (`GetDataLakeSettings`), appends the role to `DataLakeAdmins` if absent, and
 * writes the full settings back (`PutDataLakeSettings`) — preserving existing
 * admins and other settings. Removes the role on stack deletion, and fails the
 * deletion when it cannot: the stack keeps the role rather than leave the list
 * naming one that is gone. Every write is read back and repeated when another
 * deployment's write replaced it.
 *
 * `PutDataLakeSettings` is authorized by the IAM permission granted below, not
 * by the caller's own membership in `DataLakeAdmins`, so no out-of-band
 * bootstrap is needed. An `AccessDeniedException` means the IAM action is
 * denied: look for an SCP or permission boundary.
 */
export class LakeFormationAdmin extends Construct {
  constructor(scope: Construct, id: string, props: LakeFormationAdminProps) {
    super(scope, id);

    const onEvent = new lambda.Function(this, "OnEvent", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      timeout: cdk.Duration.minutes(2),
      code: lambda.Code.fromAsset(
        path.join(__dirname, "../lambdas/lakeformation-admin"),
      ),
    });

    // LF settings APIs do not support resource-level scoping.
    onEvent.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "lakeformation:GetDataLakeSettings",
          "lakeformation:PutDataLakeSettings",
        ],
        resources: ["*"],
      }),
    );
    // Whether a provisioner role named on the list still exists: an entry of one that
    // was deleted is dropped with the next write (index.py, _gone_provisioner_roles).
    onEvent.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["iam:GetRole"],
        resources: [
          cdk.Stack.of(this).formatArn({
            service: "iam",
            region: "",
            resource: "role",
            resourceName: "*-FederationProvisionerFn*",
          }),
        ],
      }),
    );
    onEvent.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          cdk.Stack.of(this).formatArn({
            service: "ssm",
            resource: "parameter",
            resourceName: props.roleArnSsmParameterName.replace(/^\//, ""),
          }),
        ],
      }),
    );

    const provider = new Provider(this, "Provider", {
      onEventHandler: onEvent,
    });
    new cdk.CustomResource(this, "Resource", {
      serviceToken: provider.serviceToken,
      properties: {
        RoleArnSsmParameterName: props.roleArnSsmParameterName,
        // Change detector; see props.roleArn.
        RoleArn: props.roleArn,
      },
    });
  }
}
