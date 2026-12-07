// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { api, type ReplayIdentity } from "../lib/api";
import en from "../locales/en/common.json";
import zh from "../locales/zh-CN/common.json";
import { minutesLeft } from "./replayIdentity";
import { ReplayIdentityNotice } from "./ReplayIdentityNotice";

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});

const base: ReplayIdentity = {
  agent_id: "agt1", initiator: "eva", sendable: true, refusal: null,
  needs: { principal: true, coa: false }, sign_in_expires_at: null,
};

function mock(info: ReplayIdentity | Error) {
  return vi.spyOn(api, "replayIdentity").mockImplementation(() =>
    info instanceof Error ? Promise.reject(info) : Promise.resolve(info));
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("ReplayIdentityNotice", () => {
  it("says the replay is sent as the caller and who reads what it says", async () => {
    const spy = mock(base);
    render(<ReplayIdentityNotice agentId="agt1" />);
    const notice = await screen.findByTestId("v2-replay-identity");
    expect(spy).toHaveBeenCalledWith("agt1", undefined);
    expect(notice.textContent).toContain("sent as you (eva)");
    expect(notice.textContent).toContain("readable by you and administrators only");
    // no COA: nothing about the sign-in
    expect(screen.queryByTestId("v2-replay-identity-sign-in")).toBeNull();
  });

  it("says how long the sign-in lasts and that signing out interrupts a data agent's replay", async () => {
    const until = new Date(Date.now() + (3 * 60 + 20) * 60000 + 30000).toISOString();
    mock({ ...base, needs: { principal: true, coa: true }, sign_in_expires_at: until });
    render(<ReplayIdentityNotice agentId="agt1" />);
    const line = await screen.findByTestId("v2-replay-identity-sign-in");
    expect(line.textContent).toContain("3 h 20 min left");
    expect(line.textContent).toContain("once you sign out");
    expect(screen.getByTestId("v2-replay-identity").className).toContain("warn");
  });

  it("says why a replay cannot be started, before anything is started", async () => {
    mock({ ...base, sendable: false, needs: { principal: true, coa: true },
           refusal: { code: "evaluation.replay_coa_no_identity", message: "server text" } });
    render(<ReplayIdentityNotice agentId="agt1" />);
    const notice = await screen.findByTestId("v2-replay-identity");
    expect(notice.getAttribute("data-code")).toBe("evaluation.replay_coa_no_identity");
    expect(notice.textContent).toContain("cannot be started as you");
    expect(notice.textContent).toContain("built-in administrator");
    expect(notice.className).toContain("error");
  });

  it("shows the server's sentence for a refusal the console has no text for", async () => {
    mock({ ...base, sendable: false, refusal: { code: "evaluation.replay_something_new", message: "the server says why" } });
    render(<ReplayIdentityNotice agentId="agt1" />);
    expect((await screen.findByTestId("v2-replay-identity")).textContent).toContain("the server says why");
  });

  it("renders nothing without an agent or when the question cannot be asked", async () => {
    const spy = mock(new Error("offline"));
    const { container, rerender } = render(<ReplayIdentityNotice agentId={null} />);
    expect(spy).not.toHaveBeenCalled();
    rerender(<ReplayIdentityNotice agentId="agt1" />);
    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(container.textContent).toBe("");
  });

  it("counts whole minutes and never below zero", () => {
    const now = Date.parse("2026-12-02T10:00:00Z");
    expect(minutesLeft("2026-12-02T11:30:59Z", now)).toBe(90);
    expect(minutesLeft("2026-12-02T09:00:00Z", now)).toBe(0);
    expect(minutesLeft(null, now)).toBeNull();
    expect(minutesLeft("not a time", now)).toBeNull();
  });
  // whose questions the replay sends, and the explicit confirmation
  const others = {
    dataset_id: "ds1", fingerprint: "f00dfeed00000001", count: 3, author: "mallory",
    author_known: true, mine: false, needs_confirmation: true,
  };

  it("says whose questions will be sent as the caller and hands the confirmation to the call site", async () => {
    const spy = mock({ ...base, questions: others });
    const confirmed: (string | null)[] = [];
    render(<ReplayIdentityNotice agentId="agt1" dataset={{ datasetId: "ds1", split: "held_out" }} onQuestionsConfirmed={(f) => confirmed.push(f)} />);
    const line = await screen.findByTestId("v2-replay-identity-questions");
    expect(spy).toHaveBeenCalledWith("agt1", { datasetId: "ds1", split: "held_out" });
    expect(line.textContent).toContain("written by mallory, not by you");
    expect(line.textContent).toContain("sent as you");
    const box = screen.getByTestId("v2-replay-identity-confirm") as HTMLInputElement;
    expect(box.checked).toBe(false);
    expect(confirmed.at(-1)).toBeNull(); // nothing is confirmed until the caller says so
    fireEvent.click(box);
    await waitFor(() => expect(confirmed.at(-1)).toBe("f00dfeed00000001"));
    fireEvent.click(box);
    await waitFor(() => expect(confirmed.at(-1)).toBeNull());
  });

  it("asks for nothing when the questions are the caller's own, or the caller already ran them", async () => {
    mock({ ...base, questions: { ...others, mine: true, author: "eva", needs_confirmation: false } });
    render(<ReplayIdentityNotice agentId="agt1" dataset={{ datasetId: "ds1" }} />);
    await screen.findByTestId("v2-replay-identity");
    expect(screen.queryByTestId("v2-replay-identity-questions")).toBeNull();
    expect(screen.queryByTestId("v2-replay-identity-confirm")).toBeNull();
    cleanup();
    vi.restoreAllMocks();
    // somebody else's, already run by the caller on exactly this content: said, not asked again
    mock({ ...base, questions: { ...others, needs_confirmation: false } });
    render(<ReplayIdentityNotice agentId="agt1" dataset={{ datasetId: "ds1" }} />);
    expect((await screen.findByTestId("v2-replay-identity-questions")).textContent).toContain("mallory");
    expect(screen.queryByTestId("v2-replay-identity-confirm")).toBeNull();
  });

  it("does not name a writer the record does not know", async () => {
    mock({ ...base, questions: { ...others, author: null, author_known: false } });
    render(<ReplayIdentityNotice agentId="agt1" dataset={{ runId: "run1" }} />);
    const line = await screen.findByTestId("v2-replay-identity-questions");
    expect(line.textContent).toContain("somebody the record does not name");
    expect(screen.getByTestId("v2-replay-identity-confirm")).toBeTruthy();
  });

  it("a confirmation is of one content: the same dataset after an edit is not confirmed", async () => {
    let current = others;
    vi.spyOn(api, "replayIdentity").mockImplementation(() => Promise.resolve({ ...base, questions: current }));
    const confirmed: (string | null)[] = [];
    const view = render(<ReplayIdentityNotice agentId="agt1" dataset={{ datasetId: "ds1" }} onQuestionsConfirmed={(f) => confirmed.push(f)} />);
    fireEvent.click(await screen.findByTestId("v2-replay-identity-confirm"));
    await waitFor(() => expect(confirmed.at(-1)).toBe("f00dfeed00000001"));
    current = { ...others, fingerprint: "f00dfeed00000002" }; // the owner changed an item
    view.rerender(<ReplayIdentityNotice agentId="agt1" dataset={{ datasetId: "ds1", split: "tuning" }} onQuestionsConfirmed={(f) => confirmed.push(f)} />);
    await waitFor(() => expect(confirmed.at(-1)).toBeNull());
    expect((screen.getByTestId("v2-replay-identity-confirm") as HTMLInputElement).checked).toBe(false);
  });
});
