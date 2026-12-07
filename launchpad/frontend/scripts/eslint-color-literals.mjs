// ESLint plugin of the console: a colour is a design variable, never a literal.
//
// Every colour of the console comes from src/theme/tokens.css (`--lp-*`, and the aliases
// built on them). The rule `console-colors/no-color-literal` reports a colour written out in
// the source instead:
//   - a hex colour (`#fff`, `#1664ff`, `#7f7f7f33`);
//   - a colour function with literal channels (`rgb(…)`, `rgba(…)`, `hsl(…)`, `hsla(…)`,
//     `hwb`, `lab`, `lch`, `oklab`, `oklch`). `rgba(var(--tint-rgb), .06)` is fine: the
//     colour is a variable and only the opacity is written out;
//   - in a stylesheet, a colour name (`white`, `slategray`, …) as the value of a property
//     that takes a colour.
// TypeScript is read through the parser (strings, template strings and JSX text; comments
// are not source), stylesheets through the processor below, which hands ESLint the
// stylesheet as one template string with its comments blanked, so that both kinds of file
// are reported by the same rule in the same `eslint .` run.
//
// Not covered: a colour NAME in TypeScript (`background: "white"`). The component library
// of the data pages takes names such as `color="blue"` as an enumeration, and the two cannot
// be told apart without types.
//
// Exceptions are the rule's `allow` option in eslint.config.js: a file, the literals it may
// hold and one sentence of reason each.

// not after a word or "&" (`page#add`, `&#123;`), not the start of a longer word (`#added`)
const HEX = /(?<![\w&])#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})(?![\w-])/gi;
// a colour function with a first argument that is written out, not a variable. Channels that
// come from an expression of a template string (`rgba(${rgb}, .5)`) are not literals either.
const FUNCTION = /\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(\s*(?!var\()[^)\s][^)]*\)?/gi;

// properties whose value is, or holds, a colour (custom properties included)
const COLOR_PROPERTY =
  /^(?:--[\w-]+|color|fill|stroke|background(?:-color|-image)?|border(?:-[a-z]+)*|outline(?:-color)?|box-shadow|text-shadow|filter|backdrop-filter|caret-color|accent-color|scrollbar-color|text-decoration(?:-color)?|column-rule(?:-color)?|stop-color|flood-color|lighting-color)$/i;
const COLOR_NAMES = new Set(
  (
    "aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet brown burlywood " +
    "cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan darkgoldenrod darkgray " +
    "darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen " +
    "darkslateblue darkslategray darkslategrey darkturquoise darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue " +
    "firebrick floralwhite forestgreen fuchsia gainsboro ghostwhite gold goldenrod gray green greenyellow grey honeydew " +
    "hotpink indianred indigo ivory khaki lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan " +
    "lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue lightslategray " +
    "lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon mediumaquamarine mediumblue " +
    "mediumorchid mediumpurple mediumseagreen mediumslateblue mediumspringgreen mediumturquoise mediumvioletred " +
    "midnightblue mintcream mistyrose moccasin navajowhite navy oldlace olive olivedrab orange orangered orchid " +
    "palegoldenrod palegreen paleturquoise palevioletred papayawhip peachpuff peru pink plum powderblue purple " +
    "rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown seagreen seashell sienna silver skyblue " +
    "slateblue slategray slategrey snow springgreen steelblue tan teal thistle tomato turquoise violet wheat white " +
    "whitesmoke yellow yellowgreen"
  ).split(" "),
);

/** `[index, literal]` of every colour literal in a piece of source text. */
export function colorLiterals(text, { stylesheet = false } = {}) {
  const found = [];
  for (const pattern of [HEX, FUNCTION]) {
    for (const match of text.matchAll(pattern)) found.push([match.index, match[0]]);
  }
  if (stylesheet) {
    // `property: value` up to the end of the declaration; what a url() holds is not a value
    for (const declaration of text.matchAll(/(^|[;{\s])((?:--)?[a-z][\w-]*)\s*:([^;{}]*)/gi)) {
      if (!COLOR_PROPERTY.test(declaration[2])) continue;
      const start = declaration.index + declaration[0].length - declaration[3].length;
      const value = declaration[3].replace(/url\([^)]*\)/gi, (url) => " ".repeat(url.length));
      for (const word of value.matchAll(/(?<![\w-])[a-z]+(?![\w(-])/gi)) {
        if (COLOR_NAMES.has(word[0].toLowerCase())) found.push([start + word.index, word[0]]);
      }
    }
  }
  return found.sort((a, b) => a[0] - b[0]);
}

const MODULE_HEAD = "export default `";

/** A stylesheet as a module ESLint can parse: one template string, comments blanked, every
 *  character at the line and column it has in the stylesheet (the first line moves right by
 *  the module's opening, which `postprocess` takes off again). */
export function stylesheetAsModule(css) {
  const body = css
    .replace(/\/\*[\s\S]*?\*\//g, (comment) => comment.replace(/[^\n]/g, " "))
    // characters that would end or escape the template string; none can be part of a colour
    .replace(/[`\\]/g, "?")
    .replace(/\$\{/g, "?{");
  return `${MODULE_HEAD}${body}\`;\n`;
}

const rule = {
  meta: {
    type: "problem",
    docs: { description: "a colour is a design variable (src/theme/tokens.css), never a literal" },
    messages: {
      literal:
        "Colour literal {{literal}}: use a design variable of src/theme/tokens.css (var(--lp-…)); an exception goes into the rule's `allow` list in eslint.config.js with its reason.",
      stale: "The `allow` list in eslint.config.js lets this file hold {{literal}}, which it no longer does: remove the entry.",
    },
    schema: [
      {
        type: "object",
        additionalProperties: false,
        properties: {
          allow: {
            type: "array",
            items: {
              type: "object",
              additionalProperties: false,
              required: ["file", "literals", "reason"],
              properties: {
                // path from the frontend directory, forward slashes
                file: { type: "string", minLength: 1 },
                literals: { type: "array", minItems: 1, items: { type: "string", minLength: 1 } },
                reason: { type: "string", minLength: 20 },
              },
            },
          },
        },
      },
    ],
  },
  create(context) {
    const file = (context.physicalFilename ?? context.filename).replaceAll("\\", "/");
    const stylesheet = file.endsWith(".css");
    const allowed = new Set(
      (context.options[0]?.allow ?? [])
        .filter((entry) => file.endsWith(`/${entry.file}`))
        .flatMap((entry) => entry.literals.map((literal) => literal.toLowerCase())),
    );
    const source = context.sourceCode;
    const met = new Set();
    /** `text` is the source from offset `start` on, character for character. */
    function check(node, text, start) {
      for (const [index, literal] of colorLiterals(text, { stylesheet })) {
        if (allowed.has(literal.toLowerCase())) {
          met.add(literal.toLowerCase());
          continue;
        }
        const at = source.getLocFromIndex(start + index);
        context.report({
          node,
          loc: { start: at, end: source.getLocFromIndex(start + index + literal.length) },
          messageId: "literal",
          data: { literal },
        });
      }
    }
    // the raw text between the quotes: it has the source's own offsets
    const inner = (node) => check(node, source.getText(node).slice(1, -1), node.range[0] + 1);
    return {
      Literal(node) {
        if (typeof node.value === "string") inner(node);
      },
      TemplateElement(node) {
        // `raw` sits after the element's opening "`" or "}"
        check(node, node.value.raw, node.range[0] + 1);
      },
      JSXText(node) {
        check(node, source.getText(node), node.range[0]);
      },
      "Program:exit"(node) {
        // an exception nothing needs any more is taken off the list, not left to cover the next one
        for (const literal of allowed) {
          if (!met.has(literal)) context.report({ node, loc: { line: 1, column: 0 }, messageId: "stale", data: { literal } });
        }
      },
    };
  },
};

const stylesheets = {
  meta: { name: "console-colors/stylesheets", version: "1" },
  preprocess: (text) => [{ text: stylesheetAsModule(text), filename: "stylesheet.js" }],
  postprocess: (messages) =>
    messages[0].map((message) =>
      message.line === 1
        ? { ...message, column: message.column - MODULE_HEAD.length, endColumn: message.endColumn && message.endColumn - MODULE_HEAD.length }
        : message,
    ),
  supportsAutofix: false,
};

export default {
  meta: { name: "console-colors", version: "1" },
  rules: { "no-color-literal": rule },
  processors: { stylesheets },
};
