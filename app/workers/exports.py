"""Export worker for the Lending Intelligence pages.

    python -m app.workers.exports run        # loop: build queued exports, delete old files
    python -m app.workers.exports once       # build whatever is queued, then exit

Uses the application's DB pool and Redis (same settings as the API). Run one or
more instances under PM2 next to the API; jobs are taken with BRPOP so several
workers never build the same job. See app/services/export_jobs.py.
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

from app.services import export_jobs as X

logger = logging.getLogger("rpm.exports")


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m app.workers.exports")
    p.add_argument("cmd", choices=("run", "once"))
    a = p.parse_args(argv)
    try:
        return _loop(a.cmd)
    except KeyboardInterrupt:   # pm2 stop / restart (SIGINT): exit cleanly, no traceback
        logger.info("export worker stopped")
        return 0


def _loop(cmd: str) -> int:
    last_cleanup = 0.0
    while True:
        try:
            job_id = X.next_job(timeout=1)
        except X.QueueUnavailable as e:
            logger.warning("%s — retrying in 10 s", e)
            time.sleep(10)
            continue
        if job_id:
            t0 = time.monotonic()
            X.run_job(job_id)
            logger.info("export %s finished in %.1fs", job_id, time.monotonic() - t0)
        elif cmd == "once":
            return 0
        if time.time() - last_cleanup > 600:
            n = X.cleanup()
            if n:
                logger.info("deleted %s expired export files", n)
            last_cleanup = time.time()


if __name__ == "__main__":
    sys.exit(main())
