// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";

import { setLanguage } from "./language";
import { formatApiTime, formatInZone } from "./timestamps";

describe("a date is written the way the console's language writes it", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    setLanguage("en"); // what test-setup.ts chose for the suite
  });
  const at = new Date("2026-11-30T01:00:00Z"); // 09:00 in the display zone

  it("Chinese console: year first, 24 hours", () => {
    setLanguage("zh-CN");
    expect(formatInZone(at)).toBe("2026/11/30 09:00:00");
    expect(formatApiTime("2026-11-30T01:00:00Z")).toBe("2026/11/30 09:00:00");
  });

  it("English console", () => {
    setLanguage("en");
    expect(formatInZone(at)).toBe("11/30/2026, 9:00:00 AM");
  });

  it("whatever the browser's language is", () => {
    vi.spyOn(navigator, "language", "get").mockReturnValue("de-DE");
    setLanguage("zh-CN");
    expect(formatInZone(at)).toBe("2026/11/30 09:00:00");
  });

  it("a caller that names a locale keeps it", () => {
    setLanguage("zh-CN");
    expect(formatInZone(at, "en-GB", { hour: "2-digit", minute: "2-digit", hour12: false })).toBe("09:00");
  });
});
