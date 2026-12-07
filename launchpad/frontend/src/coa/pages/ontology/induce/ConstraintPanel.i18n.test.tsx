// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ConstraintPanel } from "./ConstraintPanel";

function renderIn(locale: "en" | "zh-CN") {
  window.localStorage.setItem("console.language", locale);
  return render(
    <LocaleProvider>
      <ConstraintPanel
        config={{ classes: [] }}
        onConfigChange={() => {}}
        onInfer={() => {}}
        onValidate={() => {}}
        customTurtle=""
        onCustomTurtleChange={() => {}}
      />
    </LocaleProvider>,
  );
}

describe("ConstraintPanel — Beta badge", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("shows the badge in Chinese", async () => {
    renderIn("zh-CN");
    expect(await screen.findByText("测试版")).toBeInTheDocument();
    expect(screen.queryByText("Beta")).not.toBeInTheDocument();
  });

  it("keeps Beta in English", async () => {
    renderIn("en");
    expect(await screen.findByText("Beta")).toBeInTheDocument();
  });
});
