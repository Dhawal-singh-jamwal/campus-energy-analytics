import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from uuid import uuid4

from campus_energy.api import Principal, cognito_principal, route
from campus_energy.local import LocalStore
from campus_energy.pre_signup import handler as identity_trigger
from campus_energy.service import process


class PortalTests(TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.technician = Principal("meter-operator", "technician", "Technician")
        self.other = Principal("other-operator", "technician", "Other")
        self.supervisor = Principal("team-lead", "supervisor", "Supervisor")

    def request(self, method, path, data=None, principal=None, token=None, key=None, query=""):
        headers = {}
        if token:
            headers["authorization"] = "Bearer " + token
        if key:
            headers["idempotency-key"] = key
        code, _, body = route(
            self.store, "simulator-token", method, path, headers,
            json.dumps(data).encode() if data is not None else b"",
            principal=principal, query=query,
        )
        return code, json.loads(body)

    def batch(self, building, principal=None, key=None):
        path = "/portal/jobs" if principal else "/jobs"
        return self.request(
            "POST", path,
            {"building": building, "readings": [{"timestamp": "2026-01-01T09:00:00Z", "wh": 1200}]},
            principal=principal, token=None if principal else "simulator-token", key=key,
        )

    def test_technician_isolated_supervisor_can_read_all_sites_and_simulator(self):
        status, library = self.batch("main-library", self.technician)
        self.assertEqual(status, 202)
        _, lab = self.batch("cs", self.other)
        _, simulator = self.batch("sports-complex")
        for _ in range(3):
            process(self.store, self.store.messages.get_nowait())
        _, own = self.request("GET", "/portal/jobs", principal=self.technician)
        _, all_jobs = self.request("GET", "/portal/jobs", principal=self.supervisor)
        _, filtered = self.request("GET", "/portal/jobs", principal=self.supervisor, query="building=sports-complex")
        self.assertEqual(own["jobs"][0]["job_id"], library["job_id"])
        self.assertEqual(len(own["jobs"]), 1)
        self.assertEqual({job["job_id"] for job in all_jobs["jobs"]}, {
            library["job_id"], lab["job_id"], simulator["job_id"],
        })
        self.assertEqual([job["job_id"] for job in filtered["jobs"]], [simulator["job_id"]])
        self.assertEqual(self.request("GET", f'/portal/jobs/{lab["job_id"]}/readings', principal=self.technician)[0], 404)
        self.assertEqual(self.request("GET", f'/jobs/{library["job_id"]}/report', token="simulator-token")[0], 404)
        for job in [library, lab, simulator]:
            path = '/portal/jobs/' + job["job_id"]
            self.assertEqual(self.request("GET", path + "/readings", principal=self.supervisor)[1]["readings"][0]["wh"], 1200)
            self.assertEqual(self.request("GET", path + "/report", principal=self.supervisor)[1]["total_wh"], 1200)
        self.assertEqual(self.request("GET", f'/jobs/{simulator["job_id"]}/report', token="simulator-token")[0], 200)

    def test_supervisor_can_create_either_role_and_technician_cannot(self):
        for role in ["technician", "supervisor"]:
            account = {"username": "demo-" + role, "password": "Temporary-123", "role": role}
            self.assertEqual(self.request("POST", "/portal/accounts", account, principal=self.technician)[0], 403)
            self.assertEqual(self.request("POST", "/portal/accounts", account, token="simulator-token")[0], 401)
            self.assertEqual(
                self.request("POST", "/portal/accounts", account, principal=self.supervisor),
                (201, {"username": account["username"], "role": role, "created": True}),
            )
            account["role"] = "technician" if role == "supervisor" else "supervisor"
            self.assertEqual(self.request("POST", "/portal/accounts", account, principal=self.supervisor)[0], 409)
        self.assertEqual(self.batch("main-library", self.supervisor)[0], 403)

    def test_request_key_is_bound_to_technician(self):
        key = str(uuid4())
        self.assertEqual(self.batch("main-library", self.technician, key=key)[0], 202)
        self.assertEqual(self.batch("main-library", self.technician, key=key)[0], 202)
        self.assertEqual(self.batch("main-library", self.other, key=key)[0], 409)
        self.assertEqual(self.batch("main-library", key=key)[0], 409)

    def test_cognito_claims_are_checked_by_group_and_token_type(self):
        claims = {"sub": "abc", "token_use": "access", "username": "demo"}
        self.assertEqual(cognito_principal({**claims, "cognito:groups": "[submitters]"}).role, "technician")
        self.assertEqual(cognito_principal({**claims, "cognito:groups": ["supervisors"]}).role, "supervisor")
        self.assertEqual(cognito_principal({**claims, "cognito:groups": "[supervisors2]"}).role, "technician")
        self.assertIsNone(cognito_principal({**claims, "token_use": "id", "cognito:groups": ["supervisors"]}))

    def test_public_registration_accepts_exactly_the_two_roles(self):
        calls = []
        self.store.authenticate = lambda *args: calls.append(args) or {"registered": True}
        for role in ("technician", "supervisor", "admin"):
            details = {"username": "Student-1", "password": "Starter-1", "role": role}
            code, _, body = route(
                self.store, "simulator-token", "POST", "/auth/register", {}, json.dumps(details).encode(),
                auth_config={"mode": "cognito"},
            )
            if role == "admin":
                self.assertEqual(code, 400)
            else:
                self.assertEqual(json.loads(body), {"registered": True})
        self.assertEqual(calls, [
            ("register", "student-1", "Starter-1", "technician"),
            ("register", "student-1", "Starter-1", "supervisor"),
        ])

    def test_identity_trigger_confirms_signup_and_applies_role_to_tokens(self):
        sign_up = {"triggerSource": "PreSignUp_SignUp", "response": {}}
        self.assertEqual(identity_trigger(sign_up, None)["response"], {"autoConfirmUser": True})
        for role, group in [("technician", "submitters"), ("supervisor", "supervisors")]:
            token = {
                "triggerSource": "TokenGeneration_Authentication", "response": {},
                "request": {"userAttributes": {"custom:invitation_role": role}},
            }
            groups = identity_trigger(token, None)["response"]["claimsOverrideDetails"]["groupOverrideDetails"]
            self.assertEqual(groups["groupsToOverride"], [group])

    def test_hourly_and_quarter_hour_readings_conflict_at_same_location(self):
        original = {"building": "main-library", "interval_minutes": 60, "readings": [
            {"timestamp": "2026-11-30T09:00:00Z", "wh": 1600},
        ]}
        attempted = {"building": "main-library", "readings": [
            {"timestamp": "2026-11-30T14:45:00+05:30", "wh": 1200},
            {"timestamp": "2026-11-30T10:00:00Z", "wh": 1200},
        ]}
        self.assertEqual(self.request("POST", "/portal/jobs", original, self.technician)[0], 202)
        status, result = self.request("POST", "/portal/jobs", attempted, self.other)
        self.assertEqual(status, 409)
        self.assertEqual(result["code"], "reading_conflict")
        self.assertIn("09:15:00Z", result["error"])
        self.assertEqual(self.request("POST", "/portal/jobs", {**attempted, "building": "hostel-a"}, self.other)[0], 202)
        self.assertEqual(self.request("POST", "/portal/jobs", {**attempted, "readings": attempted["readings"][1:]}, self.other)[0], 202)
        self.assertEqual(self.store.messages.qsize(), 3)

    def test_same_location_and_time_cannot_be_submitted_concurrently(self):
        barrier = Barrier(2)

        def submit_one(principal):
            barrier.wait(timeout=5)
            return self.batch("electrical-department", principal)[0]

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(submit_one, (self.technician, self.other))), [202, 409])
        self.assertEqual(self.store.messages.qsize(), 1)

    def test_location_dropdown_configuration_and_validation(self):
        code, config = self.request("GET", "/auth/config")
        self.assertEqual(code, 200)
        self.assertEqual(len(config["locations"]), 11)
        self.assertEqual(config["locations"]["main-library"], "Library")
        self.assertEqual(config["locations"]["hostel-d"], "Hostel-D")
        self.assertEqual(self.batch("invented-location", self.technician)[0], 400)
