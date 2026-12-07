/**
 * The console's design variables as values, for code that cannot read a CSS variable: the
 * data pages' component library takes its theme as plain values (`./cloudscape-theme.ts`).
 *
 * `./tokens.css` is where the variables are declared (`--lp-<name>`); `tokens.test.ts` fails
 * when a value here and the variable of the same name there differ. Change both together.
 */
export const TOKENS = {
  "bg-page": "#f9f9f9",
  "bg-surface": "#ffffff",
  "bg-subtle": "#f4f3f3",
  "bg-hover": "#f1f0ee",
  "bg-selected": "#eef1fe",
  line: "#e3e1de",
  "line-control": "#939089",
  "ink-heading": "#161512",
  ink: "#201e1b",
  "ink-2": "#3d3b36",
  "ink-3": "#6e6b64",
  "ink-4": "#a8a59f",
  action: "#262420",
  "action-hover": "#3d3b36",
  "action-ink": "#ffffff",
  link: "#375df6",
  "link-strong": "#173df0",
  "link-soft": "#dde4fd",
  ok: "#00802f",
  "ok-bg": "#effff1",
  err: "#db0000",
  "err-bg": "#fff5f5",
  warn: "#855900",
  "warn-bg": "#fffef0",
  "warn-line": "#d9b300",
  info: "#375df6",
  "info-bg": "#f1f4ff",
  idle: "#6e6b64",
  "radius-container": "2px",
  "radius-control": "4px",
  "radius-badge": "4px",
  font: '"Open Sans", "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC", "Helvetica Neue", Arial, sans-serif',
  mono: 'Monaco, Menlo, Consolas, "Liberation Mono", "Noto Sans Mono CJK SC", monospace',
} as const;
