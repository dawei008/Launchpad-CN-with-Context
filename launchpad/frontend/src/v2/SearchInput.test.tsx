// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SearchInput } from "./ui";

/**
 * A search box whose value lives in the address (`?q=`) gets it back a moment after it was
 * typed. The box shows what was typed, not only what comes back: otherwise a person who
 * clears it and types the next name at once has the old term put back in front of what
 * they type — an administrator searching Users for the next account searches for
 * `oldnamenewname` and is told there is no such account.
 */

/** A parent that applies what was typed later, as a navigation does. */
function Slow({ seen }: { seen: string[] }) {
  const [value, setValue] = useState("");
  return (
    <SearchInput
      value={value}
      placeholder="Search"
      testId="search"
      onChange={(next) => {
        seen.push(next);
        setTimeout(() => setValue(next), 50);
      }}
    />
  );
}

const box = () => screen.getByTestId("search") as HTMLInputElement;
/** What a keystroke does: the box's own text, plus the key. */
const press = (key: string) => fireEvent.change(box(), { target: { value: box().value + key } });

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("SearchInput", () => {
  it("keeps what is typed while the value it was given lags behind", () => {
    vi.useFakeTimers();
    const seen: string[] = [];
    render(<Slow seen={seen} />);
    for (const key of "data") press(key);
    expect(box().value).toBe("data");
    act(() => void vi.advanceTimersByTime(60));
    expect(box().value).toBe("data");

    // clear it and type the next name before the cleared value has come back
    fireEvent.change(box(), { target: { value: "" } });
    for (const key of "eval") press(key);
    expect(box().value).toBe("eval");
    act(() => void vi.advanceTimersByTime(60));
    expect(box().value).toBe("eval");
    expect(seen[seen.length - 1]).toBe("eval");
    expect(seen).not.toContain("dataeval");
  });

  it("still follows a value that changed outside it", () => {
    function Outside() {
      const [value, setValue] = useState("first");
      return (
        <>
          <SearchInput value={value} placeholder="Search" testId="search" onChange={setValue} />
          <button type="button" data-testid="reset" onClick={() => setValue("")} />
          <button type="button" data-testid="other" onClick={() => setValue("from-a-link")} />
        </>
      );
    }
    render(<Outside />);
    expect(box().value).toBe("first");
    fireEvent.click(screen.getByTestId("other"));
    expect(box().value).toBe("from-a-link");
    press("x");
    expect(box().value).toBe("from-a-linkx");
    fireEvent.click(screen.getByTestId("reset"));
    expect(box().value).toBe("");
  });
});
