import ReactMarkdown from "react-markdown";
import rehypeHighlight from "rehype-highlight";
import remarkGfm from "remark-gfm";

import { remarkCjkStrong } from "../lib/remark-cjk-strong";

/** Chat-bubble markdown: GFM + hljs code highlighting, themed via `.md` in
 * app.css. No rehype-raw — model-emitted HTML stays escaped text. Bold is drawn
 * the way a Chinese sentence writes it (`lib/remark-cjk-strong`), as in the data
 * pages' playground. */
export function Markdown({ text }: { text: string }) {
  return (
    <div className="md">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkCjkStrong]}
        rehypePlugins={[rehypeHighlight]}
        components={{
          a: ({ node, children, ...props }) => {
            void node;
            return (
              <a {...props} target="_blank" rel="noreferrer">
                {children}
              </a>
            );
          },
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
