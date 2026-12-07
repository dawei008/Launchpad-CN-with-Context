// Which lucide drawings the console may not use, because Cloudscape's icon set draws the
// same meaning (src/components/ICONS.md). eslint.config.js turns this into
// `no-restricted-imports`; src/components/icon-registry.test.ts checks it against the
// registry.
import * as lucide from "lucide-react";

/** lucide export → the meaning in `src/components/icon-registry.ts` that replaces it. */
export const LUCIDE_DRAWN_BY_CLOUDSCAPE = {
  Plus: "add",
  Minus: "minus",
  Trash: "delete",
  Trash2: "delete",
  Pencil: "edit",
  PencilLine: "edit",
  Pen: "edit",
  PenLine: "edit",
  SquarePen: "edit",
  Copy: "copy",
  ClipboardCopy: "copy",
  RefreshCw: "refresh",
  RefreshCcw: "refresh",
  RotateCw: "refresh",
  RotateCcw: "retry",
  Undo: "undo",
  Undo2: "undo",
  Search: "search",
  Funnel: "filter",
  ListFilter: "filter",
  Settings: "settings",
  Settings2: "settings",
  Cog: "settings",
  Download: "download",
  Upload: "upload",
  Send: "send",
  SendHorizontal: "send",
  Play: "play",
  CirclePlay: "play",
  Square: "stop",
  CircleStop: "stop",
  X: "close",
  Check: "check",
  ExternalLink: "external",
  SquareArrowOutUpRight: "external",
  Ellipsis: "more",
  EllipsisVertical: "more",
  ChevronDown: "angle-down",
  ChevronUp: "angle-up",
  ChevronLeft: "angle-left",
  ChevronRight: "angle-right",
  ArrowDown: "arrow-down",
  ArrowUp: "arrow-up",
  ArrowLeft: "arrow-left",
  ArrowRight: "arrow-right",
  ArrowUpDown: "sort-none",
  ChevronsUpDown: "sort-none",
  CircleCheck: "success",
  CircleCheckBig: "success",
  CircleAlert: "error",
  CircleX: "error",
  TriangleAlert: "warning",
  Info: "info",
  Hourglass: "pending",
  Clock: "pending",
  CircleMinus: "stopped",
  User: "user",
  UserRound: "user",
  CircleUser: "user",
  Users: "users",
  UsersRound: "users",
  Bell: "notification",
  Megaphone: "announcement",
  CircleQuestionMark: "help",
  Menu: "menu",
  PanelLeft: "sidebar",
  LogOut: "sign-out",
  Key: "key",
  KeyRound: "key",
  Lock: "lock",
  LockKeyhole: "lock",
  LockOpen: "unlock",
  ShieldAlert: "no-access",
  File: "file",
  FileText: "file",
  Folder: "folder",
  Calendar: "calendar",
  CalendarDays: "calendar",
  History: "history",
  Terminal: "terminal",
  SquareTerminal: "terminal",
  Sparkle: "generate",
  Sparkles: "generate",
  Star: "star",
};

/** meaning → every name lucide exports one of its drawings under (`X`, `XIcon`, `LucideX`,
 *  and the older names lucide keeps as aliases: `AlertCircle`, `CheckCircle2`, `Loader2`…). */
export function deniedLucideNames() {
  const meaningOf = new Map();
  for (const [name, meaning] of Object.entries(LUCIDE_DRAWN_BY_CLOUDSCAPE)) {
    if (lucide[name]) meaningOf.set(lucide[name], meaning);
  }
  const byMeaning = new Map();
  for (const [exported, drawing] of Object.entries(lucide)) {
    const meaning = meaningOf.get(drawing);
    if (!meaning) continue;
    if (!byMeaning.has(meaning)) byMeaning.set(meaning, []);
    byMeaning.get(meaning).push(exported);
  }
  return byMeaning;
}

/** The drawings themselves, for a check by identity. */
export function deniedLucideDrawings() {
  return new Set(Object.keys(LUCIDE_DRAWN_BY_CLOUDSCAPE).map((name) => lucide[name]).filter(Boolean));
}

const REGISTRY = "src/components/icon-registry.ts";

/**
 * The `no-restricted-imports` settings. Everywhere but the registry no import from
 * `lucide-react` passes, and a drawing Cloudscape has is also answered with the meaning to
 * write. The registry may import lucide, except the drawings Cloudscape has.
 */
export function iconImportRules() {
  const byMeaning = deniedLucideNames();
  const denied = [...byMeaning.entries()].map(([meaning, importNames]) => ({
    name: "lucide-react",
    importNames,
    message: `Cloudscape's icon set draws this meaning: write <Icon name="${meaning}" /> (src/components/Icon.tsx).`,
  }));
  const anywhereElse = {
    group: ["lucide-react"],
    message: `Pages name a meaning: <Icon name="…" /> (src/components/Icon.tsx). A concept the table does not have yet gets one line in ${REGISTRY}.`,
  };
  return [
    {
      files: ["src/**/*.{ts,tsx}"],
      ignores: [REGISTRY],
      rules: { "no-restricted-imports": ["error", { paths: denied, patterns: [anywhereElse] }] },
    },
    {
      files: [REGISTRY],
      rules: { "no-restricted-imports": ["error", { paths: denied }] },
    },
  ];
}
