# Campus Energy Analytics

Technicians and simulated smart meters send energy readings to a REST API. The API stores each batch in Amazon S3 and queues a job in Amazon SQS. An EC2 worker generates hourly totals and a peak-interval report. Supervisors can browse every site's submissions and graph the individual readings.

## Architecture

```mermaid
flowchart LR
    Portal[Technician and supervisor portal] --> Cognito[Amazon Cognito]
    Portal --> Gateway[Amazon API Gateway]
    Simulator[Python smart-meter simulator] --> Gateway
    Gateway --> API[AWS Lambda]
    API --> DB[(Amazon DynamoDB)]
    API --> Data[(Amazon S3)]
    API --> Queue[Amazon SQS]
    Queue --> Workers[Amazon EC2 Auto Scaling workers]
    Queue --> DLQ[Dead-letter queue]
    Workers --> DB
    Workers --> Data
    Queue -. Backlog metric .-> Monitoring[Amazon CloudWatch]
    Monitoring -. Scaling policy .-> Workers
```

The API validates batches and reserves time slots in DynamoDB before enqueueing work. DynamoDB also stores job status and ownership. CloudFormation defines the infrastructure. The optional PySpark job in `analytics/` summarizes daily readings by location.

## Run locally

Python 3.11 or later is enough for the local demo. Run this from the project directory.

```bash
python3 -m campus_energy.local
```

Open [the local dashboard](http://127.0.0.1:8000), select **Try technician**, choose a location, then use **Fill & submit sample**. Sign out and select **Try supervisor** to review submissions from all sites. Local demo roles use in-memory data. You can submit more jobs from another terminal.

```bash
python3 -m campus_energy.simulator --jobs 4
python3 -m unittest discover -s tests
```

The local mode uses a single worker and in-memory storage. Restarting clears its data. The AWS deployment exercises IAM, SQS retries, and EC2 scaling.

## Deploy to AWS

Use AWS CLI v2 with an authorized profile, or open CloudShell from the AWS Console and upload the project source ZIP through **Actions → Upload file**. CloudShell already uses your console session and has the AWS CLI installed. Unzip the project and run the commands below from its root. [CloudShell upload instructions](https://docs.aws.amazon.com/cloudshell/latest/userguide/multiple-files-upload-download.html)

```bash
python3 scripts/deploy.py
```

This preflight checks your AWS sign-in, finds public subnets in the selected region's default VPC, and calls CloudFormation template validation. It only performs read and validation operations and does not verify all deployment permissions. Pass `--region` to select another region or `--vpc-id` to use an existing VPC other than the default. Workers use the selected subnets for outbound HTTPS and have no inbound security group rules.

When ready to create AWS resources, run:

```bash
export CAMPUS_ENERGY_TOKEN="$(python3 -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
python3 scripts/deploy.py --deploy
```

The deployment creates a private package bucket and the application stack. To reuse a private SSE-S3 bucket in the same region, pass `--artifact-bucket NAME`. The script prints the dashboard URL, Cognito user pool ID, and infrastructure outputs. For an existing stack, use the same profile, region, and stack name so CloudFormation updates the current application and retains its readings. Keep the same demo token for the simulator. The application keeps an EC2 worker running while deployed.

### Sign up and use the portal

Open `DashboardUrl` and choose **Create account**. Enter a username and password and choose **Technician** or **Supervisor**. Sign in with the credentials you chose.

- **Technician** can select a campus location, submit readings, and track their own submissions and reports. **Fill & submit sample** generates six consecutive hourly readings at a random start time and submits them. If that time overlaps a submitted reading, it tries another date.
- **Supervisor** can filter and review submissions across campus, including simulator and historical submissions. Submission lists show the reading start and end in UTC.
- The header switches between **Dark theme** and **Bright theme**. The browser remembers the choice.

The portal rejects overlapping readings for the same location and UTC interval across account and simulator submissions. Technicians can submit either 15-minute or hourly intervals. Your account's AWS Cognito administrator can reset a forgotten password. Use synthetic readings because registration is open to either role.

### Simulate smart meters

Leave the supervisor dashboard open. In a terminal where `CAMPUS_ENERGY_TOKEN` is exported, run:

```bash
python3 -m campus_energy.simulator --url "$dashboard_url" --jobs 4 --concurrency 1 --interval 4
```

Set `dashboard_url` to the printed `DashboardUrl` first. This submits one day of generated readings for each of four locations, with four seconds between submissions. Without an explicit `--date`, the simulator tries later dates when the same location and intervals already exist. Choose **Refresh** in **All location submissions**, filter by location if needed, and open a row to see the values graphed across the day. Omit `--interval` to send a burst for the Auto Scaling demo.

## Demonstrate the cloud concepts

1. **Normal flow.** Sign in as a technician, fill and submit a sample batch, and watch its status and graph appear. Sign in as a supervisor and open the same batch from **All location submissions**.
2. **Elasticity.** Confirm the first instance is processing jobs, then run `python3 -m campus_energy.simulator --url "$dashboard_url" --jobs 90 --concurrency 8` after setting `dashboard_url` to the stack’s dashboard URL. Watch `ApproximateNumberOfMessagesVisible` and `GroupInServiceInstances` in CloudWatch. The stack starts with one worker and scales to at most three by default. For a baseline, deploy with `--deploy --max-workers 1` and repeat the workload with the same seed on fresh dates. Compare queue delay and instance-minutes. [AWS scaling policy guide](https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-target-tracking-metric-math.html)
3. **Worker recovery.** For this run, deploy with `--deploy --worker-delay 30` so you have time to see `PROCESSING` and terminate the worker in the EC2 console. The Auto Scaling group replaces the instance, and SQS makes the unacknowledged job available after its 120-second visibility timeout. Reports use a stable key per job, so retries converge on one result. After four unsuccessful receives, SQS moves the message to the dead-letter queue. A Lambda consumer records `FAILED` in DynamoDB and logs the job ID. [AWS visibility timeout guide](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html)
4. **AMI bundling.** Launch a separate Amazon Linux 2023 x86_64 build instance and run `scripts/bake-worker-dependencies.sh` as root. Create an EBS-backed AMI from that instance, wait until it is available, and update the stack with `--deploy --custom-worker-ami ami-...`. Show the AMI ID on the replacement workers. The stack uses the standard Amazon Linux 2023 AMI until you supply the custom one. [AWS AMI creation guide](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/creating-an-ami-ebs.html)

## Run campus-wide analytics

The worker produces a report for one batch. The Spark job groups a full day of 15-minute readings by building and writes daily totals to an output prefix in S3. It counts a building and timestamp once, using the highest reading if replayed demo batches disagree.

Upload `analytics/daily.py` to the artifact bucket. Create a Spark application in EMR Serverless and submit the uploaded script with the following arguments, replacing the bucket name and date with values from your run.

```text
--input s3://DATA_BUCKET/raw/2026-01-01/
--output s3://DATA_BUCKET/analytics/2026-01-01/
```

Use a runtime role that can list the input/output prefixes, read the script and raw objects, and write and delete objects in the analytics output prefix. Use a dedicated output prefix because the Spark job replaces its previous output. [AWS EMR Serverless setup guide](https://docs.aws.amazon.com/emr/latest/EMR-Serverless-UserGuide/getting-started.html)

## API

| Method and path | Result |
| --- | --- |
| `GET /` | Dashboard page |
| `GET /portal/jobs` | Lists jobs visible to the signed-in role, with optional `building` and `cursor` |
| `POST /portal/jobs` | Accepts readings from a signed-in technician and returns a job ID |
| `GET /portal/jobs/{id}/readings` | Returns the batch's original interval readings |
| `GET /portal/jobs/{id}/report` | Returns the completed hourly report |
| `POST /portal/accounts` | Creates an account of either role when called by a supervisor |
| `POST /jobs` | Accepts simulated meter jobs using the simulator bearer token |

The browser uses a Cognito access token on `/portal/*`. The simulator token can submit and inspect simulator jobs. For safe submission retries, send the same UUID in `Idempotency-Key` and the same batch. All readings within one job cover one UTC date.

## Clean up after the demo

To clear old demo readings and portal accounts before starting over, pause submissions and run the reset preview. Run it again with `--apply` to delete the listed data. The command derives its targets from the application stack and waits for you to retry if either project queue still has work. It clears the job table and the `raw/`, `reports/`, and `analytics/` objects in the project's data bucket, plus users in the project's Cognito pool if it exists.

```bash
python3 scripts/reset_demo.py --profile campus-energy --region ap-south-1
python3 scripts/reset_demo.py --profile campus-energy --region ap-south-1 --apply
```

Delete the CloudFormation stack when the demo is complete. The stack deliberately retains the data bucket. After exporting anything needed for submission, remove demo objects and the retained bucket if it is no longer needed. Remove the uploaded code artifacts before deleting the `campus-energy-artifacts` stack if the script created it. Remove any separate AMI build instance and AMI snapshots, and any EMR application created for the project.
