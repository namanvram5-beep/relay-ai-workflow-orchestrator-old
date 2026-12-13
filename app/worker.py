"""Worker process: `python -m app.worker`. Safe to kill -9 at any moment."""

import logging
import signal
import threading

from app.db import init_db
from app.engine import Engine
from app.seed import load_seeds


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    init_db()
    load_seeds()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    Engine().run_forever(stop)


if __name__ == "__main__":
    main()
