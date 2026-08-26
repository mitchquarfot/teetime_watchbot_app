#!/bin/bash
set -euo pipefail

AWS_PROFILE=${AWS_PROFILE:-personal}
AWS_REGION=${AWS_REGION:-us-east-1}

get_parameter() {
    aws ssm get-parameter \
        --profile "${AWS_PROFILE}" \
        --region "${AWS_REGION}" \
        --name "/commonground-bot/$1" \
        --with-decryption \
        --query Parameter.Value \
        --output text
}

PUSHOVER_USER_KEY=$(get_parameter PUSHOVER_USER_KEY)
PUSHOVER_API_TOKEN=$(get_parameter PUSHOVER_API_TOKEN)
CPS_EMAIL=$(get_parameter CPS_EMAIL)
CPS_PASSWORD=$(get_parameter CPS_PASSWORD)
MEMBERSPORTS_API_KEY=$(get_parameter MEMBERSPORTS_API_KEY)
export PUSHOVER_USER_KEY PUSHOVER_API_TOKEN CPS_EMAIL CPS_PASSWORD MEMBERSPORTS_API_KEY

exec python3 main.py "$@"