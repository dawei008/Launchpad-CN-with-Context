// COA's own unit tests, run from the console's frontend with the settings they were
// written for (COA's vitest.config.ts: happy-dom, global test API, CSS off, Cloudscape
// inlined). `npm run test:coa`. The Launchpad suite keeps vite.config.ts and jsdom.
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";

import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

import { cloudscapeGlyphsAlias, coaAlias } from "./coa.vite";

const here = fileURLToPath(new URL(".", import.meta.url));

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      ...coaAlias,
      ...cloudscapeGlyphsAlias,
      "@test-fixtures": resolve(here, "../../coa/tests/unit/fixtures"),
    },
  },
  test: {
    globals: true,
    environment: "happy-dom",
    setupFiles: "./src/coa/vitest-setup.ts",
    css: false,
    include: ["src/coa/**/*.test.{ts,tsx}", "src/coa-shell/**/*.test.{ts,tsx}"],
    // Cloudscape and the vendored API clients ship extension-less ES modules: transform them
    server: { deps: { inline: [/@cloudscape-design\/.*/, /@coa\/.*/, /vendor\/coa-clients/] } },
  },
});
