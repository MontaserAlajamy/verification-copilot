#!/usr/bin/env bash
# EC2 user-data for Amazon Linux 2023: Docker + compose plugin, app folder, nightly pg_dump to S3.
# Replace BUCKET_NAME before pasting into "Advanced details > User data".
set -euxo pipefail
BUCKET="BUCKET_NAME"

dnf install -y docker cronie
systemctl enable --now docker crond

mkdir -p /usr/local/lib/docker/cli-plugins
ARCH="$(uname -m)"   # x86_64 (t3) or aarch64 (t4g)
curl -fsSL "https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-linux-${ARCH}" \
  -o /usr/local/lib/docker/cli-plugins/docker-compose
chmod +x /usr/local/lib/docker/cli-plugins/docker-compose

mkdir -p /opt/eduverify
chown ec2-user:ec2-user /opt/eduverify
usermod -aG docker ec2-user

cat > /usr/local/bin/eduverify-backup.sh <<SCRIPT
#!/usr/bin/env bash
set -euo pipefail
cd /opt/eduverify
f=/tmp/eduverify-\$(date +%F).sql.gz
docker compose -f docker-compose.aws.yml exec -T db pg_dump -U eduverify eduverify | gzip > "\$f"
aws s3 cp "\$f" "s3://${BUCKET}/backups/\$(basename "\$f")" --sse AES256
rm -f "\$f"
SCRIPT
chmod +x /usr/local/bin/eduverify-backup.sh
echo '30 2 * * * root /usr/local/bin/eduverify-backup.sh >> /var/log/eduverify-backup.log 2>&1' > /etc/cron.d/eduverify-backup
