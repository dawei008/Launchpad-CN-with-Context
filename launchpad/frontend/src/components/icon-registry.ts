// The console's icon vocabulary: a page names a meaning, this table says which drawing it
// gets. Two sources, one rule (src/components/ICONS.md):
//
// - a meaning Cloudscape's icon set has (refresh, close, search, add, delete, status marks,
//   user, help, …) is drawn with Cloudscape's glyph, the one the data semantics centre's
//   components draw for the same meaning (`iconName=`);
// - a concept of this product that Cloudscape has no glyph for (chat, tool, memory, gateway,
//   compare, …) keeps its lucide line drawing.
//
// One meaning has one drawing in the whole console. This file is the only place that may
// import from `lucide-react` (eslint.config.js), and it may not import a lucide icon whose
// meaning Cloudscape draws (scripts/icon-policy.mjs).
import cloudscapeGlyphs from "@cloudscape-glyphs";
import {
  Activity,
  ArrowLeftRight,
  Database,
  DatabaseZap,
  GitCompareArrows,
  Inbox,
  LoaderCircle,
  LogIn,
  MessagesSquare,
  Monitor,
  Network,
  Paperclip,
  Rocket,
  ShieldCheck,
  ShieldX,
  UserCheck,
  UserPlus,
  UserX,
  Wrench,
  type LucideIcon,
} from "lucide-react";
import type { SVGAttributes } from "react";

export type CloudscapeGlyphName = keyof typeof cloudscapeGlyphs;

/** Meaning → Cloudscape glyph. */
export const CLOUDSCAPE_ICONS = {
  // actions
  add: "add-plus",
  minus: "subtract-minus",
  delete: "remove",
  edit: "edit",
  copy: "copy",
  refresh: "refresh",
  retry: "refresh",
  undo: "undo",
  search: "search",
  filter: "filter",
  settings: "settings",
  download: "download",
  upload: "upload",
  send: "send",
  play: "play",
  stop: "stop-circle",
  close: "close",
  check: "check",
  external: "external",
  more: "ellipsis",
  // directions: expand and collapse, paging, "goes to"
  "angle-down": "angle-down",
  "angle-up": "angle-up",
  "angle-left": "angle-left",
  "angle-right": "angle-right",
  "arrow-down": "arrow-down",
  "arrow-up": "arrow-up",
  "arrow-left": "arrow-left",
  "arrow-right": "arrow-right",
  // a sortable column, the way Cloudscape's table header marks it
  "sort-none": "caret-down",
  "sort-asc": "caret-up-filled",
  "sort-desc": "caret-down-filled",
  // states
  success: "status-positive",
  error: "status-negative",
  warning: "status-warning",
  info: "status-info",
  "in-progress": "status-in-progress",
  pending: "status-pending",
  stopped: "status-stopped",
  // things
  user: "user-profile",
  users: "group",
  notification: "notification",
  announcement: "announcement",
  help: "support",
  menu: "menu",
  sidebar: "side-bar",
  "sign-out": "sign-out",
  key: "key",
  lock: "lock-private",
  unlock: "unlocked",
  "no-access": "security",
  file: "file",
  folder: "folder",
  calendar: "calendar",
  history: "history",
  terminal: "command-prompt",
  generate: "gen-ai",
  star: "star",
  "star-filled": "star-filled",
} as const satisfies Record<string, CloudscapeGlyphName>;

/** Meaning → lucide drawing, for what Cloudscape's set does not have. */
export const LUCIDE_ICONS = {
  // Cloudscape's loading mark is a component (Spinner), not a glyph; this arc is its shape
  loading: LoaderCircle,
  // the product's own concepts
  chat: MessagesSquare,
  tool: Wrench,
  memory: Database,
  dataset: DatabaseZap,
  gateway: Network,
  compare: GitCompareArrows,
  swap: ArrowLeftRight,
  deploy: Rocket,
  observe: Activity,
  screen: Monitor,
  permission: ShieldCheck,
  "policy-deny": ShieldX,
  // general meanings without a Cloudscape glyph
  attach: Paperclip,
  empty: Inbox,
  "sign-in": LogIn,
  "user-add": UserPlus,
  "user-on": UserCheck,
  "user-off": UserX,
} as const satisfies Record<string, LucideIcon>;

export type IconName = keyof typeof CLOUDSCAPE_ICONS | keyof typeof LUCIDE_ICONS;

/** What Cloudscape's stylesheet does for the classes the shapes of its glyphs carry, as
 *  attributes: the platform's pages do not load that stylesheet. */
export const GLYPH_CLASS: Record<string, SVGAttributes<SVGElement>> = {
  filled: { fill: "currentColor" },
  "no-stroke": { stroke: "none" },
  "stroke-linejoin-round": { strokeLinejoin: "round" },
  "stroke-linecap-round": { strokeLinecap: "round" },
  "stroke-linecap-square": { strokeLinecap: "square" },
};

/**
 * Width of the line in CSS pixels at a drawn size, for both sources. Cloudscape's own
 * steps (12 px → 1.5, 16 and 20 px → 2, 32 px → 3, 48 px → 4), joined so the sizes the
 * console's pages use in between (13, 14, 15, 18, 22, 28, 36, 40) fall on the same curve.
 */
export function strokePx(size: number): number {
  if (size <= 16) return size / 8;
  if (size <= 24) return 2;
  if (size <= 40) return 3;
  return 4;
}
