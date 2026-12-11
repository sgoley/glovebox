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

# Verify the runtime isolation contract before launching any workload. A direct
# selftest command is exempt so callers do not trigger the check twice.
selftest_enabled="${CLEANROOM_SELFTEST:-1}"
selftest_enabled="${selftest_enabled,,}"
if [[ "$selftest_enabled" != "0" && "$selftest_enabled" != "false" && "$selftest_enabled" != "off" && "$selftest_enabled" != "no" \
  && ! ( "${1:-}" == "cleanroom" && "${2:-}" == "selftest" ) ]]; then
  selftest_args=(--require-non-root)
  require_ro_fixtures="${CLEANROOM_REQUIRE_RO_FIXTURES:-}"
  require_ro_fixtures="${require_ro_fixtures,,}"
  if [[ "$require_ro_fixtures" == "1" || "$require_ro_fixtures" == "true" || "$require_ro_fixtures" == "yes" || "$require_ro_fixtures" == "on" ]]; then
    selftest_args+=(--require-ro-fixtures)
  fi
  cleanroom selftest "${selftest_args[@]}" >&2
fi

exec "$@"
