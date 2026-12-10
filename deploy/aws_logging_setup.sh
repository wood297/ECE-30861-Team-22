#!/usr/bin/env bash
# AWS side of sending the server's logs to CloudWatch (Phase 6). Safe to re-run. Needs AWS CLI v2,
# signed in (`aws login`). Run it BEFORE the first deploy that includes the agent, so the agent can
# write as soon as it starts.
#
#   ALERT_EMAIL=you@example.com deploy/aws_logging_setup.sh
#
# Creates, in $REGION:
#   - log group $NAME, kept $RETENTION_DAYS days (the agent can't create it or change retention)
#   - an inline policy "logs" on $NAME-instance: write to that one log group, nothing else
#   - metric filters in namespace Team22CRA: Errors (any ERROR line), RateLimited (429s),
#     ServerErrors (5xx)
#   - with ALERT_EMAIL: SNS topic $NAME-alerts emailing it, and alarms on Errors and RateLimited.
#     AWS emails a confirmation link first; alerts arrive only after it's clicked.
#
# The server side (rsyslog, the agent and its config) is in deploy/server_setup.sh, which every
# deploy runs. To stop sending logs: remove the agent block there, or delete the "logs" policy.
set -euo pipefail

REGION="${REGION:-us-east-2}"
NAME="${NAME:-team22-cra}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
NAMESPACE=Team22CRA
GROUP="$NAME"

aws() { command aws --region "$REGION" --output text "$@"; }

ACCOUNT_ID="$(aws sts get-caller-identity --query Account)"
GROUP_ARN="arn:aws:logs:$REGION:$ACCOUNT_ID:log-group:$GROUP"

# 1. Log group and retention
if [[ -z "$(aws logs describe-log-groups --log-group-name-prefix "$GROUP" \
      --query "logGroups[?logGroupName=='$GROUP'].logGroupName")" ]]; then
  aws logs create-log-group --log-group-name "$GROUP"
fi
aws logs put-retention-policy --log-group-name "$GROUP" --retention-in-days "$RETENTION_DAYS"
echo "log group:      $GROUP ($RETENTION_DAYS days)"

# 2. What the server may do: write to this log group only
aws iam put-role-policy --role-name "$NAME-instance" --policy-name logs --policy-document "{
  \"Version\": \"2012-10-17\",
  \"Statement\": [
    {\"Sid\": \"WriteServerLogs\", \"Effect\": \"Allow\",
     \"Action\": [\"logs:CreateLogStream\", \"logs:PutLogEvents\", \"logs:DescribeLogStreams\"],
     \"Resource\": [\"$GROUP_ARN\", \"$GROUP_ARN:*\"]}
  ]
}"
echo "instance role:  $NAME-instance (policy: logs)"

# 3. Metric filters. Access lines are: client "METHOD /path" status bytes 12ms
put_filter() {  # name pattern
  aws logs put-metric-filter --log-group-name "$GROUP" --filter-name "$1" --filter-pattern "$2" \
    --metric-transformations "metricName=$1,metricNamespace=$NAMESPACE,metricValue=1,defaultValue=0"
}
put_filter Errors 'ERROR'
put_filter RateLimited '[client, request, status=429, ...]'
put_filter ServerErrors '[client, request, status=5*, ...]'
echo "metrics:        $NAMESPACE/{Errors,RateLimited,ServerErrors}"

# 4. Optional email alarms
if [[ -n "${ALERT_EMAIL:-}" ]]; then
  TOPIC_ARN="$(aws sns create-topic --name "$NAME-alerts" --query TopicArn)"
  if [[ -z "$(aws sns list-subscriptions-by-topic --topic-arn "$TOPIC_ARN" \
        --query "Subscriptions[?Endpoint=='$ALERT_EMAIL'].SubscriptionArn")" ]]; then
    aws sns subscribe --topic-arn "$TOPIC_ARN" --protocol email --notification-endpoint "$ALERT_EMAIL" >/dev/null
    echo "subscription:   confirmation email sent to $ALERT_EMAIL"
  fi
  put_alarm() {  # metric threshold description
    aws cloudwatch put-metric-alarm --alarm-name "$NAME-$1" --alarm-description "$3" \
      --namespace "$NAMESPACE" --metric-name "$1" --statistic Sum --period 300 --evaluation-periods 1 \
      --threshold "$2" --comparison-operator GreaterThanOrEqualToThreshold \
      --treat-missing-data notBreaching --alarm-actions "$TOPIC_ARN" --ok-actions "$TOPIC_ARN"
  }
  put_alarm Errors 1 "The CRA service logged an ERROR (traceback, failed bundle, accounts off)"
  put_alarm RateLimited 20 "20 or more bundle requests refused with 429 in 5 minutes"
  echo "alarms:         $NAME-Errors (>=1 in 5 min), $NAME-RateLimited (>=20 in 5 min) -> $NAME-alerts"
fi
