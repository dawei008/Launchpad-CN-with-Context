// @vitest-environment node
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

import en from "../locales/en/common.json";
import zh from "../locales/zh-CN/common.json";
import { PRODUCT_NAME } from "./product";

const frontend = resolve(__dirname, "../..");

describe("the product's name, wherever a person reads it", () => {
  it("is Launchpad-CN with Context", () => {
    expect(PRODUCT_NAME).toBe("Launchpad-CN with Context");
  });

  it("is the browser tab's title", () => {
    const html = readFileSync(resolve(frontend, "index.html"), "utf8");
    expect(html.match(/<title>([^<]*)<\/title>/)?.[1]).toBe(PRODUCT_NAME);
  });

  it("is what the top bar and the sign-in pages show, with the region note in the reader's language", () => {
    // the whole sentence (the brand's title). Chinese: full-width brackets, as everywhere a
    // mark touches Chinese text
    expect(zh.v2.brand).toBe(`${PRODUCT_NAME}（中国区专用）`);
    expect(en.v2.brand).toBe(`${PRODUCT_NAME} (China Region)`);
    // drawn as the name and, beside it, a small tag: the tag is the note of that sentence
    expect(zh.v2.brand).toBe(`${PRODUCT_NAME}（${zh.v2.brandRegion}）`);
    expect(en.v2.brand).toBe(`${PRODUCT_NAME} (${en.v2.brandRegion})`);
  });

  it("the brand component writes the name from the constant, never a copy of it", () => {
    const brand = readFileSync(resolve(frontend, "src/v2/Brand.tsx"), "utf8");
    expect(brand).toContain("{PRODUCT_NAME}");
    expect(brand).not.toContain(`"${PRODUCT_NAME}"`);
    for (const user of ["src/v2/V2Shell.tsx", "src/v2/AuthFrame.tsx"]) {
      expect(readFileSync(resolve(frontend, user), "utf8"), user).toContain("<V2Brand />");
    }
  });

  it("the tools page writes the name from the constant, never a copy of it", () => {
    // one place per medium: this constant, index.html, the two catalogues
    const tools = readFileSync(resolve(frontend, "src/v2/pages/governance/Tools.tsx"), "utf8");
    expect(tools).not.toContain(`"${PRODUCT_NAME}"`);
    expect(tools).toContain("PRODUCT_NAME");
  });
});
