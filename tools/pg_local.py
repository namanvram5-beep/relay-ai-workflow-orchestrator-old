#!/usr/bin/env python3
"""Start a throwaway local PostgreSQL (no Docker, no admin rights) for testing
Relay's PostgreSQL code path. Dev-only tool, NOT a runtime dependency:

    pip install pgserver==0.1.4
    python tools/pg_local.py            # prints a SQLAlchemy URL and keeps the server up
    python tools/pg_local.py --stop

Then e.g.  DATABASE_URL=<url> uvicorn app.main:app ...   or
           RELAY_TEST_DATABASE_URL=<url> python -m pytest
"""

import argparse
import os
import tempfile

import pgserver  # dev-only

ap = argparse.ArgumentParser()
ap.add_argument("--dir", default=os.path.join(tempfile.gettempdir(), "relay_pg"))
ap.add_argument("--stop", action="store_true")
a = ap.parse_args()

srv = pgserver.get_server(a.dir, cleanup_mode="stop" if a.stop else None)
uri = srv.get_uri()  # postgresql://postgres:@127.0.0.1:PORT/postgres
if a.stop:
    srv.cleanup()
    print("stopped")
else:
    print(uri.replace("postgresql://", "postgresql+psycopg://", 1))
