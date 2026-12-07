#!/bin/sh
# via-heavy-run.sh [--now] <command...>
#
# For the scripts and make targets of this repository that start pytest themselves. On a machine
# several worktrees share, a queue script (its path is in HEAVY_RUN) runs a command under a memory
# cap, so that one test that leaks cannot take the whole machine with it:
#
#   $HEAVY_RUN <command>         waits for a free slot       -> a whole suite
#   $HEAVY_RUN --now <command>   no queue, the same cap      -> one file, one small directory
#
# This script puts the command through it when HEAVY_RUN is set, and runs the command directly
# when
#   - HEAVY_RUN is unset or empty (CI, a machine of one's own), or
#   - the command is already under a memory cap: whoever started this script through the queue
#     holds a slot, and waiting for a second one while holding the first can end in every slot
#     being held by somebody who waits. It says so in one line on stderr, with the cap it found.
#
# The exit status is the command's.
set -u

now=
if [ "${1:-}" = "--now" ]; then
  now=--now
  shift
fi
if [ "$#" -eq 0 ]; then
  echo "usage: via-heavy-run.sh [--now] <command...>" >&2
  exit 2
fi

# Whether this process's own cgroup (v2) has a memory limit; leaves the limit in $limit and the
# cgroup in $group. The two locations are variables only so that a test can point them at files
# of its own.
capped() {
  group=$(sed -n 's/^0:://p' "${LPCOA_CGROUP_FILE:-/proc/self/cgroup}" 2>/dev/null)
  limit=$(cat "${LPCOA_CGROUP_ROOT:-/sys/fs/cgroup}$group/memory.max" 2>/dev/null) || return 1
  [ -n "$limit" ] && [ "$limit" != max ]
}

if [ -z "${HEAVY_RUN:-}" ]; then
  exec "$@"
fi
if capped; then
  # Said out loud: any memory limit on this cgroup counts, not only one the queue script set.
  # A terminal that sits in a capped cgroup for another reason skips the queue script here.
  echo "via-heavy-run.sh: not through \$HEAVY_RUN: already under a memory cap of $limit bytes (cgroup $group)" >&2
  exec "$@"
fi
# shellcheck disable=SC2086  # $now is "--now" or nothing
exec "$HEAVY_RUN" $now "$@"
