#!/usr/bin/env bash
# Has a job of ci.yml already done its work for these files?
#
#   .github/scripts/same-as-base.sh "<job name>" <path>...
#
# Prints the id of the run that did, or nothing (then the job does its work itself). Only for a pull request, and only when none of
# the paths differs from the commit of the base branch it is merged with, and the job succeeded for that commit in a run started by
# a push to that branch. It asks GitHub for the run and not a cache: a pull request can write to its own cache.
# Needs a checkout with fetch-depth 2, GH_TOKEN, and the permission `actions: read`.
set -euo pipefail
job="$1"
shift
[ "$GITHUB_EVENT_NAME" = pull_request ] || exit 0
git diff --quiet HEAD^1 HEAD -- .github/workflows/ci.yml .github/scripts "$@" || exit 0
base="$(git rev-parse HEAD^1)"
runs="$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/ci.yml/runs?event=push&branch=$GITHUB_BASE_REF&head_sha=$base" \
    --jq '.workflow_runs[].id')" || exit 0
for run in $runs; do
    done_there="$(JOB="$job" gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run/jobs?per_page=100" \
        --jq '.jobs[] | select(.name == env.JOB and .conclusion == "success") | .id')" || exit 0
    if [ -n "$done_there" ]; then
        echo "$run"
        exit 0
    fi
done
