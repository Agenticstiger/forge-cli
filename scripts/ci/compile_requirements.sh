#!/usr/bin/env bash
# Regenerate the hash-locked requirements files under requirements/ from their
# .in sources. Run from anywhere; needs uv (https://docs.astral.sh/uv/).
#
#   scripts/ci/compile_requirements.sh              # all lock files
#   scripts/ci/compile_requirements.sh ci-tools     # one of them
#
# --universal resolves once for every platform and Python version at or above
# --python-version, so a lock serves every interpreter from there up. Each lock
# is compiled for the oldest Python that installs it (see the case below): the
# CI tools and the type checker run across the matrix, so they start at 3.10.
# --generate-hashes records every wheel and sdist hash, so
# `pip install --require-hashes -r <file>` rejects anything else.
#
# A requirements/<name>.overrides file, when present, is passed as --override:
# its pins replace whatever version a dependency asks for. A lock built with
# one must be installed with --no-deps, or pip re-checks the original pin.
#
# Arguments after the Python version are compiled before the .in file: a lock
# for a job that installs the project itself names pyproject.toml and the
# extras the job needs, so the project's own dependencies are locked too.
#
# ci-constraints is not a lock a job installs: the pull-request jobs pass it to pip as
# PIP_CONSTRAINT, so it has no hashes. A run keeps the versions the file already
# records; --upgrade moves them all and --upgrade-package NAME moves one:
#
#   scripts/ci/compile_requirements.sh ci-constraints --upgrade-package litellm
#
# --upgrade, --upgrade-package NAME and --exclude-newer DATE go on to uv.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."

targets=()
uv_options=()
while [ $# -gt 0 ]; do
  case "$1" in
    --upgrade) uv_options+=("$1") ;;
    --upgrade-package | --exclude-newer)
      uv_options+=("$1" "$2")
      shift
      ;;
    -*)
      echo "unknown option: $1" >&2
      exit 2
      ;;
    *) targets+=("$1") ;;
  esac
  shift
done

compile_one() {
  local name="$1" python_version="$2"
  shift 2
  local extra=()
  if [ -f "requirements/${name}.overrides" ]; then
    extra+=(--override "requirements/${name}.overrides")
  fi
  extra+=(${uv_options[@]+"${uv_options[@]}"})
  uv pip compile "$@" "requirements/${name}.in" \
    --universal \
    --generate-hashes \
    --python-version "${python_version}" \
    ${extra[@]+"${extra[@]}"} \
    --output-file "requirements/${name}.txt"
}

if [ "${#targets[@]}" -eq 0 ]; then
  targets=(ci-tools ci-security ci-typecheck ci-credential-pairing ci-dagster ci-prefect ci-provider-sdk ci-constraints verify-image singer-tap release-tools release-image)
fi

for target in "${targets[@]}"; do
  case "${target}" in
    ci-tools | ci-typecheck | ci-provider-sdk) compile_one "${target}" 3.10 ;;
    ci-security | ci-dagster | ci-prefect | verify-image | singer-tap | release-tools) compile_one "${target}" 3.12 ;;
    release-image) compile_one "${target}" 3.14 ;;
    ci-credential-pairing)
      compile_one "${target}" 3.12 pyproject.toml \
        --extra dev --extra local --extra snowflake --extra databricks --extra test-emulators
      ;;
    ci-constraints)
      uv pip compile pyproject.toml requirements/ci-constraints.in \
        --extra dev --extra local --extra test-emulators --extra test-emulators-heavy \
        --extra privacy --extra audit --extra profile --extra postgres --extra aws --extra gcp \
        --extra snowflake --extra databricks --extra litellm --extra mcp --extra lineage --extra kafka \
        --override requirements/ci-constraints.overrides \
        --universal \
        --python-version 3.10 \
        ${uv_options[@]+"${uv_options[@]}"} \
        --output-file requirements/ci-constraints.txt
      ;;
    *)
      echo "unknown lock file: ${target}" >&2
      exit 2
      ;;
  esac
done
