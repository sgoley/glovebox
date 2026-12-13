#!/usr/bin/env bash
set -euo pipefail

export GLOVEBOX_WORKSPACE="${GLOVEBOX_WORKSPACE:-/workspace}"
export GLOVEBOX_FIXTURES="${GLOVEBOX_FIXTURES:-/fixtures}"
export GLOVEBOX_STATE="${GLOVEBOX_STATE:-/state}"
export GLOVEBOX_ARTIFACTS="${GLOVEBOX_ARTIFACTS:-/artifacts}"
export GLOVEBOX_TIMEZONE="${GLOVEBOX_TIMEZONE:-UTC}"
export TZ="${GLOVEBOX_TIMEZONE:-UTC}"

if [[ -n "${GLOVEBOX_AS_OF:-}" ]]; then
  export GLOVEBOX_AS_OF
fi

if [[ "$#" -eq 0 ]]; then
  set -- glovebox --help
fi

# Verify the runtime isolation contract before launching any workload. A direct
# selftest command is exempt so callers do not trigger the check twice.
selftest_enabled="${GLOVEBOX_SELFTEST:-1}"
selftest_enabled="${selftest_enabled,,}"
if [[ "$selftest_enabled" != "0" && "$selftest_enabled" != "false" && "$selftest_enabled" != "off" && "$selftest_enabled" != "no" \
  && ! ( "${1:-}" == "glovebox" && "${2:-}" == "selftest" ) ]]; then
  selftest_args=(--require-non-root --require-clean-home)
  require_ro_fixtures="${GLOVEBOX_REQUIRE_RO_FIXTURES:-}"
  require_ro_fixtures="${require_ro_fixtures,,}"
  if [[ "$require_ro_fixtures" == "1" || "$require_ro_fixtures" == "true" || "$require_ro_fixtures" == "yes" || "$require_ro_fixtures" == "on" ]]; then
    selftest_args+=(--require-ro-fixtures)
  fi
  require_no_network="${GLOVEBOX_REQUIRE_NO_NETWORK:-}"
  require_no_network="${require_no_network,,}"
  if [[ "$require_no_network" == "1" || "$require_no_network" == "true" || "$require_no_network" == "yes" || "$require_no_network" == "on" ]]; then
    selftest_args+=(--require-no-network)
  fi
  require_hardened_proc="${GLOVEBOX_REQUIRE_HARDENED_PROC:-}"
  require_hardened_proc="${require_hardened_proc,,}"
  if [[ "$require_hardened_proc" == "1" || "$require_hardened_proc" == "true" || "$require_hardened_proc" == "yes" || "$require_hardened_proc" == "on" ]]; then
    selftest_args+=(--require-hardened-proc)
  fi
  glovebox selftest "${selftest_args[@]}" >&2
fi

exec "$@"
