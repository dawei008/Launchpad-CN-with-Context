// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { Stack } from "aws-cdk-lib";
import {
  injectLambdaProxyIntegrations,
  mergeOpenApiPaths,
} from "../../lib/utils/api-utils";

describe("API Gateway Lambda integration URIs", () => {
  const lambdaArn = (partition: string, region: string) =>
    `arn:${partition}:lambda:${region}:123456789012:function:fn`;
  const specWithOneGet = () => ({ paths: { "/things": { get: {} } } });
  const integrationUri = (region: string, arn: string) =>
    injectLambdaProxyIntegrations(specWithOneGet(), {
      pathLambdaMap: { "/things": arn },
      region,
    }).paths["/things"].get["x-amazon-apigateway-integration"].uri;

  it("keeps the stock URI for a commercial region", () => {
    const arn = lambdaArn("aws", "us-east-1");
    expect(integrationUri("us-east-1", arn)).toBe(
      `arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/${arn}/invocations`,
    );
  });

  it("uses the aws-cn partition for a China region", () => {
    const arn = lambdaArn("aws-cn", "cn-northwest-1");
    expect(integrationUri("cn-northwest-1", arn)).toBe(
      `arn:aws-cn:apigateway:cn-northwest-1:lambda:path/2015-03-31/functions/${arn}/invocations`,
    );
  });

  it("leaves the partition to CloudFormation when the region is a token", () => {
    const stack = new Stack();
    const uri = integrationUri(stack.region, "LAMBDA_ARN");
    expect(stack.resolve(uri)).toEqual({
      "Fn::Join": [
        "",
        [
          "arn:",
          { Ref: "AWS::Partition" },
          ":apigateway:",
          { Ref: "AWS::Region" },
          ":lambda:path/2015-03-31/functions/LAMBDA_ARN/invocations",
        ],
      ],
    });
  });
});

describe("mergeOpenApiPaths", () => {
  it("throws when both specs define the same path and method", () => {
    // A plain spread would let the overlay win, publishing the overlay's
    // parameters and response schema in front of the base operation's integration.
    const base = {
      paths: {
        "/namespaces/{namespaceId}/metrics": {
          get: { operationId: "ListMetrics" },
        },
      },
    };
    const overlay = {
      paths: {
        "/namespaces/{namespaceId}/metrics": {
          get: { operationId: "ServeListMetrics" },
        },
      },
    };

    expect(() => mergeOpenApiPaths(base, overlay)).toThrow(
      /merge conflict on "\/namespaces\/\{namespaceId\}\/metrics": \[get\]/,
    );
  });

  it("merges different methods on a shared path", () => {
    const base = {
      paths: { "/things": { post: { operationId: "CreateThing" } } },
    };
    const overlay = {
      paths: { "/things": { get: { operationId: "ListThings" } } },
    };

    const merged = mergeOpenApiPaths(base, overlay);

    expect(Object.keys(merged.paths["/things"]).sort()).toEqual([
      "get",
      "post",
    ]);
    expect(merged.paths["/things"].post.operationId).toBe("CreateThing");
    expect(merged.paths["/things"].get.operationId).toBe("ListThings");
  });

  it("adds paths the base spec does not have", () => {
    const base = { paths: { "/a": { get: { operationId: "GetA" } } } };
    const overlay = { paths: { "/b": { get: { operationId: "GetB" } } } };

    const merged = mergeOpenApiPaths(base, overlay);

    expect(Object.keys(merged.paths).sort()).toEqual(["/a", "/b"]);
  });

  it("tolerates a base spec with no paths", () => {
    const base = {};
    const overlay = { paths: { "/a": { get: { operationId: "GetA" } } } };

    expect(mergeOpenApiPaths(base, overlay).paths["/a"].get.operationId).toBe(
      "GetA",
    );
  });
});
