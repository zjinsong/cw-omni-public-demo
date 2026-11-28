"""China CloudWatch Logs -> Global (us-east-1) CloudWatch Logs forwarder.

Triggered by a CloudWatch Logs subscription filter in cn-northwest-1.
Each record is filtered (field allowlist + masking, fail-closed) and written
to the destination log group in the aws partition using credentials obtained
through IAM cross-partition identity federation (no long-term keys).
"""

import base64
import gzip
import json
import logging
import os
import re
import time

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

SOURCE_REGION = os.environ.get("SOURCE_REGION", "cn-northwest-1")
DEST_REGION = os.environ.get("DEST_REGION", "us-east-1")
DEST_ROLE_ARN = os.environ.get("DEST_ROLE_ARN", "")
DEST_LOG_GROUP = os.environ.get("DEST_LOG_GROUP", "/omni/china/ec2")
AUDIENCE = os.environ.get("AUDIENCE", "cloudwatch-omni-ingest")
SOURCE_LOG_GROUP = os.environ.get("SOURCE_LOG_GROUP", "/omni/source/ec2")

# Only these fields leave the source partition. Anything else is dropped.
ALLOWED_FIELDS = {"ts", "level", "service", "route", "method", "status",
                  "latency_ms", "trace_id", "msg", "host",
                  "version", "event", "error_code", "upstream"}
MAX_MSG_LEN = 512

MASKS = [
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "<AK>"),
    (re.compile(r"\b1[3-9]\d{9}\b"), "<PHONE>"),
    (re.compile(r"\b\d{17}[\dXx]\b"), "<ID>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<EMAIL>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<IP>"),
    (re.compile(r"\b\d{12}\b"), "<ACCOUNT>"),
]


def mask(text):
    for pattern, repl in MASKS:
        text = pattern.sub(repl, text)
    return text


def transform(message, resource=None):
    """Return the sanitized JSON string, or None to drop the record."""
    try:
        rec = json.loads(message)
    except (ValueError, TypeError):
        return None  # fail-closed: non-JSON lines are not forwarded
    if not isinstance(rec, dict):
        return None
    out = {k: v for k, v in rec.items() if k in ALLOWED_FIELDS}
    for k, v in list(out.items()):
        if isinstance(v, str):
            out[k] = mask(v)[:MAX_MSG_LEN]
        elif not isinstance(v, (int, float, bool)) and v is not None:
            del out[k]  # nested objects are not allowed
    if resource:
        # Generated from the subscription envelope, never from log content.
        attributes = dict(resource)
        if out.get('service') == os.environ.get('SERVICE_NAME','checkout'):
            attributes.update({'service.name':os.environ.get('SERVICE_NAME','checkout'),
                'service.namespace':os.environ.get('SERVICE_NAMESPACE','omni-demo'),
                'deployment.environment.name':os.environ.get('SERVICE_ENVIRONMENT','demo')})
        out["resource"] = dict(attributes, attributes=attributes)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def source_resource(payload):
    """Identify EC2 streams collected with the Agent's {instance_id} setting.

    Preserve the source partition/account/Region rather than the destination's.
    Unknown groups and non-instance streams are forwarded without enrichment.
    """
    owner = payload.get("owner", "")
    instance = payload.get("logStream", "")
    if (payload.get("logGroup") != SOURCE_LOG_GROUP
            or not re.fullmatch(r"[0-9]{12}", owner)
            or not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", instance)):
        return None
    partition = "aws-cn" if SOURCE_REGION.startswith("cn-") else (
        "aws-us-gov" if SOURCE_REGION.startswith("us-gov-") else "aws")
    return {
        "cloud.provider": "aws",
        "cloud.platform": "aws_ec2",
        "cloud.account.id": owner,
        "cloud.region": SOURCE_REGION,
        "cloud.resource_id": f"arn:{partition}:ec2:{SOURCE_REGION}:{owner}:instance/{instance}",
        "host.id": instance,
    }


# ---- cross-partition credentials, cached across invocations ----
_dest_logs = None
_dest_expiry = 0.0


def dest_logs_client():
    global _dest_logs, _dest_expiry
    if _dest_logs and time.time() < _dest_expiry - 300:
        return _dest_logs
    src_sts = boto3.client("sts", region_name=SOURCE_REGION)
    token = src_sts.get_web_identity_token(
        Audience=[AUDIENCE], SigningAlgorithm="ES384", DurationSeconds=300,
    )["WebIdentityToken"]
    dst_sts = boto3.client("sts", region_name=DEST_REGION,
                           config=Config(signature_version=UNSIGNED))
    creds = dst_sts.assume_role_with_web_identity(
        RoleArn=DEST_ROLE_ARN, RoleSessionName="cloudwatch-omni-forwarder",
        WebIdentityToken=token,
    )["Credentials"]
    _dest_logs = boto3.client(
        "logs", region_name=DEST_REGION,
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
    )
    _dest_expiry = creds["Expiration"].timestamp()
    log.info("refreshed cross-partition credentials, expire %s", creds["Expiration"])
    return _dest_logs


def put_events(client, stream, events):
    try:
        client.put_log_events(logGroupName=DEST_LOG_GROUP, logStreamName=stream,
                              logEvents=events)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        try:
            client.create_log_stream(logGroupName=DEST_LOG_GROUP, logStreamName=stream)
        except ClientError as e2:
            if e2.response["Error"]["Code"] != "ResourceAlreadyExistsException":
                raise
        client.put_log_events(logGroupName=DEST_LOG_GROUP, logStreamName=stream,
                              logEvents=events)


def lambda_handler(event, context):
    payload = json.loads(gzip.decompress(base64.b64decode(event["awslogs"]["data"])))
    if payload.get("messageType") != "DATA_MESSAGE":
        return {"skipped": payload.get("messageType")}

    resource = source_resource(payload)
    events, dropped = [], 0
    for e in payload["logEvents"]:
        msg = transform(e["message"], resource)
        if msg is None:
            dropped += 1
            continue
        events.append({"timestamp": e["timestamp"], "message": msg})
    events.sort(key=lambda x: x["timestamp"])

    stream = payload["logStream"]
    if events:
        put_events(dest_logs_client(), stream, events)
    result = {"source": f'{payload["logGroup"]}/{stream}', "received": len(payload["logEvents"]),
              "forwarded": len(events), "dropped": dropped}
    log.info(json.dumps(result))
    return result
