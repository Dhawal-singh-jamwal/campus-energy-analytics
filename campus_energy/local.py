"""Run the API and one worker locally with in-memory adapters."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
from queue import Queue
from threading import Lock, Thread

from .accounts import AccountConflict
from .api import Principal, response, route
from .service import ObjectNotFound, ReadingConflict, process, timestamp

log = logging.getLogger(__name__)


class LocalStore:
    def __init__(self):
        self.jobs = {}
        self.objects = {}
        self.account_roles = {}
        self.reservations = {}
        self.messages = Queue()
        self.lock = Lock()

    def reserve_job(self, job, slots):
        with self.lock:
            existing = self.jobs.get(job["job_id"])
            if existing is not None:
                return existing.copy()
            occupied = self.reservations.setdefault((job["building"], job["date"]), set())
            for slot in slots:
                if slot in occupied:
                    raise ReadingConflict(slots[slot])
            occupied.update(slots)
            self.jobs[job["job_id"]] = job
            return job.copy()

    def get_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            return job.copy() if job is not None else None

    def list_jobs(self, owner, building, cursor):
        with self.lock:
            identifiers = [job_id for job_id in sorted(self.jobs) if not cursor or job_id > cursor]
            page = [
                self.jobs[job_id].copy() for job_id in identifiers[:100]
                if (owner is None or self.jobs[job_id].get("owner") == owner)
                and (not building or self.jobs[job_id]["building"] == building)
            ]
        return page, identifiers[99] if len(identifiers) > 100 else None

    def create_account(self, username, password, role):
        with self.lock:
            if username not in self.account_roles:
                self.account_roles[username] = role
                return True
            if self.account_roles[username] != role:
                raise AccountConflict
            return False

    def advance(self, job_id, status, **fields):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job["status"] in {"COMPLETED", "FAILED"}:
                return False
            now = timestamp()
            if status == "PROCESSING":
                job.setdefault("started_at", now)
            job.update(status=status, updated_at=now, **fields)
            return True

    def put_json(self, key, data):
        with self.lock:
            self.objects[key] = data

    def get_json(self, key):
        with self.lock:
            if key not in self.objects:
                raise ObjectNotFound(key)
            return self.objects[key]

    def enqueue(self, message):
        self.messages.put(message)


def serve_worker(store, delay):
    while True:
        message = store.messages.get()
        try:
            process(store, message, delay)
        except Exception:
            log.exception("Local job failed")
            store.advance(message["job_id"], "FAILED", error="Local processing failed.")
        finally:
            store.messages.task_done()


def make_handler(store, token):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.handle_request(b"")

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 512_000:
                    self.write_result(*response(413, {"error": "Batch exceeds 512 KB."}))
                    return
            except ValueError:
                self.write_result(*response(400, {"error": "Invalid content length."}))
                return
            self.handle_request(self.rfile.read(length))

        def handle_request(self, body):
            headers = {name.lower(): value for name, value in self.headers.items()}
            path, _, query = self.path.partition("?")
            local_users = {
                "Bearer local-technician": Principal("local-technician", "technician", "Demo technician"),
                "Bearer local-supervisor": Principal("local-supervisor", "supervisor", "Demo supervisor"),
            }
            try:
                result = route(
                    store, token, self.command, path, headers, body,
                    query=query, principal=local_users.get(headers.get("authorization")),
                    auth_config={"mode": "local"},
                )
            except Exception:
                log.exception("Local request failed")
                result = response(500, {"error": "Request failed. Retry with the same job ID."})
            self.write_result(*result)

        def write_result(self, status, headers, body):
            content = body.encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--delay", type=float, default=0.75)
    parser.add_argument("--token", default="")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    store = LocalStore()
    Thread(target=serve_worker, args=(store, args.delay), daemon=True).start()
    with ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(store, args.token)) as server:
        print(f"Dashboard at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
