"""Check AWS access and deploy the Campus Energy project using AWS CLI v2."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent


def aws(cli, *arguments, capture=True, allow_empty=False):
    command = [*cli, *arguments]
    result = subprocess.run(command, text=True, stdout=subprocess.PIPE if capture else None)
    if result.returncode:
        raise SystemExit(f"AWS CLI command failed: {arguments[0]} {' '.join(arguments[1:2])}")
    if not capture:
        return None
    if allow_empty and not result.stdout.strip():
        return {}
    return json.loads(result.stdout)


def network(cli, vpc_id, subnet_ids):
    if vpc_id is None:
        vpcs = aws(cli, "ec2", "describe-vpcs", "--filters", "Name=is-default,Values=true")["Vpcs"]
        if not vpcs:
            raise SystemExit("No default VPC in this region. Pass --vpc-id for an existing VPC.")
        vpc_id = vpcs[0]["VpcId"]

    subnets = aws(cli, "ec2", "describe-subnets", "--filters", f"Name=vpc-id,Values={vpc_id}")["Subnets"]
    routes = aws(cli, "ec2", "describe-route-tables", "--filters", f"Name=vpc-id,Values={vpc_id}")["RouteTables"]
    main_table = None
    explicit_tables = {}
    for table in routes:
        for association in table["Associations"]:
            if association.get("Main"):
                main_table = table
            if association.get("SubnetId"):
                explicit_tables[association["SubnetId"]] = table

    public = []
    for subnet in subnets:
        if subnet["State"] != "available" or subnet.get("Ipv6Native"):
            continue
        table = explicit_tables.get(subnet["SubnetId"], main_table)
        if table and any(
            route.get("DestinationCidrBlock") == "0.0.0.0/0"
            and route.get("GatewayId", "").startswith("igw-")
            and route.get("State") == "active"
            for route in table["Routes"]
        ):
            public.append(subnet)
    public.sort(key=lambda subnet: (subnet["AvailabilityZone"], subnet["SubnetId"]))
    valid_ids = {subnet["SubnetId"] for subnet in public}
    if subnet_ids and not set(subnet_ids) <= valid_ids:
        raise SystemExit("Every selected subnet must be available in the chosen VPC with an active IPv4 route to an internet gateway.")

    if not subnet_ids:
        # Pick one subnet in each Availability Zone to give Auto Scaling a choice.
        by_zone = {}
        for subnet in public:
            by_zone.setdefault(subnet["AvailabilityZone"], subnet["SubnetId"])
        subnet_ids = list(by_zone.values())
    if not subnet_ids:
        raise SystemExit("No public IPv4 subnets found in the selected VPC.")
    return vpc_id, subnet_ids


def outputs(cli, stack):
    result = aws(cli, "cloudformation", "describe-stacks", "--stack-name", stack)
    return {item["OutputKey"]: item["OutputValue"] for item in result["Stacks"][0]["Outputs"]}


def deploy(cli, args, vpc, subnets):
    token = os.environ.get("CAMPUS_ENERGY_TOKEN", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{24,128}", token):
        raise SystemExit("Set CAMPUS_ENERGY_TOKEN to a 24–128 character URL-safe demo token.")
    bucket = args.artifact_bucket
    if bucket is None:
        artifact_stack = f"{args.stack}-artifacts"
        aws(cli, "cloudformation", "deploy", "--stack-name", artifact_stack,
            "--template-file", str(ROOT / "infra" / "artifacts.yaml"), "--no-fail-on-empty-changeset",
            capture=False)
        bucket = outputs(cli, artifact_stack)["ArtifactBucket"]

    artifact = Path(subprocess.check_output(
        [sys.executable, str(ROOT / "scripts" / "package.py")], text=True,
    ).strip())
    key = f"{args.stack}/{artifact.name}"
    aws(cli, "s3", "cp", str(artifact), f"s3://{bucket}/{key}", capture=False)
    values = {
        "VpcId": vpc, "PublicSubnetIds": ",".join(subnets), "ArtifactBucket": bucket,
        "ArtifactKey": key, "DemoToken": token,
    }
    if args.max_workers is not None:
        values["MaxWorkers"] = str(args.max_workers)
    if args.worker_delay is not None:
        values["WorkerDelaySeconds"] = str(args.worker_delay)
    if args.custom_worker_ami is not None:
        values["CustomWorkerAmi"] = args.custom_worker_ami
    with TemporaryDirectory(prefix="campus-energy-") as directory:
        parameters = Path(directory) / "parameters.json"
        parameters.write_text(json.dumps([
            {"ParameterKey": key, "ParameterValue": value} for key, value in values.items()
        ]))
        aws(cli, "cloudformation", "deploy", "--stack-name", args.stack,
            "--template-file", str(ROOT / "infra" / "stack.yaml"), "--capabilities", "CAPABILITY_IAM",
            "--parameter-overrides", f"file://{parameters}", "--no-fail-on-empty-changeset", capture=False)
    print(json.dumps(outputs(cli, args.stack), indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deploy", action="store_true", help="Create or update the AWS stacks")
    parser.add_argument("--profile", help="AWS CLI profile")
    parser.add_argument("--region", help="AWS deployment region")
    parser.add_argument("--stack", default="campus-energy")
    parser.add_argument("--vpc-id", help="Use an existing VPC instead of the regional default")
    parser.add_argument("--subnet-ids", nargs="+", help="Use specific public subnets")
    parser.add_argument("--artifact-bucket", help="Use an existing private SSE-S3 bucket in the deployment region")
    parser.add_argument("--max-workers", type=int, choices=range(1, 6))
    parser.add_argument("--worker-delay", type=int, metavar="SECONDS")
    parser.add_argument("--custom-worker-ami")
    args = parser.parse_args()
    if args.worker_delay is not None and not 0 <= args.worker_delay <= 30:
        parser.error("--worker-delay must be between 0 and 30 seconds")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,117}", args.stack):
        parser.error("--stack must begin with a letter and use up to 118 ASCII letters, digits, or hyphens")
    executable = shutil.which("aws")
    if not executable:
        raise SystemExit("AWS CLI is missing. Run this script in AWS CloudShell or install AWS CLI v2.")
    cli = [executable, "--no-cli-pager", "--output", "json"]
    if args.profile:
        cli.extend(["--profile", args.profile])
    region = args.region or os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
    if not region:
        region = subprocess.run([*cli, "configure", "get", "region"], capture_output=True, text=True).stdout.strip()
    if not region:
        parser.error("Use --region or set a default AWS region")
    cli.extend(["--region", region])
    identity = aws(cli, "sts", "get-caller-identity")
    vpc, subnets = network(cli, args.vpc_id, args.subnet_ids)
    aws(cli, "cloudformation", "validate-template", "--template-body", f"file://{ROOT / 'infra' / 'stack.yaml'}")
    print(f"AWS preflight passed for account ending in {identity['Account'][-4:]} in {region}.", flush=True)
    print(f"VPC {vpc}, subnets {', '.join(subnets)}.", flush=True)
    if args.deploy:
        deploy(cli, args, vpc, subnets)


if __name__ == "__main__":
    main()
