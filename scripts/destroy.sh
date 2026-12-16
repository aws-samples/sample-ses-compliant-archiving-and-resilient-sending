#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Delete the SES kit stacks. Only stacks tagged sample=ses-kit are touched.
# Retained by the templates on purpose (they hold compliance data): the export, replica and payload
# buckets, the KMS keys, the exporter state table and the two Mail Manager archives. --include-data
# removes the ones this kit created (tagged sample=ses-kit), after you have copied what you need.
# The artifacts bucket is not part of any stack; --include-data removes it too.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: scripts/destroy.sh --region REGION (--yes | --dry-run) [options]

  --region REGION          Region of the SES account (required)
  --replica-region REGION  Region of the replica stack, if you deployed one
  --prefix NAME            Prefix used at deploy time (default: sampletest)
  --include-data           Also delete the retained buckets, the two Mail Manager archives (and the mail
                           in them), the state table and the artifacts bucket, and schedule the KMS keys
                           for deletion in 7 days (the shortest allowed)
  --yes                    Really delete
  --dry-run                Print what would be deleted
  -h, --help               Show this help

Buckets under COMPLIANCE Object Lock cannot be emptied until their retention ends; the script
reports them and continues.
USAGE
}

PREFIX="sampletest"; REGION=""; REPLICA_REGION=""; INCLUDE_DATA=0; YES=0; DRY_RUN=0
die() { echo "error: $*" >&2; exit 2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="${2:?}"; shift 2 ;;
    --region) REGION="${2:?}"; shift 2 ;;
    --replica-region) REPLICA_REGION="${2:?}"; shift 2 ;;
    --include-data) INCLUDE_DATA=1; shift ;;
    --yes) YES=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

[ -n "$REGION" ] || { usage >&2; die "--region is required"; }
[[ "$PREFIX" =~ ^[a-z][a-z0-9-]{2,20}$ ]] || die "--prefix must match ^[a-z][a-z0-9-]{2,20}\$"
[ "$YES" = 1 ] || [ "$DRY_RUN" = 1 ] || die "pass --yes to delete or --dry-run to see the plan"

cd "$(dirname "$0")/.."
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"

run() {
  if [ "$YES" = 1 ] && [ "$DRY_RUN" = 0 ]; then
    "$@"
  else
    printf '+'; printf ' %q' "$@"; printf '\n'
  fi
}

tagged() {  # region stack -> 0 when the stack exists and carries sample=ses-kit
  local value
  value="$(aws cloudformation describe-stacks --region "$1" --stack-name "$2" \
    --query "Stacks[0].Tags[?Key=='sample'].Value | [0]" --output text 2>/dev/null || true)"
  [ "$value" = "ses-kit" ]
}

stack_output() {
  aws cloudformation describe-stacks --region "$1" --stack-name "$2" \
    --query "Stacks[0].Outputs[?OutputKey=='$3'].OutputValue" --output text 2>/dev/null || true
}

FAILED_STACKS=0

report_failed_stack() {  # region stack
  local status reason
  status="$(aws cloudformation describe-stacks --region "$1" --stack-name "$2" \
    --query "Stacks[0].StackStatus" --output text 2>/dev/null || true)"
  reason="$(aws cloudformation describe-stack-events --region "$1" --stack-name "$2" \
    --query "StackEvents[?contains(ResourceStatus, 'FAILED')].[LogicalResourceId, ResourceStatusReason] | [0]" \
    --output text 2>/dev/null || true)"
  echo "error: stack $2 did not delete (status: ${status:-unknown}); latest failure: ${reason:-unknown}" >&2
}

delete_stack() {  # region name
  if tagged "$1" "${PREFIX}-$2"; then
    run aws cloudformation delete-stack --region "$1" --stack-name "${PREFIX}-$2"
    if [ "$YES" = 1 ] && [ "$DRY_RUN" = 0 ]; then
      # A stack that ends in DELETE_FAILED must not stop the remaining stacks from being deleted.
      if ! aws cloudformation wait stack-delete-complete --region "$1" --stack-name "${PREFIX}-$2"; then
        report_failed_stack "$1" "${PREFIX}-$2"
        FAILED_STACKS=$((FAILED_STACKS + 1))
      fi
    fi
  else
    echo "skip ${PREFIX}-$2: not found or not tagged sample=ses-kit"
  fi
}

resource_tag() {  # prints the value of the sample tag of a KMS key or DynamoDB table, or nothing
  case "$1" in
    kms) aws kms list-resource-tags --region "$2" --key-id "$3" \
           --query "Tags[?TagKey=='sample'].TagValue | [0]" --output text 2>/dev/null || true ;;
    dynamodb) aws dynamodb list-tags-of-resource --region "$2" --resource-arn "$3" \
           --query "Tags[?Key=='sample'].Value | [0]" --output text 2>/dev/null || true ;;
  esac
}

schedule_key_deletion() {  # region key-id
  if [ -z "$2" ] || [ "$2" = None ]; then return 0; fi
  if [ "$(resource_tag kms "$1" "$2")" = "ses-kit" ]; then
    run aws kms schedule-key-deletion --region "$1" --key-id "$2" --pending-window-in-days 7
  else
    echo "skip KMS key $2 in $1: not tagged sample=ses-kit"
  fi
}

drop_archive() {  # region archive-name: delete a Mail Manager archive that carries sample=ses-kit
  local id ids count arn tag
  # list-archives is paginated and --output text prints one line per page (None for a page without a
  # match; several matches in one page are tab separated). Keep the distinct ids and drop the rest.
  ids="$(aws mailmanager list-archives --region "$1" \
    --query "Archives[?ArchiveName=='$2'].ArchiveId" --output text 2>/dev/null \
    | tr '\t' '\n' | awk '$1 != "" && $1 != "None" && !seen[$1]++ { print $1 }' || true)"
  count="$(printf '%s\n' "$ids" | awk 'NF' | wc -l | tr -d ' ')"
  if [ "$count" -eq 0 ]; then
    echo "skip archive $2: not found"
    return 0
  fi
  if [ "$count" -gt 1 ]; then
    echo "skip archive $2: $count archives have this name; delete the right one by hand"
    return 0
  fi
  id="$(printf '%s\n' "$ids" | sed -n 1p)"
  arn="$(aws mailmanager get-archive --region "$1" --archive-id "$id" --query ArchiveArn --output text 2>/dev/null || true)"
  tag=""
  if [ -n "$arn" ] && [ "$arn" != None ]; then
    tag="$(aws mailmanager list-tags-for-resource --region "$1" --resource-arn "$arn" \
      --query "Tags[?Key=='sample'].Value | [0]" --output text 2>/dev/null || true)"
  fi
  if [ "$tag" = "ses-kit" ]; then
    run aws mailmanager delete-archive --region "$1" --archive-id "$id" || echo "kept archive $2 (could not be deleted)"
  else
    echo "skip archive $2: not tagged sample=ses-kit"
  fi
}

drop_state_table() {  # region table-name
  local arn
  arn="$(aws dynamodb describe-table --region "$1" --table-name "$2" --query Table.TableArn --output text 2>/dev/null || true)"
  if [ -n "$arn" ] && [ "$arn" != None ] && [ "$(resource_tag dynamodb "$1" "$arn")" = "ses-kit" ]; then
    run aws dynamodb delete-table --region "$1" --table-name "$2"
  else
    echo "skip table $2: not found or not tagged sample=ses-kit"
  fi
}

# Collect what the stacks retain before the stacks go away.
STATE_TABLE=""
if tagged "$REGION" "${PREFIX}-export"; then
  STATE_TABLE="$(stack_output "$REGION" "${PREFIX}-export" StateTableName)"
fi
ARCHIVE_KEY="$(aws kms describe-key --region "$REGION" --key-id "alias/${PREFIX}-archive" \
  --query KeyMetadata.KeyId --output text 2>/dev/null || true)"
REPLICA_KEY=""
if [ -n "$REPLICA_REGION" ]; then
  REPLICA_KEY="$(aws kms describe-key --region "$REPLICA_REGION" --key-id "alias/${PREFIX}-replica" \
    --query KeyMetadata.KeyId --output text 2>/dev/null || true)"
fi

delete_stack "$REGION" events
delete_stack "$REGION" send
delete_stack "$REGION" export
delete_stack "$REGION" archive
if [ -n "$REPLICA_REGION" ]; then delete_stack "$REPLICA_REGION" replica; fi

if [ "$INCLUDE_DATA" = 1 ]; then
  drop_bucket() {  # region bucket
    if ! aws s3api head-bucket --region "$1" --bucket "$2" >/dev/null 2>&1; then return 0; fi
    local flag=()
    if [ "$YES" = 1 ] && [ "$DRY_RUN" = 0 ]; then flag=(--yes); fi
    if python3 scripts/empty_bucket.py --region "$1" --bucket "$2" --prefix "$PREFIX" ${flag[@]+"${flag[@]}"}; then
      run aws s3api delete-bucket --region "$1" --bucket "$2"
    else
      echo "kept $2 (could not be emptied)"
    fi
  }
  drop_bucket "$REGION" "${PREFIX}-export-${ACCOUNT}-${REGION}"
  drop_bucket "$REGION" "${PREFIX}-payloads-${ACCOUNT}-${REGION}"
  drop_bucket "$REGION" "${PREFIX}-artifacts-${ACCOUNT}-${REGION}"
  if [ -n "$REPLICA_REGION" ]; then drop_bucket "$REPLICA_REGION" "${PREFIX}-replica-${ACCOUNT}-${REPLICA_REGION}"; fi
  if [ -n "$STATE_TABLE" ] && [ "$STATE_TABLE" != None ]; then drop_state_table "$REGION" "$STATE_TABLE"; fi
  drop_archive "$REGION" "${PREFIX}-sg"
  drop_archive "$REGION" "${PREFIX}-hk"
  schedule_key_deletion "$REGION" "$ARCHIVE_KEY"
  if [ -n "$REPLICA_REGION" ]; then schedule_key_deletion "$REPLICA_REGION" "$REPLICA_KEY"; fi
fi
if [ "$FAILED_STACKS" -gt 0 ]; then
  echo "done, but ${FAILED_STACKS} stack(s) could not be deleted" >&2
  exit 1
fi
echo "done"
