"""Finishes the orders that the scheduler puts into the queue."""

import logging
import os
import time

import psycopg  # type: ignore[import-not-found]  # installed in the demo's image only
import redis  # type: ignore[import-not-found]  # installed in the demo's image only

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level="INFO")
log = logging.getLogger("worker")
queue = redis.from_url(os.environ["REDIS_URL"])

while True:
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as db:
            log.info("connected to the database")
            while True:
                if job := queue.blpop("orders", timeout=5):
                    db.execute("UPDATE orders SET done = true WHERE id = %s", [int(job[1])])
                    db.commit()
    except psycopg.OperationalError as error:
        log.error("database error, next try in 5 s: %s", error)
        time.sleep(5)
