/**
 * `registry.forbidden` is the creator-or-admin refusal of the registry console's record
 * mutations (PUT / reimport / DELETE), so the copy names exactly those actions, in both
 * languages.
 */
import { describe, expect, it } from "vitest";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";

describe("registry.forbidden copy", () => {
  it("names the creator-or-admin actions (en + zh-CN)", () => {
    expect(en.apiErrors["registry.forbidden"]).toBe(
      "Only the record's creator or an administrator may edit, reimport or delete it.",
    );
    expect(zh.apiErrors["registry.forbidden"]).toBe(
      "只有该记录的创建者或管理员才能编辑、重新导入或删除它。",
    );
  });
});
