// The breadcrumb trail above a data page. A page publishes where it is
// (coa/components/BreadcrumbProvider); this draws it the way the rest of the console draws
// one (pages/SystemPresets.tsx): a crumb that leads to a page is a real link to that page's
// address, and everything else is text.
//
// Cloudscape's own BreadcrumbGroup cannot do that: it renders every crumb but the last as a
// link, so a group that has no page ("Data semantics", "Ontology") would be a link to a
// placeholder address that goes nowhere.
import Box from "@cloudscape-design/components/box";
import Icon from "@cloudscape-design/components/icon";
import Link from "@cloudscape-design/components/link";
import { useNavigate } from "react-router-dom";

import type { BreadcrumbItem } from "../coa/components/BreadcrumbProvider";

function Crumb({ item, current }: { item: BreadcrumbItem; current: boolean }) {
  const navigate = useNavigate();
  const { text, href, onClick } = item;
  // the page that is open: where the reader is, not somewhere to go
  if (current) {
    return (
      <span className="coa-crumb" aria-current="page" title={text} data-testid="coa-crumb-current">
        <Box variant="span" color="text-body-secondary" fontWeight="bold">
          {text}
        </Box>
      </span>
    );
  }
  // a page: its address, so it also opens in a new tab; a plain click stays in the console
  if (href !== undefined) {
    return (
      <span className="coa-crumb" title={text}>
        <Link
          href={href}
          onFollow={(event) => {
            event.preventDefault();
            if (onClick) onClick();
            else navigate(href);
          }}
          data-testid="coa-crumb-link"
        >
          {text}
        </Link>
      </span>
    );
  }
  // something the open page does (the graph explorer's own steps): a button, no address
  if (onClick) {
    return (
      <span className="coa-crumb" title={text}>
        <Link onFollow={() => onClick()} data-testid="coa-crumb-action">
          {text}
        </Link>
      </span>
    );
  }
  // a group without a page of its own
  return (
    <span className="coa-crumb" title={text} data-testid="coa-crumb-text">
      <Box variant="span" color="text-body-secondary">
        {text}
      </Box>
    </span>
  );
}

export function CoaBreadcrumbs({ items, label }: { items: BreadcrumbItem[]; label: string }) {
  return (
    <nav className="coa-crumbs" aria-label={label} data-testid="coa-breadcrumbs">
      <ol>
        {items.map((item, index) => (
          <li key={`${index}:${item.text}`}>
            {index > 0 && (
              <span className="coa-crumb-sep" aria-hidden="true">
                <Icon name="angle-right" size="small" variant="subtle" />
              </span>
            )}
            <Crumb item={item} current={index === items.length - 1} />
          </li>
        ))}
      </ol>
    </nav>
  );
}
