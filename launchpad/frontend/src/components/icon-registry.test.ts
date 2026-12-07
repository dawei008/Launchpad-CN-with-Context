// @vitest-environment node
//
// The guard against a second icon vocabulary (eslint.config.js ← scripts/icon-policy.mjs),
// checked against the registry and run on deliberate violations through the real config.
import { ESLint } from "eslint";
import { describe, expect, it } from "vitest";

import { deniedLucideDrawings, deniedLucideNames, LUCIDE_DRAWN_BY_CLOUDSCAPE } from "../../scripts/icon-policy.mjs";
import { CLOUDSCAPE_ICONS, LUCIDE_ICONS } from "./icon-registry";

describe("the icon policy and the registry agree", () => {
  it("every lucide drawing the policy refuses is answered with a meaning Cloudscape draws", () => {
    const unknown = Object.entries(LUCIDE_DRAWN_BY_CLOUDSCAPE).filter(([, meaning]) => !(meaning in CLOUDSCAPE_ICONS));
    expect(unknown).toEqual([]);
  });

  it("the registry keeps no lucide drawing the policy refuses", () => {
    const denied = deniedLucideDrawings();
    const kept = Object.entries(LUCIDE_ICONS).filter(([, drawing]) => denied.has(drawing));
    expect(kept.map(([meaning]) => meaning)).toEqual([]);
  });

  it("a refused drawing is refused under every name lucide exports it by", () => {
    const names = deniedLucideNames();
    expect(names.get("close")).toEqual(expect.arrayContaining(["X", "XIcon", "LucideX"]));
    expect(names.get("error")).toEqual(expect.arrayContaining(["CircleAlert", "AlertCircle", "XCircle"]));
    expect(names.get("success")).toEqual(expect.arrayContaining(["CircleCheck", "CheckCircle2"]));
    expect(names.get("warning")).toEqual(expect.arrayContaining(["TriangleAlert", "AlertTriangle"]));
  });
});

describe("eslint refuses a second icon vocabulary", () => {
  const eslint = new ESLint({ cwd: process.cwd() });

  async function lint(filePath: string, code: string): Promise<string[]> {
    const [result] = await eslint.lintText(code, { filePath });
    return result.messages.filter((m) => m.ruleId === "no-restricted-imports").map((m) => m.message);
  }

  const PAGE = "src/v2/pages/Agents.tsx";
  const REGISTRY = "src/components/icon-registry.ts";

  it("a page that imports a lucide drawing Cloudscape has is told the meaning to write", async () => {
    const found = await lint(PAGE, 'import { Plus, RefreshCw as Reload } from "lucide-react";\nexport const a = [Plus, Reload];\n');
    expect(found.filter((m) => m.includes('<Icon name="add" />'))).toHaveLength(1);
    expect(found.filter((m) => m.includes('<Icon name="refresh" />'))).toHaveLength(1);
    expect(found.filter((m) => m.includes(REGISTRY))).toHaveLength(1);
    expect(found).toHaveLength(3);
  }, 30_000);

  it.each(["CircleAlert", "AlertCircle", "XCircleIcon", "LucideX"])("…under any name lucide exports it by: %s", async (name) => {
    const found = await lint(PAGE, `import { ${name} } from "lucide-react";\nexport const a = ${name};\n`);
    expect(found.filter((m) => m.includes("Cloudscape's icon set draws this meaning"))).toHaveLength(1);
  });

  it("a page may not import any lucide drawing: a new concept goes into the registry", async () => {
    for (const code of [
      'import { Bot } from "lucide-react";\nexport const a = Bot;\n',
      'import { Loader2Icon } from "lucide-react";\nexport const a = Loader2Icon;\n',
      'import type { LucideIcon } from "lucide-react";\nexport type A = LucideIcon;\n',
    ]) {
      const found = await lint(PAGE, code);
      expect(found, code).toHaveLength(1);
      expect(found[0]).toContain(REGISTRY);
    }
    expect(await lint(PAGE, 'import * as icons from "lucide-react";\nexport const a = icons;\n')).not.toEqual([]);
    expect(await lint("src/coa/pages/Home.tsx", 'import { Bot } from "lucide-react";\nexport const a = Bot;\n')).toHaveLength(1);
  });

  it("the registry may import a product concept's drawing, not one Cloudscape has", async () => {
    expect(await lint(REGISTRY, 'import { Bot } from "lucide-react";\nexport const a = Bot;\n')).toEqual([]);
    const found = await lint(REGISTRY, 'import { Bot, Trash2 } from "lucide-react";\nexport const a = [Bot, Trash2];\n');
    expect(found).toHaveLength(1);
    expect(found[0]).toContain('<Icon name="delete" />');
  });

  it("a page that names a meaning passes", async () => {
    const code = 'import { Icon } from "../../components/Icon";\nexport const a = <Icon name="add" size={14} />;\n';
    expect(await lint(PAGE, code)).toEqual([]);
  });
});
