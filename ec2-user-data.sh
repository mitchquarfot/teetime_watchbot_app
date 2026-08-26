#!/bin/bash
# EC2 user-data script -- runs on first boot to start the tee time bot container.
# This script is injected via --user-data when launching the EC2 instance.

set -euo pipefail

yum update -y
yum install -y docker amazon-cloudwatch-agent
systemctl enable docker
systemctl start docker

# Add low-priority swap so Playwright memory spikes do not freeze the host.
if ! swapon --show=NAME --noheadings | grep -q '^/swapfile$'; then
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
echo 'vm.swappiness=10' > /etc/sysctl.d/99-swap.conf
sysctl -p /etc/sysctl.d/99-swap.conf

# Bound persistent journals on the small root filesystem.
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/commonground-bot.conf <<'EOF'
[Journal]
SystemMaxUse=150M
SystemMaxFileSize=25M
EOF
systemctl restart systemd-journald

cat > /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json <<'EOF'
{
  "agent": {"metrics_collection_interval": 60},
  "logs": {
    "logs_collected": {
      "files": {
        "collect_list": [{
          "file_path": "/var/lib/docker/containers/*/*-json.log",
          "log_group_name": "/commonground-bot/application",
          "log_stream_name": "{instance_id}/docker",
          "timezone": "UTC"
        }]
      }
    }
  },
  "metrics": {
    "namespace": "CommonGroundBot",
    "append_dimensions": {"InstanceId": "${aws:InstanceId}"},
    "metrics_collected": {
      "disk": {"measurement": ["used_percent"], "resources": ["/"]},
      "mem": {"measurement": ["mem_used_percent"]},
      "swap": {"measurement": ["swap_used_percent"]}
    }
  }
}
EOF
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
    -a fetch-config -m ec2 \
    -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json \
    -s

mkdir -p /var/lib/commonground-bot
chown 10001:10001 /var/lib/commonground-bot
chmod 700 /var/lib/commonground-bot

TOKEN=$(curl -s -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 21600")
AWS_ACCOUNT_ID=$(curl -s -H "X-aws-ec2-metadata-token: ${TOKEN}" http://169.254.169.254/latest/dynamic/instance-identity/document | grep accountId | awk -F\" '{print $4}')
AWS_REGION="us-east-1"
ECR_REPO="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/commonground-bot"

# Fetch the current healthy image digest and runtime secrets from SSM.
get_param() {
    aws ssm get-parameter --name "$1" --with-decryption \
        --query "Parameter.Value" --output text --region ${AWS_REGION}
}

IMAGE_URI=$(get_param "/commonground-bot/IMAGE_URI")
PUSHOVER_USER_KEY=$(get_param "/commonground-bot/PUSHOVER_USER_KEY")
PUSHOVER_API_TOKEN=$(get_param "/commonground-bot/PUSHOVER_API_TOKEN")
CPS_EMAIL=$(get_param "/commonground-bot/CPS_EMAIL")
CPS_PASSWORD=$(get_param "/commonground-bot/CPS_PASSWORD")
MEMBERSPORTS_API_KEY=$(get_param "/commonground-bot/MEMBERSPORTS_API_KEY")

aws ecr get-login-password --region "${AWS_REGION}" | docker login --username AWS --password-stdin "${ECR_REPO}"
docker pull "${IMAGE_URI}"

docker run -d \
    --name commonground-bot \
    --restart unless-stopped \
    --init \
    --log-driver json-file \
    --log-opt max-size=10m \
    --log-opt max-file=3 \
    --memory=768m \
    --memory-swap=2560m \
    --cpus=1 \
    --pids-limit=256 \
    --security-opt no-new-privileges \
    --cap-drop ALL \
    --read-only \
    --tmpfs /tmp:rw,noexec,nosuid,size=256m \
    --shm-size=256m \
    -v /var/lib/commonground-bot:/data \
    -e PUSHOVER_USER_KEY="${PUSHOVER_USER_KEY}" \
    -e PUSHOVER_API_TOKEN="${PUSHOVER_API_TOKEN}" \
    -e CPS_EMAIL="${CPS_EMAIL}" \
    -e CPS_PASSWORD="${CPS_PASSWORD}" \
    -e MEMBERSPORTS_API_KEY="${MEMBERSPORTS_API_KEY}" \
    "${IMAGE_URI}" \
    monitor

# Restart the container if its heartbeat-based Docker health check fails.
cat > /usr/local/sbin/commonground-bot-watchdog <<'EOF'
#!/bin/bash
set -euo pipefail
status=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' commonground-bot 2>/dev/null || true)
if [ "$status" = "unhealthy" ]; then
    logger -t commonground-bot-watchdog "Restarting unhealthy container"
    docker restart commonground-bot
fi
EOF
chmod 755 /usr/local/sbin/commonground-bot-watchdog

cat > /etc/systemd/system/commonground-bot-watchdog.service <<'EOF'
[Unit]
Description=Restart unhealthy CommonGround bot container
After=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/commonground-bot-watchdog
EOF

cat > /etc/systemd/system/commonground-bot-watchdog.timer <<'EOF'
[Unit]
Description=Check CommonGround bot container health

[Timer]
OnBootSec=20min
OnUnitActiveSec=5min
Unit=commonground-bot-watchdog.service

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now commonground-bot-watchdog.timer

if [ -n "${BACKUP_BUCKET:-}" ]; then
cat > /usr/local/sbin/commonground-bot-backup <<'EOF'
#!/bin/bash
set -euo pipefail
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
backup=/var/lib/commonground-bot/backups/state-${timestamp}.sqlite3
mkdir -p "$(dirname "${backup}")"
chown 10001:10001 "$(dirname "${backup}")"
docker exec commonground-bot python main.py backup-state --output /data/backups/state-${timestamp}.sqlite3
aws s3 cp "${backup}" "s3://${BACKUP_BUCKET}/state/${timestamp}.sqlite3" \
    --only-show-errors
find /var/lib/commonground-bot/backups -type f -mtime +7 -delete
EOF
chmod 750 /usr/local/sbin/commonground-bot-backup

cat > /etc/systemd/system/commonground-bot-backup.service <<EOF
[Unit]
Description=Back up CommonGround bot state
After=docker.service

[Service]
Type=oneshot
Environment=BACKUP_BUCKET=${BACKUP_BUCKET}
ExecStart=/usr/local/sbin/commonground-bot-backup
EOF

cat > /etc/systemd/system/commonground-bot-backup.timer <<'EOF'
[Unit]
Description=Daily CommonGround bot state backup

[Timer]
OnCalendar=daily
RandomizedDelaySec=30m
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now commonground-bot-backup.timer
fi
