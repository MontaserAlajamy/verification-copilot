#!/usr/bin/env bash
# Log group (30 days), ERROR metric filter, alarm, and a $10 budget. Run once from your laptop / CloudShell.
# Usage: EMAIL=you@example.com [REGION=me-central-1] bash alarm.sh
set -euo pipefail
: "${EMAIL:?set EMAIL=you@example.com}"
REGION="${REGION:-me-central-1}"
GROUP=/eduverify/app
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"

aws logs create-log-group --log-group-name "$GROUP" --region "$REGION" 2>/dev/null || echo "log group exists"
aws logs put-retention-policy --log-group-name "$GROUP" --retention-in-days 30 --region "$REGION"

aws logs put-metric-filter --region "$REGION" --log-group-name "$GROUP" --filter-name eduverify-errors \
  --filter-pattern '?ERROR ?Traceback ?CRITICAL' \
  --metric-transformations metricName=ErrorLines,metricNamespace=EduVerify,metricValue=1,defaultValue=0

TOPIC_ARN="$(aws sns create-topic --name eduverify-alerts --region "$REGION" --query TopicArn --output text)"
aws sns subscribe --topic-arn "$TOPIC_ARN" --protocol email --notification-endpoint "$EMAIL" --region "$REGION" >/dev/null
echo "Confirm the subscription e-mail AWS just sent to $EMAIL."

aws cloudwatch put-metric-alarm --region "$REGION" --alarm-name eduverify-errors \
  --namespace EduVerify --metric-name ErrorLines --statistic Sum --period 300 --evaluation-periods 1 \
  --threshold 5 --comparison-operator GreaterThanOrEqualToThreshold --treat-missing-data notBreaching \
  --alarm-actions "$TOPIC_ARN"

# Budgets are global (always us-east-1 endpoint). $10/month, e-mail at 80% actual and 100% forecast.
aws budgets create-budget --account-id "$ACCOUNT_ID" --region us-east-1 \
  --budget '{"BudgetName":"eduverify-monthly","BudgetLimit":{"Amount":"10","Unit":"USD"},"TimeUnit":"MONTHLY","BudgetType":"COST"}' \
  --notifications-with-subscribers "[
    {\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":80,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"$EMAIL\"}]},
    {\"Notification\":{\"NotificationType\":\"FORECASTED\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"$EMAIL\"}]}
  ]" || echo "budget already exists (or create it in the console: Billing > Budgets)"
echo done
