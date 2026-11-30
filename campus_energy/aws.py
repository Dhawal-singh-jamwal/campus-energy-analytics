"""AWS storage and queue adapters."""

import json
import os
import time

import boto3
from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from .accounts import AccountConflict, AuthError, GROUPS
from .core import reading_slots
from .service import ObjectNotFound, ReadingConflict, SubmissionBusy, timestamp


class AwsStore:
    def __init__(self):
        self.s3 = boto3.client("s3")
        self.sqs = boto3.client("sqs")
        self.table = boto3.resource("dynamodb").Table(os.environ["JOB_TABLE"])
        self.bucket = os.environ["DATA_BUCKET"]
        self.queue_url = os.environ["QUEUE_URL"]

    def reserve_job(self, job, slots):
        self.check_legacy_readings(job, slots)
        key = f'slots#{job["building"]}#{job["date"]}'
        serializer = TypeSerializer()
        names = {f"#s{index}": slot for index, slot in enumerate(slots)}
        actions = [
            {"Put": {
                "TableName": self.table.name,
                "Item": {name: serializer.serialize(value) for name, value in job.items()},
                "ConditionExpression": "attribute_not_exists(job_id)",
            }},
            {"Update": {
                "TableName": self.table.name,
                "Key": {"job_id": {"S": key}},
                "ConditionExpression": " AND ".join(f"attribute_not_exists({name})" for name in names),
                "UpdateExpression": "SET " + ", ".join(f"{name} = :claimed" for name in names),
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {":claimed": {"BOOL": True}},
            }},
        ]
        dynamodb = boto3.client("dynamodb")
        for attempt in range(3):
            try:
                dynamodb.transact_write_items(TransactItems=actions)
                return job
            except dynamodb.exceptions.TransactionCanceledException as error:
                existing = self.get_job(job["job_id"])
                if existing is not None:
                    return existing
                occupied = self.get_job(key) or {}
                for slot, instant in slots.items():
                    if occupied.get(slot):
                        raise ReadingConflict(instant) from None
                reasons = {reason.get("Code") for reason in error.response.get("CancellationReasons", [])}
                if not reasons <= {"None", "TransactionConflict", "ProvisionedThroughputExceeded", "ThrottlingError"}:
                    raise
                if attempt < 2:
                    time.sleep(0.05 * 2 ** attempt)
        raise SubmissionBusy

    def check_legacy_readings(self, job, slots):
        # Existing batches predate reservations. Check their S3 readings in the same
        # location and UTC day before relying on the transactional guard for new work.
        legacy = Attr("slot_guard").not_exists()
        read_page = self.table.query
        params = {
            "IndexName": "LocationDate",
            "KeyConditionExpression": Key("building").eq(job["building"]) & Key("date").eq(job["date"]),
            "FilterExpression": legacy,
        }
        while True:
            try:
                page = read_page(**params)
            except ClientError as error:
                details = error.response["Error"]
                message = details["Message"].lower()
                if (
                    "IndexName" not in params
                    or details["Code"] != "ValidationException"
                    or not ("backfilling" in message or "specified index" in message)
                ):
                    raise
                # Restart pagination against the base table while the index is being built.
                read_page = self.table.scan
                params = {
                    "ConsistentRead": True,
                    "FilterExpression": (
                        legacy & Attr("building").eq(job["building"]) & Attr("date").eq(job["date"])
                    ),
                }
                continue
            for previous in page["Items"]:
                try:
                    batch = self.get_json(previous["raw_key"])
                except ObjectNotFound:
                    continue
                for slot, instant in reading_slots(batch):
                    if slot in slots:
                        raise ReadingConflict(instant)
            if "LastEvaluatedKey" not in page:
                return
            params["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def get_job(self, job_id):
        return self.table.get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item")

    def list_jobs(self, owner, building, cursor):
        params = {"Limit": 100, "ConsistentRead": True}
        if cursor:
            params["ExclusiveStartKey"] = {"job_id": cursor}
        filters = Attr("created_at").exists()
        if owner is not None:
            filters &= Attr("owner").eq(owner)
        if building:
            filters &= Attr("building").eq(building)
        params["FilterExpression"] = filters
        page = self.table.scan(**params)
        return page["Items"], page.get("LastEvaluatedKey", {}).get("job_id")

    def authenticate(self, action, username, *arguments):
        cognito = boto3.client("cognito-idp")
        app = {"ClientId": os.environ["COGNITO_CLIENT_ID"]}
        try:
            if action == "register":
                password, role = arguments
                registration = cognito.sign_up(
                    **app, Username=username, Password=password,
                    UserAttributes=[{"Name": "custom:invitation_role", "Value": role}],
                )
                if not registration["UserConfirmed"]:
                    raise AuthError(503, "Account activation is unavailable. Ask a supervisor for help.")
                return {"registered": True}
            if action == "sign_in":
                result = cognito.initiate_auth(
                    **app, AuthFlow="USER_PASSWORD_AUTH",
                    AuthParameters={"USERNAME": username, "PASSWORD": arguments[0]},
                )
            else:
                password, session = arguments
                result = cognito.respond_to_auth_challenge(
                    **app, ChallengeName="NEW_PASSWORD_REQUIRED", Session=session,
                    ChallengeResponses={"USERNAME": username, "NEW_PASSWORD": password},
                )
        except cognito.exceptions.UserNotConfirmedException:
            raise AuthError(400, "This account has not been activated. Ask a supervisor for help.") from None
        except cognito.exceptions.UsernameExistsException:
            raise AuthError(409, "That username is already in use.") from None
        except (cognito.exceptions.NotAuthorizedException, cognito.exceptions.UserNotFoundException):
            raise AuthError(400, "Check your username and password and try again.") from None
        except cognito.exceptions.InvalidPasswordException:
            raise AuthError(400, "Use at least 8 characters with uppercase and lowercase letters, a number, and a symbol.") from None
        except (cognito.exceptions.TooManyRequestsException, cognito.exceptions.LimitExceededException):
            raise AuthError(429, "Too many attempts. Wait before trying again.") from None
        if result.get("ChallengeName") == "NEW_PASSWORD_REQUIRED":
            return {"new_password_required": True, "session": result["Session"]}
        if "AuthenticationResult" in result:
            return {"access_token": result["AuthenticationResult"]["AccessToken"]}
        raise AuthError(400, "This account requires a sign-in challenge that the portal does not support.")

    def create_account(self, username, password, role):
        cognito = boto3.client("cognito-idp")
        user = {"UserPoolId": os.environ["COGNITO_POOL_ID"], "Username": username}
        role_attribute = {"Name": "custom:invitation_role", "Value": role}
        created = True
        try:
            cognito.admin_create_user(
                **user, MessageAction="SUPPRESS", TemporaryPassword=password, UserAttributes=[role_attribute],
            )
        except cognito.exceptions.InvalidPasswordException:
            raise AuthError(400, "Use at least 8 characters with uppercase and lowercase letters, a number, and a symbol.") from None
        except cognito.exceptions.UsernameExistsException:
            existing = cognito.admin_get_user(**user)
            existing_attributes = {item["Name"]: item["Value"] for item in existing["UserAttributes"]}
            if (
                existing["UserStatus"] != "FORCE_CHANGE_PASSWORD"
                or not existing["Enabled"]
                or existing_attributes.get(role_attribute["Name"]) != role
            ):
                raise AccountConflict from None
            created = False
        cognito.admin_add_user_to_group(**user, GroupName=GROUPS[role])
        return created

    def advance(self, job_id, status, **fields):
        values = {
            ":status": status, ":updated": timestamp(),
            ":completed": "COMPLETED", ":failed": "FAILED",
        }
        updates = ["#status = :status", "updated_at = :updated"]
        if status == "PROCESSING":
            updates.append("started_at = if_not_exists(started_at, :updated)")
        if status == "COMPLETED":
            updates.append("report_key = :report")
            values[":report"] = fields["report_key"]
        try:
            self.table.update_item(
                Key={"job_id": job_id},
                UpdateExpression="SET " + ", ".join(updates),
                ConditionExpression="attribute_exists(job_id) AND #status <> :completed AND #status <> :failed",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=values,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            return False
        return True

    def put_json(self, key, data):
        self.s3.put_object(
            Bucket=self.bucket, Key=key, Body=json.dumps(data).encode(), ContentType="application/json",
        )

    def get_json(self, key):
        try:
            response = self.s3.get_object(Bucket=self.bucket, Key=key)
        except self.s3.exceptions.NoSuchKey:
            raise ObjectNotFound(key) from None
        with response["Body"] as body:
            return json.load(body)

    def enqueue(self, message):
        self.sqs.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps(message))

    def receive(self):
        response = self.sqs.receive_message(
            QueueUrl=self.queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=20,
        )
        return response.get("Messages", [])

    def acknowledge(self, message):
        self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"])
