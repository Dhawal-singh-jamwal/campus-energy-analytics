"""Poll SQS and run jobs on an EC2 instance."""

import json
import logging
import os
import time

from .aws import AwsStore
from .service import process

log = logging.getLogger(__name__)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = AwsStore()
    delay = int(os.environ.get("WORKER_DELAY_SECONDS", "0"))
    while True:
        try:
            messages = store.receive()
        except Exception:
            log.exception("Queue polling failed")
            time.sleep(5)
            continue
        for message in messages:
            try:
                process(store, json.loads(message["Body"]), delay)
                store.acknowledge(message)
            except Exception:
                log.exception("Job attempt failed. SQS will make the message available again.")


if __name__ == "__main__":
    main()
