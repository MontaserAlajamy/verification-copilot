#!/usr/bin/env bash
# Build -> push to ECR -> tell the instance (SSM) to pull and restart.
# Usage: EC2_INSTANCE_ID=i-0abc... ECR_REPOSITORY=eduverify [AWS_REGION=me-central-1] deploy/aws/scripts/deploy.sh
set -euo pipefail
: "${EC2_INSTANCE_ID:?set EC2_INSTANCE_ID}"
REGION="${AWS_REGION:-me-central-1}"
REPO="${ECR_REPOSITORY:-eduverify}"
TAG="${IMAGE_TAG:-$(git rev-parse --short HEAD 2>/dev/null || date +%s)}"
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com"
IMAGE="${REGISTRY}/${REPO}:${TAG}"
cd "$(dirname "$0")/../../.."   # app root

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY"
docker build -f deploy/aws/Dockerfile -t "$IMAGE" -t "${REGISTRY}/${REPO}:latest" .
docker push "$IMAGE"
docker push "${REGISTRY}/${REPO}:latest"

CMD_ID="$(aws ssm send-command --region "$REGION" --instance-ids "$EC2_INSTANCE_ID" \
  --document-name AWS-RunShellScript --comment "eduverify deploy $TAG" \
  --parameters "commands=[
    \"set -e\",
    \"cd /opt/eduverify\",
    \"aws ecr get-login-password --region $REGION | docker login --username AWS --password-stdin $REGISTRY\",
    \"sed -i '/^ECR_IMAGE=/d' .env && echo 'ECR_IMAGE=$IMAGE' >> .env\",
    \"docker compose -f docker-compose.aws.yml pull api\",
    \"docker compose -f docker-compose.aws.yml up -d\",
    \"docker image prune -f\"
  ]" --query Command.CommandId --output text)"
echo "SSM command $CMD_ID"
aws ssm wait command-executed --region "$REGION" --command-id "$CMD_ID" --instance-id "$EC2_INSTANCE_ID" \
  || { aws ssm get-command-invocation --region "$REGION" --command-id "$CMD_ID" --instance-id "$EC2_INSTANCE_ID" \
       --query '[Status,StandardErrorContent]' --output text; exit 1; }
echo "Deployed $IMAGE"
