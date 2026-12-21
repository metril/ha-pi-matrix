#!/usr/bin/env bash
# Release gate: the tagged commit must be on origin/main and the checks of its ci.yml run on main must be green.
# Only check runs of .github/workflows/ci.yml runs with head_branch=main are considered. This excludes the tag run
# of the release workflow itself and PR-branch runs; a successful `tests` check must be present.
# Waits (poll 60 s, up to GATE_TIMEOUT seconds, default 6 h) until none is queued/in_progress, then decides:
# success|skipped|neutral pass; anything else, or zero checks, fails closed. Needs GH_TOKEN (checks+actions: read),
# GH_REPO, GITHUB_SHA and a checkout with full history.
set -euo pipefail
git fetch --no-tags origin main
git merge-base --is-ancestor "$GITHUB_SHA" origin/main || { echo "gate: $GITHUB_SHA is not an ancestor of origin/main" >&2; exit 1; }
deadline=$((SECONDS + ${GATE_TIMEOUT:-21600}))
while :; do
  ids=$(gh api --paginate "repos/$GH_REPO/actions/runs?head_sha=$GITHUB_SHA&per_page=100" --jq '.workflow_runs[] | select(.head_branch == "main" and .path == ".github/workflows/ci.yml") | .id' | jq -s -c .)
  runs=$(gh api --paginate "repos/$GH_REPO/commits/$GITHUB_SHA/check-runs?per_page=100" --jq '.check_runs[]' |
    jq -s --argjson ids "$ids" '[.[] | select((.details_url // "") as $u | any($ids[]; . as $i | $u | contains("/actions/runs/\($i)/")))]')
  n=$(jq length <<<"$runs")
  pending=$(jq '[.[] | select(.status != "completed")] | length' <<<"$runs")
  if [ "$n" -gt 0 ] && [ "$pending" -eq 0 ] && jq -e 'any(.[]; .name == "tests")' <<<"$runs" >/dev/null; then break; fi
  [ "$SECONDS" -lt "$deadline" ] || { echo "gate: timed out ($n checks, $pending pending) on $GITHUB_SHA" >&2; exit 1; }
  echo "gate: waiting ($n checks, $pending pending)"
  sleep 60
done
jq -e 'any(.[]; .name == "tests" and .conclusion == "success")' <<<"$runs" >/dev/null || { echo "gate: no successful tests check on $GITHUB_SHA" >&2; exit 1; }
bad=$(jq -r '.[] | select(.conclusion | IN("success","skipped","neutral") | not) | "\(.name): \(.conclusion)"' <<<"$runs")
if [ -n "$bad" ]; then echo "gate: checks not green on $GITHUB_SHA:" >&2; echo "$bad" >&2; exit 1; fi
echo "gate: $n checks green, $GITHUB_SHA is on main"
