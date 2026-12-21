#!/usr/bin/env bash
# Regenerate the TypedDict models from the Pi OpenAPI document.
set -euo pipefail
cd "$(dirname "$0")/.."
out="${1:-custom_components/pi_matrix/api_models.py}"
# GEN_UV_RUN lets a caller reuse its own environment (default: sync the project one).
read -r -a run <<<"${GEN_UV_RUN:-uv run}"
"${run[@]}" datamodel-codegen --input openapi/openapi.json --input-file-type openapi \
  --output-model-type typing.TypedDict --target-python-version 3.14 \
  --disable-timestamp --output "$out"
"${run[@]}" ruff format "$out"
