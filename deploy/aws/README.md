# Deploying EduVerify on AWS (me-central-1, UAE)

One small EC2 box running Docker (app + Postgres/pgvector), documents in a private S3 bucket, logs and alarms in
CloudWatch. About 1 to 2 hours the first time. Replace `ACCOUNT_ID`, `BUCKET_NAME`, `INSTANCE_ID` everywhere you see them.
Region note: me-central-1 is an opt-in region. Enable it first: Console > Account > AWS Regions > Middle East (UAE) > Enable (a few minutes).

## 1. Account safety (15 min)
1. Create the account, then sign in as root once. Top right > Security credentials > **Assign MFA device** (authenticator app).
2. Create a daily-use identity, never use root again: **IAM Identity Center** > Enable > create a user + permission set
   `AdministratorAccess`, sign in at the portal URL it gives you. (Simpler alternative: IAM > Users > create an admin user with MFA.)
3. Budget alarm: run step 8 (it creates a $10/month budget with e-mail), or Console > Billing > Budgets > Create > Monthly cost budget, $10, your e-mail.
4. Install the AWS CLI v2 on your laptop and run `aws configure sso` (or use CloudShell in the console, region me-central-1, nothing to install).

```bash
export AWS_REGION=me-central-1
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
export BUCKET=eduverify-docs-$ACCOUNT_ID
```

## 2. ECR repository
```bash
aws ecr create-repository --repository-name eduverify --region $AWS_REGION \
  --image-scanning-configuration scanOnPush=true --encryption-configuration encryptionType=AES256
aws ecr put-lifecycle-policy --repository-name eduverify --region $AWS_REGION --lifecycle-policy-text \
 '{"rules":[{"rulePriority":1,"description":"keep 10","selection":{"tagStatus":"any","countType":"imageCountMoreThan","countNumber":10},"action":{"type":"expire"}}]}'
```

## 3. Private S3 bucket
```bash
aws s3api create-bucket --bucket $BUCKET --region $AWS_REGION \
  --create-bucket-configuration LocationConstraint=$AWS_REGION
aws s3api put-public-access-block --bucket $BUCKET --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket $BUCKET --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"},"BucketKeyEnabled":true}]}'
aws s3api put-bucket-versioning --bucket $BUCKET --versioning-configuration Status=Enabled
aws s3api put-bucket-lifecycle-configuration --bucket $BUCKET --lifecycle-configuration '{"Rules":[
 {"ID":"old-versions","Status":"Enabled","Filter":{},"NoncurrentVersionExpiration":{"NoncurrentDays":30},
  "AbortIncompleteMultipartUpload":{"DaysAfterInitiation":7}},
 {"ID":"db-backups","Status":"Enabled","Filter":{"Prefix":"backups/"},"Expiration":{"Days":30}}]}'
```
Uploaded documents are personal data: keep the bucket private, never add a public policy.

## 4. IAM role for the instance
Edit `iam/ec2-policy.json`: replace `BUCKET_NAME`, `REGION` (me-central-1), `ACCOUNT_ID`. Then:
```bash
cd deploy/aws
sed -i "s/BUCKET_NAME/$BUCKET/g;s/REGION/$AWS_REGION/g;s/ACCOUNT_ID/$ACCOUNT_ID/g" iam/ec2-policy.json
aws iam create-role --role-name eduverify-ec2 --assume-role-policy-document file://iam/ec2-role-trust.json
aws iam put-role-policy --role-name eduverify-ec2 --policy-name eduverify-app --policy-document file://iam/ec2-policy.json
aws iam attach-role-policy --role-name eduverify-ec2 --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
aws iam create-instance-profile --instance-profile-name eduverify-ec2
aws iam add-role-to-instance-profile --instance-profile-name eduverify-ec2 --role-name eduverify-ec2
```
(Do not commit the edited policy if it contains your account id; use `git checkout` on it afterwards, or copy it first.)
The policy gives: S3 read/write on this bucket only, ECR pull for `eduverify`, log writes to `/eduverify/*`,
`PutMetricData` only in namespace `EduVerify`, SSM core (Session Manager), and read of `/eduverify/*` parameters.

## 5. EC2 instance
Console > EC2 > Launch instance (region UAE):
- Name `eduverify`; AMI **Amazon Linux 2023**; type **t3.small** (2 GB RAM; use t4g.small for ARM, then build the image on ARM or with buildx `--platform linux/arm64`).
- Key pair: **Proceed without a key pair** (SSH stays closed).
- Network: new security group with inbound **80 and 443 only** (no port 22). If you use Cloudflare, limit 80/443 to [Cloudflare IP ranges](https://www.cloudflare.com/ips/).
- Storage: **20 GB gp3**, encrypted.
- Advanced details > IAM instance profile `eduverify-ec2`; Metadata version: **V2 only**; User data: paste `user-data.sh` after setting `BUCKET_NAME`.
- Launch, then allocate an **Elastic IP** (EC2 > Elastic IPs) and associate it, so the address never changes.

Open a shell without SSH: EC2 > select instance > Connect > **Session Manager** (appears after ~3 min), or
`aws ssm start-session --target INSTANCE_ID`.

## 6. First run on the instance
In the Session Manager shell (`sudo -iu ec2-user`):
```bash
cd /opt/eduverify
# copy docker-compose.aws.yml here (paste it with nano, or from S3: aws s3 cp ... )
cat > .env <<'ENV'
ECR_IMAGE=ACCOUNT_ID.dkr.ecr.me-central-1.amazonaws.com/eduverify:latest
AWS_REGION=me-central-1
POSTGRES_PASSWORD=change-me-long-random
STORAGE=s3
S3_BUCKET=BUCKET_NAME
S3_REGION=me-central-1
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=...
VISION_MODEL=
ENV
chmod 600 .env
```
Secrets alternative: store values in SSM Parameter Store (`aws ssm put-parameter --name /eduverify/ANTHROPIC_API_KEY --type SecureString --value ...`)
and write them into `.env` at deploy time with `aws ssm get-parameters-by-path --path /eduverify --with-decryption`. The role already allows it.

Create the log group first (step 8, `cloudwatch/alarm.sh`), then do the first deploy from your laptop (step 7) and open `http://<Elastic IP>/healthz`.

## 7. Deploying the app
Laptop (needs Docker):
```bash
EC2_INSTANCE_ID=INSTANCE_ID deploy/aws/scripts/deploy.sh
```
It builds `deploy/aws/Dockerfile` (the repo Dockerfile plus boto3), pushes to ECR, and sends an SSM command that
pulls and restarts. **GitHub Actions:** `.github/workflows/deploy.yml` does the same on every push to main, with no stored AWS keys (OIDC):
```bash
aws iam create-open-id-connect-provider --url https://token.actions.githubusercontent.com \
  --client-id-list sts.amazonaws.com --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea1
# edit ACCOUNT_ID, GITHUB_OWNER, GITHUB_REPO in iam/github-oidc-trust.json; REGION, ACCOUNT_ID, INSTANCE_ID in iam/github-deploy-policy.json
aws iam create-role --role-name eduverify-github-deploy --assume-role-policy-document file://iam/github-oidc-trust.json
aws iam put-role-policy --role-name eduverify-github-deploy --policy-name deploy --policy-document file://iam/github-deploy-policy.json
```
In GitHub > Settings > Secrets and variables > Actions > **Variables** add `AWS_ROLE_ARN` (role ARN), `ECR_REPOSITORY` (`eduverify`),
`EC2_INSTANCE_ID`, optional `AWS_REGION`. Until they exist the job is skipped. (If the OIDC provider already exists, skip its creation.)

## 8. CloudWatch (logs, alarm, budget)
```bash
EMAIL=you@example.com bash deploy/aws/cloudwatch/alarm.sh
```
Creates log group `/eduverify/app` (30 days), a metric filter counting `ERROR`/`Traceback` lines, an alarm (5+ in 5 min) e-mailing you
through SNS (confirm the e-mail), and the $10 budget. The compose file ships container logs there with the `awslogs` driver.
Custom metrics (cases ingested, replies read, documents read, cost USD): see `metrics.md` (optional).

## 9. HTTPS
**Option A, Cloudflare (cheapest, $0):** put the domain on Cloudflare, DNS `A app -> Elastic IP` with the orange cloud (proxied).
SSL/TLS mode **Full (strict)**. Create an Origin Certificate (SSL/TLS > Origin Server) and terminate it on the instance with Caddy/nginx in
front of the app (`443 -> localhost:8000`), or, simplest, mode **Flexible** for a demo (browser to Cloudflare encrypted, Cloudflare to origin plain: not for real applicant data).
**Option B, ALB + ACM (~$20/month more):** request a certificate in ACM (me-central-1), create an Application Load Balancer in two
subnets with an HTTPS:443 listener forwarding to a target group on port 80 (health check `/healthz`), and allow only the ALB's security group to reach the instance.

## 10. Backups
Documents: S3 versioning (step 3). Database: `user-data.sh` installs a nightly (02:30) `pg_dump` to `s3://BUCKET/backups/` (kept 30 days).
Test a restore once: `aws s3 cp s3://$BUCKET/backups/<file> - | gunzip | docker compose -f docker-compose.aws.yml exec -T db psql -U eduverify eduverify`.
Also take an EBS snapshot before big changes. Upgrade path: **RDS PostgreSQL** (pgvector is supported) removes the on-box database
(about +$25/month for db.t4g.micro); set `DATABASE_URL` to it and drop the `db` service.

## Cost per month (approximate, me-central-1 prices are about 10-15% above us-east-1)
| Item | USD |
|---|---|
| EC2 t3.small on-demand | 17-19 |
| EBS 20 GB gp3 | 2 |
| Elastic IP (public IPv4) | 3.7 |
| S3 + ECR + CloudWatch logs/alarm | 1-3 |
| Custom metrics (optional, 4) | 1.2 |
| **Total** | **about 25-30** |
LLM calls are billed by your model provider, not AWS. An ALB adds about 20. A 1-year savings plan or a t4g.small saves about 20-30%.

## Teardown
```bash
aws ec2 terminate-instances --instance-ids INSTANCE_ID        # then release the Elastic IP
aws s3 rm s3://$BUCKET --recursive                            # versions too: empty the bucket in the console
aws s3api delete-bucket --bucket $BUCKET
aws ecr delete-repository --repository-name eduverify --force
aws logs delete-log-group --log-group-name /eduverify/app
aws cloudwatch delete-alarms --alarm-names eduverify-errors
aws iam remove-role-from-instance-profile --instance-profile-name eduverify-ec2 --role-name eduverify-ec2
aws iam delete-instance-profile --instance-profile-name eduverify-ec2
aws iam delete-role-policy --role-name eduverify-ec2 --policy-name eduverify-app
aws iam detach-role-policy --role-name eduverify-ec2 --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
aws iam delete-role --role-name eduverify-ec2
aws iam delete-role-policy --role-name eduverify-github-deploy --policy-name deploy && aws iam delete-role --role-name eduverify-github-deploy
```
Also delete the security group, the SNS topic `eduverify-alerts` and the budget. Deleting is permanent: documents and backups are lost.
