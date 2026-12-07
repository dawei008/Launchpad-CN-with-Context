// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { type ModelProviderOut, type ModelProviderProbeOut } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { probeErrorParts } from "./common";
import { ProviderProbeDialog } from "./ProbeDialog";

/**
 * Probing a provider that has no key does not show the cut-off
 * English sentence written for the backend's log — it sends the reader to "Settings →
 * Model Providers", which no page is called, and to an SSM parameter, while the card has
 * "enter key" right there. The probe's error starts with what kind of failure it is; the
 * console words the kinds a person can act on and shows the rest as it came.
 */

const NO_KEY =
  "credential_unavailable: the provider row holds no registered key — SSM parameter " +
  "launchpad-fake-t1-api-key is not read and the provider API key variable is not set on the hub; " +
  "enter the Fake key under Settings → Model Providers (or store i";

let answer: ModelProviderProbeOut;

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: { ...actual.api, modelProviders: { ...actual.api.modelProviders, probe: () => Promise.resolve(answer) } },
  };
});

const provider = { id: "p-1", name: "fake", label: "Fake" } as unknown as ModelProviderOut;
const failed = (error: string): ModelProviderProbeOut =>
  ({ state: "failed", checked_at: "2026-12-03T10:00:00+08:00", latency_ms: 3, models_seen: [], error }) as
    unknown as ModelProviderProbeOut;

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "zh-CN", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});
afterEach(cleanup);

describe("what a failed probe says", () => {
  it("a provider without a key: enter the key on the card, in the console's own words", async () => {
    answer = failed(NO_KEY);
    render(<ProviderProbeDialog provider={provider} onClose={() => undefined} onDone={() => undefined} />);
    const text = (await screen.findByTestId("v2-mp-probe-error-text")).textContent ?? "";
    expect(text).toContain("还没有登记密钥");
    expect(text).toContain("输入密钥");
    // nothing of the log sentence: no page that does not exist, no cut-off English
    expect(text).not.toContain("Settings");
    expect(text).not.toContain("SSM");
    expect(text).not.toContain("store i");
  });

  it("a key the provider refuses: replace the key, with what the provider answered", async () => {
    answer = failed("auth_failed: HTTP 401 invalid api key");
    render(<ProviderProbeDialog provider={provider} onClose={() => undefined} onDone={() => undefined} />);
    const text = (await screen.findByTestId("v2-mp-probe-error-text")).textContent ?? "";
    expect(text).toContain("替换密钥");
    expect(text).toContain("HTTP 401 invalid api key");
  });

  it("anything else is shown as it came", async () => {
    answer = failed("connect timeout after 5 s");
    render(<ProviderProbeDialog provider={provider} onClose={() => undefined} onDone={() => undefined} />);
    expect((await screen.findByTestId("v2-mp-probe-error-text")).textContent).toBe("connect timeout after 5 s");
  });

  it("splits the kind from the detail, and knows the bare kind too", () => {
    expect(probeErrorParts(NO_KEY).kind).toBe("credential_unavailable");
    expect(probeErrorParts("credential_unavailable")).toEqual({ kind: "credential_unavailable", detail: "" });
    expect(probeErrorParts("auth_failed: HTTP 403")).toEqual({ kind: "auth_failed", detail: "HTTP 403" });
    expect(probeErrorParts("models_endpoint_unsupported (HTTP 404): no list")).toEqual({
      kind: null, detail: "models_endpoint_unsupported (HTTP 404): no list",
    });
  });
});

describe("a card whose provider has no key", () => {
  it("says to enter the key, and keeps the parameter as the operator's other way", () => {
    const text = i18next.t("modelProviders.credential.missing", { parameter: "launchpad-fake-t1-api-key" });
    expect(text).toContain("输入密钥");
    expect(text).toContain("launchpad-fake-t1-api-key");
    expect(text.indexOf("输入密钥")).toBeLessThan(text.indexOf("launchpad-fake-t1-api-key"));
  });
});
