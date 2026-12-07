// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import { Construct } from "constructs";
import { prefixed } from "../context";
import {
  keepsResource,
  resolveDataRetention,
} from "../utils/environment-policy";

/** Props for the DynamoDBTable construct. */
export interface DynamoDBTableProps {
  /**
   * Logical table name — will be prefixed automatically via `prefixed()`.
   * Example: `"namespaces"` → `"coa-dev-namespaces"`
   */
  tableName: string;

  /** Partition key definition. */
  partitionKey: dynamodb.Attribute;

  /** Optional sort key definition. */
  sortKey?: dynamodb.Attribute;

  /** Optional DynamoDB stream view type. Defaults to no stream. */
  stream?: dynamodb.StreamViewType;

  /** Optional TTL attribute name. Enables automatic item expiration. */
  timeToLiveAttribute?: string;

  /**
   * Override the removal policy. Default: the deployment's `data_retention`
   * (kept unless the deployment is declared ephemeral).
   */
  removalPolicy?: cdk.RemovalPolicy;

  /**
   * DynamoDB deletion protection, as the template states it. Default: left out
   * when the removal policy keeps the table (the step after the deploy turns it
   * on once the stack exists, so that a failed first creation can roll back;
   * lib/utils/environment-policy.ts), `false` when the table goes with its stack.
   */
  deletionProtection?: boolean;
}

/**
 * Reusable DynamoDB table construct with secure defaults.
 *
 * Enforces:
 *   - PAY_PER_REQUEST billing
 *   - AWS-managed encryption at rest
 *   - Point-in-time recovery enabled
 *   - kept on stack deletion unless the deployment is declared ephemeral
 *     (`data_retention`, overridable); deletion protection is turned on after
 *     the stack is created, not in the template
 */
export class DynamoDBTable extends Construct {
  public readonly table: dynamodb.Table;

  constructor(scope: Construct, id: string, props: DynamoDBTableProps) {
    super(scope, id);

    const removalPolicy =
      props.removalPolicy ?? resolveDataRetention(this.node).removalPolicy;

    this.table = new dynamodb.Table(this, "Table", {
      tableName: prefixed(this.node, props.tableName),
      partitionKey: props.partitionKey,
      sortKey: props.sortKey,
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy,
      stream: props.stream,
      timeToLiveAttribute: props.timeToLiveAttribute,
      deletionProtection:
        props.deletionProtection ??
        (keepsResource(removalPolicy) ? undefined : false),
    });
  }

  /** Delegate addGlobalSecondaryIndex to the underlying table. */
  addGlobalSecondaryIndex(props: dynamodb.GlobalSecondaryIndexProps): void {
    this.table.addGlobalSecondaryIndex(props);
  }
}
