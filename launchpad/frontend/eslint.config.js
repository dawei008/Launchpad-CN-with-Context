import js from "@eslint/js";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import globals from "globals";
import tseslint from "typescript-eslint";

import consoleColors from "./scripts/eslint-color-literals.mjs";
import { iconImportRules } from "./scripts/icon-policy.mjs";

export default [
  // dist = build output; vendor/coa-clients = the Smithy-generated API clients (build
  // output, not source)
  { ignores: ["dist", "vendor/**"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    // node-side evidence tooling (playwright screenshot runs), not app code
    files: ["scripts/**/*.mjs"],
    languageOptions: { ecmaVersion: 2022, globals: { ...globals.node, ...globals.browser } },
  },
  {
    files: ["**/*.{ts,tsx}"],
    languageOptions: {
      ecmaVersion: 2022,
      globals: globals.browser,
    },
    plugins: {
      "react-hooks": reactHooks,
      "react-refresh": reactRefresh,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "react-refresh/only-export-components": ["warn", { allowConstantExport: true }],
    },
  },
  // one icon vocabulary: pages name a meaning (src/components/Icon.tsx); a lucide drawing
  // whose meaning Cloudscape's set has is refused everywhere
  ...iconImportRules(),
  // A colour is a design variable (src/theme/tokens.css), never a literal: a hex colour or an
  // rgb() / hsl() with written-out channels in the console's source is an error
  // (scripts/eslint-color-literals.mjs; stylesheets reach the rule through its processor).
  // Outside the rule: the two files that DECLARE the variables, and tests and fixtures.
  {
    files: ["src/**/*.css"],
    ignores: ["src/theme/tokens.css"],
    processor: consoleColors.processors.stylesheets,
  },
  {
    files: ["src/**/*.{ts,tsx}", "src/**/*.css/*.js"],
    ignores: [
      "src/theme/tokens.ts",
      "**/*.test.{ts,tsx}",
      "**/__tests__/**",
      "src/test-fixtures/**",
      "src/test-setup.ts",
      "src/coa/vitest-setup.ts",
    ],
    plugins: { "console-colors": consoleColors },
    rules: {
      "console-colors/no-color-literal": [
        "error",
        {
          // The exceptions: a file, the literals it may hold, and why they are not variables.
          allow: [
            {
              file: "src/v2/Logo.tsx",
              literals: ["#2f7bff", "#1250e6", "#5ee7ff", "#fff"],
              reason:
                "The product mark draws in its own colours, the same as public/favicon.svg; the mark's blue stays in the mark and is not an interface colour.",
            },
          ],
        },
      ],
    },
  },
];
