#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Delete every object version in a bucket that this kit created.

Refuses unless the bucket name starts with "<prefix>-" and the bucket is tagged
sample=ses-kit. Objects under Object Lock cannot be deleted; that is reported, not forced.
"""
import argparse
import sys

from botocore.exceptions import ClientError


def empty_bucket(s3, bucket, prefix, yes=False):
    if not bucket.startswith(prefix + "-"):
        raise SystemExit("refusing: %s does not start with %s-" % (bucket, prefix))
    try:
        tag_set = s3.get_bucket_tagging(Bucket=bucket)["TagSet"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != "NoSuchTagSet":
            raise
        tag_set = []
    tags = {t["Key"]: t["Value"] for t in tag_set}
    if tags.get("sample") != "ses-kit":
        raise SystemExit("refusing: %s is not tagged sample=ses-kit" % bucket)
    deleted = 0
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket):
        batch = [{"Key": v["Key"], "VersionId": v["VersionId"]} for v in page.get("Versions", []) + page.get("DeleteMarkers", [])]
        if not batch:
            continue
        if not yes:
            deleted += len(batch)
            continue
        response = s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
        if response.get("Errors"):
            first = response["Errors"][0]
            raise SystemExit("could not delete %s (%s): %s" % (first.get("Key"), first.get("Code"), first.get("Message")))
        deleted += len(batch)
    return deleted


def main(argv=None):
    parser = argparse.ArgumentParser(description="Empty a bucket created by the SES kit.")
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", required=True, help="the --prefix the kit was deployed with")
    parser.add_argument("--region", default=None)
    parser.add_argument("--yes", action="store_true", help="really delete; without it only count")
    args = parser.parse_args(argv)
    import boto3

    count = empty_bucket(boto3.Session(region_name=args.region).client("s3"), args.bucket, args.prefix, args.yes)
    print("%s %d object versions in %s" % ("deleted" if args.yes else "would delete", count, args.bucket))
    return 0


if __name__ == "__main__":
    sys.exit(main())
