import "@testing-library/jest-dom/vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { BreadcrumbItem } from "../coa/components/BreadcrumbProvider";
import { CoaBreadcrumbs } from "./CoaBreadcrumbs";

function Where() {
  const { pathname, hash } = useLocation();
  return <p data-testid="address">{pathname + hash}</p>;
}

function show(items: BreadcrumbItem[], at = "/namespaces/ns-sales/sources/src-orders") {
  render(
    <MemoryRouter initialEntries={[at]}>
      <CoaBreadcrumbs items={items} label="Breadcrumbs" />
      <Where />
    </MemoryRouter>,
  );
  return within(screen.getByRole("navigation", { name: "Breadcrumbs" }));
}
const address = () => screen.getByTestId("address").textContent;
const anchors = () => screen.getByTestId("coa-breadcrumbs").querySelectorAll("a");
const texts = (trail: ReturnType<typeof show>) => trail.getAllByRole("listitem").map((item: HTMLElement) => item.textContent);

describe("CoaBreadcrumbs, the trail above a data page", () => {
  it("a group without a page and the page that is open are text, never links", () => {
    // the data-domain list: the sidebar's group, the section inside it, the page itself
    const trail = show([{ text: "数据语义中心" }, { text: "管理" }, { text: "数据域" }], "/namespaces");
    expect(texts(trail)).toEqual(["数据语义中心", "管理", "数据域"]);
    expect(trail.queryAllByRole("link")).toEqual([]);
    expect(trail.queryAllByRole("button")).toEqual([]);
    expect(anchors()).toHaveLength(0);
    expect(trail.getByText("数据域").closest("[aria-current]")).toHaveAttribute("aria-current", "page");
    // nothing to click, so nothing changes the address
    fireEvent.click(trail.getByText("数据语义中心"));
    fireEvent.click(trail.getByText("管理"));
    expect(address()).toBe("/namespaces");
  });

  it("a crumb that leads to a page is a link to that page's own address, and a click goes there", () => {
    const trail = show([
      { text: "数据语义中心" },
      { text: "销售数据域", href: "/namespaces/ns-sales" },
      { text: "数据源", href: "/namespaces/ns-sales/sources" },
      { text: "订单库" },
    ]);
    const links = trail.getAllByRole("link");
    expect(links.map((link) => [link.textContent, link.getAttribute("href")])).toEqual([
      ["销售数据域", "/namespaces/ns-sales"],
      ["数据源", "/namespaces/ns-sales/sources"],
    ]);
    fireEvent.click(trail.getByRole("link", { name: "数据源" }));
    expect(address()).toBe("/namespaces/ns-sales/sources");
    fireEvent.click(trail.getByRole("link", { name: "销售数据域" }));
    expect(address()).toBe("/namespaces/ns-sales");
  });

  it("no crumb is ever a link to a placeholder", () => {
    show([
      { text: "数据语义中心" },
      { text: "销售数据域", href: "/namespaces/ns-sales", onClick: vi.fn() },
      { text: "本体" },
      { text: "浏览", onClick: vi.fn() },
      { text: "Order", onClick: vi.fn() },
    ]);
    expect(anchors().length).toBeGreaterThan(0);
    for (const anchor of anchors()) {
      const href = anchor.getAttribute("href");
      // an address of the console, or no address at all (a button)
      expect(href === null || href.startsWith("/"), `${anchor.textContent}: ${href}`).toBe(true);
    }
  });

  it("runs the click the page gave with the address, once, instead of navigating a second time", () => {
    const go = vi.fn();
    const trail = show([{ text: "数据语义中心" }, { text: "销售数据域", href: "/namespaces/ns-sales", onClick: go }, { text: "数据源" }]);
    fireEvent.click(trail.getByRole("link", { name: "销售数据域" }));
    expect(go).toHaveBeenCalledTimes(1);
    expect(address()).toBe("/namespaces/ns-sales/sources/src-orders");
  });

  it("leaves a click with a modifier key to the browser: the address opens in a new tab", () => {
    const go = vi.fn();
    const trail = show([{ text: "数据语义中心" }, { text: "销售数据域", href: "/namespaces/ns-sales", onClick: go }, { text: "数据源" }]);
    const link = trail.getByRole("link", { name: "销售数据域" });
    for (const modifier of [{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { button: 1 }]) fireEvent.click(link, modifier);
    expect(go).not.toHaveBeenCalled();
    expect(address()).toBe("/namespaces/ns-sales/sources/src-orders");
  });

  it("a step of the open page is a button: it does its thing and has no address", () => {
    const back = vi.fn();
    const trail = show([{ text: "数据语义中心" }, { text: "本体" }, { text: "浏览", onClick: back }, { text: "Order" }], "/namespaces/ns-sales/ontology/graph");
    expect(trail.queryAllByRole("link")).toEqual([]);
    const step = trail.getByRole("button", { name: "浏览" });
    expect(step).not.toHaveAttribute("href");
    fireEvent.click(step);
    expect(back).toHaveBeenCalledTimes(1);
    expect(address()).toBe("/namespaces/ns-sales/ontology/graph");
  });

  it("the last crumb is where the reader is, whatever the page gave it", () => {
    const again = vi.fn();
    const trail = show([{ text: "数据语义中心" }, { text: "图", href: "/namespaces/ns-sales/ontology/graph", onClick: again }]);
    expect(anchors()).toHaveLength(0);
    fireEvent.click(trail.getByText("图"));
    expect(again).not.toHaveBeenCalled();
  });

  it("keeps a long name whole in its title", () => {
    const name = "一个很长很长的指标名称".repeat(6);
    const trail = show([{ text: "数据语义中心" }, { text: name, href: "/namespaces/ns-sales/metrics/m" }, { text: "编辑" }]);
    expect(trail.getByRole("link", { name }).closest(".coa-crumb")).toHaveAttribute("title", name);
  });
});
