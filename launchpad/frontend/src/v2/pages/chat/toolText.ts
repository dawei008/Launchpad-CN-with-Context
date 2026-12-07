/**
 * How a tool call's recorded arguments / result are shown.
 *
 * What the ledger keeps is a bounded, single-line summary the runtime streamed:
 * usually JSON, often a tool's own JSON with non-ASCII text written as `\uXXXX`, and — when
 * it was longer than the bound — cut, with the marker `… [+N chars]` at its end. A person
 * reads none of that comfortably. This turns the text into what the card shows:
 *
 *  - `line`: one line for the closed card — escapes decoded, the cut marker taken off;
 *  - `full`: what the opened card shows — JSON laid out one key per line when the text is
 *    whole JSON (a string value that is itself JSON is opened too, twice at most), else the
 *    decoded text as it is;
 *  - `cut`: how many characters the record left out, or null.
 *
 * Display only, and exact: the text is re-indented token by token, never parsed into values
 * and written out again — a number keeps every digit it was recorded with (an id past 2^53,
 * `14746.50`), and the stored text is never changed.
 */
export interface ToolText {
  line: string;
  full: string;
  cut: number | null;
}

const CUT_MARK = /… \[\+(\d+) chars\]$/;

/** `\uXXXX` → the character, for what is not ASCII: a quote or a control character
 *  written as an escape stays one (decoded, it would break the string it sits in). An
 *  escaped backslash (`\\`) is left alone, so `\\u4e2d` — a backslash followed by "u4e2d" —
 *  is not turned into a character. */
export function decodeUnicodeEscapes(text: string): string {
  return text.replace(/\\\\|\\u([0-9a-fA-F]{4})/g, (match, hex?: string) => {
    if (hex === undefined) return match;
    const code = parseInt(hex, 16);
    return code >= 0x80 ? String.fromCharCode(code) : match;
  });
}

function looksLikeJson(text: string): boolean {
  const s = text.trim();
  return (s.startsWith("{") && s.endsWith("}")) || (s.startsWith("[") && s.endsWith("]"));
}

function isJson(text: string): boolean {
  if (!looksLikeJson(text)) return false;
  try {
    JSON.parse(text);
    return true;
  } catch {
    return false;
  }
}

const pad = (level: number) => "  ".repeat(level);
const isSpace = (ch: string | undefined) => ch === " " || ch === "\n" || ch === "\t" || ch === "\r";

/** Re-indent VALID JSON text, two spaces a level, in `JSON.stringify(_, null, 2)`'s shape.
 *  Tokens are copied as written (numbers digit for digit); a string VALUE that is itself
 *  JSON — a tool that wraps its answer in a text field — is laid out in place, `nested`
 *  levels deep. */
function layOut(raw: string, nested: number, base = 0): string {
  let out = "";
  let level = base;
  let i = 0;
  while (i < raw.length) {
    const ch = raw[i];
    if (ch === '"') {
      let j = i + 1;
      while (j < raw.length && raw[j] !== '"') j += raw[j] === "\\" ? 2 : 1;
      const token = raw.slice(i, j + 1);
      i = j + 1;
      let k = i;
      while (isSpace(raw[k])) k += 1;
      if (raw[k] !== ":" && nested > 0) {
        const inner: unknown = JSON.parse(token);
        if (typeof inner === "string" && isJson(inner)) {
          out += layOut(inner.trim(), nested - 1, level);
          continue;
        }
      }
      out += decodeUnicodeEscapes(token);
    } else if (ch === "{" || ch === "[") {
      let k = i + 1;
      while (isSpace(raw[k])) k += 1;
      if (raw[k] === (ch === "{" ? "}" : "]")) {
        out += ch + raw[k];
        i = k + 1;
      } else {
        level += 1;
        out += `${ch}\n${pad(level)}`;
        i += 1;
      }
    } else if (ch === "}" || ch === "]") {
      level -= 1;
      out += `\n${pad(level)}${ch}`;
      i += 1;
    } else if (ch === ",") {
      out += `,\n${pad(level)}`;
      i += 1;
    } else if (ch === ":") {
      out += ": ";
      i += 1;
    } else {
      if (!isSpace(ch)) out += ch;
      i += 1;
    }
  }
  return out;
}

export function toolText(raw: string): ToolText {
  const mark = CUT_MARK.exec(raw);
  const cut = mark ? Number(mark[1]) : null;
  const body = mark ? raw.slice(0, mark.index) : raw;
  const line = decodeUnicodeEscapes(body);
  // a cut record is never whole JSON; anything else that is not JSON (a sentence, a Python
  // repr in braces) is shown as the text it is
  const full = cut === null && isJson(body) ? layOut(body.trim(), 2) : line;
  return { line, full, cut };
}
