#!/bin/bash
set -euo pipefail

AWS_PROFILE=${AWS_PROFILE:-personal}
AWS_REGION=${AWS_REGION:-us-east-1}
REPOSITORY=commonground-bot
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
cd "${SCRIPT_DIR}"

ACCOUNT=$(aws sts get-caller-identity --profile "${AWS_PROFILE}" --query Account --output text)
ECR="${ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com/${REPOSITORY}"
RELEASE_ID=$(COPYFILE_DISABLE=1 tar \
    --exclude=.git --exclude='*.pyc' --exclude=__pycache__ \
    --exclude=venv --exclude=infra/cdk.out -cf - . \
    | shasum -a 256 | cut -c1-16)

INSTANCE_OUTPUT=$(aws ec2 describe-instances \
    --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
    --filters 'Name=tag:Name,Values=commonground-bot' \
              'Name=instance-state-name,Values=running' \
    --query 'Reservations[].Instances[].InstanceId' --output text)
read -r -a INSTANCES <<<"${INSTANCE_OUTPUT}"
if [ "${#INSTANCES[@]}" -ne 1 ]; then
    echo "Expected exactly one running commonground-bot instance; found ${#INSTANCES[@]}" >&2
    exit 1
fi
INSTANCE_ID=${INSTANCES[0]}

echo "Building immutable release ${RELEASE_ID} for linux/amd64"
docker buildx build --platform linux/amd64 -t "${ECR}:${RELEASE_ID}" --load .
aws ecr get-login-password --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
    | docker login --username AWS --password-stdin "${ECR}"
docker push "${ECR}:${RELEASE_ID}"
DIGEST=$(aws ecr describe-images \
    --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
    --repository-name "${REPOSITORY}" \
    --image-ids imageTag="${RELEASE_ID}" \
    --query 'imageDetails[0].imageDigest' --output text)
IMAGE="${ECR}@${DIGEST}"

read -r -d '' REMOTE_SCRIPT <<'EOF' || true
set -euo pipefail
: "${AWS_REGION:?}"
: "${ECR:?}"
: "${IMAGE:?}"
PREVIOUS_IMAGE=$(docker inspect commonground-bot --format '{{.Config.Image}}' 2>/dev/null || true)
aws ecr get-login-password --region "${AWS_REGION}" \
    | docker login --username AWS --password-stdin "${ECR}"
docker pull "${IMAGE}"
get_parameter(){
    aws ssm get-parameter --region "${AWS_REGION}" \
        --name "/commonground-bot/$1" --with-decryption \
        --query Parameter.Value --output text
}
mkdir -p /var/lib/commonground-bot
chown 10001:10001 /var/lib/commonground-bot
docker rm -f commonground-bot 2>/dev/null || true
run_bot(){
    docker run -d --name commonground-bot --restart unless-stopped --init \
        --log-driver json-file --log-opt max-size=10m --log-opt max-file=3 \
        --memory=768m --memory-swap=2560m --cpus=1 --pids-limit=256 \
        --security-opt no-new-privileges --cap-drop ALL --read-only \
        --tmpfs /tmp:rw,noexec,nosuid,size=256m --shm-size=256m \
        -v /var/lib/commonground-bot:/data \
        -e PUSHOVER_USER_KEY="$(get_parameter PUSHOVER_USER_KEY)" \
        -e PUSHOVER_API_TOKEN="$(get_parameter PUSHOVER_API_TOKEN)" \
        -e CPS_EMAIL="$(get_parameter CPS_EMAIL)" \
        -e CPS_PASSWORD="$(get_parameter CPS_PASSWORD)" \
        -e MEMBERSPORTS_API_KEY="$(get_parameter MEMBERSPORTS_API_KEY)" \
        "$1" monitor
}
wait_healthy(){
    for attempt in $(seq 1 24); do
        status=$(docker inspect commonground-bot \
            --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}')
        [ "${status}" = healthy ] && return 0
        [ "${status}" = unhealthy ] && return 1
        sleep 10
    done
    return 1
}
run_bot "${IMAGE}"
wait_healthy && exit 0
docker logs --tail 100 commonground-bot >&2 || true
docker rm -f commonground-bot || true
if [ -n "${PREVIOUS_IMAGE}" ]; then
    echo "Candidate failed; rolling back to ${PREVIOUS_IMAGE}" >&2
    run_bot "${PREVIOUS_IMAGE}"
    if wait_healthy; then
        echo "Rollback is healthy" >&2
    else
        echo "Rollback also failed health validation" >&2
        docker logs --tail 100 commonground-bot >&2 || true
    fi
fi
exit 1
EOF

REMOTE_SCRIPT_B64=$(printf '%s' "${REMOTE_SCRIPT}" | base64 | tr -d '\n')
REMOTE_COMMAND="printf '%s' '${REMOTE_SCRIPT_B64}' | base64 -d | AWS_REGION='${AWS_REGION}' ECR='${ECR}' IMAGE='${IMAGE}' bash"
PARAMETERS=$(python3 -c \
    'import json,sys; print(json.dumps({"commands": [sys.stdin.read()]}))' \
    <<<"${REMOTE_COMMAND}")

COMMAND_ID=$(aws ssm send-command \
    --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
    --instance-ids "${INSTANCE_ID}" --document-name AWS-RunShellScript \
    --parameters "${PARAMETERS}" --query Command.CommandId --output text)

if ! aws ssm wait command-executed \
    --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
    --command-id "${COMMAND_ID}" --instance-id "${INSTANCE_ID}"; then
    aws ssm get-command-invocation \
        --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
        --command-id "${COMMAND_ID}" --instance-id "${INSTANCE_ID}" \
        --query '[Status,StandardOutputContent,StandardErrorContent]' --output text
    exit 1
fi
aws ssm get-command-invocation \
    --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
    --command-id "${COMMAND_ID}" --instance-id "${INSTANCE_ID}" \
    --query '[Status,StandardOutputContent,StandardErrorContent]' --output text
aws ssm put-parameter \
    --profile "${AWS_PROFILE}" --region "${AWS_REGION}" \
    --name /commonground-bot/IMAGE_URI --type String --overwrite \
    --value "${IMAGE}" >/dev/null
echo "Release ${RELEASE_ID} (${DIGEST}) is healthy on ${INSTANCE_ID}"