#!/usr/bin/env bash
set -euo pipefail

export CLEANROOM_WORKSPACE="${CLEANROOM_WORKSPACE:-/workspace}"
export CLEANROOM_FIXTURES="${CLEANROOM_FIXTURES:-/fixtures}"
export CLEANROOM_STATE="${CLEANROOM_STATE:-/state}"
export CLEANROOM_ARTIFACTS="${CLEANROOM_ARTIFACTS:-/artifacts}"
export CLEANROOM_TIMEZONE="${CLEANROOM_TIMEZONE:-UTC}"
export TZ="${CLEANROOM_TIMEZONE:-UTC}"

if [[ -n "${CLEANROOM_AS_OF:-}" ]]; then
  export CLEANROOM_AS_OF
fi

if [[ "$#" -eq 0 ]]; then
  set -- cleanroom --help
fi

exec "$@"
