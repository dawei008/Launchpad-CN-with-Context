# The data pages

`src/coa/` holds the console's data pages: data domains, sources, ontology, metrics, the
playground, query history, identity, system health, profile and MCP. The sources come from
the Context Ontology Accelerator's web app. They have no shell of their own. The console
mounts them, signs them in and styles them.
[`../coa-shell/README.md`](../coa-shell/README.md) describes how.

The pages use the [Cloudscape Design System](https://cloudscape.design/). They call COA
through the Smithy-generated `@coa/control-plane-client` and a generic `ApiClient` for the
endpoints the Smithy model does not cover.

## Layout

| Directory | Contents |
| --- | --- |
| `pages/` | One component per route. |
| `components/` | Shared components and the providers the pages read. |
| `api-hooks/` | React Query hooks, one per API operation. |
| `services/` | Clients of the services behind the pages. |
| `auth/` | The user context the pages read. |
| `i18n/` | The message catalogue, the locale provider and the glossary. |
| `utils/` | Helpers, error types and the permission table. |
| `app-types/` | Shared TypeScript interfaces. |
| `__tests__/unit/` | Vitest unit tests, in the same sub-directories as the sources. |

## Commands

Run them in `launchpad/frontend`:

```bash
npm run test:coa     # the data pages' unit tests (vitest.coa.config.ts)
npm run lint
npm run build
```

`npm test` runs the console's own unit tests and then `test:coa`.

## UI copy

The pages show the console's language: Simplified Chinese unless the reader chose English
with the switch in the top bar. Both Cloudscape component strings and application copy are
localized. Application components read typed messages from `i18n/appMessages.ts` through
the `useAppI18n` hook.

To add copy, call `t()` with the English text as the key and add its Chinese translation
to `i18n/messages.zh-CN.ts`. The build fails without the translation. Use the terms in
`i18n/GLOSSARY.zh-CN.md`; `i18n/glossary.test.ts` checks the ones that are easy to get
wrong.

Unit tests assert on the English copy: `vitest-setup.ts` stores the English preference
before each test. A test of the Chinese pages stores `zh-CN` itself.

## API hooks

All data-fetching hooks live in `api-hooks/` and follow one pattern:

- **Query hooks** (`useGet*`, `useList*`) wrap `useQuery` or `useInfiniteQuery`. They are
  keyed by resource ID and disabled when the ID is empty.
- **Mutation hooks** (`useCreate*`, `useUpdate*`, `useDelete*`) wrap `useMutation` and
  invalidate the related query caches on success.

| Client | Used by | Hook pattern |
| --- | --- | --- |
| `useControlPlaneClient()` | Data domain, role and grant operations | Smithy client methods |
| `useApiClient()` | Sources, metrics, ontology | Generic `get/post/put/del` with a written-out path |

`api-hooks/index.ts` re-exports the hooks for imports through the `@api-hooks` alias.
