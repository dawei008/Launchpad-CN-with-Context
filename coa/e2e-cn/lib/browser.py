from __future__ import annotations

from contextlib import contextmanager

from playwright.sync_api import expect, sync_playwright

from . import tls

PAGE_SECONDS = 30  # how long a page or an element may take to appear (E2E_T_PAGE)

# The console is Simplified Chinese unless the reader chose English, and it does not look at
# the browser's language (launchpad/frontend/src/lib/language.ts: localStorage key
# "console.language"; the data pages follow the console's choice). Every label these scripts
# look for is the English one, so each context stores that choice before the first page loads.
CONSOLE_LOCALE_KEY, CONSOLE_LOCALE = "console.language", "en"
CONSOLE_LOCALE_SCRIPT = (
    f"try {{ window.localStorage.setItem('{CONSOLE_LOCALE_KEY}', '{CONSOLE_LOCALE}'); }} catch (e) {{}}"
)


def origins(cfg) -> list[str]:
    """The addresses the browser visits: the console (the pages) and the entry (the realm's forms)."""
    return list(dict.fromkeys([cfg.browser_url, cfg.base_url]))


@contextmanager
def open_browser(cfg, record_dir=None):
    """Yields (browser, new_context, tls_facts). new_context() gives a fresh,
    signed-out context with this run's certificate handling."""
    args, facts = [], {"mode": cfg.tls}
    if cfg.tls == "ca":
        # Each address's certificate is verified against the CA here; Chromium then accepts
        # exactly those public keys and no other.
        checked = {url: tls.verify_with_ca(url, cfg.ca_file) for url in origins(cfg) if url.startswith("https://")}
        facts.update(checked.get(cfg.base_url) or {})
        facts["addresses"] = {url: fact["sha256_fingerprint"] for url, fact in checked.items()}
        pins = ",".join(dict.fromkeys(fact["spki_sha256_b64"] for fact in checked.values()))
        args.append(f"--ignore-certificate-errors-spki-list={pins}")
    # A page of the console is loaded the first time it is opened, over the internet: an
    # expectation without its own time limit waits as long as an action does, not Playwright's
    # five seconds, which a page that is still loading outlasts.
    expect.set_options(timeout=getattr(cfg, "t_page", PAGE_SECONDS) * 1000)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not cfg.headed, args=args)

        def new_context(**kw):
            ctx = browser.new_context(
                base_url=cfg.browser_url,
                ignore_https_errors=(cfg.tls == "ignore"),
                viewport={"width": 1440, "height": 1000},
                locale="en-US",
                **kw,
            )
            ctx.add_init_script(CONSOLE_LOCALE_SCRIPT)
            ctx.set_default_timeout(getattr(cfg, "t_page", PAGE_SECONDS) * 1000)
            ctx.set_default_navigation_timeout(60_000)
            return ctx

        try:
            yield browser, new_context, facts
        finally:
            browser.close()
