"""`python -m argus.worker`: run the background worker as its own process (set ARGUS_WORKER_IN_PROCESS=false
for the API). Stops cleanly on SIGTERM/SIGINT: the running job pauses at its next window boundary."""

import logging
import signal

from argus.db import Database
from argus.settings import Settings

from . import RUNNERS, Worker


def main() -> None:
    from argus.jobs.binding import make_binder  # imported at run time: the pipeline imports argus.worker
    from argus.pipeline import KIND, make_runner

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    db = Database(settings.database_path)
    db.migrate()
    worker = Worker(settings, db, {**RUNNERS, KIND: make_runner(settings, make_binder(settings, db))})
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.stop())
    worker.run_forever()


if __name__ == "__main__":
    main()
