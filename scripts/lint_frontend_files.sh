#!/usr/bin/env bash
set -eu

make frontend-install
cd frontend
exec node_modules/.bin/eslint --fix --cache --cache-strategy content \
    --cache-location node_modules/.cache/pre-commit-eslint -- "${@#frontend/}"
