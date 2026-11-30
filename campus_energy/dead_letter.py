"""Record exhausted jobs when SQS moves their messages to the dead-letter queue."""

import json
import logging
import os

import boto3

from .service import timestamp

log = logging.getLogger(__name__)


def handler(event, _context):
    table = boto3.resource("dynamodb").Table(os.environ["JOB_TABLE"])
    failures = []
    for record in event["Records"]:
        try:
            message = json.loads(record["body"])
            job_id = message["job_id"]
            table.update_item(
                Key={"job_id": job_id},
                ConditionExpression="attribute_exists(job_id) AND raw_key = :raw AND #status <> :completed AND #status <> :failed",
                UpdateExpression="SET #status = :failed, #error = :error, updated_at = :updated",
                ExpressionAttributeNames={"#status": "status", "#error": "error"},
                ExpressionAttributeValues={
                    ":raw": message["raw_key"], ":completed": "COMPLETED", ":failed": "FAILED",
                    ":updated": timestamp(),
                    ":error": "The worker could not finish this job after several attempts.",
                },
            )
            log.warning("Job %s exhausted its worker retries", job_id)
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            continue
        except (KeyError, TypeError, ValueError):
            log.exception("Invalid dead-letter message %s", record["messageId"])
        except Exception:
            log.exception("Could not update job from dead-letter message")
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
