// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Draw `**bold**` as bold where CommonMark does not, in a sentence written in Chinese.
 *
 * A closing `**` must not follow punctuation when a letter comes after it
 * (CommonMark's flanking rule, written for languages that put spaces between
 * words). Chinese does both all the time: `**下一步：**接着做` ends its bold label
 * with a full-width colon and goes straight on, `超过 **1 天（24 小时）**未完成`
 * with a bracket. The parser then reads that `**` as one that opens, and one of
 * two things happens:
 *
 * - nothing closes it, and all four asterisks stay in the text;
 * - a later bold phrase closes it (`**结论：**销售额**上升**。`), and the parser
 *   returns bold inside bold: the label, the plain words and the phrase all
 *   drawn bold.
 *
 * This runs after the parse and puts both right. A text node that still holds a
 * `**…**` pair is split into text and a `strong` node. A `strong` node that
 * holds another one right after punctuation, with a Chinese character on either
 * side of that place, is read the way it was written: its own text bold, the
 * inner node's plain. Bold inside bold between Latin words and brackets
 * (`**(**b**)**`) is left as the parser returned it. The third shape is the
 * same misreading without an outer pair (`**甲：**乙**丙：**丁`): the plain words
 * come back bold between two phrases that kept their asterisks.
 *
 * Code spans and blocks are not text nodes, and a pair the author escaped
 * (`\*\*…\*\*`) is recognised by the backslashes in the node's source and left
 * alone.
 */

interface Position {
  start: { offset?: number };
  end: { offset?: number };
}

interface Node {
  type: string;
  value?: string;
  children?: Node[];
  position?: Position;
}

interface File {
  value?: unknown;
}

// A pair on one line, with something other than a space or an asterisk at both ends.
const PAIR = /\*\*([^\s*](?:[^*\n]*[^\s*])?)\*\*/g;

function sourceOf(node: Node, file: File): string | undefined {
  const start = node.position?.start.offset;
  const end = node.position?.end.offset;
  if (typeof file.value !== "string" || start === undefined || end === undefined)
    return undefined;
  return file.value.slice(start, end);
}

function split(node: Node, file: File): Node[] {
  const text = node.value ?? "";
  if (!text.includes("**")) return [node];
  // Escaped in the source: the author wants the asterisks.
  if (sourceOf(node, file)?.includes("\\*")) return [node];
  const parts: Node[] = [];
  let last = 0;
  for (const match of text.matchAll(PAIR)) {
    const at = match.index ?? 0;
    if (at > last) parts.push({ type: "text", value: text.slice(last, at) });
    parts.push({
      type: "strong",
      children: [{ type: "text", value: match[1] }],
    });
    last = at + match[0].length;
  }
  if (parts.length === 0) return [node];
  if (last < text.length) parts.push({ type: "text", value: text.slice(last) });
  return parts;
}

const PUNCTUATION = /[\p{P}\p{S}]$/u;
// Han, kana and the full-width forms with the punctuation written beside them,
// and the quotation marks, dash and ellipsis Chinese shares with other scripts.
const CJK = /[\u2E80-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF\u2018\u2019\u201C\u201D\u2014\u2026]/u;

function firstText(node: Node): string {
  if (node.type === "text") return node.value ?? "";
  for (const child of node.children ?? []) {
    const text = firstText(child);
    if (text) return text;
  }
  return "";
}

/** A `strong` inside `outer` that the parser opened where the writer closed one. */
function misread(outer: Node[], at: number): boolean {
  const before = outer[at - 1];
  if (!before || before.type !== "text") return false;
  const text = before.value ?? "";
  const after = firstText(outer[at]).charAt(0);
  if (!PUNCTUATION.test(text) || !after) return false;
  return CJK.test(text.slice(-1)) || CJK.test(after);
}

/**
 * `strong(label, strong(plain), phrase)` as `strong(label) plain strong(phrase)`:
 * every part of the outer node between two inner ones stays bold, what the
 * inner ones hold does not. Only when every inner node is such a misreading
 * and bold text follows the last of them; anything else is returned as it is.
 */
function unnest(node: Node): Node[] {
  const children = node.children ?? [];
  const inner = children.flatMap((child, at) =>
    child.type === "strong" ? [at] : [],
  );
  if (inner.length === 0) return [node];
  if (!inner.every((at) => misread(children, at))) return [node];
  const tail = children[children.length - 1];
  if (tail.type === "strong") return [node];
  const parts: Node[] = [];
  let bold: Node[] = [];
  const close = () => {
    if (bold.length > 0) parts.push({ type: "strong", children: bold });
    bold = [];
  };
  for (const child of children) {
    if (child.type !== "strong") {
      bold.push(child);
      continue;
    }
    close();
    parts.push(...(child.children ?? []));
  }
  // What follows an inner node begins a bold phrase, so it cannot begin with a space.
  if (/^\s/.test(firstText(bold[0] ?? { type: "text", value: "" }))) return [node];
  close();
  return parts;
}

// An opening `**` nothing closed, with what follows it; a closing `**` nothing
// opened, with what precedes it. Each on one line and without a space next to
// the asterisks.
const OPEN_AT_END = /\*\*([^\s*](?:[^*\n]*[^\s*])?)$/;
const CLOSE_AT_START = /^([^\s*](?:[^*\n]*[^\s*])?)\*\*/;

const text = (value: string): Node => ({ type: "text", value });
const strong = (children: Node[]): Node => ({ type: "strong", children });

/**
 * `"**label" strong(plain) "phrase**"` as `strong(label) plain strong(phrase)`.
 * Two bold phrases with plain words between them, where the parser paired the
 * closing `**` of the first with the opening `**` of the second (the first
 * ends with punctuation and could not be closed where it was). Any number of
 * turns: every text between two such nodes is a bold phrase as well.
 */
function turned(children: Node[], from: number, file: File): Node[] | undefined {
  const first = children[from];
  const opened = OPEN_AT_END.exec(first.value ?? "");
  if (!opened || sourceOf(first, file)?.includes("\\*")) return undefined;
  const parts: Node[] = [];
  const lead = (first.value ?? "").slice(0, opened.index);
  if (lead) parts.push(text(lead));
  let bold = opened[1];
  for (let at = from + 1; at + 1 < children.length; at += 2) {
    const inner = children[at];
    const next = children[at + 1];
    if (inner.type !== "strong" || next.type !== "text") return undefined;
    if (!misread([text(bold), inner], 1)) return undefined;
    if (sourceOf(next, file)?.includes("\\*")) return undefined;
    parts.push(strong([text(bold)]), ...(inner.children ?? []));
    const value = next.value ?? "";
    const closed = CLOSE_AT_START.exec(value);
    if (closed) {
      parts.push(strong([text(closed[1])]));
      const rest = value.slice(closed[0].length);
      if (rest) parts.push(text(rest));
      return [...children.slice(0, from), ...parts, ...children.slice(at + 2)];
    }
    if (!value || value.includes("*") || /^\s|\s$/.test(value)) return undefined;
    bold = value;
  }
  return undefined;
}

function walk(node: Node, file: File): void {
  if (!node.children) return;
  let children = node.children.flatMap((child) => {
    if (child.type === "text") return split(child, file);
    if (child.type === "strong") return unnest(child);
    return [child];
  });
  for (let at = 0; at < children.length; at++) {
    if (children[at].type !== "text") continue;
    children = turned(children, at, file) ?? children;
  }
  node.children = children;
  for (const child of node.children) walk(child, file);
}

/** A remark plugin, after GFM: `remarkPlugins={[remarkGfm, remarkCjkStrong]}`. */
export function remarkCjkStrong() {
  return (tree: unknown, file: unknown): void => {
    walk(tree as Node, (file ?? {}) as File);
  };
}
