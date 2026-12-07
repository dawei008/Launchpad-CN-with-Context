#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# Lint the synthesized templates of one region with cfn-lint, against that
# region's resource specification.
#
# cfn-lint knows which resource types and properties a region offers, so it
# reports a resource a China template must not contain (a service Ningxia does
# not have) that a synth alone accepts.
#
# Usage:
#   scripts/cn-cfn-lint.sh [-d <cdk.out>] <region> [<context-key>=<value> ...]
#
#   scripts/cn-cfn-lint.sh cn-northwest-1 resource_prefix=<prefix> env=<env>   # synthesize, then lint
#   scripts/cn-cfn-lint.sh -d /tmp/cn-out cn-northwest-1  # lint an existing synth
#
# Without -d the app is synthesized first with scripts/cn-synth.sh (no AWS
# credentials, the region's true default switches plus the context given, which
# must name the deployment: resource_prefix=<prefix> env=<env>).
#
# cfn-lint is run with `uvx`, pinned below; it is not a dependency of the repo.
# Exit status: 0 no error (warnings are listed); 1 at least one error, or the
# synth failed; 2 usage error.
set -euo pipefail

CFN_LINT_VERSION="1.61.0"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  sed -n '12,21p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

OUTDIR=""
while getopts ":d:h" opt; do
  case "$opt" in
    d) OUTDIR="$OPTARG" ;;
    *) usage ;;
  esac
done
shift $((OPTIND - 1))
[ $# -ge 1 ] || usage
REGION="$1"
shift

if [ -z "$OUTDIR" ]; then
  OUTDIR="$(mktemp -d "${TMPDIR:-/tmp}/coa-cfn-lint-${REGION}-XXXXXX")"
  "${REPO_ROOT}/scripts/cn-synth.sh" -o "$OUTDIR" "$REGION" "$@" || exit 1
fi
shopt -s nullglob
TEMPLATES=("$OUTDIR"/*.template.json)
if [ "${#TEMPLATES[@]}" -eq 0 ]; then
  echo "cn-cfn-lint: no *.template.json in ${OUTDIR}" >&2
  exit 2
fi

echo "cn-cfn-lint: cfn-lint ${CFN_LINT_VERSION}, region ${REGION}, ${#TEMPLATES[@]} templates in ${OUTDIR}"
# Exit status of cfn-lint is a bit mask: 2 = errors, 4 = warnings, 8 = informational.
set +e
uvx "cfn-lint==${CFN_LINT_VERSION}" --regions "$REGION" --format parseable "${TEMPLATES[@]}" >"${OUTDIR}.cfn-lint.txt" 2>&1
RC=$?
set -e
ERRORS="$({ grep -cE ':E[0-9]{4}:' "${OUTDIR}.cfn-lint.txt" || true; })"
WARNINGS="$({ grep -cE ':W[0-9]{4}:' "${OUTDIR}.cfn-lint.txt" || true; })"
INFOS="$({ grep -cE ':I[0-9]{4}:' "${OUTDIR}.cfn-lint.txt" || true; })"
# A non-zero exit without a single finding line is not a lint result: uvx is
# missing (127), could not start cfn-lint, or cfn-lint failed on its own. So is
# an exit that reports errors (bit 2) when none is listed.
if { [ "$RC" -ne 0 ] && [ "$ERRORS" -eq 0 ] && [ "$WARNINGS" -eq 0 ] && [ "$INFOS" -eq 0 ]; } \
  || { [ $((RC & 2)) -ne 0 ] && [ "$RC" -lt 16 ] && [ "$ERRORS" -eq 0 ]; } \
  || [ "$RC" -ge 16 ]; then
  echo "cn-cfn-lint: cfn-lint did not run (exit ${RC}); output: ${OUTDIR}.cfn-lint.txt" >&2
  head -n 5 "${OUTDIR}.cfn-lint.txt" >&2
  exit 1
fi
if [ "$WARNINGS" -gt 0 ]; then
  echo "cn-cfn-lint: ${WARNINGS} warning(s), by rule:"
  grep -oE ':W[0-9]{4}:' "${OUTDIR}.cfn-lint.txt" | sort | uniq -c | sed 's/^/  /'
fi
if [ "$ERRORS" -gt 0 ]; then
  echo "cn-cfn-lint: ${ERRORS} error(s):" >&2
  grep -E ':E[0-9]{4}:' "${OUTDIR}.cfn-lint.txt" | sed "s|${OUTDIR}/||" | cut -c1-400 >&2
  echo "cn-cfn-lint: FAIL — full output: ${OUTDIR}.cfn-lint.txt" >&2
  exit 1
fi
echo "cn-cfn-lint: OK — 0 errors, ${WARNINGS} warning(s) in ${#TEMPLATES[@]} templates for ${REGION}; full output: ${OUTDIR}.cfn-lint.txt"
