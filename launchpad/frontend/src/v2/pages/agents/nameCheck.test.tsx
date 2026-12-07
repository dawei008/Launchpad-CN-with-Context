// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { useState } from "react";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../../locales/en/common.json";
import { NameField } from "./MethodSections";
import { NAME_CHECK_DELAY_MS, useAgentNameCheck } from "./nameCheck";
import type { SectionProps } from "./wizardKit";

/**
 * a name another agent already holds is refused by "create and deploy", at the end of the
 * wizard. The name field says so while the name
 * is typed — the server is asked once the name has its shape and has rested.
 */

const agentNameCheck = vi.fn(async (name: string) =>
  name === "taken-name"
    ? { name, available: false, reason: "exists" as const, agent_id: "a9" }
    : name === "launchpad-eval-worker"
      ? { name, available: false, reason: "reserved" as const, agent_id: null }
      : { name, available: true, reason: null, agent_id: null },
);

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return { ...actual, api: { ...actual.api, agentNameCheck: (name: string) => agentNameCheck(name) } };
});

/** The name field as the wizard wires it: the server's word about the name is shown as the
 *  field's error at once, without waiting for "next". */
function Field({ edit = false }: { edit?: boolean }) {
  const { t } = i18next;
  const [name, setName] = useState("");
  const taken = useAgentNameCheck(name, !edit);
  const props = {
    form: { name },
    set: (patch: { name?: string }) => setName(patch.name ?? name),
    err: (key: string) =>
      key === "name" && taken ? t(taken === "exists" ? "v2.agents.wizard.errNameTaken" : "v2.agents.wizard.errNameReserved") : undefined,
    nameLocked: edit,
  } as unknown as Omit<SectionProps, "cat">;
  return <NameField {...props} />;
}

const type = (value: string) =>
  fireEvent.change(screen.getByTestId("v2-agent-name"), { target: { value } });
const rest = async () => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(NAME_CHECK_DELAY_MS + 10);
  });
};

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});
beforeEach(() => {
  vi.useFakeTimers();
  agentNameCheck.mockClear();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("the wizard's name field asks whether the name is free", () => {
  it("says a taken name at the field once typing rests, and takes it back for a free one", async () => {
    render(<Field />);
    type("taken-name");
    expect(screen.queryByText(en.v2.agents.wizard.errNameTaken)).toBeNull();
    await rest();
    expect(agentNameCheck).toHaveBeenCalledWith("taken-name");
    expect(screen.getByText(en.v2.agents.wizard.errNameTaken)).toBeTruthy();

    // a letter more: the old answer is not this name's
    type("taken-name-2");
    expect(screen.queryByText(en.v2.agents.wizard.errNameTaken)).toBeNull();
    await rest();
    expect(agentNameCheck).toHaveBeenLastCalledWith("taken-name-2");
    expect(screen.queryByText(en.v2.agents.wizard.errNameTaken)).toBeNull();
  });

  it("says a preset's reserved name in its own words", async () => {
    render(<Field />);
    type("launchpad-eval-worker");
    await rest();
    expect(screen.getByText(en.v2.agents.wizard.errNameReserved)).toBeTruthy();
  });

  it("asks once per rested name, and not for a name that has no valid shape yet", async () => {
    render(<Field />);
    type("t");
    type("ta");
    type("tak");
    await rest();
    expect(agentNameCheck).toHaveBeenCalledTimes(1);
    expect(agentNameCheck).toHaveBeenCalledWith("tak");
    agentNameCheck.mockClear();
    type("Not A Name!");
    await rest();
    expect(agentNameCheck).not.toHaveBeenCalled();
  });

  it("does not ask when an existing agent is edited (its name is its own)", async () => {
    render(<Field edit />);
    await rest();
    expect(agentNameCheck).not.toHaveBeenCalled();
  });
});
