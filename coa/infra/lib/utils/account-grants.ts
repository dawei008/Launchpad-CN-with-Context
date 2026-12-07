// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Construct } from "constructs";

import { prefixed, prefixedLambdaArn } from "../context";

/**
 * Name (before the deployment prefix) of the namespace stack's function that
 * takes a person's grants back when their account ends
 * (`coa_control_plane.grants.account_grants`). One constant: the identity
 * stack addresses the function by this name, without a reference to a stack
 * that is deployed after it.
 */
export const ACCOUNT_GRANTS_FUNCTION = "account-grants";

/**
 * Lets a function of the identity stack that ends an account, or gives an
 * address to another account, have the data service take the grants made to
 * that account or address back first (`idp/init/grants.py`).
 *
 * The function is told the account-grants function's name and may invoke it —
 * that one function, which does this and nothing else: no table, no key, and
 * not the grants API's function (which refuses a direct invocation).
 */
export function letTakeAccountGrantsBack(
  scope: Construct,
  fn: lambda.Function,
): void {
  fn.addEnvironment(
    "IDP_GRANTS_FUNCTION",
    prefixed(scope.node, ACCOUNT_GRANTS_FUNCTION),
  );
  fn.addToRolePolicy(
    new iam.PolicyStatement({
      actions: ["lambda:InvokeFunction"],
      resources: [prefixedLambdaArn(scope, ACCOUNT_GRANTS_FUNCTION)],
    }),
  );
}
