#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Deploy the SES kit stacks in order: replica (other Region), archive, export, send, events.
# Uses the AWS CLI credentials and profile already in your environment (AWS_PROFILE).
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: scripts/deploy.sh --region REGION [options]

Required:
  --region REGION            Region of the SES account, for example ap-southeast-1

A stack parameter you do not pass keeps the value the stack already has; the template default
applies only when the stack is first created. Only the options you pass are sent to CloudFormation.

Options:
  --prefix NAME              Resource name prefix (default: sampletest)
  --replica-region REGION    Also deploy the replica stack there and replicate exports into it
  --brands A,B               Alphanumeric brand keys, one SES tenant each (new stack: BrandA)
  --identity NAME            Verified SES identity to associate with every tenant (new stack: none)
  --suppression-scope S      ACCOUNT or TENANT (new stack: ACCOUNT)
  --retention PERIOD         Mail Manager archive retention (new stack: THREE_MONTHS)
  --object-lock MODE         NONE, GOVERNANCE or COMPLIANCE for the export and replica buckets (new stack: NONE)
  --object-lock-days N       Default retention in days when Object Lock is on (new stack: 365)
  --timezone ZONE            IANA zone that defines an export day (new stack: Asia/Shanghai)
  --max-results N            MaxResults passed to archive exports (1 to 250000; new stack: 250000)
  --lookback-days N          On the first export run, how many days back the cursor starts (1 to 30; new stack: 1)
  --settle-hours X           Hours to wait after a local day ends before it is exported, fractions allowed
                             (0 to 24; new stack: 2)
  --utilization X            Share of MaxSendRate the dispatcher may use, 0 < X <= 1 (new stack: 0.8)
  --rate-cap N               Hard cap in messages per second, 0 for none (new stack: 0)
  --send-workers N           SES calls the dispatcher may have in flight at once (1 to 32; new stack: 10)
  --dispatcher-memory MB     Lambda memory of the dispatcher (512 to 10240; new stack: 1769, one vCPU)
  --alert-email ADDRESS      Subscribe this address to the alert topics (new stack: none)
  --alert-topic-key ARN      Customer managed KMS key ARN (a key ARN, not an alias or id) to encrypt the alert
                             topics; its key policy must allow cloudwatch.amazonaws.com to kms:Decrypt and
                             kms:GenerateDataKey*. New stack default: unencrypted topics (alerts carry masked
                             addresses and no message bodies). The AWS managed SNS key does not work.
  --access-log-bucket NAME   Optional S3 server access logging of the export bucket (archive stack) and the payload
                             bucket (send stack) into this bucket (new stack: no access logging). The log bucket
                             must already exist, be in the same Region and account as --region, allow
                             logging.s3.amazonaws.com to s3:PutObject, use SSE-S3 and have no Object Lock default
                             retention. This script does not create or change it.
  --replica-access-log-bucket NAME
                             The same for the replica bucket; the bucket must be in --replica-region
  --subnet-ids A,B           Run the Lambda functions of the export, send and events stacks in these subnets of a VPC
                             (new stack: no VPC). Give it together with --security-group-ids. The functions then reach
                             AWS only through NAT or interface endpoints; docs/operations.md lists the endpoints.
  --security-group-ids A,B   Security groups for those functions; required together with --subnet-ids
  --only STACK               replica, archive, export, send or events: deploy just that stack
  --dry-run                  Print the commands without running anything that changes AWS
  -h, --help                 Show this help

COMPLIANCE Object Lock cannot be shortened or removed by anyone, including the account root user,
until the retention period ends. Use NONE or GOVERNANCE for experiments.
USAGE
}

PREFIX="sampletest"; REGION=""; REPLICA_REGION=""; BRANDS="BrandA"; IDENTITY=""; SCOPE="ACCOUNT"
RETENTION="THREE_MONTHS"; LOCK="NONE"; LOCK_DAYS="365"; TIMEZONE="Asia/Shanghai"; MAX_RESULTS="250000"
UTILIZATION="0.8"; RATE_CAP="0"; LOOKBACK_DAYS="1"; SETTLE_HOURS="2"; SEND_WORKERS="10"; DISPATCHER_MEMORY="1769"
ALERT_EMAIL=""; TOPIC_KEY=""; ACCESS_LOG=""; REPLICA_ACCESS_LOG=""; SUBNET_IDS=""; SECURITY_GROUP_IDS=""; ONLY=""; DRY_RUN=0

die() { echo "error: $*" >&2; exit 2; }

GIVEN=" "  # names of the stack-parameter options that were passed on the command line
given() { case "$GIVEN" in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="${2:?}"; shift 2 ;;
    --region) REGION="${2:?}"; shift 2 ;;
    --replica-region) REPLICA_REGION="${2:?}"; shift 2 ;;
    --brands) BRANDS="${2:?}"; GIVEN="${GIVEN}brands "; shift 2 ;;
    --identity) IDENTITY="${2:?}"; GIVEN="${GIVEN}identity "; shift 2 ;;
    --suppression-scope) SCOPE="${2:?}"; GIVEN="${GIVEN}suppression-scope "; shift 2 ;;
    --retention) RETENTION="${2:?}"; GIVEN="${GIVEN}retention "; shift 2 ;;
    --object-lock) LOCK="${2:?}"; GIVEN="${GIVEN}object-lock "; shift 2 ;;
    --object-lock-days) LOCK_DAYS="${2:?}"; GIVEN="${GIVEN}object-lock-days "; shift 2 ;;
    --timezone) TIMEZONE="${2:?}"; GIVEN="${GIVEN}timezone "; shift 2 ;;
    --max-results) MAX_RESULTS="${2:?}"; GIVEN="${GIVEN}max-results "; shift 2 ;;
    --lookback-days) LOOKBACK_DAYS="${2:?}"; GIVEN="${GIVEN}lookback-days "; shift 2 ;;
    --settle-hours) SETTLE_HOURS="${2:?}"; GIVEN="${GIVEN}settle-hours "; shift 2 ;;
    --send-workers) SEND_WORKERS="${2:?}"; GIVEN="${GIVEN}send-workers "; shift 2 ;;
    --dispatcher-memory) DISPATCHER_MEMORY="${2:?}"; GIVEN="${GIVEN}dispatcher-memory "; shift 2 ;;
    --utilization) UTILIZATION="${2:?}"; GIVEN="${GIVEN}utilization "; shift 2 ;;
    --rate-cap) RATE_CAP="${2:?}"; GIVEN="${GIVEN}rate-cap "; shift 2 ;;
    --alert-email) ALERT_EMAIL="${2:?}"; GIVEN="${GIVEN}alert-email "; shift 2 ;;
    --alert-topic-key) TOPIC_KEY="${2:?}"; GIVEN="${GIVEN}alert-topic-key "; shift 2 ;;
    --access-log-bucket) ACCESS_LOG="${2:?}"; GIVEN="${GIVEN}access-log-bucket "; shift 2 ;;
    --replica-access-log-bucket) REPLICA_ACCESS_LOG="${2:?}"; GIVEN="${GIVEN}replica-access-log-bucket "; shift 2 ;;
    --subnet-ids) SUBNET_IDS="${2:?}"; GIVEN="${GIVEN}subnet-ids "; shift 2 ;;
    --security-group-ids) SECURITY_GROUP_IDS="${2:?}"; GIVEN="${GIVEN}security-group-ids "; shift 2 ;;
    --only) ONLY="${2:?}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

[ -n "$REGION" ] || { usage >&2; die "--region is required"; }
[[ "$PREFIX" =~ ^[a-z][a-z0-9-]{2,20}$ ]] || die "--prefix must match ^[a-z][a-z0-9-]{2,20}\$"
region_re='^[a-z]{2}(-[a-z]+)+-[0-9]$'
[[ "$REGION" =~ $region_re ]] || die "--region does not look like a Region name"
if [ -n "$REPLICA_REGION" ]; then
  [[ "$REPLICA_REGION" =~ $region_re ]] || die "--replica-region does not look like a Region name"
  [ "$REPLICA_REGION" != "$REGION" ] || die "--replica-region must differ from --region"
fi
[[ "$BRANDS" =~ ^[A-Za-z0-9]+(,[A-Za-z0-9]+)*$ ]] || die "--brands must be comma-separated alphanumeric keys"
brand_seen=","
for brand in ${BRANDS//,/ }; do
  case "$brand_seen" in *",${brand},"*) die "--brands lists ${brand} more than once" ;; esac
  brand_seen="${brand_seen}${brand},"
done
case "$SCOPE" in ACCOUNT|TENANT) ;; *) die "--suppression-scope must be ACCOUNT or TENANT" ;; esac
case "$LOCK" in NONE|GOVERNANCE|COMPLIANCE) ;; *) die "--object-lock must be NONE, GOVERNANCE or COMPLIANCE" ;; esac
[[ "$LOCK_DAYS" =~ ^[0-9]+$ ]] && [ "$LOCK_DAYS" -ge 1 ] || die "--object-lock-days must be a positive integer"
[[ "$MAX_RESULTS" =~ ^[0-9]+$ ]] && [ "${#MAX_RESULTS}" -le 7 ] && [ "$MAX_RESULTS" -ge 1 ] && [ "$MAX_RESULTS" -le 250000 ] || die "--max-results must be an integer from 1 to 250000"
whole_in_range() {  # option value min max: a whole number from min to max, at most 5 digits
  [[ "$2" =~ ^[0-9]+$ ]] && [ "${#2}" -le 5 ] && [ "$2" -ge "$3" ] && [ "$2" -le "$4" ] \
    || die "$1 must be an integer from $3 to $4"
}
whole_in_range --lookback-days "$LOOKBACK_DAYS" 1 30
whole_in_range --send-workers "$SEND_WORKERS" 1 32
whole_in_range --dispatcher-memory "$DISPATCHER_MEMORY" 512 10240
settle_re='^(([0-9]|1[0-9]|2[0-3])(\.[0-9]{1,6})?|24(\.0{1,6})?)$'
[[ "$SETTLE_HOURS" =~ $settle_re ]] || die "--settle-hours must be a number from 0 to 24"
[[ "$UTILIZATION" =~ ^(0\.[0-9]+|1(\.0+)?)$ ]] || die "--utilization must be above 0 and at most 1"
[[ "$UTILIZATION" =~ ^0\.0*$ ]] && die "--utilization must be above 0 and at most 1"
[[ "$RATE_CAP" =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "--rate-cap must be a number"
if [ -n "$ALERT_EMAIL" ]; then
  email_re='^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$'
  [[ "$ALERT_EMAIL" =~ $email_re ]] || die "--alert-email does not look like an email address"
fi
if [ -n "$TOPIC_KEY" ]; then
  key_re='^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]+$'
  [[ "$TOPIC_KEY" =~ $key_re ]] || die "--alert-topic-key must be a KMS key ARN (arn:aws:kms:REGION:ACCOUNT:key/ID), not an alias or key id"
fi
bucket_re='^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$'
if [ -n "$ACCESS_LOG" ]; then
  [[ "$ACCESS_LOG" =~ $bucket_re ]] || die "--access-log-bucket must be a bucket name (3 to 63 lowercase letters, digits, dots or hyphens)"
fi
if [ -n "$REPLICA_ACCESS_LOG" ]; then
  [ -n "$REPLICA_REGION" ] || die "--replica-access-log-bucket needs --replica-region"
  [[ "$REPLICA_ACCESS_LOG" =~ $bucket_re ]] || die "--replica-access-log-bucket must be a bucket name (3 to 63 lowercase letters, digits, dots or hyphens)"
fi
if [ -n "$SUBNET_IDS" ] || [ -n "$SECURITY_GROUP_IDS" ]; then
  [ -n "$SUBNET_IDS" ] && [ -n "$SECURITY_GROUP_IDS" ] || die "--subnet-ids and --security-group-ids must be given together"
  [[ "$SUBNET_IDS" =~ ^subnet-[a-z0-9]+(,subnet-[a-z0-9]+)*$ ]] || die "--subnet-ids must be a comma-separated list of subnet ids (subnet-...)"
  [[ "$SECURITY_GROUP_IDS" =~ ^sg-[a-z0-9]+(,sg-[a-z0-9]+)*$ ]] || die "--security-group-ids must be a comma-separated list of security group ids (sg-...)"
fi
case "$ONLY" in ""|replica|archive|export|send|events) ;; *) die "--only must be replica, archive, export, send or events" ;; esac
if [ "$ONLY" = replica ] && [ -z "$REPLICA_REGION" ]; then die "--only replica needs --replica-region"; fi

for tool in aws zip shasum python3; do
  command -v "$tool" >/dev/null 2>&1 || die "$tool is required but was not found on PATH"
done
python3 - "$TIMEZONE" 2>/dev/null <<'PY' || die "--timezone is not a known IANA zone: ${TIMEZONE}"
import sys
import zoneinfo

zoneinfo.ZoneInfo(sys.argv[1])
PY

cd "$(dirname "$0")/.."

run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf '+'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
}

want() { [ -z "$ONLY" ] || [ "$ONLY" = "$1" ]; }

stack_output() {  # region stack key
  if [ "$DRY_RUN" = 1 ]; then echo "<${3}>"; return; fi
  aws cloudformation describe-stacks --region "$1" --stack-name "$2" \
    --query "Stacks[0].Outputs[?OutputKey=='$3'].OutputValue" --output text
}

require_output() {  # region stack key -> the output value; stops when it is missing
  local value
  value="$(stack_output "$1" "$2" "$3" 2>/dev/null)" || value=""
  if [ "$DRY_RUN" != 1 ] && { [ -z "$value" ] || [ "$value" = None ]; }; then
    die "output $3 of stack $2 in $1 is missing: deploy that stack first (it did not create the output or does not exist)"
  fi
  printf '%s\n' "$value"
}

deploy_stack() {  # name region template [Key=Value ...]
  local name=$1 region=$2 template=$3
  shift 3
  run aws cloudformation deploy --region "$region" --stack-name "${PREFIX}-${name}" \
    --template-file "template/${template}" --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND \
    --no-fail-on-empty-changeset --tags sample=ses-kit \
    --parameter-overrides "NamePrefix=${PREFIX}" "$@"
}

if command -v cfn-lint >/dev/null 2>&1; then
  cfn-lint --ignore-checks W1030 W3045 -- template/*.yaml
fi

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
echo "account ${ACCOUNT}, region ${REGION}, prefix ${PREFIX}"

# --- code package -------------------------------------------------------------
ARTIFACTS="${PREFIX}-artifacts-${ACCOUNT}-${REGION}"
HASH="$(find src/ses_kit -name '*.py' -print0 | sort -z | xargs -0 shasum -a 256 | shasum -a 256 | cut -c1-12)"
CODE_KEY="ses-kit-${HASH}.zip"
mkdir -p build
rm -f "build/${CODE_KEY}"
(cd src && zip -qr "../build/${CODE_KEY}" ses_kit -x '*/__pycache__/*')

if ! aws s3api head-bucket --bucket "$ARTIFACTS" >/dev/null 2>&1; then
  if [ "$REGION" = us-east-1 ]; then
    run aws s3api create-bucket --bucket "$ARTIFACTS" --region "$REGION"
  else
    run aws s3api create-bucket --bucket "$ARTIFACTS" --region "$REGION" \
      --create-bucket-configuration "LocationConstraint=${REGION}"
  fi
  run aws s3api put-public-access-block --bucket "$ARTIFACTS" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  run aws s3api put-bucket-tagging --bucket "$ARTIFACTS" --tagging 'TagSet=[{Key=sample,Value=ses-kit}]'
  # This bucket holds only code packages, no mail or customer data; it still refuses plain HTTP.
  POLICY="$(printf '{"Version":"2012-10-17","Statement":[{"Sid":"DenyInsecureTransport","Effect":"Deny","Principal":"*","Action":"s3:*","Resource":["arn:aws:s3:::%s","arn:aws:s3:::%s/*"],"Condition":{"Bool":{"aws:SecureTransport":"false"}}}]}' "$ARTIFACTS" "$ARTIFACTS")"
  run aws s3api put-bucket-policy --bucket "$ARTIFACTS" --policy "$POLICY"
fi
run aws s3 cp "build/${CODE_KEY}" "s3://${ARTIFACTS}/${CODE_KEY}" --only-show-errors

# --- stacks -------------------------------------------------------------------
# Only parameters that were passed on the command line, plus values derived from other stacks, are
# handed to CloudFormation. "aws cloudformation deploy" keeps the current value of every parameter it
# is not given, so a later partial deploy never resets what an earlier one set.
if [ -n "$REPLICA_REGION" ] && want replica; then
  REPLICA_PARAMS=()
  given object-lock && REPLICA_PARAMS+=("ObjectLockMode=${LOCK}")
  given object-lock-days && REPLICA_PARAMS+=("ObjectLockDays=${LOCK_DAYS}")
  given replica-access-log-bucket && REPLICA_PARAMS+=("AccessLogBucketName=${REPLICA_ACCESS_LOG}")
  deploy_stack replica "$REPLICA_REGION" replica.yaml ${REPLICA_PARAMS[@]+"${REPLICA_PARAMS[@]}"}
fi

if want archive; then
  ARCHIVE_PARAMS=()
  if [ -n "$REPLICA_REGION" ]; then
    REPLICA_BUCKET_ARN="$(require_output "$REPLICA_REGION" "${PREFIX}-replica" ReplicaBucketArn)"
    REPLICA_KEY_ARN="$(require_output "$REPLICA_REGION" "${PREFIX}-replica" ReplicaKeyArn)"
    ARCHIVE_PARAMS+=("ReplicaBucketArn=${REPLICA_BUCKET_ARN}" "ReplicaKeyArn=${REPLICA_KEY_ARN}")
  fi
  given retention && ARCHIVE_PARAMS+=("RetentionPeriod=${RETENTION}")
  given brands && ARCHIVE_PARAMS+=("Brands=${BRANDS}")
  given identity && ARCHIVE_PARAMS+=("SendingIdentityName=${IDENTITY}")
  given suppression-scope && ARCHIVE_PARAMS+=("SuppressionScope=${SCOPE}")
  given object-lock && ARCHIVE_PARAMS+=("ObjectLockMode=${LOCK}")
  given object-lock-days && ARCHIVE_PARAMS+=("ObjectLockDays=${LOCK_DAYS}")
  given access-log-bucket && ARCHIVE_PARAMS+=("AccessLogBucketName=${ACCESS_LOG}")
  deploy_stack archive "$REGION" archive.yaml ${ARCHIVE_PARAMS[@]+"${ARCHIVE_PARAMS[@]}"}
fi

ARCHIVE_STACK="${PREFIX}-archive"
if want export; then
  # Plain assignments (not inline $(...)) so that a missing output stops the script under set -e.
  SG_ID="$(require_output "$REGION" "$ARCHIVE_STACK" ArchiveSgId)"
  HK_ID="$(require_output "$REGION" "$ARCHIVE_STACK" ArchiveHkId)"
  EXPORT_BUCKET="$(require_output "$REGION" "$ARCHIVE_STACK" ExportBucketName)"
  ARCHIVE_KEY_ARN="$(require_output "$REGION" "$ARCHIVE_STACK" KeyArn)"
  EXPORT_PARAMS=()
  given timezone && EXPORT_PARAMS+=("TimeZone=${TIMEZONE}")
  given max-results && EXPORT_PARAMS+=("MaxResults=${MAX_RESULTS}")
  given lookback-days && EXPORT_PARAMS+=("LookbackDays=${LOOKBACK_DAYS}")
  given settle-hours && EXPORT_PARAMS+=("SettleHours=${SETTLE_HOURS}")
  given alert-email && EXPORT_PARAMS+=("AlertEmail=${ALERT_EMAIL}")
  given alert-topic-key && EXPORT_PARAMS+=("AlertTopicKmsKeyId=${TOPIC_KEY}")
  given subnet-ids && EXPORT_PARAMS+=("SubnetIds=${SUBNET_IDS}" "SecurityGroupIds=${SECURITY_GROUP_IDS}")
  deploy_stack export "$REGION" export.yaml "CodeBucket=${ARTIFACTS}" "CodeKey=${CODE_KEY}" \
    "ArchiveSgId=${SG_ID}" "ArchiveHkId=${HK_ID}" "ExportBucketName=${EXPORT_BUCKET}" "KeyArn=${ARCHIVE_KEY_ARN}" \
    ${EXPORT_PARAMS[@]+"${EXPORT_PARAMS[@]}"}
fi

if want send; then
  # Messages that name no configuration set are sent through the SG one, so they are archived and evented.
  CONFIG_SG_DEFAULT="$(require_output "$REGION" "$ARCHIVE_STACK" ConfigSetSgName)"
  SEND_KEY_ARN="$(require_output "$REGION" "$ARCHIVE_STACK" KeyArn)"
  SEND_PARAMS=()
  given utilization && SEND_PARAMS+=("Utilization=${UTILIZATION}")
  given rate-cap && SEND_PARAMS+=("RateCap=${RATE_CAP}")
  given send-workers && SEND_PARAMS+=("SendWorkers=${SEND_WORKERS}")
  given dispatcher-memory && SEND_PARAMS+=("DispatcherMemoryMb=${DISPATCHER_MEMORY}")
  given access-log-bucket && SEND_PARAMS+=("AccessLogBucketName=${ACCESS_LOG}")
  given alert-email && SEND_PARAMS+=("AlertEmail=${ALERT_EMAIL}")
  given alert-topic-key && SEND_PARAMS+=("AlertTopicKmsKeyId=${TOPIC_KEY}")
  given subnet-ids && SEND_PARAMS+=("SubnetIds=${SUBNET_IDS}" "SecurityGroupIds=${SECURITY_GROUP_IDS}")
  deploy_stack send "$REGION" send.yaml "CodeBucket=${ARTIFACTS}" "CodeKey=${CODE_KEY}" \
    "ConfigurationSet=${CONFIG_SG_DEFAULT}" "KeyArn=${SEND_KEY_ARN}" ${SEND_PARAMS[@]+"${SEND_PARAMS[@]}"}
fi

if want events; then
  CONFIG_SG="$(require_output "$REGION" "$ARCHIVE_STACK" ConfigSetSgName)"
  CONFIG_HK="$(require_output "$REGION" "$ARCHIVE_STACK" ConfigSetHkName)"
  EVENTS_KEY_ARN="$(require_output "$REGION" "$ARCHIVE_STACK" KeyArn)"
  EVENTS_PARAMS=()
  given alert-email && EVENTS_PARAMS+=("AlertEmail=${ALERT_EMAIL}")
  given alert-topic-key && EVENTS_PARAMS+=("AlertTopicKmsKeyId=${TOPIC_KEY}")
  given subnet-ids && EVENTS_PARAMS+=("SubnetIds=${SUBNET_IDS}" "SecurityGroupIds=${SECURITY_GROUP_IDS}")
  deploy_stack events "$REGION" events.yaml "CodeBucket=${ARTIFACTS}" "CodeKey=${CODE_KEY}" \
    "ConfigSetSgName=${CONFIG_SG}" "ConfigSetHkName=${CONFIG_HK}" "KeyArn=${EVENTS_KEY_ARN}" \
    ${EVENTS_PARAMS[@]+"${EVENTS_PARAMS[@]}"}
fi

echo "done. Queue URLs and other outputs: aws cloudformation describe-stacks --region ${REGION} --stack-name ${PREFIX}-send"
