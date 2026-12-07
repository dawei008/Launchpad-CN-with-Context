"""身份源登录页的样式与控制台的设计变量是同一组值：改一边要改另一边。

身份源的页面在 ``coa/`` 的登录主题里，控制台在 ``launchpad/frontend`` 里，两边各有一份数值、
字体文件和产品名。这里逐项对照，谁改了一边没改另一边就红。只读仓库里的文件。
"""

from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[2]
THEME = REPO / "coa" / "idp" / "keycloak" / "themes" / "platform" / "login"
CONSOLE = REPO / "launchpad" / "frontend" / "src"

# 主题里用到的变量：名字和控制台的 tokens.css 相同
SHARED = (
    "--lp-bg-page", "--lp-bg-surface", "--lp-line", "--lp-line-control", "--lp-ink-heading", "--lp-ink",
    "--lp-ink-2", "--lp-ink-3", "--lp-action", "--lp-action-hover", "--lp-link", "--lp-err", "--lp-err-bg",
)


def _variables(text: str) -> dict[str, str]:
    """样式表里第一次出现的 ``--lp-*: 值;``（亮色那一组）。"""
    found: dict[str, str] = {}
    for name, value in re.findall(r"(--lp-[a-z0-9-]+):\s*([^;]+);", text):
        found.setdefault(name, value.strip().lower())
    return found


def test_the_theme_holds_the_consoles_values():
    theme = _variables((THEME / "resources" / "css" / "platform.css").read_text(encoding="utf-8"))
    console = _variables((CONSOLE / "theme" / "tokens.css").read_text(encoding="utf-8"))
    for name in SHARED:
        assert name in theme and name in console, name
        assert theme[name] == console[name], f"{name}: 主题 {theme[name]}，控制台 {console[name]}"


def test_the_font_files_are_the_consoles():
    for name in ("open-sans-400.woff2", "open-sans-700.woff2", "LICENSE.txt"):
        ours = (THEME / "resources" / "fonts" / name).read_bytes()
        theirs = (CONSOLE / "theme" / "fonts" / name).read_bytes()
        assert ours == theirs, name


def test_the_brand_line_says_what_the_console_says():
    init = (REPO / "coa" / "idp" / "init" / "idp_init.py").read_text(encoding="utf-8")
    product = re.search(r'^PRODUCT_NAME = "([^"]+)"$', init, re.M)
    tag = re.search(r'^PRODUCT_REGION_TAG = "([^"]+)"$', init, re.M)
    assert product and tag
    console = (CONSOLE / "lib" / "product.ts").read_text(encoding="utf-8")
    assert f'export const PRODUCT_NAME = "{product.group(1)}";' in console
    locale = (CONSOLE / "locales" / "zh-CN" / "common.json").read_text(encoding="utf-8")
    assert f'"brandRegion": "{tag.group(1)}"' in locale


def test_the_entrys_own_refusal_page_uses_the_same_values():
    page = (REPO / "coa" / "entry" / "src" / "coa_entry" / "applications.py").read_text(encoding="utf-8")
    console = _variables((CONSOLE / "theme" / "tokens.css").read_text(encoding="utf-8"))
    for name in ("--lp-bg-page", "--lp-line", "--lp-ink", "--lp-ink-heading"):
        assert console[name] in page.lower(), name
