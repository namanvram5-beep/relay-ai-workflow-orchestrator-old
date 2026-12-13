"""Shared fixtures: a temp SQLite DB, an in-memory mock world, and an engine."""

import json
import os
import time
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import config
from app.db import Base, init_db, make_engine
from app.engine import Engine
from app.main import create_app

TOKEN = config.API_TOKEN
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class SimulatedCrash(BaseException):
    """BaseException so the engine's generic error handling cannot swallow it:
    it models the process dying, not a step failing."""


class FakeWorld:
    """Same semantics as scripts/mock_world.py: ledger + Idempotency-Key replay."""

    def __init__(self):
        self.ledger = []
        self.seen = []              # every request that reached the "network", side effect or not
        self.idem = {}
        self.orders = {"ord_2001": {"status": "processing", "amount_usd": 89.0},
                       "ord_2002": {"status": "delivered", "amount_usd": 45.5},
                       "ord_2003": {"status": "processing", "amount_usd": 210.0}}
        self.fail_next = 0          # respond 503 to the next N side-effect calls
        self.crash_after = None     # action name: record side effect, then "kill" the worker

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(f"{request.method} {request.url}")
        path = request.url.path
        body = json.loads(request.content or b"{}")
        if request.method == "GET" and path.startswith("/orders/"):
            oid = path.split("/")[2]
            return httpx.Response(200, json={"order_id": oid, **self.orders[oid]}) if oid in self.orders \
                else httpx.Response(404, json={"error": {"message": "unknown order"}})
        if self.fail_next > 0:
            self.fail_next -= 1
            return httpx.Response(503, json={"error": {"message": "down (injected)"}})
        key = request.headers.get("Idempotency-Key")
        action = {"/email/send": "email.send", "/chat/message": "chat.message", "/shipments": "shipment.create"}.get(path)
        if path.endswith("/refund"):
            action = "order.refund"
        elif path.endswith("/replacement"):
            action = "order.replacement"
        if key and key in self.idem:
            self.ledger.append({"action": action, "payload": body, "key": key, "replayed": True})
            status, resp = self.idem[key]
            return httpx.Response(status, json=resp, headers={"x-mockworld-replayed": "true"})
        if action == "order.refund":
            oid = path.split("/")[2]
            self.orders[oid]["status"] = "refunded"
            status, resp = 200, {"status": "refunded", "reference_id": f"ref_{uuid.uuid4().hex[:6]}"}
        elif action == "shipment.create":
            status, resp = 201, {"shipment_id": f"shp_{uuid.uuid4().hex[:6]}"}
        else:
            status, resp = 200, {"delivered": True, "notification_id": f"n_{uuid.uuid4().hex[:6]}"}
        self.ledger.append({"action": action, "payload": body, "key": key, "replayed": False})
        if key:
            self.idem[key] = (status, resp)
        if self.crash_after == action:
            self.crash_after = None
            raise SimulatedCrash(f"worker died after {action} landed, before the step was persisted")
        return httpx.Response(status, json=resp)

    def executed(self, action=None):
        return [e for e in self.ledger if not e["replayed"] and (action is None or e["action"] == action)]


@pytest.fixture
def sf(tmp_path):
    """Fresh database per test: a temp SQLite file by default, or the database in
    RELAY_TEST_DATABASE_URL (e.g. PostgreSQL), whose tables are dropped and
    recreated for every test."""
    url = os.getenv("RELAY_TEST_DATABASE_URL")
    eng = make_engine(url or f"sqlite:///{tmp_path / 'test.db'}")
    if url:
        Base.metadata.drop_all(eng)
    init_db(eng)
    yield sessionmaker(bind=eng, expire_on_commit=False)
    eng.dispose()


@pytest.fixture
def world():
    return FakeWorld()


@pytest.fixture
def make_engine_for(sf, world):
    def factory(provider=None):
        client = httpx.Client(transport=httpx.MockTransport(world.handler))
        return Engine(session_factory=sf, http_client=client, provider=provider, sleep=lambda _s: None)
    return factory


@pytest.fixture
def client(sf):
    with TestClient(create_app(session_factory=sf, seed=True)) as c:
        yield c


def run_until_settled(engine, client, run_id, timeout=15, settle=("succeeded", "failed", "cancelled", "waiting_approval")):
    deadline = time.time() + timeout
    while time.time() < deadline:
        engine.run_once()
        run = client.get(f"/runs/{run_id}", headers=AUTH).json()
        if run["status"] in settle:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not settle: {run['status']}")
