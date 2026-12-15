#!/usr/bin/env bash
# Regenerate the TypedDict models from the Pi OpenAPI document.
set -euo pipefail
cd "$(dirname "$0")/.."
out="${1:-custom_components/pi_matrix/api_models.py}"
uv run datamodel-codegen --input app/openapi.json --input-file-type openapi \
  --output-model-type typing.TypedDict --target-python-version 3.14 \
  --disable-timestamp --output "$out"
uv run ruff format "$out"
