#!/usr/bin/env bash
set -eu

make frontend-install
cd frontend
exec node_modules/.bin/eslint --fix -- "${@#frontend/}"
