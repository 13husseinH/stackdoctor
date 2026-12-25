"""Creates an order every ten seconds."""

import logging
import os
import time

import psycopg  # type: ignore[import-not-found]  # installed in the demo's image only
import redis  # type: ignore[import-not-found]  # installed in the demo's image only

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level="INFO")
queue = redis.from_url(os.environ["REDIS_URL"])

with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as db:
    db.execute("CREATE TABLE IF NOT EXISTS orders (id serial, done bool DEFAULT false)")
    db.commit()
    logging.info("scheduler started")
    while True:
        [number] = db.execute("INSERT INTO orders DEFAULT VALUES RETURNING id").fetchone()
        db.commit()
        queue.rpush("orders", number)
        time.sleep(10)
