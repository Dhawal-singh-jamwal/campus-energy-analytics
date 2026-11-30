from datetime import date
from unittest import TestCase
from uuid import uuid4

from campus_energy.local import LocalStore
from campus_energy.service import JobConflict, process, submit
from campus_energy.simulator import batch_for


class JobTests(TestCase):
    def setUp(self):
        self.store = LocalStore()
        self.job_id = str(uuid4())
        self.batch = batch_for(0, date(2026, 11, 30), 42)

    def test_repeated_delivery_keeps_report_and_timestamp(self):
        job = submit(self.store, self.job_id, self.batch)
        message = self.store.messages.get_nowait()
        process(self.store, message)
        completed = self.store.get_job(self.job_id)
        process(self.store, message)

        self.assertEqual(self.store.get_job(self.job_id), completed)
        self.assertEqual(completed["status"], "COMPLETED")
        report = self.store.get_json(completed["report_key"])
        self.assertEqual(report["total_wh"], sum(row["wh"] for row in self.batch["readings"]))
        self.assertEqual(len(report["hourly"]), 24)
        self.assertEqual(job["status"], "QUEUED")

    def test_retry_repairs_interrupted_submission(self):
        class InterruptedStore(LocalStore):
            def enqueue(self, message):
                if self.messages.empty() and not getattr(self, "interrupted", False):
                    self.interrupted = True
                    raise OSError("Simulated queue outage")
                super().enqueue(message)

        store = InterruptedStore()
        with self.assertRaises(OSError):
            submit(store, self.job_id, self.batch)
        submit(store, self.job_id, self.batch)
        process(store, store.messages.get_nowait())
        self.assertEqual(store.get_job(self.job_id)["status"], "COMPLETED")

    def test_different_batch_cannot_reuse_job_id(self):
        submit(self.store, self.job_id, self.batch)
        with self.assertRaises(JobConflict):
            submit(self.store, self.job_id, batch_for(1, date(2026, 11, 30), 42))
        self.assertEqual(self.store.messages.qsize(), 1)
