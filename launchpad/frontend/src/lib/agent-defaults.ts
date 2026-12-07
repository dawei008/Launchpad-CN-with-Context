/** Ordinary agent defaults; system presets supply their own explicit budgets. Mirrors backend
 *  `schemas/agent.py` DEFAULT_TIMEOUT_SECONDS (3600: the self-built Harness
 *  counts this budget over the whole session, see the comment there). */
export const DEFAULT_TIMEOUT_SECONDS = 3600;

/** The DeepSeek Harness template bounds each TURN with this budget, so its card keeps the
 *  per-turn value instead of the session-sized default. */
export const DEEPSEEK_TEMPLATE_TIMEOUT_SECONDS = 600;

/** A new self-built Harness starts with both native tools ticked (shell + file operations). */
export const DEFAULT_HARNESS_NATIVE_TOOLS = ["shell", "file_operations"] as const;
