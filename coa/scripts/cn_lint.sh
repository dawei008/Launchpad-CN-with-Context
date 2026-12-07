#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# cn_lint — fail when non-test source hard-codes the commercial partition.
#
# COA runs in the commercial partition (arn:aws:, amazonaws.com) and the China
# partition (arn:aws-cn:, amazonaws.com.cn). Source must not write either form
# by hand; it derives them:
#   CDK         partitionOf(this) / dnsSuffixOf(this)   infra/lib/utils/partition.ts
#   Python      aws_partition() / aws_dns_suffix()      coa_common.partition
#   TypeScript  awsPartition() / awsDnsSuffix()         @coa/shared
#   shell       coa_partition / coa_dns_suffix          scripts/lib/partition.sh
# See docs/cn/interfaces/partition.md.
#
# What is scanned: EVERY file git tracks (and every untracked file git does not
# ignore), so a new directory is covered the day it is created. Left out, by an
# explicit list (EXCLUDE below): test code, documentation (docs/, *.md), lock
# files and licence texts.
#
# What is flagged:
#   1. `arn:aws:`            an ARN pinned to one partition (`arn:aws-cn:` and
#                            `arn:aws-us-gov:` are flagged the same way)
#   2. `amazonaws.com`       a service host or DNS suffix, in plain or regex-escaped
#                            form (`amazonaws\.com`); `amazonaws.com.cn` matches too
#
# Legitimate occurrences (the lookup tables themselves, IAM service principals,
# messages shown to people, validators that enumerate partitions, services that
# exist only in the commercial partition) are listed, each with its reason, in
# scripts/cn_lint_allowlist.txt. A single line can also be exempted where it
# stands with a trailing comment containing `cn-lint: allow` and a reason.
# Prefer the allowlist file: it keeps every exemption reviewable in one place.
#
# Usage: scripts/cn_lint.sh [--list-allowed] [--strict-allowlist]
#   --list-allowed       also print every allowed occurrence and the rule that allowed it
#   --strict-allowlist   fail when an allowlist rule matches nothing (a stale rule)
# Environment (for tests): CN_LINT_ROOT (tree to scan, a git work tree),
#   CN_LINT_ALLOWLIST (allowlist file).
# Exit status: 0 clean, 1 violations (or stale rules with --strict-allowlist), 2 usage or setup error.
set -euo pipefail

LIST_ALLOWED=false
STRICT_ALLOWLIST=false
for arg in "$@"; do
  case "$arg" in
    --list-allowed) LIST_ALLOWED=true ;;
    --strict-allowlist) STRICT_ALLOWLIST=true ;;
    -h | --help)
      sed -n '5,36p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "cn_lint: unknown argument '$arg'" >&2
      exit 2
      ;;
  esac
done

ROOT="${CN_LINT_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
ALLOWLIST="${CN_LINT_ALLOWLIST:-$ROOT/scripts/cn_lint_allowlist.txt}"
cd "$ROOT"

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "cn_lint: $ROOT is not a git work tree" >&2
  exit 2
fi
if [ ! -f "$ALLOWLIST" ]; then
  echo "cn_lint: allowlist not found: $ALLOWLIST" >&2
  exit 2
fi

# Extended regex for the two literals. The backslash-optional forms catch a host
# written inside a regular expression (`amazonaws\.com`).
PATTERN='arn:aws(-cn|-us-gov)?:|amazonaws\\?\.com'

# Not scanned. Keep this list short and explicit: anything not named here is linted.
#   - test code: it may name partitions freely
#   - documentation and prose: docs/, any *.md
#   - lock files, licence and notice texts
#   - this script and its allowlist, which hold the patterns themselves
EXCLUDE='(^|/)(tests?|__tests__|node_modules)/|\.test\.|\.spec\.|(^|/)test_[^/]*\.py$|(^|/)conftest\.py$'
EXCLUDE="$EXCLUDE"'|^docs/|\.md$|(^|/)(uv\.lock|pnpm-lock\.yaml)$|^(LICENSE|NOTICE)$'
EXCLUDE="$EXCLUDE"'|^scripts/cn_lint\.sh$|^scripts/cn_lint_allowlist\.txt$'

# ── Allowlist: `<path glob> :: <extended regex>` per rule ───────────────────
RULE_GLOBS=()
RULE_REGEXES=()
RULE_LINES=()
RULE_HITS=()
rule_number=0
while IFS= read -r rule || [ -n "$rule" ]; do
  rule_number=$((rule_number + 1))
  case "$rule" in
    '' | '#'*) continue ;;
  esac
  if [[ "$rule" != *" :: "* ]]; then
    echo "cn_lint: $ALLOWLIST:$rule_number: expected '<path glob> :: <regex>'" >&2
    exit 2
  fi
  RULE_GLOBS+=("${rule%% :: *}")
  RULE_REGEXES+=("${rule#* :: }")
  RULE_LINES+=("$rule_number")
  RULE_HITS+=(0)
done <"$ALLOWLIST"

# Prints the index of the first rule that allows `path`/`text`, or returns 1.
# A glob is a shell pattern matched against the whole repo-relative path; `*`
# also matches `/`, so `infra/lib/*` covers every file below infra/lib.
allowing_rule() {
  local path="$1" text="$2" i
  for i in "${!RULE_GLOBS[@]}"; do
    # shellcheck disable=SC2254  # the glob is meant to be a pattern
    case "$path" in
      ${RULE_GLOBS[$i]}) ;;
      *) continue ;;
    esac
    if [[ "$text" =~ ${RULE_REGEXES[$i]} ]]; then
      printf '%s\n' "$i"
      return 0
    fi
  done
  return 1
}

# Hits as `path:line:text`, one per line. File names are passed NUL-separated;
# an empty file list must not reach grep (it would read stdin).
FILES_FILE="$(mktemp)"
HITS_FILE="$(mktemp)"
trap 'rm -f "$FILES_FILE" "$HITS_FILE"' EXIT
git ls-files --cached --others --exclude-standard \
  | { grep -vE "$EXCLUDE" || true; } >"$FILES_FILE"
if [ -s "$FILES_FILE" ]; then
  tr '\n' '\0' <"$FILES_FILE" | { xargs -0 grep -nIHE "$PATTERN" -- 2>/dev/null || true; } >"$HITS_FILE"
fi

VIOLATIONS=()
ALLOWED=()
while IFS= read -r hit; do
  [ -n "$hit" ] || continue
  path="${hit%%:*}"
  rest="${hit#*:}"
  line_number="${rest%%:*}"
  text="${rest#*:}"
  if [[ "$text" == *"cn-lint: allow"* ]]; then
    ALLOWED+=("$path:$line_number: [inline] ${text}")
    continue
  fi
  if index="$(allowing_rule "$path" "$text")"; then
    RULE_HITS[index]=$((RULE_HITS[index] + 1))
    ALLOWED+=("$path:$line_number: [allowlist line ${RULE_LINES[$index]}] ${text}")
  else
    VIOLATIONS+=("$path:$line_number:${text}")
  fi
done <"$HITS_FILE"

if [ "$LIST_ALLOWED" = true ] && [ "${#ALLOWED[@]}" -gt 0 ]; then
  echo "cn_lint: allowed occurrences"
  printf '  %s\n' "${ALLOWED[@]}"
fi

STALE=0
for i in "${!RULE_GLOBS[@]}"; do
  if [ "${RULE_HITS[$i]}" -eq 0 ]; then
    STALE=$((STALE + 1))
    echo "cn_lint: warning: allowlist line ${RULE_LINES[$i]} matches nothing: ${RULE_GLOBS[$i]} :: ${RULE_REGEXES[$i]}" >&2
  fi
done

if [ "${#VIOLATIONS[@]}" -gt 0 ]; then
  echo "cn_lint: ${#VIOLATIONS[@]} hard-coded partition literal(s):" >&2
  printf '  %s\n' "${VIOLATIONS[@]}" >&2
  cat >&2 <<'EOF'

Derive the partition and DNS suffix instead of writing them:
  CDK         `arn:${partitionOf(this)}:...`, dnsSuffixOf(this)       infra/lib/utils/partition.ts
  Python      aws_partition(), aws_dns_suffix()                       coa_common.partition
  TypeScript  awsPartition(region), awsDnsSuffix(region)              @coa/shared
  shell       coa_partition "$REGION", coa_dns_suffix "$REGION"       scripts/lib/partition.sh
If the occurrence is legitimate (a message, a validator that names every partition,
a commercial-only service), add a rule with its reason to scripts/cn_lint_allowlist.txt.
See docs/cn/interfaces/partition.md.
EOF
  exit 1
fi

if [ "$STRICT_ALLOWLIST" = true ] && [ "$STALE" -gt 0 ]; then
  echo "cn_lint: $STALE stale allowlist rule(s)" >&2
  exit 1
fi

echo "cn_lint: OK (${#ALLOWED[@]} allowed occurrence(s), ${#RULE_GLOBS[@]} allowlist rule(s))"
