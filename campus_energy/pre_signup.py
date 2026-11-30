"""Activate public registrations and include their selected role in tokens."""

from .accounts import GROUPS


def handler(event, _context):
    source = event.get("triggerSource", "")
    if source == "PreSignUp_SignUp":
        event["response"]["autoConfirmUser"] = True
    if source.startswith("TokenGeneration_"):
        request = event["request"]
        role = request["userAttributes"].get("custom:invitation_role")
        group = GROUPS.get(role)
        if group:
            configuration = request.get("groupConfiguration") or {}
            groups = configuration.get("groupsToOverride") or []
            if group not in groups:
                event["response"]["claimsOverrideDetails"] = {
                    "groupOverrideDetails": {**configuration, "groupsToOverride": [*groups, group]},
                }
    return event
