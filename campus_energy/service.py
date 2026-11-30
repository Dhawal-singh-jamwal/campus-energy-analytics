"""Job submission and worker processing."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import time

from .core import normalize_batch, reading_slots, summarize

log = logging.getLogger(__name__)


class JobConflict(Exception):
    pass


class ReadingConflict(Exception):
    def __init__(self, timestamp):
        self.timestamp = timestamp


class SubmissionBusy(Exception):
    pass


class ObjectNotFound(Exception):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def reading_bounds(batch):
    starts = [datetime.fromisoformat(reading["timestamp"]) for reading in batch["readings"]]
    end = max(starts) + timedelta(minutes=batch.get("interval_minutes", 15))
    return {
        "reading_start": min(starts).isoformat().replace("+00:00", "Z"),
        "reading_end": end.isoformat().replace("+00:00", "Z"),
    }


def submit(store, job_id, payload, owner=None):
    batch = normalize_batch(payload)
    digest = hashlib.sha256(json.dumps(batch, sort_keys=True).encode()).hexdigest()
    raw_key = f'raw/{batch["date"]}/{job_id}.json'
    record = {
        "job_id": job_id,
        "building": batch["building"],
        "date": batch["date"],
        "digest": digest,
        "status": "QUEUED",
        "created_at": timestamp(),
        "raw_key": raw_key,
        "slot_guard": True,
        **reading_bounds(batch),
    }
    if owner is not None:
        record["owner"] = owner
    job = store.get_job(job_id) or store.reserve_job(record, dict(reading_slots(batch)))
    if job["digest"] != digest or job.get("owner") != owner:
        raise JobConflict
    if job["status"] == "QUEUED":
        # An interrupted submission can repeat both operations with the same ID.
        store.put_json(raw_key, batch)
        store.enqueue({"job_id": job_id, "raw_key": raw_key})
    return job


def process(store, message, delay=0):
    job_id = message["job_id"]
    job = store.get_job(job_id)
    if job is None or job["raw_key"] != message["raw_key"]:
        raise ValueError(f"Queue message does not identify a known job: {job_id}")
    if job["status"] in {"COMPLETED", "FAILED"}:
        return
    if not store.advance(job_id, "PROCESSING"):
        return
    log.info("Processing job %s", job_id)
    if delay:
        time.sleep(delay)
    batch = store.get_json(job["raw_key"])
    report_key = f"reports/{job_id}.json"
    store.put_json(report_key, summarize(batch))
    store.advance(job_id, "COMPLETED", report_key=report_key)
    log.info("Completed job %s", job_id)
