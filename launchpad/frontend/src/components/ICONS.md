# The console's icons

One vocabulary for both halves of the console. A page writes the **meaning**; one table
decides the drawing.

```tsx
import { Icon } from "../../components/Icon";

<Button><Icon name="add" size={14} /> {t("new")}</Button>          // decoration: the text names the button
<Button title={t("delete")}><Icon name="delete" size={13} label={t("delete")} /></Button>  // the icon is the name
```

## The rule

- A meaning Cloudscape's icon set has is drawn with **Cloudscape's glyph**, the one the data
  semantics centre's components draw for it (`iconName="refresh"`, `<StatusIndicator>`).
- A concept of this product that Cloudscape has no glyph for keeps its **lucide** line drawing.
- One meaning, one drawing, in the whole console. The sidebar has no icons. No AWS logo,
  service icon or brand colour.
- The data pages keep Cloudscape's own interface (`iconName=`, `<Icon name>` from
  `@cloudscape-design/components`): the same glyphs, drawn by the component.

`icon-registry.ts` is the table. `Icon.tsx` draws either source as a bare `<svg>` of
`size` × `size` CSS pixels, without fill, in `currentColor` (the colour comes from the
design variables through the surrounding rule), and with the same line width at the same
size: Cloudscape's own steps — 1.5 px at 12, 2 px at 16 and 20, 3 px at 32, 4 px at 48 —
joined for the sizes in between (`strokePx`). lucide's default line (2 units of a 24-unit
box, 1.2 px at 14) is not used.

An icon is decoration (`aria-hidden`) unless it gets `label`; a button or link that shows
nothing but an icon needs `aria-label`, or `label` on its icon
(`icon-only-controls.test.ts` reads every page for it).

## Adding one

1. Is the meaning in Cloudscape's set (`node_modules/@cloudscape-design/components/icon/generated/icons.d.ts`)?
   Add `meaning: "glyph-name"` to `CLOUDSCAPE_ICONS`.
2. Otherwise add `meaning: LucideDrawing` to `LUCIDE_ICONS`, named after the concept, and use
   that one drawing wherever the concept appears.

`eslint` refuses an import from `lucide-react` anywhere but `icon-registry.ts`, and refuses
there the lucide drawings whose meaning Cloudscape draws (`scripts/icon-policy.mjs` lists
them with the meaning to use; every alias lucide exports is covered).

## The table

"Instead of" is what a page does not draw itself: the lucide names for the meaning, and
hand-drawn SVG (the state marks, the data pages' get-started trigger).

### Drawn with Cloudscape's glyph (43 meanings in use)

| Meaning | Instead of | Drawn as |
|---|---|---|
| `add` | `Plus` | Cloudscape `add-plus` |
| `delete` | `Trash2` | Cloudscape `remove` |
| `copy` | `Copy` | Cloudscape `copy` |
| `refresh` | `RefreshCw`, `RotateCw` | Cloudscape `refresh` |
| `retry` | `RotateCcw` | Cloudscape `refresh` |
| `search` | `Search` | Cloudscape `search` |
| `download` | `Download` | Cloudscape `download` |
| `upload` | `Upload` | Cloudscape `upload` |
| `send` | `SendHorizontal` | Cloudscape `send` |
| `play` | `Play`, `PlayCircle` | Cloudscape `play` |
| `stop` | `Square` | Cloudscape `stop-circle` |
| `close` | `X` | Cloudscape `close` |
| `check` | `Check` | Cloudscape `check` |
| `external` | `ExternalLink` | Cloudscape `external` |
| `angle-down` | `ChevronDown` | Cloudscape `angle-down` |
| `angle-left` | `ChevronLeft` | Cloudscape `angle-left` |
| `angle-right` | `ChevronRight` | Cloudscape `angle-right` |
| `arrow-down` | `ArrowDown` | Cloudscape `arrow-down` |
| `arrow-right` | `ArrowRight` | Cloudscape `arrow-right` |
| `sort-none` | `ArrowUpDown` | Cloudscape `caret-down` |
| `sort-asc` | `ArrowUp` | Cloudscape `caret-up-filled` |
| `sort-desc` | `ArrowDown` | Cloudscape `caret-down-filled` |
| `success` | `CheckCircle2`, hand-drawn state mark (done) | Cloudscape `status-positive` |
| `error` | `CircleAlert`, `AlertCircle`, hand-drawn state mark (failed) | Cloudscape `status-negative` |
| `warning` | `TriangleAlert`, hand-drawn state mark (waiting) | Cloudscape `status-warning` |
| `info` | `Info` | Cloudscape `status-info` |
| `in-progress` | hand-drawn state mark (under way) | Cloudscape `status-in-progress` |
| `pending` | `Hourglass` | Cloudscape `status-pending` |
| `stopped` | hand-drawn state mark (idle) | Cloudscape `status-stopped` |
| `user` | `User` | Cloudscape `user-profile` |
| `notification` | `Bell` | Cloudscape `notification` |
| `announcement` | `Megaphone` | Cloudscape `announcement` |
| `help` | `CircleHelp` | Cloudscape `support` |
| `menu` | `Menu` | Cloudscape `menu` |
| `sidebar` | `PanelLeft` | Cloudscape `side-bar` |
| `sign-out` | `LogOut` | Cloudscape `sign-out` |
| `key` | `KeyRound` | Cloudscape `key` |
| `no-access` | `ShieldAlert` | Cloudscape `security` |
| `file` | `FileText` | Cloudscape `file` |
| `terminal` | `SquareTerminal` | Cloudscape `command-prompt` |
| `generate` | `Sparkles` | Cloudscape `gen-ai` |
| `star` | `Star` | Cloudscape `star` |
| `star-filled` | `Star` with `fill` | Cloudscape `star-filled` |

`refresh` and `retry` share a glyph (Cloudscape has one "again"); `play` replaces both the
bare and the circled triangle; the three `sort-*` are what Cloudscape's table header shows.
A tag with a state mark (`<Tag dot>`) draws `success` / `error` / `warning` / `in-progress` /
`stopped` by its tone. The data pages' get-started trigger uses `iconName="map"`.

Also in the table, not used by a page yet: `minus` (`subtract-minus`), `edit` (`edit`), `undo` (`undo`), `filter` (`filter`), `settings` (`settings`), `more` (`ellipsis`), `angle-up` (`angle-up`), `arrow-up` (`arrow-up`), `arrow-left` (`arrow-left`), `users` (`group`), `lock` (`lock-private`), `unlock` (`unlocked`), `folder` (`folder`), `calendar` (`calendar`), `history` (`history`).

### Kept as lucide drawings (19 meanings)

| Meaning | Instead of | Drawn as |
|---|---|---|
| `loading` | `Loader2`, `LoaderCircle` | lucide `LoaderCircle` |
| `chat` | `MessagesSquare`, `MessageSquare` | lucide `MessagesSquare` |
| `tool` | `Wrench` | lucide `Wrench` |
| `memory` | `Database` | lucide `Database` |
| `dataset` | `DatabaseZap` | lucide `DatabaseZap` |
| `gateway` | `Network` | lucide `Network` |
| `compare` | `GitCompareArrows` | lucide `GitCompareArrows` |
| `swap` | `ArrowLeftRight` | lucide `ArrowLeftRight` |
| `deploy` | `Rocket` | lucide `Rocket` |
| `observe` | `Activity` | lucide `Activity` |
| `screen` | `Monitor` | lucide `Monitor` |
| `permission` | `ShieldCheck` | lucide `ShieldCheck` |
| `policy-deny` | `ShieldX` | lucide `ShieldX` |
| `attach` | `Paperclip` | lucide `Paperclip` |
| `empty` | `Inbox` | lucide `Inbox` |
| `sign-in` | `LogIn` | lucide `LogIn` |
| `user-add` | `UserPlus` | lucide `UserPlus` |
| `user-on` | `UserCheck` | lucide `UserCheck` |
| `user-off` | `UserX` | lucide `UserX` |

`loading` is in this half because Cloudscape's loading mark is a component (`Spinner`), not a
glyph of the set; the arc is the same shape. The others are the product's own concepts, or
general meanings Cloudscape's set lacks (attach, empty, sign in, the three account actions).

## Not icons

Charts and graphs (`TrendChart`, the sparkline, the observability and online-evaluation
plots) and the product mark (`v2/Logo.tsx`) are drawings of their own and do not go through
`Icon`.
