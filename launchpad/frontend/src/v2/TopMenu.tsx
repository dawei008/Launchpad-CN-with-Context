import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router-dom";

export interface TopMenuItem {
  key: string;
  label: ReactNode;
  /** an address of the console: the item is a link */
  to?: string;
  /** something to do: the item is a button */
  onSelect?: () => void;
  /** marks the page that is open */
  current?: boolean;
  testId?: string;
}

/**
 * A menu of the top bar (the user menu, Help, the centres on a narrow window): a button and
 * the list it opens. Closes on a choice, on Escape (focus goes back to the button) and on a
 * click anywhere else.
 */
export function TopMenu({ label, ariaLabel, items, header, className, testId, align = "end" }: {
  /** what the button shows */
  label: ReactNode;
  ariaLabel?: string;
  items: TopMenuItem[];
  /** a line above the items that is not a choice (who is signed in) */
  header?: ReactNode;
  className?: string;
  testId?: string;
  align?: "start" | "end";
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const listId = useId();

  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      setOpen(false);
      button.current?.focus();
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div className={className ? `v2-menu ${className}` : "v2-menu"} ref={root}>
      <button
        type="button"
        ref={button}
        className="v2-menu-button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-label={ariaLabel}
        title={ariaLabel}
        data-testid={testId}
        onClick={() => setOpen((was) => !was)}
      >
        {label}
      </button>
      {open && (
        <div id={listId} className={`v2-menu-list ${align}`} role="menu" data-testid={testId ? `${testId}-list` : undefined}>
          {header && <div className="v2-menu-header">{header}</div>}
          {items.map((item) =>
            item.to !== undefined ? (
              <Link
                key={item.key}
                to={item.to}
                role="menuitem"
                className={item.current ? "v2-menu-item on" : "v2-menu-item"}
                aria-current={item.current ? "page" : undefined}
                data-testid={item.testId}
                onClick={() => setOpen(false)}
              >
                {item.label}
              </Link>
            ) : (
              <button
                key={item.key}
                type="button"
                role="menuitem"
                className="v2-menu-item"
                data-testid={item.testId}
                onClick={() => {
                  setOpen(false);
                  item.onSelect?.();
                }}
              >
                {item.label}
              </button>
            ),
          )}
        </div>
      )}
    </div>
  );
}
