"""Generate repeatable 15-minute meter data and submit it to the REST API."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import json
from math import isfinite
import os
import random
import sys
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from .core import LOCATIONS

BUILDINGS = tuple(LOCATIONS)


class ReadingAlreadySubmitted(RuntimeError):
    pass


def upload(url, token, batch):
    headers = {"Content-Type": "application/json", "Idempotency-Key": str(uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url + "/jobs", json.dumps(batch).encode(), headers)
    for attempt in range(3):
        try:
            with urlopen(request, timeout=15) as result:
                return json.load(result)["job_id"]
        except HTTPError as error:
            if error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                details = error.read().decode()
                if error.code == 409:
                    try:
                        problem = json.loads(details)
                    except ValueError:
                        problem = {}
                    if isinstance(problem, dict) and problem.get("code") == "reading_conflict":
                        raise ReadingAlreadySubmitted(problem.get("error", details)) from error
                raise RuntimeError(f"HTTP {error.code}: {details}") from error
        except (TimeoutError, URLError):
            if attempt == 2:
                raise
        sleep(2 ** attempt)


def batch_for(index, first_day, seed):
    building_index = index % len(BUILDINGS)
    day = first_day + timedelta(days=index // len(BUILDINGS))
    start = datetime.combine(day, time.min, timezone.utc)
    randomizer = random.Random(seed + index)
    return {
        "building": BUILDINGS[building_index],
        "readings": [
            {
                "timestamp": (start + timedelta(minutes=15 * interval)).isoformat(),
                "wh": 650 + building_index * 120 + randomizer.randint(0, 350) + (
                    1600 if 32 <= interval < 72 else 0
                ),
            }
            for interval in range(96)
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--interval", type=float, default=0, help="Seconds between submissions. Default sends a burst.")
    parser.add_argument("--date", type=date.fromisoformat, help="Start date in UTC. Without it, advance to fresh dates on conflict.")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.jobs < 1 or not 1 <= args.concurrency <= 20:
        parser.error("Provide at least one job and concurrency from 1 to 20")
    if not isfinite(args.interval) or args.interval < 0:
        parser.error("--interval must be a finite non-negative number")
    token = os.environ.get("CAMPUS_ENERGY_TOKEN", "")
    start = monotonic()
    first_day = args.date or datetime.now(timezone.utc).date()
    days_per_run = (args.jobs + len(BUILDINGS) - 1) // len(BUILDINGS)
    attempts = 1 if args.date else 20

    def run_job(index):
        if args.interval:
            sleep(max(0, start + index * args.interval - monotonic()))
        for attempt in range(attempts):
            batch = batch_for(index, first_day + timedelta(days=attempt * days_per_run), args.seed)
            try:
                return upload(args.url.rstrip("/"), token, batch)
            except ReadingAlreadySubmitted:
                if attempt == attempts - 1:
                    raise

    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            for job_id in executor.map(run_job, range(args.jobs)):
                print(job_id, flush=True)
    except (RuntimeError, URLError, TimeoutError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
