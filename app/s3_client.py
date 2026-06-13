"""Shared boto3 S3 client — reads endpoint + credentials from env vars."""

import os

import boto3


def make_s3():
    return boto3.client(
        "s3",
        endpoint_url=os.getenv("AWS_ENDPOINT_URL", "http://localhost:4566"),
        region_name=os.getenv("AWS_DEFAULT_REGION", "us-east-1"),
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "test"),
    )


CUR_BUCKET      = os.getenv("CUR_BUCKET", "cur-bucket")
PLATFORM_BUCKET = os.getenv("PLATFORM_BUCKET", "platform-bucket")
