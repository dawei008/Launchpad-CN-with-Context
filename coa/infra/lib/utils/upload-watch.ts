// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

const GIB = 1024 ** 3;

/** What bounds a bucket that browsers upload into with presigned URLs. */
export interface UploadWatchProps {
  /** The bucket. */
  readonly bucket: s3.Bucket;
  /** Name of the alarm (unique in the account and region). */
  readonly alarmName: string;
  /**
   * Stored size, in GiB, above which the alarm fires. The buckets hold files
   * of megabytes; the threshold says "far more than that has arrived".
   */
  readonly storedGibThreshold: number;
  /**
   * Prefix that holds uploads only until they are processed, and for how many
   * days an object may stay there. Default: nothing expires.
   */
  readonly staging?: { readonly prefix: string; readonly days: number };
}

/**
 * Bound what direct uploads can leave in a bucket, without changing how a page
 * uploads.
 *
 * A presigned PUT cannot carry a size limit (a signed `Content-Length` only
 * forces an exact length), so one URL accepts up to 5 GB and the handlers
 * check the size when they process the file, when it is already stored. The
 * alternative that does limit the size, a presigned POST with a
 * `content-length-range` policy, changes the request the pages send and the
 * answer of four API operations at once; it is the better end state and is not
 * what this does. What this does:
 *
 * - an alarm on the bucket's stored size (the daily S3 storage metric, which
 *   every region has): an operator learns within about a day that far more
 *   arrived than the product's files account for;
 * - an upload that was started in parts and never finished is removed after a
 *   day;
 * - objects under the staging prefix, which are read once right after the
 *   upload, are removed after `staging.days`.
 *
 * No bucket property is added that a region might not support: the alarm is a
 * CloudWatch resource of its own, and the two lifecycle actions are the
 * oldest there are.
 */
export function watchUploads(
  scope: Construct,
  id: string,
  props: UploadWatchProps,
): cloudwatch.Alarm {
  if (
    !Number.isFinite(props.storedGibThreshold) ||
    props.storedGibThreshold <= 0
  ) {
    throw new Error(`${id}: storedGibThreshold must be a positive number`);
  }
  props.bucket.addLifecycleRule({
    id: "abort-unfinished-uploads",
    abortIncompleteMultipartUploadAfter: cdk.Duration.days(1),
  });
  if (props.staging) {
    if (
      !/^[A-Za-z0-9._-]+\/$/.test(props.staging.prefix) ||
      !Number.isInteger(props.staging.days) ||
      props.staging.days < 1
    ) {
      throw new Error(
        `${id}: staging needs a one-level prefix ending in "/" and a whole number of days`,
      );
    }
    props.bucket.addLifecycleRule({
      id: "expire-staged-uploads",
      prefix: props.staging.prefix,
      expiration: cdk.Duration.days(props.staging.days),
      noncurrentVersionExpiration: cdk.Duration.days(props.staging.days),
    });
  }
  return new cloudwatch.Alarm(scope, id, {
    alarmName: props.alarmName,
    alarmDescription:
      `More than ${props.storedGibThreshold} GiB is stored in a bucket that pages upload into directly. ` +
      "A presigned upload has no size limit: look at what arrived (the bucket's access log names the keys).",
    metric: new cloudwatch.Metric({
      namespace: "AWS/S3",
      metricName: "BucketSizeBytes",
      dimensionsMap: {
        BucketName: props.bucket.bucketName,
        StorageType: "StandardStorage",
      },
      statistic: "Maximum",
      period: cdk.Duration.days(1),
    }),
    threshold: props.storedGibThreshold * GIB,
    comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
    evaluationPeriods: 1,
    // The metric arrives once a day; a day without it is not an alarm.
    treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
  });
}
