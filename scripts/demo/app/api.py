"""Shows the open orders."""

import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg  # type: ignore[import-not-found]  # installed in the demo's image only

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level="INFO")
log = logging.getLogger("api")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        try:
            with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as db:
                [count] = db.execute("SELECT count(*) FROM orders WHERE NOT done").fetchone()
            status, text = 200, f"{count} open orders\n"
        except psycopg.Error:
            log.exception("GET %s failed", self.path)
            status, text = 500, "Internal Server Error\n"
        self.send_response(status)
        self.end_headers()
        self.wfile.write(text.encode())


log.info("listening on port 8000")
ThreadingHTTPServer(("", 8000), Handler).serve_forever()
