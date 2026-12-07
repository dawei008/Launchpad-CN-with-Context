#!/usr/bin/env python3
"""Development aid: signs in as the administrator and prints the accessibility tree of
the given console paths (and saves a screenshot), to check selectors against a real build.
An argument click=<name> clicks a button, link or tab on the current page instead.

  E2E_... python3 tools/explore.py --prefix PFX --env ENV /namespaces /namespaces/create

It signs in as the administrator at E2E_BASE_URL and can click, so like run.py it names the
deployment it is meant for (no default, a frozen live environment is refused) and asks the
target which deployment it is before the browser opens.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import auth, cmd, config, oidc
from lib.browser import open_browser
from lib.evidence import Item, Masker


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cmd.add_target_arguments(ap)
    ap.add_argument("paths", nargs="+", help="console paths to open, or click=<name>")
    args = ap.parse_args()
    cmd.require_target(args)
    cfg = config.load()
    cmd.require_same_deployment(cfg, args, oidc.runtime_config)
    masker = Masker(cfg.secrets)
    it = Item(cfg, 0, "explore", masker)
    with open_browser(cfg) as (_b, new_context, _facts):
        page = new_context().new_page()
        auth.sign_in(page, cfg, cfg.admin_user, cfg.admin_password)
        for path in args.paths:
            if path.startswith("click="):  # click a button/link/tab by name on the current page
                name = path[6:]
                page.get_by_role("button", name=name).or_(page.get_by_role("link", name=name)).or_(
                    page.get_by_role("tab", name=name)
                ).first.click()
            else:
                page.goto(path)
            page.wait_for_timeout(int(os.environ.get("E2E_EXPLORE_WAIT", "5000")))
            print(f"##### {path} -> {page.url}")
            print(masker.text(page.locator(os.environ.get("E2E_EXPLORE_ROOT", "main")).first.aria_snapshot()))
            it.shot(page, "explore " + path, full_page=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
