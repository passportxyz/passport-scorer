#!/usr/bin/env bash
# Runs passportxyz/core-infra's GCP workflows from this repository's release
# and waits for them, so a release reaches GCP as well as AWS.
#
#   core-infra.sh dispatch <workflow-file> [input=value ...]  prints the run id
#   core-infra.sh wait <run-id>                               fails unless the run succeeded
#   core-infra.sh image <run-id>                              prints a gcp-build-image run's digest
#
# GH_TOKEN must be allowed Actions read and write on core-infra. The run id
# comes from the dispatch response; guessing it from the run list could pick
# up somebody else's run of the same workflow.
set -euo pipefail

repo=${CORE_INFRA_REPO:-passportxyz/core-infra}
ref=${CORE_INFRA_REF:-main}
poll_seconds=${CORE_INFRA_POLL_SECONDS:-20}
timeout_seconds=${CORE_INFRA_TIMEOUT_SECONDS:-5400}

if [ -z "${GH_TOKEN:-}" ]; then
  echo "::error::CORE_INFRA_DISPATCH_TOKEN is not set; GCP deploys need it (see .github/workflows/gcp_deploy_generic.yml)" >&2
  exit 1
fi

dispatch() {
  local workflow=$1
  shift
  local args=(-X POST "repos/$repo/actions/workflows/$workflow/dispatches" -f "ref=$ref" -F return_run_details=true)
  local pair
  for pair in "$@"; do
    args+=(-f "inputs[${pair%%=*}]=${pair#*=}")
  done
  local response id
  response=$(gh api "${args[@]}")
  id=$(jq -r '.workflow_run_id // empty' <<<"$response")
  if [ -z "$id" ]; then
    echo "::error::dispatching $workflow returned no run id: $response" >&2
    exit 1
  fi
  echo "$workflow $* -> $(jq -r '.html_url // .run_url // empty' <<<"$response")" >&2
  echo "$id"
}

wait_for() {
  local id=$1 waited=0 run="" status="" conclusion="" url="run $1"
  while :; do
    # A failed poll is retried until the timeout: one API blip must not fail a release.
    if run=$(gh api "repos/$repo/actions/runs/$id" --jq '[.status, (.conclusion // "-"), .html_url] | @tsv'); then
      read -r status conclusion url <<<"$run"
    else
      status=unknown
    fi
    if [ "$status" = completed ]; then
      if [ "$conclusion" = success ]; then
        echo "core-infra run $id succeeded: $url" >&2
        return 0
      fi
      # cancelled counts as failed: a newer run in the same concurrency group
      # replaced this one, so this release's change was not applied.
      echo "::error::core-infra run $id ended $conclusion: $url" >&2
      return 1
    fi
    if [ "$waited" -ge "$timeout_seconds" ]; then
      echo "::error::core-infra run $id still $status after ${timeout_seconds}s: $url" >&2
      return 1
    fi
    sleep "$poll_seconds"
    waited=$((waited + poll_seconds))
  done
}

image() {
  local id=$1 dir digest
  dir=$(mktemp -d)
  gh run download "$id" --repo "$repo" --name gcp-image --dir "$dir" >&2
  digest=$(tr -d '[:space:]' <"$dir/image")
  rm -rf "$dir"
  case "$digest" in
    *@sha256:*) echo "$digest" ;;
    *)
      echo "::error::run $id gave no image digest (got '$digest')" >&2
      exit 1
      ;;
  esac
}

command=${1:-}
shift || true
if [ "$command" != dispatch ] && [ -z "${1:-}" ]; then
  echo "::error::$command needs a run id" >&2
  exit 2
fi
case "$command" in
  dispatch) dispatch "$@" ;;
  wait) wait_for "$@" ;;
  image) image "$@" ;;
  *)
    echo "usage: $0 dispatch|wait|image ..." >&2
    exit 2
    ;;
esac
