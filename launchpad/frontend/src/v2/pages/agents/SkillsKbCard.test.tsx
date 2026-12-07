// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it } from "vitest";

import { type AgentForm, emptyAgentForm, registrySkillName, sameSkill } from "../../../lib/agent-spec";
import en from "../../../locales/en/common.json";
import zhCN from "../../../locales/zh-CN/common.json";
import { V2ToastProvider } from "../../ui";
import { SkillsKbCard, type WizardCatalogs } from "./wizardKit";

/** A Registry skill's path names one VERSION of its files, and the server pins an
 *  Agent to the approved one at every publish. An Agent published before the skill was
 *  edited and approved again holds the earlier version's path; the attach list offers the
 *  current one. In the wizard that is ONE skill: one row, ticked, and one click takes it
 *  off — never a second "extra" row beside an unticked catalog row. */
beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zhCN } }, defaultNS: "common", interpolation: { escapeValue: false },
  });
});
afterEach(cleanup);

const BUCKET = "s3://launchpad-artifacts-test";
const EARLIER = `${BUCKET}/skills/_v/0123456789abcdef/notes-writer/`;
const CURRENT = `${BUCKET}/skills/_v/fedcba9876543210/notes-writer/`;
const BEFORE_VERSIONS = `${BUCKET}/skills/notes-writer/`;
const UPLOADED = `${BUCKET}/agent-skills/0123abcd/notes-writer/`;

function cat(): WizardCatalogs {
  return {
    loading: false, gatewayTargets: [], remoteMcp: [], agents: [], kbCatalog: [], memories: [], methodCaps: null,
    skills: [{ name: "notes-writer", description: "writes notes", path: CURRENT }],
  };
}

function renderCard(skills: string[]) {
  let form: AgentForm = { ...emptyAgentForm("harness"), skills };
  const set = (patch: Partial<AgentForm> | ((prev: AgentForm) => Partial<AgentForm>)) => {
    form = { ...form, ...(typeof patch === "function" ? patch(form) : patch) };
  };
  render(
    <V2ToastProvider>
      <SkillsKbCard form={form} set={set} cat={cat()} err={() => undefined} customSkills={[]} setCustomSkills={() => undefined} kbNote="" />
    </V2ToastProvider>,
  );
  const boxes = () => screen.getByTestId("v2-agent-skills").querySelectorAll<HTMLInputElement>("input[type=checkbox]");
  return { boxes, skills: () => form.skills };
}

describe("two paths of one Registry skill are one choice", () => {
  it("names the Registry skill of a path, whatever version it is", () => {
    expect(registrySkillName(CURRENT)).toBe("notes-writer");
    expect(registrySkillName(BEFORE_VERSIONS)).toBe("notes-writer");
    expect(registrySkillName(UPLOADED)).toBeNull();
    expect(registrySkillName(`${BUCKET}/skills/_v/notes-writer/`)).toBeNull();
    expect(sameSkill(EARLIER, CURRENT)).toBe(true);
    expect(sameSkill(BEFORE_VERSIONS, CURRENT)).toBe(true);
    expect(sameSkill(UPLOADED, CURRENT)).toBe(false);
    expect(sameSkill(UPLOADED, UPLOADED)).toBe(true);
    expect(sameSkill(CURRENT, `${BUCKET}/skills/_v/fedcba9876543210/other-skill/`)).toBe(false);
  });

  it.each([EARLIER, BEFORE_VERSIONS])("shows the skill an Agent holds as the catalog's row, ticked (%s)", (held) => {
    const { boxes, skills } = renderCard([held]);
    expect(boxes()).toHaveLength(1);
    expect(boxes()[0].checked).toBe(true);
    fireEvent.click(boxes()[0]);
    expect(skills()).toEqual([]);
  });

  it("keeps an uploaded bundle of the same name apart from the Registry skill", () => {
    const { boxes } = renderCard([UPLOADED]);
    expect(boxes()).toHaveLength(2);
    expect(boxes()[0].checked).toBe(false); // the Registry skill: offered, not held
    expect(boxes()[1].checked).toBe(true); // the uploaded bundle
  });
});
