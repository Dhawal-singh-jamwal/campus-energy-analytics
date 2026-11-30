"""Validation and group names for campus accounts."""

import re

GROUPS = {"technician": "submitters", "supervisor": "supervisors"}


class AccountConflict(Exception):
    pass


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def string_field(payload, name, limit):
    value = payload.get(name)
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"Enter a valid {name.replace('_', ' ')}.")
    return value


def normalize_username(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{2,31}", value.strip()):
        raise ValueError("Use a username of 3–32 letters, numbers, dots, underscores, or hyphens.")
    return value.strip().lower()


def normalize_account(payload):
    if not isinstance(payload, dict):
        raise ValueError("Expected account details.")
    role = payload.get("role")
    if not isinstance(role, str) or role not in GROUPS:
        raise ValueError("Choose Submitter or Supervisor.")
    return normalize_username(payload.get("username")), string_field(payload, "password", 256), role
