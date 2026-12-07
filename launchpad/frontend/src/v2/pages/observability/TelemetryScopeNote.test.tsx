// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { AuthContext, useAuth } from "../../../auth/auth-context";
import i18n from "../../../i18n";
import { TelemetryScopeNote } from "./TelemetryScopeNote";

afterEach(cleanup);

function Scope({ admin }: { admin: boolean }) {
  const auth = useAuth();
  return <AuthContext.Provider value={{ ...auth, isAdmin: admin }}>
    <TelemetryScopeNote />
  </AuthContext.Provider>;
}

describe("telemetry scope", () => {
  it.each(["en", "zh-CN"])("says the administrator's scope or the member's in %s", async (locale) => {
    await i18n.changeLanguage(locale);
    const first = render(<Scope admin />);
    expect(screen.getByTestId("telemetry-scope-note").textContent)
      .toBe(i18n.t("v2.observability.scopeAdmin"));
    first.unmount();
    render(<Scope admin={false} />);
    expect(screen.getByTestId("telemetry-scope-note").textContent)
      .toBe(i18n.t("v2.observability.scopeMember"));
  });

  // What the four sentences must say is the back end's rule; the words are pinned next to
  // it, in `backend/tests/test_unowned_calls.py` (the sentences are read from these files).
  it.each(["en", "zh-CN"])("has four different sentences in %s", async (locale) => {
    await i18n.changeLanguage(locale);
    const keys = ["scopeAdmin", "scopeMember", "dash.scopeAdmin", "dash.scopeMember"];
    const sentences = keys.map((key) => i18n.t(`v2.observability.${key}`));
    expect(new Set(sentences).size).toBe(keys.length);
    for (const [index, sentence] of sentences.entries()) {
      expect(sentence, keys[index]).not.toContain("v2.observability");
    }
  });
});
