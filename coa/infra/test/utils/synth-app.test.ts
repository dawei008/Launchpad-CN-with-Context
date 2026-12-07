// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * `templatesByImageBuild`: what makes two syntheses of the same app comparable
 * when a file of an image's build context changed between them.
 */

import { templatesByImageBuild, type Json } from "./synth-app";

const TAG_A = "a".repeat(64);
const TAG_B = "b".repeat(64);
const OTHER_TAG = "c".repeat(64);
const FILE_ASSET = "f".repeat(64);
const REPOSITORY =
  "${AWS::AccountId}.dkr.ecr.${AWS::Region}.${AWS::URLSuffix}/cdk-hnb659fds-container-assets-${AWS::AccountId}-${AWS::Region}";

const template = (tag: string, fileAsset = FILE_ASSET): Json => ({
  Resources: {
    Task: {
      Type: "AWS::ECS::TaskDefinition",
      Properties: {
        ContainerDefinitions: [
          { Image: { "Fn::Sub": `${REPOSITORY}:${tag}` } },
        ],
      },
    },
    Function: {
      Type: "AWS::Lambda::Function",
      Properties: { Code: { S3Key: `${fileAsset}.zip` } },
    },
  },
});

const build = (name: string, args: Record<string, string> = {}) =>
  JSON.stringify({
    image: name,
    dockerBuildArgs: args,
    dockerFile: "packages/ontology-engine/Dockerfile",
    platform: "linux/amd64",
  });

const app = (
  tag: string,
  imageBuild = build("Task/Container/AssetImage"),
  fileAsset = FILE_ASSET,
) => ({
  templates: { stack: template(tag, fileAsset), plain: { Resources: {} } },
  imageBuilds: { stack: { [tag]: imageBuild } },
});

const text = (templates: Record<string, Json>) => JSON.stringify(templates);

describe("templatesByImageBuild", () => {
  it("the same build under two tags (a file of the context changed) compares equal, and no tag is left", () => {
    const first = app(TAG_A);
    const second = app(TAG_B);
    expect(text(first.templates)).not.toBe(text(second.templates));
    const named = templatesByImageBuild(first);
    expect(named).toEqual(templatesByImageBuild(second));
    expect(text(named)).not.toContain(TAG_A);
    expect(
      named.stack.Resources.Task.Properties.ContainerDefinitions[0].Image[
        "Fn::Sub"
      ],
    ).toBe(`${REPOSITORY}:${build("Task/Container/AssetImage")}`);
  });

  it("a different build still differs: an argument, or another image of the stack", () => {
    const stock = templatesByImageBuild(app(TAG_A));
    expect(
      templatesByImageBuild(
        app(TAG_B, build("Task/Container/AssetImage", { PIP_INDEX_URL: "x" })),
      ),
    ).not.toEqual(stock);
    expect(
      templatesByImageBuild(app(TAG_B, build("Other/Container/AssetImage"))),
    ).not.toEqual(stock);
  });

  it("leaves everything else as it is: a file asset's hash, a tag no image of the stack has, a stack without images", () => {
    const changedCode = app(TAG_A, undefined, "e".repeat(64));
    expect(templatesByImageBuild(changedCode)).not.toEqual(
      templatesByImageBuild(app(TAG_A)),
    );
    const foreign = {
      templates: { stack: template(OTHER_TAG) },
      imageBuilds: { stack: { [TAG_A]: build("Task/Container/AssetImage") } },
    };
    expect(templatesByImageBuild(foreign)).toEqual(foreign.templates);
    const input = app(TAG_A);
    const before = text(input.templates);
    expect(templatesByImageBuild(input).plain).toBe(input.templates.plain);
    // The input is not modified.
    expect(text(input.templates)).toBe(before);
  });
});
