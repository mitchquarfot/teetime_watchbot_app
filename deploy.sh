#!/bin/bash
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
echo "deploy.sh now performs an immutable release to the single existing service."
echo "Provision replacement infrastructure from infra/ with AWS CDK."
exec "${SCRIPT_DIR}/deploy-release.sh" "$@"