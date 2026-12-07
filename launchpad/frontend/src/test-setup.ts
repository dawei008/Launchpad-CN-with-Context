import { afterEach } from "vitest";

import { setLanguage } from "./lib/language";
import { abandonRestartRetries } from "./lib/restartRetry";

// The console is Simplified Chinese unless English was chosen, but most unit tests assert on
// the English copy. Choose English once per test file, before the file loads ./i18n; a test
// of the Chinese console changes the language itself (or clears the choice and loads afresh).
setLanguage("en");

// a restart-window retry (lib/api.ts) never outlives the test that started it.
afterEach(() => abandonRestartRetries());
