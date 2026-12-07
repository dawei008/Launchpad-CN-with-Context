// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";

import { loginOfMadeUpAddress, mailboxOf, personLabel, principalOfInput } from "./person";

describe("an account without a mailbox is named by its login name", () => {
  it.each([
    ["admin@platform.invalid", "admin"],
    ["zhang.san-2@platform.invalid", "zhang.san-2"],
    ["Li-Si@Platform.Invalid", "Li-Si"],
    ["  wang_wu@platform.invalid ", "wang_wu"],
  ])("%s is shown as %s", (address, login) => {
    expect(loginOfMadeUpAddress(address)).toBe(login);
    expect(personLabel(address)).toBe(login);
    expect(mailboxOf(address)).toBeNull();
  });

  it.each([
    "zhang.san@corp.example",
    "someone@platform.invalid.example",
    "someone@notplatform.invalid",
    "a@b@platform.invalid",
    "@platform.invalid",
    "launchpad-users",
    "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
  ])("%s is shown as it is", (text) => {
    expect(loginOfMadeUpAddress(text)).toBeNull();
    expect(personLabel(text)).toBe(text);
  });

  it("a real address is the mailbox; nothing is none", () => {
    expect(mailboxOf("zhang.san@corp.example")).toBe("zhang.san@corp.example");
    for (const none of [null, undefined, "", "  "]) expect(mailboxOf(none)).toBeNull();
    expect(personLabel(null)).toBe("");
    expect(personLabel(undefined)).toBe("");
  });
});

describe("what a grant form sends for what was typed", () => {
  it("an address is sent as typed, the made-up one included", () => {
    expect(principalOfInput(" Zhang.San@corp.example ")).toBe("Zhang.San@corp.example");
    expect(principalOfInput("zhangsan@platform.invalid")).toBe("zhangsan@platform.invalid");
  });

  it("a bare login name stands for the account without a mailbox", () => {
    expect(principalOfInput("zhangsan")).toBe("zhangsan@platform.invalid");
    expect(principalOfInput(" Li-Si ")).toBe("li-si@platform.invalid");
    expect(personLabel(principalOfInput("zhangsan"))).toBe("zhangsan");
  });

  it.each(["", "ab", "-zhang", "zhang san", "zhang@", "@corp.example", "a".repeat(33)])(
    "%j is neither",
    (typed) => expect(principalOfInput(typed)).toBeNull(),
  );
});

describe("one place knows the made-up address", () => {
  it("no other source of the console or the data pages names its domain", async () => {
    const fs = await import("node:fs");
    const path = await import("node:path");
    const root = path.resolve(__dirname, "..");
    const walk = (dir: string): string[] =>
      fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) =>
        entry.isDirectory()
          ? walk(path.join(dir, entry.name))
          : /\.(ts|tsx)$/.test(entry.name) && !/\.(test|property|fake)\./.test(entry.name)
            ? [path.join(dir, entry.name)]
            : [],
      );
    const naming = walk(root)
      .filter((file) => /platform\.invalid/i.test(fs.readFileSync(file, "utf8")))
      .map((file) => path.relative(root, file).split(path.sep).join("/"));
    expect(naming).toEqual(["lib/person.ts"]);
  });
});
