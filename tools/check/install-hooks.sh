#!/usr/bin/env bash
# 给当前这个工作树装提交钩子（tools/check/hooks/pre-commit：提交前跑敏感串扫描）。
#
#   tools/check/install-hooks.sh              装
#   tools/check/install-hooks.sh --uninstall  卸
#   tools/check/install-hooks.sh --status     只看现在的状态
#
# 做法：把 git 的 core.hooksPath 指到这个工作树的 tools/check/hooks，并且只写进这个工作树自己的
# 配置（git config --worktree）。不往 .git/hooks 里放任何东西：那个目录是所有工作树共用的，
# 往里放钩子等于替别的工作树做了决定。
#
# 为了让配置能只属于一个工作树，要打开 git 的 extensions.worktreeConfig（写在共用的配置里，
# 它本身不改变任何行为）。还没打开时这个脚本会打开它，并说明。
#
# 装了以后，这个工作树只用 tools/check/hooks 下的钩子，共用目录 .git/hooks 里的钩子在这个工作树里不再运行。
# core.hooksPath 已经指向别处时不改，直接报出来。
set -euo pipefail

mode="${1:-install}"
case "$mode" in
  install|--install) mode=install ;;
  --uninstall|uninstall) mode=uninstall ;;
  --status|status) mode=status ;;
  *) echo "用法: install-hooks.sh [--uninstall | --status]" >&2; exit 2 ;;
esac

top="$(git rev-parse --show-toplevel)"
hooks="$top/tools/check/hooks"
current="$(git -C "$top" config --get core.hooksPath || true)"

if [ "$mode" = status ]; then
  if [ "$current" = "$hooks" ]; then echo "install-hooks: 已装（core.hooksPath = $hooks）"
  elif [ -n "$current" ]; then echo "install-hooks: 没装；core.hooksPath 指向别处：$current"
  else echo "install-hooks: 没装"
  fi
  exit 0
fi

if [ "$mode" = uninstall ]; then
  if [ "$current" != "$hooks" ]; then
    echo "install-hooks: 这个工作树没有装这里的钩子（core.hooksPath = ${current:-未设置}），什么都没改"
    exit 0
  fi
  git -C "$top" config --worktree --unset core.hooksPath
  echo "install-hooks: 已卸掉（只动了这个工作树自己的配置）"
  exit 0
fi

[ -x "$hooks/pre-commit" ] || { echo "install-hooks: $hooks/pre-commit 不在或不能执行" >&2; exit 1; }
if [ "$current" = "$hooks" ]; then
  echo "install-hooks: 已经装好了（core.hooksPath = $hooks）"
  exit 0
fi
if [ -n "$current" ]; then
  echo "install-hooks: core.hooksPath 已经指向 $current（$(git -C "$top" config --show-origin --get core.hooksPath | cut -f1)），不改它。" >&2
  echo "  要用这里的钩子，先把那一项去掉，或者在那个目录的 pre-commit 里调用 $hooks/pre-commit。" >&2
  exit 1
fi

if [ "$(git -C "$top" config --get extensions.worktreeConfig || true)" != true ]; then
  # 打开这个扩展之前，共用配置里不能留着只该属于主工作树的两项（git-worktree 文档的要求）。
  if [ "$(git -C "$top" config --get core.bare || true)" = true ] || [ -n "$(git -C "$top" config --get core.worktree || true)" ]; then
    echo "install-hooks: 共用配置里有 core.bare=true 或 core.worktree；先按 git-worktree 文档把它们挪到主工作树的配置里，再装。" >&2
    exit 1
  fi
  git -C "$top" config extensions.worktreeConfig true
  echo "install-hooks: 打开了 extensions.worktreeConfig（共用配置；它只是允许每个工作树有自己的配置）"
fi
git -C "$top" config --worktree core.hooksPath "$hooks"
echo "install-hooks: 已装。这个工作树提交前会跑 tools/check/scan-sensitive.py --staged；别的工作树不受影响。"
echo "  卸掉：tools/check/install-hooks.sh --uninstall"
