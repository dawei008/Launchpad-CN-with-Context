// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * DynamoDB table behind the metadata store (the catalog of projects and data
 * assets), plus the helpers a stack needs to hand it to a service: grants and
 * environment variables.
 *
 * Contract with the run-time code (`coa_common.metadata_store.dynamodb`):
 * string keys `PK` / `SK`, no secondary index. Schema, access patterns and
 * per-consumer IAM are in `docs/cn/interfaces/metadata-store.md`.
 */

import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as cdk from "aws-cdk-lib";
import { Construct } from "constructs";
import { resolveContext } from "../../context";
import { DynamoDBTable } from "../dynamodb-table";

/** Logical table name; deployed as `<prefix>-<env>-metadata-store`. */
export const METADATA_TABLE_NAME = "metadata-store";

/** SSM parameter suffixes (under the deployment's SSM prefix) that publish the table. */
export const METADATA_TABLE_NAME_SSM_SUFFIX = "/metadata-store/table-name";
export const METADATA_TABLE_ARN_SSM_SUFFIX = "/metadata-store/table-arn";

/**
 * Actions for a service that only reads the catalog. Reads are `GetItem`,
 * `BatchGetItem` and `Query` on the base table; the store never scans.
 */
export const METADATA_STORE_READ_ACTIONS: readonly string[] = [
  "dynamodb:GetItem",
  "dynamodb:BatchGetItem",
  "dynamodb:Query",
];

/**
 * Additional actions for a service that writes. `TransactWriteItems` is
 * authorized through the item actions it contains, so it needs no entry.
 */
export const METADATA_STORE_WRITE_ACTIONS: readonly string[] = [
  "dynamodb:PutItem",
  "dynamodb:UpdateItem",
  "dynamodb:DeleteItem",
];

/** Props for {@link MetadataTable}. */
export interface MetadataTableProps {
  /** Override the removal policy. Default: the deployment's `data_retention`, like the other tables. */
  readonly removalPolicy?: cdk.RemovalPolicy;
  /**
   * Publish the table name and ARN to SSM so that other stacks can import the
   * table with {@link importMetadataTable}. Default: true.
   */
  readonly publishToSsm?: boolean;
}

/**
 * The metadata-store table: on-demand billing, point-in-time recovery,
 * encryption at rest (AWS-managed key), keys `PK` / `SK`, no secondary index.
 */
export class MetadataTable extends Construct {
  public readonly table: dynamodb.Table;

  constructor(scope: Construct, id: string, props: MetadataTableProps = {}) {
    super(scope, id);

    this.table = new DynamoDBTable(this, "Table", {
      tableName: METADATA_TABLE_NAME,
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
      removalPolicy: props.removalPolicy,
    }).table;

    if (props.publishToSsm ?? true) {
      const { ssmPrefix } = resolveContext(this.node);
      new ssm.StringParameter(this, "SsmTableName", {
        parameterName: `${ssmPrefix}${METADATA_TABLE_NAME_SSM_SUFFIX}`,
        stringValue: this.table.tableName,
        description: "Metadata store DynamoDB table name",
      });
      new ssm.StringParameter(this, "SsmTableArn", {
        parameterName: `${ssmPrefix}${METADATA_TABLE_ARN_SSM_SUFFIX}`,
        stringValue: this.table.tableArn,
        description: "Metadata store DynamoDB table ARN",
      });
    }
  }

  /** Grant `grantee` read access. See {@link grantMetadataStoreRead}. */
  grantRead(grantee: iam.IGrantable): iam.Grant {
    return grantMetadataStoreRead(this.table, grantee);
  }

  /** Grant `grantee` read and write access. See {@link grantMetadataStoreReadWrite}. */
  grantReadWrite(grantee: iam.IGrantable): iam.Grant {
    return grantMetadataStoreReadWrite(this.table, grantee);
  }

  /** Environment variables for a service that uses this table. See {@link metadataStoreEnvironment}. */
  environment(): Record<string, string> {
    return metadataStoreEnvironment(this.table);
  }
}

/**
 * Import the table in a stack other than the one that created it, from the
 * SSM parameter {@link MetadataTable} publishes (resolved at deploy time, so
 * no cross-stack export is created). The importing stack must be deployed
 * after the owning one, as with the `/namespace/*` parameters.
 */
export function importMetadataTable(
  scope: Construct,
  id: string,
): dynamodb.ITable {
  const { ssmPrefix } = resolveContext(scope.node);
  const tableArn = ssm.StringParameter.valueForStringParameter(
    scope,
    `${ssmPrefix}${METADATA_TABLE_ARN_SSM_SUFFIX}`,
  );
  return dynamodb.Table.fromTableArn(scope, id, tableArn);
}

/** Read-only access: for services that only read the catalog (metric service, ontology engine). */
export function grantMetadataStoreRead(
  table: dynamodb.ITable,
  grantee: iam.IGrantable,
): iam.Grant {
  return table.grant(grantee, ...METADATA_STORE_READ_ACTIONS);
}

/** Read and write access: for services that create, revise or delete projects and assets. */
export function grantMetadataStoreReadWrite(
  table: dynamodb.ITable,
  grantee: iam.IGrantable,
): iam.Grant {
  return table.grant(
    grantee,
    ...METADATA_STORE_READ_ACTIONS,
    ...METADATA_STORE_WRITE_ACTIONS,
  );
}

/**
 * Environment variable for any service that builds a metadata store client:
 * `METADATA_STORE_TABLE_NAME`, read by `coa_common.metadata_store.factory`.
 */
export function metadataStoreEnvironment(
  table: dynamodb.ITable,
): Record<string, string> {
  return {
    METADATA_STORE_TABLE_NAME: table.tableName,
  };
}
