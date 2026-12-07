// @vitest-environment node
import { fileURLToPath } from "node:url";

import { ESLint } from "eslint";
import { describe, expect, it } from "vitest";

/**
 * The lint rule that keeps colours in the design variables (scripts/eslint-color-literals.mjs,
 * switched on in eslint.config.js), run the way `npm run lint` runs it: through ESLint, with
 * the console's own configuration, on source that is given a path under `src/`.
 */
const frontend = fileURLToPath(new URL("../..", import.meta.url));
const eslint = new ESLint({ cwd: frontend });

async function literals(path: string, source: string): Promise<string[]> {
  const [result] = await eslint.lintText(source, { filePath: `${frontend}/${path}` });
  return (result?.messages ?? [])
    .filter((message) => message.ruleId === "console-colors/no-color-literal")
    .map((message) => `${message.line}:${message.column} ${/literal (\S.*?):/.exec(message.message)?.[1] ?? message.message}`);
}

describe("colour literals in the console's source", () => {
  it("reports a hex colour, a colour function and a colour name in a stylesheet, where they are", async () => {
    const css = [
      ".a { color: #1664ff; } /* #abcdef in a comment is not source */",
      ".b {",
      "  background: rgba(0, 0, 0, .2);",
      "  border: 1px solid white;",
      "  --x: hsl(210 50% 40%);",
      "}",
    ].join("\n");
    expect(await literals("src/v2/pages/x/x.css", css)).toEqual([
      "1:13 #1664ff",
      "3:15 rgba(0, 0, 0, .2)",
      "4:21 white",
      "5:8 hsl(210 50% 40%)",
    ]);
  });

  it("lets a stylesheet use variables, a variable with an opacity, and words that are not colours", async () => {
    const css = [
      ".a { color: var(--lp-ink); background: color-mix(in srgb, var(--lp-viz-1) 14%, var(--lp-bg-surface)); }",
      ".b { box-shadow: 0 1px 2px rgba(var(--tint-rgb), .2); border: 1px solid transparent; fill: currentColor; }",
      ".v2-tag.red .dot { color: var(--v2-tag-red); mask: url(\"data:image/svg+xml,%3Csvg stroke='black'%3E\"); }",
      "#root .c:hover { content: \"\\201C\"; transition: color .15s; }",
    ].join("\n");
    expect(await literals("src/v2/pages/x/x.css", css)).toEqual([]);
  });

  it("reports them in a component's strings, template strings and attributes, not in its comments", async () => {
    const tsx = [
      "// upstream #277",
      "export function Probe({ rgb }: { rgb: string }) {",
      "  const style = { color: \"#fff\", border: `1px solid #e5e7eb`, background: `rgba(${rgb}, .5)`, outline: \"rgb(1,2,3)\" };",
      "  return <svg style={style}>{/* (#222) */}<circle fill=\"#5ee7ff\" stroke=\"var(--lp-viz-1)\" /><text>&#123;</text></svg>;",
      "}",
    ].join("\n");
    expect(await literals("src/v2/pages/x/Probe.tsx", tsx)).toEqual(["3:27 #fff", "3:53 #e5e7eb", "3:105 rgb(1,2,3)", "4:57 #5ee7ff"]);
  });

  it("leaves the files that declare the variables, and tests, alone", async () => {
    expect(await literals("src/theme/tokens.css", ":root { --lp-x: #123456; }")).toEqual([]);
    expect(await literals("src/theme/tokens.ts", 'export const X = "#123456";')).toEqual([]);
    expect(await literals("src/v2/x.test.ts", 'export const X = "#123456";')).toEqual([]);
  });

  it("holds an exception to the literals its entry names, and asks for the entry back when they are gone", async () => {
    const mark = '<stop stopColor="#2f7bff" /><stop stopColor="#1250e6" /><circle fill="#5ee7ff" stroke="#fff" />';
    const logo = (body: string) => `export const Logo = () => <svg>${body}</svg>;`;
    expect(await literals("src/v2/Logo.tsx", logo(mark))).toEqual([]);
    expect(await literals("src/v2/Logo.tsx", logo(`${mark}<rect fill="#ff9900" />`))).toEqual(["1:139 #ff9900"]);
    const [stale] = await eslint.lintText(logo('<circle stroke="#fff" />'), { filePath: `${frontend}/src/v2/Logo.tsx` });
    expect(stale.messages.map((message) => message.messageId)).toEqual(["stale", "stale", "stale"]);
  });
});
