// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// Runs the account theme's script the way the account page does, without a browser:
// the page's own globals stand in (the `environment` block, `fetch`), the script is
// imported, and the page's two requests are made through `fetch` as it is afterwards.
//
//   node drive.mjs <script> <scenario as JSON>
//
// scenario: { realm, account, texts, edits? }: what the provider answers for the account
// and for the page's texts (null: they cannot be had), and what the person changes in the
// form before saving. Prints what the page was given and what the provider was sent.
import { pathToFileURL } from "node:url";

const [script, text] = process.argv.slice(2);
const scenario = JSON.parse(text);
const ORIGIN = "https://id.example";
const BASE = `${ORIGIN}/idp`;
const ACCOUNT = `${BASE}/realms/${scenario.realm}/account`;

const provider = { asked: [], saved: null };
globalThis.window = globalThis;
globalThis.location = new URL(`${ACCOUNT}/`);
globalThis.document = {
  getElementById: (id) =>
    id === "environment"
      ? { textContent: JSON.stringify({ serverBaseUrl: BASE, realm: scenario.realm, locale: "zh-CN" }) }
      : null,
};
globalThis.fetch = async (input, init = {}) => {
  const url = new URL(input instanceof Request ? input.url : String(input));
  const method = (init.method ?? "GET").toUpperCase();
  provider.asked.push(`${method} ${url.pathname.replace("/idp/realms/" + scenario.realm, "")}`);
  if (url.pathname.replace(/\/$/, "") === new URL(ACCOUNT).pathname) {
    if (method === "GET")
      return new Response(JSON.stringify(scenario.account), {
        status: scenario.status ?? 200,
        headers: { "content-type": "application/json" },
      });
    provider.saved = JSON.parse(init.body);
    return new Response(null, { status: 204 });
  }
  if (url.pathname === `/idp/resources/${scenario.realm}/account/zh-CN`)
    return scenario.texts === null
      ? new Response("no", { status: 503 })
      : new Response(JSON.stringify(scenario.texts), { headers: { "content-type": "application/json" } });
  return new Response(JSON.stringify([{ type: "password" }]), { headers: { "content-type": "application/json" } });
};

await import(pathToFileURL(script).href);

// The page reads the account, shows the form, and sends the form back on "Save".
const read = await fetch(`${ACCOUNT}/?userProfileMetadata=true`, { headers: { accept: "application/json" } });
const shown = read.ok ? await read.json() : null;
const other = await (await fetch(`${ACCOUNT}/credentials`)).json();
if (shown && scenario.edits !== undefined) {
  const form = { ...shown, attributes: { ...shown.attributes, ...scenario.edits } };
  delete form.userProfileMetadata;
  await fetch(`${ACCOUNT}/`, { method: "POST", body: JSON.stringify(form), headers: { "content-type": "application/json" } });
}
console.log(JSON.stringify({ status: read.status, shown, other, saved: provider.saved, asked: provider.asked }));
