#!/usr/bin/env bash
# astromech-run.sh - run `astromech run` from a GitHub Actions step and turn
# its exit code into step outputs.
#
#   usage: astromech-run.sh <result-file> [more astromech run options...]
#
# What it does:
#   - Runs `astromech run` with the options given. The run id, runbook and
#     storage settings come from ASTROMECH_* environment variables.
#   - On exit 6 (paused: Azure is still working on a step) it runs again with
#     the same run id, up to ASTROMECH_PAUSE_RETRIES tries in all, waiting
#     ASTROMECH_PAUSE_SECONDS between tries. A paused run is not a failure;
#     running it again just keeps waiting.
#   - Writes outcome, exitCode, stage and runId to $GITHUB_OUTPUT, read from
#     the run's JSON result, so later jobs can decide what to do.
#   - Ends the step green on 0, and on 2 (waiting for approval) when
#     ASTROMECH_GATE_OK=true. Every other code fails the step.
set -euo pipefail

result_file="$1"; shift
max_tries="${ASTROMECH_PAUSE_RETRIES:-3}"
pause_seconds="${ASTROMECH_PAUSE_SECONDS:-60}"

try=1
while true; do
  # Capture the exit code without letting `set -e` end the script.
  set +e
  astromech run "$@" --result-file "$result_file"
  code=$?
  set -e

  # Anything but "paused", or out of tries: stop here.
  if [[ "$code" -ne 6 || "$try" -ge "$max_tries" ]]; then
    break
  fi
  echo "::notice::Run ${ASTROMECH_RUN_ID} is paused: Azure is still working. Trying again (${try} of ${max_tries} done) in ${pause_seconds}s."
  sleep "$pause_seconds"
  try=$((try + 1))
done

# The result file holds the outcome and the stage the run stopped on. It is
# missing if astromech could not start at all (exit 64), so default them.
outcome=""
stage=""
message=""
if [[ -f "$result_file" ]]; then
  outcome="$(jq -r '.outcome // empty' "$result_file")"
  stage="$(jq -r '.stage // empty' "$result_file")"
  message="$(jq -r '.message // empty' "$result_file")"
fi
{
  echo "outcome=${outcome:-unknown}"
  echo "exitCode=${code}"
  echo "stage=${stage}"
  echo "runId=${ASTROMECH_RUN_ID}"
} >> "$GITHUB_OUTPUT"

case "$code" in
  0)
    exit 0 ;;
  2)
    if [[ "${ASTROMECH_GATE_OK:-false}" == "true" ]]; then
      echo "::notice::Run ${ASTROMECH_RUN_ID} is waiting for approval at stage ${stage}."
      exit 0
    fi
    # A second gate after the one this workflow approves.
    echo "::error::Run ${ASTROMECH_RUN_ID} stopped at another gate (${stage}). This workflow approves one gate; add an approve job for each further gate."
    exit 2 ;;
  6)
    echo "::error::Run ${ASTROMECH_RUN_ID} is still paused after ${max_tries} tries. Nothing is wrong: use \"Re-run failed jobs\" to keep waiting. The run id stays the same."
    exit 6 ;;
  *)
    echo "::error::astromech run ended ${outcome:-with exit code ${code}}${stage:+ at stage ${stage}}${message:+: ${message}}"
    exit "$code" ;;
esac
