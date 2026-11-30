"""Preview or clear Campus Energy demo data and app users from one existing stack."""

import argparse
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import sleep

from deploy import aws

DATA_PREFIXES = ("raw/", "reports/", "analytics/")
QUEUE_ATTRIBUTES = (
    "ApproximateNumberOfMessages",
    "ApproximateNumberOfMessagesNotVisible",
    "ApproximateNumberOfMessagesDelayed",
)


def stack_resources(cli, stack):
    result = aws(cli, "cloudformation", "list-stack-resources", "--stack-name", stack)
    resources = {item["LogicalResourceId"]: item for item in result["StackResourceSummaries"]}
    expected = {
        "Jobs": "AWS::DynamoDB::Table", "DataBucket": "AWS::S3::Bucket",
        "JobQueue": "AWS::SQS::Queue", "DeadLetterQueue": "AWS::SQS::Queue",
        "PortalUsers": "AWS::Cognito::UserPool",
    }
    targets = {}
    for name, resource_type in expected.items():
        if name == "PortalUsers" and name not in resources:
            continue
        item = resources.get(name, {})
        if item.get("ResourceType") != resource_type or not item.get("PhysicalResourceId"):
            raise SystemExit(f"Cannot identify {name} in {stack}.")
        targets[name] = item["PhysicalResourceId"]
    return targets


def queue_counts(cli, url):
    result = aws(cli, "sqs", "get-queue-attributes", "--queue-url", url,
                 "--attribute-names", *QUEUE_ATTRIBUTES)
    return sum(int(result["Attributes"][attribute]) for attribute in QUEUE_ATTRIBUTES)


def collect(cli, targets):
    table = targets["Jobs"]
    bucket = targets["DataBucket"]
    keys = aws(cli, "dynamodb", "scan", "--table-name", table,
               "--projection-expression", "job_id", "--consistent-read")["Items"]
    objects = []
    versioning = aws(cli, "s3api", "get-bucket-versioning", "--bucket", bucket, "--query", "{Status:Status}")
    for prefix in DATA_PREFIXES:
        if versioning["Status"] in {"Enabled", "Suspended"}:
            page = aws(cli, "s3api", "list-object-versions", "--bucket", bucket, "--prefix", prefix)
            for kind in ("Versions", "DeleteMarkers"):
                objects.extend({"Key": entry["Key"], "VersionId": entry["VersionId"]} for entry in page.get(kind, []))
        else:
            page = aws(cli, "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix)
            objects.extend({"Key": entry["Key"]} for entry in page.get("Contents", []))
    pool = targets.get("PortalUsers")
    users = aws(cli, "cognito-idp", "list-users", "--user-pool-id", pool)["Users"] if pool else []
    return keys, objects, users


def clear(cli, targets, keys, objects, users):
    with TemporaryDirectory(prefix="campus-energy-reset-") as directory:
        payload = Path(directory) / "request.json"
        table = targets["Jobs"]
        for index in range(0, len(keys), 25):
            items = {table: [{"DeleteRequest": {"Key": key}} for key in keys[index:index + 25]]}
            for retry in range(6):
                payload.write_text(json.dumps(items))
                result = aws(cli, "dynamodb", "batch-write-item", "--request-items", f"file://{payload}")
                items = result.get("UnprocessedItems", {})
                if not items:
                    break
                sleep(0.2 * 2 ** retry)
            if items:
                raise SystemExit("DynamoDB still has unprocessed deletes. Run the reset again to finish.")

        for index in range(0, len(objects), 1_000):
            payload.write_text(json.dumps({"Objects": objects[index:index + 1_000], "Quiet": True}))
            # In quiet mode the CLI can emit no output when every delete succeeds.
            result = aws(cli, "s3api", "delete-objects", "--bucket", targets["DataBucket"],
                         "--delete", f"file://{payload}", allow_empty=True)
            if result.get("Errors"):
                raise SystemExit(f"S3 reported {len(result['Errors'])} errors. Check bucket permissions and retry.")

    for user in users:
        aws(cli, "cognito-idp", "admin-delete-user", "--user-pool-id", targets["PortalUsers"],
            "--username", user["Username"], capture=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile")
    parser.add_argument("--region", required=True)
    parser.add_argument("--stack", default="campus-energy")
    parser.add_argument("--apply", action="store_true", help="Permanently delete the listed project data")
    args = parser.parse_args()
    executable = shutil.which("aws")
    if not executable:
        parser.error("AWS CLI v2 is required.")
    cli = [executable, "--region", args.region, "--output", "json", "--no-cli-pager"]
    if args.profile:
        cli.extend(["--profile", args.profile])
    targets = stack_resources(cli, args.stack)
    queued = sum(queue_counts(cli, targets[name]) for name in ("JobQueue", "DeadLetterQueue"))
    keys, objects, users = collect(cli, targets)
    print(f"{args.stack} in {args.region}: {len(keys)} table rows, {len(objects)} S3 object versions, "
          f"{len(users)} portal accounts, {queued} queued or in-flight messages.", flush=True)
    if not args.apply:
        return
    if queued or any(queue_counts(cli, targets[name]) for name in ("JobQueue", "DeadLetterQueue")):
        raise SystemExit("The project queues still have work. Wait for the workers to finish, then retry the reset.")
    clear(cli, targets, keys, objects, users)
    remaining = collect(cli, targets)
    if any(remaining):
        raise SystemExit("Some project data is still visible. Run the preview again to check what remains.")
    print("Reset verified. The application infrastructure is ready for fresh demo data.")


if __name__ == "__main__":
    main()
