#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: push-to-spcs.sh --source SOURCE --target TARGET [options]

Mirror a Clean Room OCI image into a Snowflake Image Repository for Snowpark
Container Services (SPCS). The image is pulled for linux/amd64 by default,
retagged, and pushed with docker.

Required:
  --source IMAGE       Source image reference, for example:
                       ghcr.io/<owner>/clean-room:dbt-snowflake
  --target IMAGE       Snowflake Image Repository reference, for example:
                       <org>-<account>.registry.snowflakecomputing.com/<db>/<schema>/<repo>/<image>:<tag>

Options:
  --platform PLATFORM  OCI platform to pull (default: linux/amd64)
  --dry-run            Print the docker commands without executing them
  --help               Show this help

Environment variables:
  CLEANROOM_SPCS_SOURCE    Default for --source
  CLEANROOM_SPCS_TARGET    Default for --target
  CLEANROOM_SPCS_PLATFORM  Default for --platform

Notes:
  - Docker image references must be lowercase.
  - Authenticate docker to the Snowflake registry before pushing.
  - SPCS currently executes linux/amd64 images; keep the default platform
    unless you know your deployment differs.
USAGE
}

SOURCE="${CLEANROOM_SPCS_SOURCE:-}"
TARGET="${CLEANROOM_SPCS_TARGET:-}"
PLATFORM="${CLEANROOM_SPCS_PLATFORM:-linux/amd64}"
DRY_RUN=0

require_value() {
  local flag="$1"
  local value="${2:-}"
  if [[ -z "$value" || "$value" == --* ]]; then
    echo "error: $flag requires a value" >&2
    usage >&2
    exit 2
  fi
}

while (($#)); do
  case "$1" in
    --source)
      require_value "$1" "${2:-}"
      SOURCE="$2"
      shift 2
      ;;
    --source=*)
      SOURCE="${1#*=}"
      shift
      ;;
    --target)
      require_value "$1" "${2:-}"
      TARGET="$2"
      shift 2
      ;;
    --target=*)
      TARGET="${1#*=}"
      shift
      ;;
    --platform)
      require_value "$1" "${2:-}"
      PLATFORM="$2"
      shift 2
      ;;
    --platform=*)
      PLATFORM="${1#*=}"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "$SOURCE" || -z "$TARGET" ]]; then
  echo "error: --source and --target are required" >&2
  usage >&2
  exit 2
fi

if [[ "$TARGET" =~ [A-Z] ]]; then
  echo "error: --target must be lowercase; Docker image references do not allow uppercase repository or tag characters" >&2
  exit 2
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "error: docker is required but was not found on PATH" >&2
  exit 1
fi

run() {
  if [[ "$DRY_RUN" == "1" ]]; then
    printf '+'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

if [[ "$PLATFORM" != "linux/amd64" ]]; then
  echo "warning: SPCS images are normally linux/amd64; pulling $PLATFORM" >&2
fi

run docker pull --platform "$PLATFORM" "$SOURCE"
run docker tag "$SOURCE" "$TARGET"
run docker push "$TARGET"

if [[ "$DRY_RUN" == "1" ]]; then
  echo "dry run complete; no image was pulled, tagged, or pushed"
else
  echo "pushed $TARGET"
fi
