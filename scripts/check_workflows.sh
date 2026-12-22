#!/usr/bin/env bash
# Fail unless every workflow below passed on main for a commit. The release job
# runs this: the Docker workflows don't block merging, but must block a release.
#
#   scripts/check_workflows.sh COMMIT    (needs gh and GH_REPO)
set -euo pipefail

commit="$1"
failed=0
for workflow in ci.yml docker-integration.yml action-selftest.yml; do
  # The newest run on main counts, so a failed one can be run again.
  result="$(gh api \
    "repos/$GH_REPO/actions/workflows/$workflow/runs?head_sha=$commit&branch=main&per_page=1" \
    --jq '.workflow_runs[0] | if . == null then "not run" else .conclusion // .status end')"
  echo "$workflow: $result"
  [ "$result" = "success" ] || failed=1
done
if [ "$failed" = 1 ]; then
  echo "::error::Not every workflow passed on main for $commit. Run the failed ones again first."
  exit 1
fi
