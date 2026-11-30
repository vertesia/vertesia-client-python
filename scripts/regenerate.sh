#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"

# The generator release is pinned in generator/Dockerfile, which Dependabot keeps current.
generator_image="$(sed -n 's/^FROM //p' generator/Dockerfile)"

docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/local" -w /local "$generator_image" \
    generate -c openapi-generator-config.yaml
"$PYTHON_BIN" scripts/patch_forward_compat_enums.py
"$PYTHON_BIN" -m unittest discover -s test
