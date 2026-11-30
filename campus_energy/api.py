"""REST routes shared by the local server and API Gateway."""

import base64
from dataclasses import dataclass
from functools import lru_cache
from hmac import compare_digest
import json
import logging
import os
from pathlib import Path
from urllib.parse import parse_qs
from uuid import UUID, uuid4

from .accounts import (
    AccountConflict, AuthError, GROUPS, normalize_account,
    normalize_username, string_field,
)
from .core import BUILDING, LOCATIONS, integer_default
from .service import JobConflict, ObjectNotFound, ReadingConflict, SubmissionBusy, reading_bounds, submit

log = logging.getLogger(__name__)
PUBLIC_ASSETS = {
    "/": ("dashboard.html", "text/html"),
    "/portal.css": ("portal.css", "text/css"),
    "/portal.js": ("portal.js", "text/javascript"),
}


@dataclass(frozen=True)
class Principal:
    subject: str
    role: str
    name: str


def response(status, data):
    return status, {"content-type": "application/json", "cache-control": "no-store"}, json.dumps(
        data, default=integer_default,
    )


def cognito_principal(claims):
    # API Gateway verifies the signature, issuer, audience and scope before invoking Lambda.
    if claims.get("token_use") != "access" or not claims.get("sub"):
        return None
    groups = claims.get("cognito:groups", [])
    if isinstance(groups, str):
        groups = [group.strip().strip('"') for group in groups.strip("[]").split(",")]
    if not isinstance(groups, (list, tuple)):
        groups = []
    name = claims.get("username") or claims.get("cognito:username") or "Campus user"
    if GROUPS["supervisor"] in groups:
        return Principal(claims["sub"], "supervisor", name)
    return Principal(claims["sub"], "technician", name)


def asset(path):
    filename, content_type = PUBLIC_ASSETS[path]
    text = Path(__file__).with_name(filename).read_text(encoding="utf-8")
    headers = {
        "content-type": f"{content_type}; charset=utf-8",
        "cache-control": "no-cache",
        "x-content-type-options": "nosniff",
        "referrer-policy": "no-referrer",
        "content-security-policy": (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; connect-src 'self'"
        ),
    }
    return 200, headers, text


def route(store, token, method, path, headers, body, *, query="", principal=None, auth_config=None):
    config = auth_config or {}
    if method == "GET" and path in PUBLIC_ASSETS:
        return asset(path)
    if method == "GET" and path == "/auth/config":
        return response(200, {**config, "locations": LOCATIONS})
    if method == "POST" and path.startswith("/auth/") and config.get("mode") == "cognito":
        return authenticate(store, path, body)

    portal = path.startswith("/portal/")
    if portal:
        if principal is None:
            return response(401, {"error": "Sign in to continue."})
        if not principal.role:
            return response(403, {"error": "Ask your administrator to assign your account a campus role."})
        path = path.removeprefix("/portal")
        if method == "GET" and path == "/me":
            return response(200, {"name": principal.name, "role": principal.role})
        if method == "POST" and path == "/accounts":
            if principal.role != "supervisor":
                return response(403, {"error": "Only supervisors can create team accounts."})
            return create_account(store, body)
        if method == "GET" and path == "/jobs":
            return list_jobs(store, principal, query)
        if method == "POST" and path == "/jobs" and principal.role != "technician":
            return response(403, {"error": "Only technicians can send readings."})
    else:
        supplied = headers.get("authorization", "")
        if token and not compare_digest(supplied.encode(), f"Bearer {token}".encode()):
            return response(401, {"error": "Enter the simulator access token."})
        principal = None

    if method == "POST" and path == "/jobs":
        return create_job(store, body, headers.get("idempotency-key"), principal)
    if method == "GET" and path.startswith("/jobs/"):
        return job_details(store, path, principal)
    return response(404, {"error": "Route not found."})


def authenticate(store, path, body):
    if len(body) > 8192:
        return response(413, {"error": "Account request exceeds 8 KB."})
    actions = {
        "/auth/register": ("register", ("password",)),
        "/auth/sign-in": ("sign_in", ("password",)),
        "/auth/new-password": ("new_password", ("password", "session")),
    }
    action = actions.get(path)
    if not action:
        return response(404, {"error": "Route not found."})
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("Expected account details.")
        username = normalize_username(data.get("username"))
        limits = {"password": 256, "session": 4096}
        if action[0] == "register":
            _, password, role = normalize_account(data)
            arguments = [password, role]
        else:
            arguments = [string_field(data, field, limits[field]) for field in action[1]]
        result = store.authenticate(action[0], username, *arguments)
    except (UnicodeError, ValueError) as error:
        return response(400, {"error": str(error)})
    except AuthError as error:
        return response(error.status, {"error": str(error)})
    return response(200, result)


def create_account(store, body):
    if len(body) > 4096:
        return response(413, {"error": "Account details exceed 4 KB."})
    try:
        username, password, role = normalize_account(json.loads(body))
        created = store.create_account(username, password, role)
    except (UnicodeError, ValueError) as error:
        return response(400, {"error": str(error)})
    except AccountConflict:
        return response(409, {"error": "That username is already in use."})
    except AuthError as error:
        return response(error.status, {"error": str(error)})
    return response(201 if created else 200, {"username": username, "role": role, "created": created})


def list_jobs(store, principal, query):
    values = parse_qs(query)
    building = values.get("building", [""])[0]
    cursor = values.get("cursor", [""])[0]
    if len(cursor) > 120 or not cursor.isascii():
        return response(400, {"error": "Invalid page cursor."})
    if building and not BUILDING.fullmatch(building):
        return response(400, {"error": "Invalid site ID."})
    owner = principal.subject if principal.role == "technician" else None
    jobs, next_cursor = store.list_jobs(owner, building, cursor)
    return response(200, {"jobs": [public_job(job, store) for job in jobs], "next_cursor": next_cursor})


def create_job(store, body, key, principal):
    if len(body) > 512_000:
        return response(413, {"error": "Batch exceeds 512 KB."})
    try:
        job_id = str(UUID(key)) if key is not None else str(uuid4())
        payload = json.loads(body)
        location = payload.get("building") if isinstance(payload, dict) else None
        if principal and isinstance(payload, dict):
            if not isinstance(location, str) or location not in LOCATIONS:
                raise ValueError("Choose a location from the campus list.")
        job = submit(store, job_id, payload, owner=principal.subject if principal else None)
    except (UnicodeError, ValueError) as error:
        return response(400, {"error": str(error)})
    except JobConflict:
        return response(409, {"error": "This job ID already belongs to a different submission."})
    except ReadingConflict as error:
        return response(409, {
            "code": "reading_conflict",
            "error": f"{LOCATIONS.get(location, location)} already has a reading that overlaps {error.timestamp}.",
        })
    except SubmissionBusy:
        return response(503, {"error": "The reading check is temporarily busy. Retry this submission."})
    return response(202, public_job(job))


def job_details(store, path, principal):
    parts = path.split("/")
    view = parts[3] if len(parts) == 4 else ""
    views = {"report", "readings"} if principal else {"report"}
    if len(parts) not in {3, 4} or (len(parts) == 4 and view not in views):
        return response(404, {"error": "Route not found."})
    try:
        job_id = str(UUID(parts[2]))
    except ValueError:
        return response(404, {"error": "Job not found."})
    job = store.get_job(job_id)
    if job is None or not can_read(job, principal):
        return response(404, {"error": "Job not found."})
    if not view:
        return response(200, public_job(job))
    if view == "report" and job["status"] != "COMPLETED":
        return response(409, {"error": "Report is not ready."})
    if view == "readings" and job["status"] == "QUEUED":
        return response(409, {"error": "Readings become available when processing starts."})
    try:
        key = job["report_key"] if view == "report" else job["raw_key"]
        return response(200, store.get_json(key))
    except ObjectNotFound:
        return response(409, {"error": "The readings or report are not available yet."})


def can_read(job, principal):
    if principal is None:
        return job.get("owner") is None
    return principal.role == "supervisor" or job.get("owner") == principal.subject


def public_job(job, store=None):
    result = {
        field: job[field]
        for field in (
            "job_id", "building", "date", "reading_start", "reading_end",
            "status", "created_at", "started_at", "updated_at", "error",
        )
        if field in job
    }
    if store is not None and "reading_end" not in result and job.get("raw_key"):
        try:
            result.update(reading_bounds(store.get_json(job["raw_key"])))
        except ObjectNotFound:
            pass
    return result


@lru_cache(maxsize=1)
def aws_store():
    from .aws import AwsStore
    return AwsStore()


def handler(event, _context):
    try:
        body = event.get("body") or ""
        body = base64.b64decode(body, validate=True) if event.get("isBase64Encoded") else body.encode()
        context = event["requestContext"]
        claims = context.get("authorizer", {}).get("jwt", {}).get("claims", {})
        status, headers, result = route(
            aws_store(), os.environ["DEMO_TOKEN"], context["http"]["method"],
            event["rawPath"], event.get("headers") or {}, body,
            query=event.get("rawQueryString", ""), principal=cognito_principal(claims),
            auth_config={"mode": "cognito"},
        )
    except Exception:
        log.exception("Request failed")
        status, headers, result = response(500, {"error": "Request failed. Try again."})
    return {"statusCode": status, "headers": headers, "body": result}
