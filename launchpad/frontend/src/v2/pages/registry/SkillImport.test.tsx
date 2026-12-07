// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import type { RegistrySkillCapabilities } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { GitSkillImport } from "./SkillImport";

/**
 * What the git import says about the server's git. An https repository is cloned only by
 * a git new enough to be held to the address that was checked (`min_version`); an older
 * one is installed but not usable, and installing it again would not help — so that state
 * has its own words and no install button.
 */

let GIT: RegistrySkillCapabilities["git"] = undefined;

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: { ...actual.api, registrySkillCapabilities: () => Promise.resolve({ git: GIT }) },
  };
});

const INSTALL = { auto_installable: true, package_manager: "apt-get", hint: "sudo apt-get install -y git" };
const HOSTS = ["github.com", "gitlab.com"];

beforeAll(async () => {
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en } }, defaultNS: "common",
    interpolation: { escapeValue: false },
  });
});
afterEach(() => {
  cleanup();
  GIT = undefined;
});

const mount = () => render(<GitSkillImport onImported={() => undefined} />);
const banner = () => screen.getByTestId("v2-registry-git").textContent ?? "";

describe("GitSkillImport — the server's git", () => {
  it("says nothing when the git can be used", async () => {
    GIT = { available: true, usable: true, version: "2.43.0", min_version: "2.37", fallback_hosts: HOSTS, install: INSTALL };
    mount();
    await waitFor(() => expect(screen.getByTestId("v2-registry-git-url")).toBeTruthy());
    expect(banner()).not.toContain("older than");
    expect(banner()).not.toContain("not installed");
    expect(screen.queryByTestId("v2-registry-git-install")).toBeNull();
  });

  it("offers the install when there is no git", async () => {
    GIT = { available: false, usable: false, version: null, min_version: "2.37", fallback_hosts: HOSTS, install: INSTALL };
    mount();
    await waitFor(() => expect(banner()).toContain("git is not installed on the server."));
    expect(screen.getByTestId("v2-registry-git-install")).toBeTruthy();
    expect(banner()).toContain("other hosts require git to be installed");
  });

  it("names the version and offers no install when the git is too old", async () => {
    GIT = { available: true, usable: false, version: "2.34.1", min_version: "2.37", fallback_hosts: HOSTS, install: INSTALL };
    mount();
    await waitFor(() => expect(banner()).toContain("The git on the server (2.34.1) is older than 2.37"));
    expect(screen.queryByTestId("v2-registry-git-install")).toBeNull();
    expect(banner()).not.toContain("sudo apt-get install");
    // what still works meanwhile, and under which condition
    expect(banner()).toContain("github.com, gitlab.com still import as an archive when the ref is a full 40-character commit");
    expect(banner()).not.toContain("require git to be installed");
  });

  it("does not print a question mark for a version it could not read", async () => {
    GIT = { available: true, usable: false, version: null, min_version: "2.37", fallback_hosts: [], install: INSTALL };
    mount();
    await waitFor(() => expect(banner()).toContain("The git on the server (version unknown) is older than 2.37"));
  });

  it("keeps quiet for a server that does not say whether its git is usable", async () => {
    // an answer without `usable` (nothing to compare against): only `available` counts
    GIT = { available: true, version: "2.43.0", fallback_hosts: HOSTS, install: INSTALL };
    mount();
    await waitFor(() => expect(screen.getByTestId("v2-registry-git-url")).toBeTruthy());
    expect(banner()).not.toContain("older than");
  });
});

/**
 * A clone that does not finish in time. From the China regions a public Git host answers
 * slowly and anything but a small repository runs into the 60 seconds a clone gets. The
 * back end answers with a code of its own; the console says, in the reader's language,
 * what works instead — the control it names is the zip card's own title.
 */
describe("GitSkillImport — a clone that times out", () => {
  const BACKEND_SENTENCE =
    "git clone timed out after 60s: the repository's host is slow or unreachable from this server. "
    + "Download the repository on your own machine and import the skill as a zip instead";

  it("shows the console's hint to upload a zip, not the back end's sentence", async () => {
    GIT = { available: true, version: "2.43.0", min_version: "2.37", install: INSTALL, fallback_hosts: HOSTS };
    const fetchMock = vi.fn(async () => new Response(
      JSON.stringify({
        code: "registry.git_clone_timeout", message: BACKEND_SENTENCE, detail: { timeout_seconds: 60 },
      }),
      { status: 422, headers: { "content-type": "application/json" } },
    ));
    vi.stubGlobal("fetch", fetchMock);
    try {
      mount();
      const url = await screen.findByTestId("v2-registry-git-url");
      fireEvent.change(url, { target: { value: "https://github.com/anthropics/skills" } });
      fireEvent.click(screen.getByTestId("v2-registry-git-scan"));
      const hint = en.apiErrors["registry.git_clone_timeout"];
      await waitFor(() => expect(screen.getByTestId("v2-registry-git").textContent).toContain(hint));
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("v2-registry-git").textContent).not.toContain("git clone timed out");
      // the scan can be tried again: nothing is staged, the form is still there
      expect((screen.getByTestId("v2-registry-git-scan") as HTMLButtonElement).disabled).toBe(false);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("names the zip card as the console labels it, in both languages", () => {
    expect(en.apiErrors["registry.git_clone_timeout"]).toContain(en.v2.registry.zipTitle);
    expect(zh.apiErrors["registry.git_clone_timeout"]).toContain(zh.v2.registry.zipTitle);
    // the answer can also come after a few seconds (a host that
    // accepts no connection, or trickles), so the hint names no number of seconds
    expect(en.apiErrors["registry.git_clone_timeout"]).not.toMatch(/\d/);
    expect(zh.apiErrors["registry.git_clone_timeout"]).not.toMatch(/\d/);
  });

  it.each([
    ["an unreachable host", { connect_timeout_seconds: 5 }, "nothing answered at the repository's host within 5s"],
    ["a host that trickles", { slow_seconds: 8, min_bytes_per_second: 100000 }, "git clone was given up"],
  ])("says the same of %s", async (_what, detail, sentence) => {
    GIT = { available: true, version: "2.43.0", min_version: "2.37", install: INSTALL, fallback_hosts: HOSTS };
    vi.stubGlobal("fetch", vi.fn(async () => new Response(
      JSON.stringify({ code: "registry.git_clone_timeout", message: `${sentence}: …`, detail }),
      { status: 422, headers: { "content-type": "application/json" } },
    )));
    try {
      mount();
      fireEvent.change(await screen.findByTestId("v2-registry-git-url"), { target: { value: "https://github.com/anthropics/skills" } });
      fireEvent.click(screen.getByTestId("v2-registry-git-scan"));
      const hint = en.apiErrors["registry.git_clone_timeout"];
      await waitFor(() => expect(screen.getByTestId("v2-registry-git").textContent).toContain(hint));
      expect(screen.getByTestId("v2-registry-git").textContent).not.toContain(sentence);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
